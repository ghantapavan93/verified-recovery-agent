"""The newest evidence for a check decides it.

Regression tests for the false closure found in the external review: ``latest_valid_item`` skipped
rejected items, so an older pass outranked a newer fail. A quality engineer could pass the first
piece, re-inspect it as failed, and the incident still closed as verified with its lots released.
A technician's newer 9.9 mm/s measurement could not stop monitoring from starting on an older 3.6.

The first four tests replay the reviewer's black-box probes through the real HTTP layer, one session
per request as in production. The rest pin the rule and its variants at the service layer.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from app.domain.base import utcnow
from app.domain.enums import EvidenceStatus, WorkflowState
from app.domain.models import EvidenceRequirement, Incident
from app.gateway.gateway import GatewayError
from app.seed.northstar import IDS
from app.services.evidence import decisive_item, missing_required, requirement_satisfied
from app.workflow.recovery_service import RecoveryService, WorkflowError
from tests.helpers import appr_id, backdate_repair, principal, req_id, to_monitoring, to_window2_stable

INC = "INC-7731"          # created by triaging ALERT-7731, as in the demo video
SEEDED_INC = IDS["incident"]  # the seeded incident used by the service-layer helpers
SUP, TECH, QE = "s.vega", "a.lang", "q.idris"


# ── HTTP helpers (the reviewer's probe flow) ──────────────────────────────────
def _post(c: TestClient, path: str, user: str = SUP, **kw):
    return c.post(path, headers={"X-VRA-User": user}, **kw)


def _evidence(c: TestClient) -> dict:
    data = c.get(f"/api/incidents/{INC}/evidence").json()
    return {r["key"]: r for r in data["requirements"]}


def _approvals(c: TestClient) -> dict:
    contract = c.get(f"/api/incidents/{INC}/contract").json()
    return {a["key"]: a for a in contract["approval_requirements"]}


def _submit(c: TestClient, key: str, user: str, body: dict):
    return _post(c, f"/api/evidence/{_evidence(c)[key]['id']}/submit", user, json=body)


def _to_contract_review(c: TestClient) -> None:
    assert _post(c, "/api/alerts/ALERT-7731/triage").status_code == 200
    assert _post(c, f"/api/incidents/{INC}/diagnosis/accept").status_code == 200
    assert _post(c, f"/api/incidents/{INC}/contract/draft").status_code == 200
    assert _post(c, f"/api/incidents/{INC}/contract/review").status_code == 200


def _approve_review(c: TestClient) -> None:
    r = _post(c, f"/api/approvals/{_approvals(c)['contract_review']['id']}/decide", json={"decision": "approve"})
    assert r.status_code == 200


def _to_window2(c: TestClient) -> None:
    """The video's flow up to the second window: first repair, relapse at 17, bearing contingency."""
    _to_contract_review(c)
    assert _submit(c, "technician_completion", TECH, {"completed": True}).status_code == 200
    assert _submit(c, "post_alignment_measurement", TECH, {"value_num": 3.6, "unit": "mm/s"}).status_code == 200
    _approve_review(c)
    assert _post(c, f"/api/incidents/{INC}/monitoring/start").status_code == 200
    assert _post(c, f"/api/incidents/{INC}/advance", json={"n": 17}).json()["outcome"] == "reopened"
    assert _post(c, f"/api/incidents/{INC}/contingency/approve").status_code == 200
    assert _submit(c, "technician_completion_2", TECH, {"completed": True}).status_code == 200
    assert _submit(c, "bearing_post_measurement", TECH, {"value_num": 3.1, "unit": "mm/s"}).status_code == 200
    assert _post(c, f"/api/incidents/{INC}/contingency/complete", TECH).status_code == 200


def _state(c: TestClient) -> str:
    return c.get(f"/api/missions/{INC}").json()["state"]


# ── the reviewer's probes ─────────────────────────────────────────────────────
def test_first_piece_failed_after_passing_blocks_closure(real_client: TestClient):
    """Probe fp_pass_then_fail: pass, then a later re-inspection fails. The fail decides."""
    c = real_client
    _to_window2(c)
    assert _submit(c, "first_piece_quality", QE, {"value_text": "pass"}).json()["data"]["status"] == "VALIDATED"
    assert _submit(c, "first_piece_quality", QE, {"value_text": "fail"}).json()["data"]["status"] == "REJECTED"
    assert _evidence(c)["first_piece_quality"]["status"] == "REJECTED"
    assert _evidence(c)["first_piece_quality"]["submitted"]["value_text"] == "fail"

    _post(c, f"/api/approvals/{_approvals(c)['quality_release']['id']}/decide", QE, json={"decision": "approve"})
    _post(c, f"/api/incidents/{INC}/advance", json={"n": 31})

    assert _state(c) != WorkflowState.VERIFIED_RECOVERY.value
    closure = _post(c, "/api/tools/publish_recovery_decision", json={
        "incident_id": INC, "args": {"incident_id": INC, "decision_type": "verified_recovery", "summary": "x"}})
    assert closure.status_code == 409


def test_newer_failing_measurement_blocks_monitoring(real_client: TestClient):
    """Probe meas_good_then_bad: 3.6 mm/s, then a newer 9.9 mm/s. Monitoring must not start."""
    c = real_client
    _to_contract_review(c)
    _submit(c, "technician_completion", TECH, {"completed": True})
    assert _submit(c, "post_alignment_measurement", TECH, {"value_num": 3.6, "unit": "mm/s"}).status_code == 200
    bad = _submit(c, "post_alignment_measurement", TECH, {"value_num": 9.9, "unit": "mm/s"}).json()
    assert bad["data"]["status"] == "REJECTED"
    _approve_review(c)

    r = _post(c, f"/api/incidents/{INC}/monitoring/start")
    assert r.status_code == 409
    assert "post_alignment_measurement" in r.text
    assert _state(c) != WorkflowState.MONITORING_RECOVERY.value


def test_an_idempotency_key_is_scoped_to_its_caller_and_tool(real_client: TestClient):
    """Probe idem_cross_tool. Keys are scoped per principal and per tool (ADR 0006, rule f): the
    technician's evidence key K1 is not the supervisor's approval key K1. The approval runs as its own
    request; it is never served as a replay of the evidence result, and it cannot squat the other key."""
    c = real_client
    _to_contract_review(c)
    first = _post(c, "/api/tools/submit_evidence", TECH, json={
        "incident_id": INC, "idempotency_key": "K1",
        "args": {"requirement_id": _evidence(c)["technician_completion"]["id"], "completed": True}})
    assert first.status_code == 200

    reused = _post(c, "/api/tools/record_human_approval", SUP, json={
        "incident_id": INC, "idempotency_key": "K1",
        "args": {"requirement_id": _approvals(c)["contract_review"]["id"], "decision": "approve"}})
    assert reused.status_code == 200, reused.text
    assert reused.json().get("source") != "idempotent-replay"
    assert _approvals(c)["contract_review"]["status"] != "PENDING"


def test_idempotency_key_reused_with_different_arguments_is_refused(real_client: TestClient):
    """Same tool and caller, different arguments: still a different request."""
    c = real_client
    _to_contract_review(c)
    _submit(c, "technician_completion", TECH, {"completed": True})
    req = _evidence(c)["post_alignment_measurement"]["id"]
    body = {"incident_id": INC, "idempotency_key": "K2", "args": {"requirement_id": req, "value_num": 3.6, "unit": "mm/s"}}
    assert _post(c, "/api/tools/submit_evidence", TECH, json=body).status_code == 200
    body["args"]["value_num"] = 9.9
    assert _post(c, "/api/tools/submit_evidence", TECH, json=body).status_code == 409


def test_idempotent_retry_of_the_same_request_still_replays(real_client: TestClient):
    c = real_client
    _to_contract_review(c)
    body = {"incident_id": INC, "idempotency_key": "K3",
            "args": {"requirement_id": _evidence(c)["technician_completion"]["id"], "completed": True}}
    first = _post(c, "/api/tools/submit_evidence", TECH, json=body)
    retry = _post(c, "/api/tools/submit_evidence", TECH, json=body)
    assert first.status_code == retry.status_code == 200
    assert retry.json()["source"] == "idempotent-replay"
    assert retry.json()["ref"] == first.json()["ref"]


# ── the rule at the service layer ─────────────────────────────────────────────
def _first_piece(session: Session, contract_id: str) -> EvidenceRequirement:
    return session.get(EvidenceRequirement, req_id(session, contract_id, "first_piece_quality"))


def _submit_fp(session: Session, svc, inc, contract_id: str, verdict: str, **kw):
    return svc.submit_evidence(inc, principal(session, QE), requirement_id=req_id(session, contract_id,
                               "first_piece_quality"), value_text=verdict, **kw)


@pytest.mark.parametrize("chain, satisfied", [
    (["pass"], True),
    (["pass", "fail"], False),
    (["fail", "pass"], True),                     # a correction is a newer observation
    (["pass", "fail", "pass"], True),             # re-inspection after rework passes again
    (["fail", "pass", "fail"], False),
    (["pass", "pass", "fail"], False),
])
def test_correction_chains_resolve_to_the_newest_result(session: Session, chain, satisfied):
    svc, inc, c2 = to_window2_stable(session, cycles=30)
    for verdict in chain:
        _submit_fp(session, svc, inc, c2.id, verdict)
    req = _first_piece(session, c2.id)
    assert requirement_satisfied(session, req) is satisfied
    assert decisive_item(session, req.id).value_text == chain[-1]
    assert req.status == (EvidenceStatus.VALIDATED if satisfied else EvidenceStatus.REJECTED)


def test_back_dated_pass_cannot_replace_a_newer_fail(session: Session):
    """Out-of-order evidence: a pass observed before the fail, submitted after it, is refused."""
    svc, inc, c2 = to_window2_stable(session, cycles=30)
    backdate_repair(session, inc, contract=c2)  # the back-dated pass still postdates the bearing work
    _submit_fp(session, svc, inc, c2.id, "fail")
    with pytest.raises(GatewayError) as exc:
        _submit_fp(session, svc, inc, c2.id, "pass", evidence_timestamp=utcnow() - timedelta(minutes=10))
    assert exc.value.status_code == 409 and exc.value.code == "out_of_order"
    assert requirement_satisfied(session, _first_piece(session, c2.id)) is False


def test_newest_result_expiring_does_not_fall_back_to_an_older_pass(session: Session):
    """Stale evidence: if the deciding item is too old at closure, the requirement is unsatisfied."""
    svc, inc, c2 = to_window2_stable(session, cycles=30)
    backdate_repair(session, inc, contract=c2)
    _submit_fp(session, svc, inc, c2.id, "pass", evidence_timestamp=utcnow() - timedelta(minutes=30))
    _submit_fp(session, svc, inc, c2.id, "pass", evidence_timestamp=utcnow() - timedelta(minutes=5))
    req = _first_piece(session, c2.id)
    later = utcnow() + timedelta(seconds=req.freshness_max_s)
    assert requirement_satisfied(session, req, as_of=utcnow()) is True
    assert requirement_satisfied(session, req, as_of=later) is False


def test_quality_release_denied_after_approval_blocks_closure(session: Session):
    svc, inc, c2 = to_window2_stable(session, cycles=30)
    qe = principal(session, QE)
    _submit_fp(session, svc, inc, c2.id, "pass")
    apr = appr_id(session, c2.id, "quality_release")
    svc.record_approval(inc, qe, requirement_id=apr, decision="approve", reason="first piece ok")
    svc.record_approval(inc, qe, requirement_id=apr, decision="reject", reason="lot 2 failed audit")
    svc.advance(inc, 1)
    session.refresh(inc)
    assert inc.state != WorkflowState.VERIFIED_RECOVERY


def test_service_layer_newer_bad_measurement_blocks_monitoring(session: Session):
    svc, inc, c1 = to_monitoring(session)  # reaches monitoring with 3.6 mm/s
    assert inc.state == WorkflowState.MONITORING_RECOVERY
    tech = principal(session, TECH)
    svc.submit_evidence(inc, tech, requirement_id=req_id(session, c1.id, "post_alignment_measurement"),
                        value_num=9.9, unit="mm/s")
    missing = [r.key for r in missing_required(session, c1.id, "monitoring")]
    assert "post_alignment_measurement" in missing


def test_start_monitoring_refuses_when_the_newest_measurement_fails(session: Session):
    svc = RecoveryService(session)
    inc = session.get(Incident, SEEDED_INC)
    sup, tech = principal(session, SUP), principal(session, TECH)
    c1 = svc.draft_contract(inc)
    svc.review_contract(inc, sup)
    meas = req_id(session, c1.id, "post_alignment_measurement")
    svc.submit_evidence(inc, tech, requirement_id=req_id(session, c1.id, "technician_completion"),
                        completed=True)
    svc.submit_evidence(inc, tech, requirement_id=meas, value_num=3.6, unit="mm/s")
    svc.submit_evidence(inc, tech, requirement_id=meas, value_num=9.9, unit="mm/s")
    svc.record_approval(inc, sup, requirement_id=appr_id(session, c1.id, "contract_review"))
    assert [r.key for r in missing_required(session, c1.id, "monitoring")] == ["post_alignment_measurement"]
    with pytest.raises(WorkflowError):
        svc.start_monitoring(inc)
