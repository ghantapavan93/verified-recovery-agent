"""Database engine + session management.

SQLite by default (zero infra); the same SQLModel schema runs on PostgreSQL in production. Foreign
keys are enforced on SQLite via a PRAGMA so referential-integrity tests behave like Postgres.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Iterator
from pathlib import Path

from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlmodel import Session, SQLModel, create_engine

from app.config import get_settings

_settings = get_settings()
_log = logging.getLogger("vra.db")
_AFTER_ROLLBACK = "after_rollback"


def _ensure_sqlite_dir(url: str) -> None:
    """Make sure the parent dir for a file-based SQLite DB exists."""
    prefix = "sqlite:///"
    if url.startswith(prefix):
        db_path = url[len(prefix):]
        if db_path and db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)


def _normalize_db_url(url: str) -> str:
    """SQLAlchemy needs an explicit driver. We ship psycopg (v3, the ``postgres`` extra), so map the
    Postgres URL shapes managed providers hand out — Neon/Render give ``postgresql://`` and some give
    the legacy ``postgres://`` — onto the psycopg3 driver. Non-Postgres URLs (SQLite) pass through."""
    for prefix in ("postgresql+psycopg://",):
        if url.startswith(prefix):
            return url
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url[len("postgresql://"):]
    return url


_db_url = _normalize_db_url(_settings.database_url)
_ensure_sqlite_dir(_db_url)

_connect_args = {"check_same_thread": False} if _settings.is_sqlite else {}
# On a managed Postgres (Neon) that scales to zero, connections drop while suspended; pre-ping
# revalidates a connection before use and recycle drops stale ones, so the first request after a
# resume succeeds instead of erroring. SQLite keeps its original (pool-less) behaviour.
_engine_kwargs: dict = {} if _settings.is_sqlite else {"pool_pre_ping": True, "pool_recycle": 300}
engine: Engine = create_engine(
    _db_url,
    echo=os.getenv("VRA_SQL_ECHO") == "1",
    connect_args=_connect_args,
    **_engine_kwargs,
)


@event.listens_for(Engine, "connect")
def _set_sqlite_pragma(dbapi_connection, _connection_record):  # noqa: ANN001
    """Enforce FK constraints on SQLite (off by default)."""
    if _settings.is_sqlite:
        cur = dbapi_connection.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()


def init_db() -> None:
    """Create all tables. Import models for side-effect registration first."""
    import app.domain.models  # noqa: F401  (registers tables on SQLModel.metadata)

    SQLModel.metadata.create_all(engine)


def drop_all() -> None:
    import app.domain.models  # noqa: F401

    SQLModel.metadata.drop_all(engine)


def run_after_rollback(session: Session, fn: Callable[[Session], None]) -> None:
    """Register ``fn`` to run in a fresh transaction if this request's transaction is rolled back.

    A denied or failed gateway action raises, so the request's transaction is rolled back and every row
    it wrote is discarded, including the audit row that records the denial. Callbacks registered here
    re-record that evidence after the rollback. They do nothing when the request commits normally.
    """
    session.info.setdefault(_AFTER_ROLLBACK, []).append(fn)


def session_scope(bind: Engine) -> Iterator[Session]:
    """A request-scoped session that rolls back on error, then persists any after-rollback records."""
    with Session(bind) as session:
        try:
            yield session
        except Exception:
            session.rollback()
            _flush_after_rollback(session)
            raise
        finally:
            session.info.pop(_AFTER_ROLLBACK, None)


def _flush_after_rollback(session: Session) -> None:
    callbacks = session.info.pop(_AFTER_ROLLBACK, [])
    if not callbacks:
        return
    try:
        for fn in callbacks:
            fn(session)
        session.commit()
    except Exception:  # never mask the original error; the failure is logged
        session.rollback()
        _log.exception("could not persist after-rollback audit records")


def get_session() -> Iterator[Session]:
    """FastAPI dependency: a request-scoped session."""
    yield from session_scope(engine)
