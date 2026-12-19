import os
import socket
from urllib.parse import urlparse

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker, DeclarativeBase


def _resolve_ipv4_hostaddr(url: str) -> str | None:
    """IPv4 adresa Postgres hostitele, nebo None když se nepodaří zjistit.

    Supabase pooler hostname má i AAAA (IPv6) záznam, ale řada prostředí
    (GitHub Actions runnery, a zjevně i občas Streamlit Cloud) na IPv6
    reálně nedosáhne — spojení pak padá na OperationalError. `hostaddr`
    donutí psycopg připojit se rovnou na IPv4, zatímco `host` v URL
    zůstává zachovaný pro TLS ověření."""
    try:
        host = urlparse(url).hostname
        if not host:
            return None
        return socket.getaddrinfo(host, None, socket.AF_INET)[0][4][0]
    except Exception:
        return None


def _normalize_pg_url(url: str) -> str:
    """Vynutí driver psycopg (v3) explicitně — bez toho si SQLAlchemy může
    na nepodporované verzi Pythonu zvolit dialekt, pro který chybí balíček
    (viděno: zkusilo `psycopg`, ale nainstalovaný byl jen psycopg2-binary)."""
    url = url.replace("postgres://", "postgresql://", 1)
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]
    return url


def _get_db_url() -> str:
    # 1. Streamlit secrets (produkce — Supabase/Postgres)
    try:
        import streamlit as st
        url = st.secrets.get("DATABASE_URL", "")
        if url:
            return _normalize_pg_url(url)
    except Exception:
        pass

    # 2. Env proměnná (lokální vývoj s Postgres)
    url = os.environ.get("DATABASE_URL", "")
    if url:
        return _normalize_pg_url(url)

    # 3. SQLite fallback (lokální vývoj)
    db_path = os.environ.get("TIPOVACKA_PL_DB", "tipovacka_pl.db")
    return f"sqlite:///{db_path}"


_DB_URL = _get_db_url()
_is_sqlite = _DB_URL.startswith("sqlite")

if _is_sqlite:
    engine = create_engine(
        _DB_URL,
        connect_args={"check_same_thread": False},
        pool_pre_ping=True,
    )
else:
    _connect_args = {"connect_timeout": 10}
    _hostaddr = _resolve_ipv4_hostaddr(_DB_URL)
    if _hostaddr:
        _connect_args["hostaddr"] = _hostaddr
    engine = create_engine(
        _DB_URL,
        pool_pre_ping=True,
        connect_args=_connect_args,
        pool_size=2,
        max_overflow=3,
        pool_recycle=300,
    )

SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


class Base(DeclarativeBase):
    pass


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db():
    from app.models import models  # noqa: F401 — registers all models
    Base.metadata.create_all(engine)
    _migrate_additive()
    from app.services.seed import seed_if_empty
    db = SessionLocal()
    try:
        seed_if_empty(db)
    finally:
        db.close()


def _migrate_additive():
    """Přídavné migrace pro sloupce přidané po prvním nasazení."""
    with engine.connect() as conn:
        if _is_sqlite:
            def cols(table):
                return {row[1] for row in conn.execute(text(f"PRAGMA table_info({table})"))}
            if "reminder_sent_at" not in cols("gameweeks"):
                conn.execute(text("ALTER TABLE gameweeks ADD COLUMN reminder_sent_at DATETIME"))
            if "is_active" not in cols("players"):
                conn.execute(text("ALTER TABLE players ADD COLUMN is_active BOOLEAN NOT NULL DEFAULT 1"))
            if "stats_synced_at" not in cols("fixtures"):
                conn.execute(text("ALTER TABLE fixtures ADD COLUMN stats_synced_at DATETIME"))
                _backfill_stats_synced(conn, "datetime(kickoff_at, '+1 day') < datetime('now')")
            conn.commit()
        else:
            conn.execute(text("ALTER TABLE gameweeks ADD COLUMN IF NOT EXISTS reminder_sent_at TIMESTAMP"))
            conn.execute(text("ALTER TABLE players ADD COLUMN IF NOT EXISTS is_active BOOLEAN NOT NULL DEFAULT TRUE"))
            had = conn.execute(text(
                "SELECT 1 FROM information_schema.columns WHERE table_name='fixtures' AND column_name='stats_synced_at'"
            )).first()
            if not had:
                conn.execute(text("ALTER TABLE fixtures ADD COLUMN IF NOT EXISTS stats_synced_at TIMESTAMP"))
                _backfill_stats_synced(conn, "kickoff_at + interval '1 day' < now()")
            conn.commit()


def _backfill_stats_synced(conn, older_than_sql: str) -> None:
    """Při zavedení sloupce označí už dříve zpracované (starší než den) zápasy za synchronizované,
    ať se jejich statistiky nestahují znovu."""
    conn.execute(text(
        f"UPDATE fixtures SET stats_synced_at = kickoff_at WHERE is_finished AND kickoff_at IS NOT NULL AND {older_than_sql}"
    ))
