"""Shared pytest fixtures: an isolated in-memory DB seeded with the Northstar scenario."""

from __future__ import annotations

import os
import tempfile

# Point the app's module-level engine at a throwaway file before anything imports app.config. Without
# this, TestClient's lifespan and the demo reset route used the developer's backend/var/vra.db.
os.environ["VRA_DATABASE_URL"] = "sqlite:///" + os.path.join(
    tempfile.mkdtemp(prefix="vra-tests-"), "vra.db").replace("\\", "/")

import pytest  # noqa: E402
from sqlalchemy import event  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402
from sqlmodel import Session, SQLModel, create_engine  # noqa: E402

from app.domain import models  # noqa: F401, E402  (register tables)
from app.seed import seed_all  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_security_state():
    """Isolate the per-process security singletons between tests (rate-limit windows + event ring),
    so request counts from one test can never throttle or leak into another."""
    try:
        from app import security_events
        from app.security_http import LIMITER

        LIMITER.reset()
        security_events.REGISTRY.reset()
    except Exception:
        pass
    yield


@pytest.fixture()
def engine():
    eng = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(eng, "connect")
    def _fk(dbapi_connection, _record):  # noqa: ANN001
        cur = dbapi_connection.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    SQLModel.metadata.create_all(eng)
    return eng


@pytest.fixture()
def session(engine):
    with Session(engine) as s:
        seed_all(s)
        try:
            from app.rag.corpus import seed_documents

            seed_documents(s)
        except Exception:
            pass  # corpus optional for non-RAG tests
        yield s


@pytest.fixture()
def file_engine(tmp_path):
    """A file-backed DB used through the production session dependency (commit/rollback per request)."""
    eng = create_engine(f"sqlite:///{tmp_path / 'vra.db'}", connect_args={"check_same_thread": False})

    @event.listens_for(eng, "connect")
    def _fk(dbapi_connection, _record):  # noqa: ANN001
        cur = dbapi_connection.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    SQLModel.metadata.create_all(eng)
    with Session(eng) as s:
        seed_all(s)
        s.commit()
    return eng


@pytest.fixture()
def real_client(file_engine):
    """A TestClient whose requests each get their own session, committed or rolled back like production."""
    from fastapi.testclient import TestClient

    from app.db import get_session, session_scope
    from app.main import app

    app.dependency_overrides[get_session] = lambda: (yield from session_scope(file_engine))
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()
