"""Regression tests for correctness findings from an outside review (round 3).

Each test names the finding it pins and failed on the code before its fix.
"""

from __future__ import annotations

from sqlmodel import Session, select

from app.domain.base import utcnow
from app.domain.enums import Severity
from app.domain.models import AuditEvent, Incident, UpstreamAlert
from app.seed.northstar import IDS
from app.workflow import locks
from app.workflow.recovery_service import RecoveryService


def _h(user: str) -> dict:
    return {"X-VRA-User": user}


def _alert(session: Session, alert_id: str, source: str) -> UpstreamAlert:
    seeded = session.get(UpstreamAlert, IDS["alert"])
    row = UpstreamAlert(
        id=alert_id, tenant_id=seeded.tenant_id, plant_id=seeded.plant_id, source=source,
        kind="fault_recurrence", machine_id=seeded.machine_id, order_id=seeded.order_id, fault_code="F27",
        severity=Severity.S2, status="open", detected_at=utcnow(), correlation_id=f"cor-{alert_id}",
        message="F27 repeating", signals={},
    )
    session.add(row)
    session.commit()
    return row


# ── 1. incident ID collision across alert sources ─────────────────────────────
def test_alerts_from_two_sources_with_the_same_numeric_suffix_get_distinct_incidents(real_client, file_engine):
    with Session(file_engine) as s:
        _alert(s, "MON-A-100", "monitor-a")
        _alert(s, "MON-B-100", "monitor-b")
    a = real_client.post("/api/alerts/MON-A-100/triage", headers=_h("s.vega"))
    b = real_client.post("/api/alerts/MON-B-100/triage", headers=_h("s.vega"))
    assert a.status_code == 200, a.text
    assert b.status_code == 200, b.text
    assert a.json()["incident_id"] == "INC-100"  # the readable ID is kept when it is free
    assert b.json()["incident_id"] != a.json()["incident_id"]


def test_an_alert_whose_suffix_matches_the_seeded_incident_does_not_take_its_id(session):
    seeded = session.get(Incident, IDS["incident"])  # INC-2841
    suffix = IDS["incident"].split("-")[-1]
    row = _alert(session, f"EXT-{suffix}", "external")
    from app.adapters.mes_port import UpstreamAlertDTO

    dto = UpstreamAlertDTO(id=row.id, source=row.source, kind=row.kind, machine_id=row.machine_id,
                           order_id=row.order_id, fault_code=row.fault_code, severity="S2",
                           message=row.message, signals={}, detected_at=row.detected_at, status=row.status)
    inc = RecoveryService(session).triage_from_alert(dto)
    assert inc.id != seeded.id
    assert session.get(Incident, IDS["incident"]).origin_alert_id == seeded.origin_alert_id


def test_the_seeded_alert_still_triages_to_its_readable_id(session):
    svc = RecoveryService(session)
    alert = next(a for a in svc.port.get_open_alerts() if a.id == IDS["alert"])
    assert svc.triage_from_alert(alert).id == "INC-" + IDS["alert"].split("-")[-1]


# ── 2. the lock registry does not grow with junk incident IDs ─────────────────
def test_junk_incident_ids_do_not_add_lock_registry_entries(real_client):
    before = len(locks._locks)
    for i in range(25):
        r = real_client.post("/api/tools/submit_evidence", headers=_h("a.lang"),
                             json={"args": {}, "incident_id": f"JUNK-{i}"})
        assert r.status_code == 404, r.text
        r = real_client.post(f"/api/incidents/JUNK-{i}/diagnosis/accept", headers=_h("s.vega"))
        assert r.status_code == 404, r.text
    assert len(locks._locks) == before


def test_tool_call_incident_id_length_is_capped(real_client):
    before = len(locks._locks)
    r = real_client.post("/api/tools/machine_start", headers=_h("s.vega"),
                         json={"args": {}, "incident_id": "X" * 5000})
    assert r.status_code == 422
    assert "incident_id" in r.text
    assert len(locks._locks) == before


def test_the_lock_entry_is_dropped_once_released_but_shared_while_held():
    import threading

    key = "INC-lock-probe"
    with locks.incident_lock(key):
        held = locks._locks[key]
        entered = threading.Event()

        def _waiter() -> None:
            with locks.incident_lock(key):
                entered.set()

        t = threading.Thread(target=_waiter)
        t.start()
        assert not entered.wait(0.2), "a second holder entered while the lock was held"
        assert locks._locks[key] is held
    t.join(5)
    assert entered.is_set()
    assert key not in locks._locks


# ── 3. ad-hoc tool calls each get their own audit correlation ─────────────────
def test_ad_hoc_tool_calls_get_distinct_correlation_ids(real_client, file_engine):
    for _ in range(3):
        r = real_client.post("/api/tools/machine_start", headers=_h("s.vega"), json={"args": {}})
        assert r.status_code < 500, r.text
    with Session(file_engine) as s:
        rows = s.exec(select(AuditEvent).where(AuditEvent.incident_id == None)  # noqa: E711
                      .where(AuditEvent.summary.contains("machine_start"))).all()  # type: ignore[attr-defined]
    cids = [r.correlation_id for r in rows]
    assert len(cids) >= 3
    assert "adhoc" not in cids
    assert len(set(cids)) == len(cids)


def test_concurrent_ad_hoc_tool_calls_never_500(real_client):
    from concurrent.futures import ThreadPoolExecutor

    def _call(_i: int) -> int:
        return real_client.post("/api/tools/machine_start", headers=_h("s.vega"), json={"args": {}}).status_code

    with ThreadPoolExecutor(8) as pool:
        codes = list(pool.map(_call, range(16)))
    assert all(c < 500 for c in codes), codes


# ── 6. trace wording says what the code does ──────────────────────────────────
def test_traces_call_retrieval_lexical_and_the_checklist_a_single_pass(session):
    from app.agent.trace import list_traces
    from tests.helpers import to_monitoring

    _svc, inc, _c = to_monitoring(session)
    traces = list_traces(session, inc.id)
    retrieve = [t for t in traces if t.node == "retrieve"]
    checklist = [t for t in traces if t.node == "self_critique"]
    assert retrieve and checklist
    # Retrieval ranks a 256-dim hashed bag of words (rag/embeddings.py), not semantic embeddings.
    assert all("semantic similarity" not in t.rationale for t in retrieve)
    assert all("lexical" in t.rationale for t in retrieve)
    # The checklist is run once on the draft; nothing revises it between runs.
    assert all("run once" in t.rationale and t.revision == 0 for t in checklist)
