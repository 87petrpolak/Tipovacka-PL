"""Orchestrace synchronizace s Livesportem: týmy, výsledky, soupisky, střelci."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

from sqlalchemy.orm import Session, joinedload

from app.models.models import DataRefreshLog, Fixture, Gameweek, Player, Prediction, ScorerNomination, Team
from app.providers import livesport_provider as lp
from app.services.scoring import compute_match_points, compute_scorer_points


def sync_teams(db: Session) -> None:
    """Přiřadí Flashscore external_id/slug našim týmům (jednorázově, idempotentní)."""
    teams_by_name = {t.name: t for t in db.query(Team).all()}
    changed = False
    for name, (slug, team_id) in lp.TEAM_IDS.items():
        team = teams_by_name.get(name)
        if team and (team.external_id != team_id or team.slug != slug):
            team.external_id = team_id
            team.slug = slug
            changed = True
    if changed:
        db.commit()


def refresh_results(db: Session, day_offsets: range = range(-14, 8)) -> DataRefreshLog:
    """Stáhne aktuální/dokončené zápasy Premier League a promítne je do Fixture."""
    sync_teams(db)

    teams_by_ext_id = {t.external_id: t for t in db.query(Team).filter(Team.external_id.isnot(None)).all()}
    added, updated, skipped = 0, 0, 0
    notes = []

    try:
        scraped = lp.fetch_pl_matches(day_offsets)
    except Exception as e:
        log = DataRefreshLog(provider="livesport", success=False, notes=f"Chyba stahování: {e}")
        db.add(log)
        db.commit()
        return log

    # Všechny zápasy jedním dotazem — dotaz na každý stažený zápas zvlášť by při
    # vzdálené databázi trval desítky sekund.
    fixtures_by_teams = {(f.home_team_id, f.away_team_id): f for f in db.query(Fixture).all()}

    for m in scraped:
        home_team = teams_by_ext_id.get(m.home_team_ext_id)
        away_team = teams_by_ext_id.get(m.away_team_ext_id)
        if not home_team or not away_team:
            skipped += 1
            continue

        fixture = fixtures_by_teams.get((home_team.id, away_team.id))
        if not fixture:
            skipped += 1
            continue

        changed = False
        if fixture.external_id != m.external_id:
            fixture.external_id = m.external_id
            changed = True
        if m.kickoff_at and fixture.kickoff_at != m.kickoff_at:
            fixture.kickoff_at = m.kickoff_at
            changed = True
        if fixture.home_score != m.home_score or fixture.away_score != m.away_score:
            fixture.home_score = m.home_score
            fixture.away_score = m.away_score
            changed = True
        if fixture.is_finished != m.is_finished:
            fixture.is_finished = m.is_finished
            changed = True

        if changed:
            updated += 1
            _recompute_predictions(db, fixture)

    log = DataRefreshLog(
        provider="livesport",
        records_added=added,
        records_updated=updated,
        records_skipped=skipped,
        success=True,
        notes="; ".join(notes) or None,
    )
    db.add(log)
    db.commit()

    # Po aktualizaci výsledků dotáhni i statistiky střelců pro dokončené zápasy.
    refresh_scorer_stats(db)

    return log


def _recompute_predictions(db: Session, fixture: Fixture) -> None:
    predictions = db.query(Prediction).filter(Prediction.fixture_id == fixture.id).all()
    for pred in predictions:
        pred.points = compute_match_points(fixture.home_score, fixture.away_score, pred.tip_home, pred.tip_away)
    db.commit()


def sync_squad(db: Session, team: Team, scraped: list[dict]) -> dict[str, int]:
    """Srovná hráče týmu v DB s aktuální soupiskou z Livesportu.

    Nový hráč se přidá, přestupující se přesune (jen pokud na něm nevisí nominace,
    jinak by se přepsala historie), hráč mimo soupisku se jen skryje (is_active=False)
    — nominace na něj zůstávají v historii. Prázdná soupiska = chyba stahování, nic nemažeme."""
    stats = {"added": 0, "moved": 0, "deactivated": 0, "reactivated": 0}
    if not scraped:
        return stats

    live_ids = set()
    for p in scraped:
        live_ids.add(p["external_id"])
        player = db.query(Player).filter(Player.external_id == p["external_id"]).first()
        if player is None:
            player = db.query(Player).filter(Player.name == p["name"], Player.team_id == team.id).first()
            if player is not None:
                player.external_id = p["external_id"]
        if player is None:
            db.add(Player(name=p["name"], position=p["position"], external_id=p["external_id"],
                          team_id=team.id, is_active=True))
            stats["added"] += 1
            continue

        if player.team_id != team.id:
            if db.query(ScorerNomination).filter(ScorerNomination.player_id == player.id).first():
                continue  # historie nominací patří původnímu týmu
            player.team_id = team.id
            stats["moved"] += 1
        player.name = p["name"]
        player.position = p["position"] or player.position
        if not player.is_active:
            player.is_active = True
            stats["reactivated"] += 1

    for player in db.query(Player).filter(Player.team_id == team.id, Player.is_active == True).all():  # noqa: E712
        if player.external_id not in live_ids:
            player.is_active = False
            stats["deactivated"] += 1

    db.commit()
    return stats


def refresh_squads(db: Session) -> dict[str, int]:
    """Znovu stáhne soupisky všech 20 týmů. Chyba u jednoho týmu neshodí ostatní."""
    sync_teams(db)
    totals = {"added": 0, "moved": 0, "deactivated": 0, "reactivated": 0, "failed_teams": 0}
    for team in db.query(Team).filter(Team.external_id.isnot(None), Team.slug.isnot(None)).all():
        try:
            scraped = lp.scrape_squad(team.slug, team.external_id)
        except Exception:
            totals["failed_teams"] += 1
            continue
        for k, v in sync_squad(db, team, scraped).items():
            totals[k] += v
    return totals


def ensure_squad(db: Session, team: Team) -> list[Player]:
    """Aktivní hráči týmu; když tým nemá žádné, soupisku nejdřív stáhne z Livesportu."""
    def active() -> list[Player]:
        return db.query(Player).filter(Player.team_id == team.id, Player.is_active == True).all()  # noqa: E712

    existing = active()
    if existing:
        return existing

    if not team.slug or not team.external_id:
        sync_teams(db)
        db.refresh(team)
    if not team.slug or not team.external_id:
        return []

    try:
        scraped = lp.scrape_squad(team.slug, team.external_id)
    except Exception:
        return []

    sync_squad(db, team, scraped)
    return active()


STATS_RESYNC_WINDOW = timedelta(hours=24)


def _needs_stats_sync(fixture: Fixture, now: datetime) -> bool:
    """Statistiky se stahují jednou po skončení zápasu a pak ještě opakovaně do 24 h od výkopu
    (opravy gólů/asistencí na Livesportu); starší hotové zápasy se už nehýbou."""
    if fixture.stats_synced_at is None:
        return True
    return fixture.kickoff_at is not None and now - fixture.kickoff_at < STATS_RESYNC_WINDOW


def refresh_scorer_stats(db: Session) -> None:
    """Pro dokončené zápasy s nominacemi dotáhne góly/asistence/nastoupení a přepočítá body.
    Stahuje jen zápasy, které to potřebují (viz _needs_stats_sync), a to paralelně."""
    now = datetime.utcnow()
    finished = db.query(Fixture).filter(
        Fixture.is_finished == True,  # noqa: E712
        Fixture.external_id.isnot(None),
    ).all()
    todo = [f for f in finished if _needs_stats_sync(f, now)]
    if not todo:
        return

    noms_by_fixture: dict[int, list[ScorerNomination]] = {}
    nominations = (
        db.query(ScorerNomination)
        .options(joinedload(ScorerNomination.player))
        .filter(ScorerNomination.gameweek_id.in_({f.gameweek_id for f in todo}))
        .all()
    )
    for fixture in todo:
        teams = {fixture.home_team_id, fixture.away_team_id}
        noms_by_fixture[fixture.id] = [
            n for n in nominations
            if n.gameweek_id == fixture.gameweek_id and n.player and n.player.team_id in teams
        ]

    to_fetch = [f for f in todo if noms_by_fixture[f.id]]
    for fixture in todo:
        if not noms_by_fixture[fixture.id]:
            fixture.stats_synced_at = now  # nikdo z nikoho nenominoval — není co stahovat

    def fetch(fixture: Fixture):
        try:
            return lp.fetch_match_player_events(fixture.external_id)
        except Exception:
            return None

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(fetch, to_fetch))

    for fixture, events in zip(to_fetch, results):
        if events is None:
            continue  # chyba stahování — zkusí se příště, stats_synced_at zůstává
        events_by_ext_id = {k: v for k, v in events.items() if v.get("player_external_id")}
        for nom in noms_by_fixture[fixture.id]:
            if not nom.player.external_id:
                continue
            ev = events_by_ext_id.get(nom.player.external_id)
            if ev is None:
                nom.goals, nom.assists, nom.played = 0, 0, False
            else:
                nom.goals, nom.assists, nom.played = ev["goals"], ev["assists"], ev["played"]
            nom.points = compute_scorer_points(True, nom.goals, nom.assists, nom.played)
        fixture.stats_synced_at = now

    db.commit()


def current_gameweek(db: Session) -> Gameweek | None:
    """První kolo, které ještě nemá všechny zápasy dohrané — kolo pro tipování.

    Jeden dotaz místo N+1 (dřív se pro každé kolo zvlášť lazy-loadovaly
    fixtures — 38 dalších dotazů navíc, znatelně pomalé na pomalejším
    síťovém spojení, např. z cloudové naplánované úlohy).
    """
    gw = (
        db.query(Gameweek)
        .join(Fixture, Fixture.gameweek_id == Gameweek.id)
        .filter(Fixture.is_finished == False)  # noqa: E712
        .order_by(Gameweek.number)
        .first()
    )
    if gw is not None:
        return gw
    return db.query(Gameweek).order_by(Gameweek.number.desc()).first()
