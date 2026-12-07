"""Regression tests for defects found in the release audit.

Each test names the defect it pins. They run through the real HTTP layer where the defect lived there
(request validation, idempotency keys, transaction rollback) and through the services otherwise.
"""

from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.db import get_session
from app.domain.base import utcnow
from app.domain.models import AuditEvent, Incident, TelemetrySample
from app.main import app
from app.seed.northstar import IDS
from app.services import cycle_engine
from app.services.evaluator import evaluate
from app.workflow.demo import _appr_id, _principal, _req_id
from app.workflow.recovery_service import RecoveryService

INC = IDS["incident"]
MACHINE = "MCH-L4-CONV"
EDGE = "edge.gateway"  # the integration principal: the only one allowed to push telemetry


def _h(user: str) -> dict:
    return {"X-VRA-User": user}


@pytest.fixture()
def client(session: Session):
    app.dependency_overrides[get_session] = lambda: session
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def _to_monitoring(session: Session) -> tuple[RecoveryService, Incident]:
    svc = RecoveryService(session)
    inc = session.get(Incident, INC)
    sup, tech = _principal(session, "s.vega"), _principal(session, "a.lang")
    c1 = svc.draft_contract(inc)
    svc.review_contract(inc, sup)
    svc.submit_evidence(inc, tech, requirement_id=_req_id(session, c1.id, "technician_completion"),
                        completed=True)
    svc.submit_evidence(inc, tech, requirement_id=_req_id(session, c1.id, "post_alignment_measurement"),
                        value_num=3.6, unit="mm/s")
    svc.record_approval(inc, sup, requirement_id=_appr_id(session, c1.id, "contract_review"))
    svc.start_monitoring(inc)
    session.commit()
    return svc, inc


def _queue(session: Session, readings: list[dict]) -> None:
    for i, r in enumerate(readings, start=1):
        session.add(TelemetrySample(tenant_id="northstar", machine_id=MACHINE, seq=i, source="ingested",
                                    received_at=utcnow(), extra={}, **r))
    session.flush()


# ── evaluator: missing data is not stability ──────────────────────────────────
def test_empty_samples_do_not_build_a_stable_streak(session: Session):
    svc, inc = _to_monitoring(session)
    full = {"vibration": 3.0, "temperature": 60.0, "cycle_time": 12.3, "scrap_pct": 1.0}
    _queue(session, [{}] * 29 + [full])
    out = svc.advance(inc, 30)
    assert out["cycles"][-1]["stable_streak"] == 1, "29 empty samples must not count as stable cycles"


def test_a_signal_missing_from_part_of_the_streak_blocks_closure(session: Session):
    svc, inc = _to_monitoring(session)
    vib_only = {"vibration": 3.0}
    full = {"vibration": 3.0, "temperature": 60.0, "cycle_time": 12.3, "scrap_pct": 1.0}
    _queue(session, [vib_only] * 29 + [full])
    svc.advance(inc, 30)
    result = evaluate(session, svc._contract(inc))
    # Every condition must hold on every counted cycle (ADR 0006, rule d). A cycle that did not read
    # scrap cannot count, so only the one full reading does.
    assert result.stable_streak == 1
    assert result.verdict != "verified"


# ── telemetry ingestion validation ────────────────────────────────────────────
def test_non_finite_and_empty_telemetry_rejected(client):
    nan = client.post(f"/api/telemetry/{MACHINE}", headers={**_h(EDGE), "content-type": "application/json"},
                      content=b'{"sequence_start":1,"readings":[{"vibration":NaN}]}')
    assert nan.status_code == 422
    empty = client.post(f"/api/telemetry/{MACHINE}", headers=_h(EDGE), json={"sequence_start": 1, "readings": [{}]})
    assert empty.status_code == 422
    ok = client.post(f"/api/telemetry/{MACHINE}", headers=_h(EDGE),
                     json={"sequence_start": 1, "readings": [{"vibration": 3.1, "fault_code": None}]})
    assert ok.status_code == 200


def test_advance_cycle_count_is_bounded(client):
    for n in (0, -3, 101):
        assert client.post(f"/api/incidents/{INC}/advance", headers=_h("s.vega"), json={"n": n}).status_code == 422


# ── evidence timestamps ───────────────────────────────────────────────────────
def _awaiting_evidence(client) -> dict:
    """Contract reviewed and the work signed off: the measurement is the evidence still awaited."""
    client.post(f"/api/incidents/{INC}/contract/draft", headers=_h("s.vega"))
    client.post(f"/api/incidents/{INC}/contract/review", headers=_h("s.vega"))
    ids = client.get("/api/demo/ids").json()
    client.post(f"/api/evidence/{ids['evidence']['technician_completion']['id']}/submit", headers=_h("a.lang"),
                json={"completed": True})
    return ids


def test_future_dated_evidence_is_rejected(client):
    rid = _awaiting_evidence(client)["evidence"]["post_alignment_measurement"]["id"]
    r = client.post("/api/tools/submit_evidence", headers=_h("a.lang"), json={
        "incident_id": INC, "args": {"requirement_id": rid, "value_num": 3.6,
                                     "evidence_timestamp": "2099-01-01T00:00:00"}})
    assert r.status_code == 400
    assert r.json()["code"] == "invalid_timestamp"


def test_offset_aware_evidence_timestamp_is_normalised(client):
    rid = _awaiting_evidence(client)["evidence"]["post_alignment_measurement"]["id"]
    ts = utcnow().isoformat() + "+00:00"
    r = client.post("/api/tools/submit_evidence", headers=_h("a.lang"), json={
        "incident_id": INC, "args": {"requirement_id": rid, "value_num": 3.6, "unit": "mm/s", "evidence_timestamp": ts}})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["valid"] is True


# ── idempotency keys cover content ────────────────────────────────────────────
def test_corrected_evidence_is_not_replayed_as_the_rejected_one(client):
    rid = _awaiting_evidence(client)["evidence"]["post_alignment_measurement"]["id"]
    bad = client.post(f"/api/evidence/{rid}/submit", headers=_h("a.lang"), json={"value_num": 99.0, "unit": "mm/s"})
    assert bad.json()["data"]["status"] == "REJECTED"
    good = client.post(f"/api/evidence/{rid}/submit", headers=_h("a.lang"), json={"value_num": 3.6, "unit": "mm/s"})
    assert good.json()["source"] != "idempotent-replay"
    assert good.json()["data"]["status"] == "VALIDATED"
    retry = client.post(f"/api/evidence/{rid}/submit", headers=_h("a.lang"), json={"value_num": 3.6, "unit": "mm/s"})
    assert retry.json()["source"] == "idempotent-replay"


def test_approval_after_an_earlier_rejection_takes_effect(client):
    aid = _awaiting_evidence(client)["approvals"]["contract_review"]["id"]
    client.post(f"/api/approvals/{aid}/decide", headers=_h("s.vega"), json={"decision": "reject", "reason": "x"})
    r = client.post(f"/api/approvals/{aid}/decide", headers=_h("s.vega"), json={"decision": "approve"})
    assert r.json()["data"]["status"] == "APPROVED"
    assert client.get("/api/demo/ids").json()["approvals"]["contract_review"]["status"] == "APPROVED"


# ── denials survive the request rollback ──────────────────────────────────────
def test_denied_action_is_audited_even_though_the_request_rolls_back(real_client, file_engine):
    r = real_client.post("/api/tools/machine_start", headers=_h("s.vega"), json={"args": {}, "incident_id": INC})
    assert r.status_code == 403
    with Session(file_engine) as s:
        denied = s.exec(select(AuditEvent).where(AuditEvent.incident_id == INC)
                        .where(AuditEvent.type == "ACTION_DENIED")).all()
    assert len(denied) == 1
    assert "machine_start" in denied[0].summary
    chain = real_client.get(f"/api/incidents/{INC}/audit/verify").json()
    assert chain.get("valid", chain.get("ok", True)) is True


def test_a_refused_tool_call_does_not_count_against_the_circuit_breaker(real_client, file_engine):
    """Review 4: business-rule refusals opened the breaker. A refusal is the tool working as designed."""
    from app.domain.models import CircuitBreakerState

    for _ in range(4):
        r = real_client.post("/api/tools/submit_evidence", headers=_h("a.lang"),
                             json={"incident_id": INC, "args": {"requirement_id": "EVR-does-not-exist",
                                                                 "value_num": 1.0}})
        assert r.status_code == 400
    with Session(file_engine) as s:
        cb = s.get(CircuitBreakerState, f"submit_evidence@{INC}")
    assert cb is None or (cb.failures == 0 and cb.state == "closed")


def test_failed_tool_counts_against_the_circuit_breaker_after_rollback(real_client, file_engine, monkeypatch):
    """An unexpected handler failure counts, against this incident's breaker only, though the request rolls
    back."""
    from app.domain.models import CircuitBreakerState
    from app.tools import REGISTRY

    def _boom(ctx):  # noqa: ANN001
        raise RuntimeError("dependency down")

    monkeypatch.setattr(REGISTRY["submit_evidence"], "handler", _boom)
    r = real_client.post("/api/tools/submit_evidence", headers=_h("a.lang"),
                         json={"incident_id": INC, "args": {"requirement_id": "EVR-x", "value_num": 1.0}})
    assert r.status_code == 500
    with Session(file_engine) as s:
        cb = s.get(CircuitBreakerState, f"submit_evidence@{INC}")
        assert s.get(CircuitBreakerState, "submit_evidence") is None   # no plant-wide breaker
    assert cb is not None and cb.failures == 1


# ── concurrent advance ────────────────────────────────────────────────────────
def test_a_stale_window_cannot_record_a_duplicate_cycle(file_engine):
    with Session(file_engine) as a:
        svc, inc = _to_monitoring(a)
        contract = svc._contract(inc)
        cycle_engine.advance_cycle(a, svc.port, contract)  # loads the window into a's identity map
        a.commit()
        a_window = cycle_engine.get_active_window(a, contract)
        _ = a_window.observed_cycles
        # Another writer advances the same window and commits.
        with Session(file_engine) as b:
            b_contract = b.get(type(contract), contract.id)
            cycle_engine.advance_cycle(b, RecoveryService(b).port, b_contract)
            b.commit()
        # a still holds observed_cycles == 1; claiming cycle 2 again must fail, not duplicate it.
        with pytest.raises(cycle_engine.ConcurrentAdvance):
            cycle_engine.advance_cycle(a, svc.port, contract)


# ── hosted model handling ─────────────────────────────────────────────────────
def test_json_extraction_tolerates_prose_braces_and_think_blocks():
    from app.reasoning.hosted import extract_json_object

    assert extract_json_object('<think>{"draft": 1}</think> Sure {not json} {"a": {"b": 2}} tail }') == {
        "a": {"b": 2}}
    assert extract_json_object("no object here") is None
    assert extract_json_object('[1, 2] then {"ok": true}') == {"ok": True}


def test_model_failure_is_labelled_in_the_diagnosis_source(session: Session, monkeypatch):
    from app.reasoning import hosted

    def boom(*_a, **_k):
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(hosted.httpx, "post", boom)
    provider = hosted.HostedReasoningProvider()
    det = provider._validate_diagnosis(provider._complete_json("s", "p"), _det_diagnosis())
    assert det.source.startswith("deterministic (hosted fallback: ConnectError")
    assert provider.last_error is not None


def _det_diagnosis():
    from app.reasoning.base import Diagnosis

    return Diagnosis(degradation_kind="k", classification_rationale="r", root_causes=[],
                     recommended_kind="inspection", recommended_title="t", recommended_description="d",
                     recommended_hypothesis="h", contingency={"kind": "inspection", "note": ""},
                     summary="s", diagnostic_confidence=0.5)


# ── gateway: a recovery decision cannot be published ahead of the evaluator ───
def test_premature_verified_recovery_claim_is_denied_and_audited(real_client, file_engine):
    """The publish tool used to forward any decision type to the host, so a caller (or the agent) could
    announce "verified_recovery" for an incident the evaluator had not verified."""
    r = real_client.post("/api/tools/publish_recovery_decision", headers=_h("s.vega"),
                         json={"incident_id": INC,
                               "args": {"incident_id": INC, "decision_type": "verified_recovery",
                                        "summary": "line looks fine"}})
    assert r.status_code == 409, r.text
    assert "VERIFIED_RECOVERY" in r.text
    with Session(file_engine) as s:
        denied = s.exec(select(AuditEvent).where(AuditEvent.incident_id == INC)
                        .where(AuditEvent.type == "ACTION_DENIED")).all()
        published = s.exec(select(AuditEvent).where(AuditEvent.incident_id == INC)
                           .where(AuditEvent.type == "DECISION_PUBLISHED")).all()
    assert len(denied) == 1 and "publish_recovery_decision" in denied[0].summary
    assert published == []


def test_unknown_decision_type_is_rejected(real_client):
    r = real_client.post("/api/tools/publish_recovery_decision", headers=_h("s.vega"),
                         json={"incident_id": INC,
                               "args": {"incident_id": INC, "decision_type": "all_good"}})
    assert r.status_code in (400, 422), r.text


def test_closure_refusal_explains_the_evaluator_position(session: Session, client):
    svc, inc = _to_monitoring(session)
    svc.advance(inc, n=16)
    session.commit()
    r = client.post("/api/tools/publish_recovery_decision", headers=_h("s.vega"),
                    json={"incident_id": INC,
                          "args": {"incident_id": INC, "decision_type": "verified_recovery"}})
    assert r.status_code == 409, r.text
    assert "MONITORING_RECOVERY" in r.json()["detail"]
    assert "16 of 30 stable cycles" in r.json()["detail"]
    assert "quality evidence pending: first_piece" in r.json()["detail"]
    assert session.get(Incident, INC).state.value == "MONITORING_RECOVERY"
