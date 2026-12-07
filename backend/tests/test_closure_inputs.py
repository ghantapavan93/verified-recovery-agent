"""Every input to the closure decision is newest-wins, in-window, after the repair, and not synthetic.

Regression tests for the three false closures found by the second external review, and for the sibling
paths found while fixing them:

1. a rejected post-repair measurement recorded mid-window was ignored and the incident closed "certified";
2. a measurement observed before the repair was accepted as post-repair evidence;
3. a gap in recorded telemetry was filled with generated cycles that counted toward closure, and any role
   could push telemetry.

Siblings: readings queued before the window opened, generated cycles outside demo mode, a switch between
generated and recorded data inside one streak, a quality release given before the result it releases, an
approval withdrawn after the work, and the upload replay (identity and clamped measurements).

The reviewer's attacks run through the real HTTP layer, one session per request, as in production.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.domain.base import utcnow
from app.domain.enums import WorkflowState
from app.domain.models import RecoveryObservation, TelemetrySample
from app.services.closure_gate import GAP_SOURCE, SYNTHETIC_SOURCE
from app.services.evaluator import evaluate
from app.services.quality import quality_release_satisfied
from app.services.windows import get_active_window
from tests.helpers import appr_id, principal, req_id, to_monitoring, to_window2_stable

INC = "INC-7731"
MACHINE = "MCH-L4-CONV"
SUP, TECH, QE, ADMIN, EDGE = "s.vega", "a.lang", "q.idris", "p.okoro", "edge.gateway"


# ── HTTP helpers ──────────────────────────────────────────────────────────────
def _post(c: TestClient, path: str, user: str = SUP, **kw):
    return c.post(path, headers={"X-VRA-User": user}, **kw)


def _get(c: TestClient, path: str):
    return c.get(path, headers={"X-VRA-User": SUP}).json()


def _evidence(c: TestClient) -> dict:
    return {r["key"]: r for r in _get(c, f"/api/incidents/{INC}/evidence")["requirements"]}


def _approvals(c: TestClient) -> dict:
    return {a["key"]: a for a in _get(c, f"/api/incidents/{INC}/contract")["approval_requirements"]}


def _submit(c: TestClient, key: str, user: str, body: dict):
    return _post(c, f"/api/evidence/{_evidence(c)[key]['id']}/submit", user, json=body)


def _advance(c: TestClient, n: int) -> dict:
    return _post(c, f"/api/incidents/{INC}/advance", json={"n": n}).json()


def _state(c: TestClient) -> str:
    return _get(c, f"/api/missions/{INC}")["state"]


def _submit_stamped(c: TestClient, key: str, user: str, value_num: float, at: str, idem: str):
    """Submit through the gateway tool, which takes an observation timestamp (the reviewer's route)."""
    return _post(c, "/api/tools/submit_evidence", user, json={
        "incident_id": INC, "idempotency_key": idem,
        "args": {"requirement_id": _evidence(c)[key]["id"], "value_num": value_num, "unit": "mm/s",
                 "evidence_timestamp": at}})


def _to_contract_review(c: TestClient) -> None:
    assert _post(c, "/api/alerts/ALERT-7731/triage").status_code == 200
    assert _post(c, f"/api/incidents/{INC}/diagnosis/accept").status_code == 200
    assert _post(c, f"/api/incidents/{INC}/contract/draft").status_code == 200
    assert _post(c, f"/api/incidents/{INC}/contract/review").status_code == 200


def _to_monitoring(c: TestClient) -> None:
    _to_contract_review(c)
    assert _submit(c, "technician_completion", TECH, {"completed": True}).status_code == 200
    assert _submit(c, "post_alignment_measurement", TECH, {"value_num": 3.6, "unit": "mm/s"}).status_code == 200
    r = _post(c, f"/api/approvals/{_approvals(c)['contract_review']['id']}/decide", json={"decision": "approve"})
    assert r.status_code == 200
    assert _post(c, f"/api/incidents/{INC}/monitoring/start").status_code == 200


def _to_window2(c: TestClient) -> None:
    _to_monitoring(c)
    assert _advance(c, 17)["outcome"] == "reopened"
    assert _post(c, f"/api/incidents/{INC}/contingency/approve").status_code == 200
    assert _submit(c, "technician_completion_2", TECH, {"completed": True}).status_code == 200
    assert _submit(c, "bearing_post_measurement", TECH, {"value_num": 3.1, "unit": "mm/s"}).status_code == 200
    assert _post(c, f"/api/incidents/{INC}/contingency/complete", TECH).status_code == 200


def _release_quality(c: TestClient) -> None:
    assert _submit(c, "first_piece_quality", QE, {"value_text": "pass"}).status_code == 200
    r = _post(c, f"/api/approvals/{_approvals(c)['quality_release']['id']}/decide", QE, json={"decision": "approve"})
    assert r.status_code == 200


# ── 1. a rejected reading inside the window blocks closure ─────────────────────
def test_measurement_rejected_mid_window_blocks_closure(real_client: TestClient):
    """The reviewer's attack: bearing_post_measurement 9.9 mm/s at cycle 10 of window 2, then a full run."""
    c = real_client
    _to_window2(c)
    assert _advance(c, 10)["cycles"][-1]["stable_streak"] == 10
    bad = _submit(c, "bearing_post_measurement", TECH, {"value_num": 9.9, "unit": "mm/s"})
    assert bad.json()["data"]["status"] == "REJECTED"
    assert _get(c, f"/api/incidents/{INC}/outcome")["stable_cycles"] == 0, "the streak restarts at the failure"

    _release_quality(c)
    out = _advance(c, 31)
    assert out["outcome"] == "monitoring"
    assert _state(c) == WorkflowState.MONITORING_RECOVERY.value
    outcome = _get(c, f"/api/incidents/{INC}/outcome")
    assert any("bearing_post_measurement" in b and "REJECTED" in b for b in outcome["closure_blocks"])
    assert _get(c, f"/api/incidents/{INC}/certificate")["status"] != "certified"


def test_a_corrected_measurement_needs_a_full_window_after_it(session: Session):
    svc, inc, c2 = to_window2_stable(session, cycles=10)
    tech, rid = principal(session, TECH), req_id(session, c2.id, "bearing_post_measurement")
    svc.submit_evidence(inc, tech, requirement_id=rid, value_num=9.9, unit="mm/s")
    svc.submit_evidence(inc, tech, requirement_id=rid, value_num=3.2, unit="mm/s")  # newer, in spec
    qe = principal(session, QE)
    svc.submit_evidence(inc, qe, requirement_id=req_id(session, c2.id, "first_piece_quality"), value_text="pass")
    svc.record_approval(inc, qe, requirement_id=appr_id(session, c2.id, "quality_release"))
    assert svc.advance(inc, 29)["outcome"] == "monitoring", "29 cycles after the failure are not a window"
    assert svc.advance(inc, 1)["outcome"] == "verified"


def test_evaluator_limits_the_streak_even_if_the_stored_count_was_not_reset(session: Session):
    """Defence in depth: the evaluator re-derives the limit from the rejected item, whatever wrote it."""
    svc, inc, c2 = to_window2_stable(session, cycles=10)
    svc.submit_evidence(inc, principal(session, TECH), requirement_id=req_id(session, c2.id, "bearing_post_measurement"),
                        value_num=9.9, unit="mm/s")
    w = get_active_window(session, c2)
    w.stable_streak = 40  # as if a writer had skipped the reset
    session.add(w)
    session.flush()
    ev = evaluate(session, c2)
    assert ev.stable_streak == 0 and ev.verdict != "verified"


# ── 2. evidence must postdate the repair ───────────────────────────────────────
def test_measurement_observed_before_the_repair_is_refused(real_client: TestClient):
    """post_alignment_measurement stamped 60 min before the technician signed the work off as completed."""
    c = real_client
    _to_contract_review(c)
    assert _submit(c, "technician_completion", TECH, {"completed": True}).status_code == 200
    before = (utcnow() - timedelta(minutes=60)).isoformat()
    r = _submit_stamped(c, "post_alignment_measurement", TECH, 3.4, before, "PRE-1")
    assert r.status_code == 400 and r.json()["code"] == "before_repair"
    assert _evidence(c)["post_alignment_measurement"]["status"] != "VALIDATED"


def test_contingency_evidence_is_refused_until_the_work_is_approved(real_client: TestClient):
    c = real_client
    _to_monitoring(c)
    assert _advance(c, 17)["outcome"] == "reopened"
    r = _submit(c, "bearing_post_measurement", TECH, {"value_num": 3.1, "unit": "mm/s"})
    assert r.status_code == 409 and r.json()["code"] == "work_not_approved"


def test_future_evidence_beyond_clock_skew_is_still_refused(real_client: TestClient):
    c = real_client
    _to_contract_review(c)
    future = (utcnow() + timedelta(minutes=30)).isoformat()
    r = _submit_stamped(c, "post_alignment_measurement", TECH, 3.4, future, "FUT-1")
    assert r.status_code == 400 and r.json()["code"] == "invalid_timestamp"


# ── 3. telemetry: no synthetic data in closure, a gap is not recovery, ingest is gated ──
@pytest.mark.parametrize("user", [SUP, TECH, QE, ADMIN])
def test_only_the_integration_role_can_ingest_telemetry(real_client: TestClient, user: str):
    r = _post(real_client, f"/api/telemetry/{MACHINE}", user, json={"sequence_start": 1, "readings": [{"vibration": 3.0}]})
    assert r.status_code == 403


def test_the_integration_principal_can_ingest_but_cannot_act(real_client: TestClient):
    c = real_client
    assert _post(c, f"/api/telemetry/{MACHINE}", EDGE, json={"sequence_start": 1, "readings": [{"vibration": 3.0}]}).status_code == 200
    _to_contract_review(c)
    r = _submit(c, "technician_completion", EDGE, {"completed": True})
    assert r.status_code == 403, "an integration may push readings, never evidence or approvals"


def test_a_gap_in_recorded_telemetry_is_not_filled_with_generated_cycles(real_client: TestClient):
    """The reviewer's attack: 3 ingested readings in window 2, then 28 more advances."""
    c = real_client
    _to_window2(c)
    reading = {"vibration": 3.1, "temperature": 63.0, "cycle_time": 12.2, "scrap_pct": 1.6}
    assert _post(c, f"/api/telemetry/{MACHINE}", EDGE, json={"sequence_start": 1, "readings": [reading] * 3}).status_code == 200
    _release_quality(c)
    out = _advance(c, 31)
    assert out["outcome"] == "monitoring"
    cycles = _get(c, f"/api/incidents/{INC}/timeline")["cycles"]
    window2 = [cy for cy in cycles if cy["window"] == cycles[-1]["window"]]
    sources = [cy["source"] for cy in window2]
    assert sources[:3] == ["ingested"] * 3
    assert set(sources[3:]) == {GAP_SOURCE}, "after the recorded readings run out, cycles are gaps"
    assert SYNTHETIC_SOURCE not in sources
    assert all(cy["vibration"] is None for cy in window2[3:])
    assert out["cycles"][-1]["stable_streak"] == 0


def test_readings_queued_before_the_window_opened_do_not_count(session: Session):
    """A reading received before the window opened describes a cycle before it, possibly before the repair."""
    session.add(TelemetrySample(tenant_id="northstar", machine_id=MACHINE, seq=1, vibration=3.0, temperature=60.0,
                                cycle_time=12.3, scrap_pct=1.0, source="ingested",
                                received_at=utcnow() - timedelta(hours=1)))
    session.flush()
    svc, inc, c1 = to_monitoring(session)
    svc.advance(inc, 1)
    obs = session.exec(select(RecoveryObservation).where(RecoveryObservation.contract_id == c1.id)).all()
    assert [o.source for o in obs] == [SYNTHETIC_SOURCE], "the stale queued reading was not used"


def test_outside_demo_mode_nothing_is_generated(session: Session, monkeypatch):
    monkeypatch.setenv("VRA_DEMO_MODE", "0")
    svc, inc, c1 = to_monitoring(session)
    out = svc.advance(inc, 5)
    obs = session.exec(select(RecoveryObservation).where(RecoveryObservation.contract_id == c1.id)).all()
    assert {o.source for o in obs} == {GAP_SOURCE}
    assert out["cycles"][-1]["stable_streak"] == 0


def test_outside_demo_mode_generated_cycles_never_count(session: Session, monkeypatch):
    """A window run in demo mode and judged with demo mode off: its generated cycles are not evidence."""
    svc, inc, c1 = to_monitoring(session)
    svc.advance(inc, 12)
    assert evaluate(session, c1).stable_streak == 12
    monkeypatch.setenv("VRA_DEMO_MODE", "0")
    ev = evaluate(session, c1)
    assert ev.stable_streak == 0 and ev.verdict != "verified"


def test_switching_from_generated_to_recorded_data_restarts_the_count(session: Session):
    svc, inc, c1 = to_monitoring(session)
    svc.advance(inc, 5)
    session.add(TelemetrySample(tenant_id="northstar", machine_id=MACHINE, seq=1, vibration=3.0, temperature=60.0,
                                cycle_time=12.3, scrap_pct=1.0, source="ingested", received_at=utcnow()))
    session.flush()
    out = svc.advance(inc, 1)
    assert out["cycles"][-1]["stable_streak"] == 1


def test_demo_mode_closure_is_labelled_synthetic(real_client: TestClient):
    c = real_client
    _to_window2(c)
    _release_quality(c)
    assert _advance(c, 31)["outcome"] == "verified"
    cert = _get(c, f"/api/incidents/{INC}/certificate")
    assert cert["status"] == "certified"
    assert cert["telemetry"]["basis"] == "synthetic"
    assert "synthetic" in cert["telemetry_statement"].lower()
    assert _get(c, f"/api/incidents/{INC}/outcome")["telemetry"]["counted_synthetic_cycles"] > 0


# ── siblings: approvals ────────────────────────────────────────────────────────
def test_quality_release_before_any_first_piece_is_refused(real_client: TestClient):
    c = real_client
    _to_window2(c)
    r = _post(c, f"/api/approvals/{_approvals(c)['quality_release']['id']}/decide", QE, json={"decision": "approve"})
    assert r.status_code == 409 and r.json()["code"] == "evidence_required"


def test_a_re_inspection_after_the_release_needs_a_new_release(session: Session):
    svc, inc, c2 = to_window2_stable(session, cycles=30)
    qe = principal(session, QE)
    fp = req_id(session, c2.id, "first_piece_quality")
    svc.submit_evidence(inc, qe, requirement_id=fp, value_text="pass")
    svc.record_approval(inc, qe, requirement_id=appr_id(session, c2.id, "quality_release"))
    evaluate(session, c2)  # refresh the quality condition's status
    assert quality_release_satisfied(session, c2.id)[0] is True
    svc.submit_evidence(inc, qe, requirement_id=fp, value_text="pass", source="re-inspection")  # newer
    evaluate(session, c2)
    ok, reason = quality_release_satisfied(session, c2.id)
    assert ok is False and "predates" in reason


def test_contingency_rejected_after_the_work_blocks_closure(session: Session):
    """From the review: a supervisor rejects release_contingency after the work; it used to close anyway."""
    svc, inc, c2 = to_window2_stable(session, cycles=10)
    qe = principal(session, QE)
    svc.submit_evidence(inc, qe, requirement_id=req_id(session, c2.id, "first_piece_quality"), value_text="pass")
    svc.record_approval(inc, qe, requirement_id=appr_id(session, c2.id, "quality_release"))
    sup = principal(session, SUP)
    svc.record_approval(inc, sup, requirement_id=appr_id(session, c2.id, "release_contingency"),
                        decision="reject", reason="work order withdrawn")
    out = svc.advance(inc, 30)
    assert out["outcome"] == "monitoring"
    ev = evaluate(session, c2)
    assert any("release_contingency" in b for b in ev.closure_blocks)


def test_monitoring_evidence_turning_bad_is_named_in_the_refusal(real_client: TestClient):
    c = real_client
    _to_window2(c)
    _advance(c, 16)
    _submit(c, "bearing_post_measurement", TECH, {"value_num": 9.9, "unit": "mm/s"})
    _advance(c, 30)
    _release_quality(c)
    r = _post(c, "/api/tools/publish_recovery_decision", json={
        "incident_id": INC, "idempotency_key": "P1",
        "args": {"incident_id": INC, "decision_type": "verified_recovery", "summary": "closing"}})
    assert r.status_code == 409
    assert "bearing_post_measurement" in r.json()["detail"]


# ── siblings: the upload replay ────────────────────────────────────────────────
def test_upload_replay_requires_a_supervisor(real_client: TestClient):
    r = _post(real_client, "/api/intake/missions/INC-UNKNOWN/run-verification", TECH)
    assert r.status_code == 403
