"""False closures through inputs a client controls, one regression test per case, plus siblings found by a
sweep of the same seams. Each test fails on the code before these guards (git tree b172c9d).

The seams: a client-supplied field that shadows a server-computed one, a refusal that changes shared state,
and a time comparison that trusts a timestamp the client chose.

* telemetry ``extra`` named a standard field and replaced the reading (a 9.9 mm/s vibration, an F27).
* business-rule refusals opened a plant-wide circuit breaker; the quality engineer's fail then got a 503
  and the incident closed without it.
* a pass stamped within the clock-skew allowance ahead of now made the real fail "out of order".
* an upload replay sorted by cycle number, had no age bound or gap check, and counted as recorded
  telemetry outside demo mode.
* a vibration sensor stuck except for one glitch every 12th cycle read TRUSTED.
* nits: ``sequence_start`` overflow, a waiver on ``stable_cycles``, the upload dead-end message, no audit event
  for an imported intervention.
* siblings: the ask body claimed another role, any role could mark any notification read, and the generic tool
  route accepted an incident id that disagreed with the arguments.

The role matrix for every write route is in test_role_matrix.py.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.domain.base import utcnow
from app.domain.enums import AuditEventType, Role, WorkflowState
from app.domain.models import (
    AuditEvent,
    CircuitBreakerState,
    Incident,
    Notification,
    RecoveryWindow,
    TelemetrySample,
)
from app.services.intake_mission import create_mission_from_upload
from app.services.sensor_trust import classify_sensor
from app.services.telemetry import LIVE_STREAM, StreamTelemetrySource
from app.services.uploaded_verification import MAX_UPLOAD_AGE, run_uploaded_verification
from app.tools import REGISTRY
from app.workflow.recovery_service import RecoveryService
from tests.helpers import appr_id, backdate_repair, principal, req_id
from tests.test_closure_inputs import (
    EDGE,
    INC,
    MACHINE,
    QE,
    SUP,
    TECH,
    _advance,
    _approvals,
    _evidence,
    _get,
    _post,
    _release_quality,
    _state,
    _submit,
    _to_monitoring,
)


# ── shared helpers ────────────────────────────────────────────────────────────
def _healthy(i: int) -> float:
    return round(3.05 + (i % 5) * 0.03, 3)


def _reading(i: int, vib: float, **kw) -> dict:
    return {"vibration": vib, "temperature": round(64.0 - 0.1 * i, 2), "cycle_time": 12.2, "scrap_pct": 1.6, **kw}


def _ingest(c: TestClient, readings: list[dict], start: int = 1):
    return _post(c, f"/api/telemetry/{MACHINE}", EDGE, json={"sequence_start": start, "readings": readings})


def _blocks(c: TestClient) -> list[str]:
    return _get(c, f"/api/incidents/{INC}/outcome").get("closure_blocks") or []


def _iso(dt) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


def _boom(ctx):  # noqa: ANN001
    raise RuntimeError("evidence store unavailable")


# ── #16/#17: telemetry extra cannot shadow a standard field ───────────────────
@pytest.mark.parametrize("key", ["vibration", "fault_code", "temperature", "cycle_time", "scrap_pct",
                                 "vibration_rms", "observed_at", "seq", "source", "Vibration", " vibration"])
def test_extra_naming_a_standard_or_reserved_field_is_refused(real_client: TestClient, key):
    r = _ingest(real_client, [{**_reading(0, 9.9), "extra": {key: 3.1}}])
    assert r.status_code == 422, r.text


def test_a_masked_relapse_is_refused_whole(real_client: TestClient):
    """F27 at cycle 21 with extra.fault_code=0.0: the batch is refused, nothing is stored, nothing closes."""
    c = real_client
    _to_monitoring(c)
    _release_quality(c)
    readings = [_reading(i, _healthy(i)) for i in range(31)]
    readings[20] = {**readings[20], "fault_code": "F27", "extra": {"fault_code": 0.0}}
    assert _ingest(c, readings).status_code == 422
    readings[20] = {**readings[20], "extra": {}}
    assert _ingest(c, readings).status_code == 200
    _advance(c, 31)
    assert _state(c) != WorkflowState.VERIFIED_RECOVERY.value


def test_a_machine_class_signal_in_extra_is_still_accepted(real_client: TestClient):
    r = _ingest(real_client, [{**_reading(0, 3.1), "extra": {"spindle_load_pct": 41.0}}])
    assert r.status_code == 200, r.text


def test_a_stored_extra_never_replaces_a_reading(session: Session):
    """Defence in depth for rows stored before the API refused the collision (or written by another path)."""
    session.add(TelemetrySample(tenant_id="northstar", machine_id=MACHINE, seq=1, vibration=9.9, temperature=60.0,
                                cycle_time=12.3, scrap_pct=1.0, fault_code="F27", source="ingested",
                                received_at=utcnow(), extra={"vibration": 3.1, "fault_code": 0.0, "spindle": 2.0}))
    session.flush()
    window = RecoveryWindow(id="WIN-X", tenant_id="northstar", incident_id=INC, contract_id="RC-X", opened_at=None)
    s = StreamTelemetrySource(session, window, MACHINE, LIVE_STREAM).next_sample(
        machine_id=MACHINE, window_seq=1, cycle_index=1, baseline={})
    assert s["vibration"] == 9.9 and s["fault_code"] == "F27" and s["spindle"] == 2.0


def test_sequence_start_is_bounded(real_client: TestClient):
    r = _ingest(real_client, [_reading(0, 3.1), _reading(1, 3.1)], start=2**63 - 1)
    assert r.status_code == 422, r.text


# ── #19: the circuit breaker ──────────────────────────────────────────────────
def test_refused_submissions_do_not_shut_out_the_quality_engineers_fail(real_client: TestClient):
    """Three technician submissions refused on their merits, then the QE's fail."""
    c = real_client
    _to_monitoring(c)
    _release_quality(c)
    assert _ingest(c, [_reading(i, _healthy(i)) for i in range(31)]).status_code == 200
    _advance(c, 29)
    stale = _iso(utcnow() - timedelta(days=2))
    rid = _evidence(c)["post_alignment_measurement"]["id"]
    for _ in range(3):
        r = _post(c, "/api/tools/submit_evidence", TECH, json={"incident_id": INC, "args": {
            "requirement_id": rid, "value_num": 3.5, "unit": "mm/s", "evidence_timestamp": stale}})
        assert r.status_code in (400, 409), r.text
    fail = _submit(c, "first_piece_quality", QE, {"value_text": "fail"})
    assert fail.status_code == 200, fail.text
    assert fail.json()["data"]["status"] == "REJECTED"
    _advance(c, 2)
    assert _state(c) != WorkflowState.VERIFIED_RECOVERY.value


def test_a_breaker_is_scoped_to_one_incident(real_client: TestClient, monkeypatch):
    c = real_client
    # The tool route 404s an incident that does not exist, so triage the alert to create INC first.
    assert _post(c, "/api/alerts/ALERT-7731/triage", SUP).status_code == 200
    monkeypatch.setattr(REGISTRY["submit_evidence"], "handler", _boom)
    body = {"incident_id": INC, "args": {"requirement_id": "EVR-x", "value_num": 1.0}}
    codes = [_post(c, "/api/tools/submit_evidence", TECH, json=body).status_code for _ in range(4)]
    assert codes == [500, 500, 500, 503]
    monkeypatch.undo()
    other = _post(c, "/api/tools/submit_evidence", TECH,
                  json={"incident_id": "INC-2841", "args": {"requirement_id": "EVR-x", "value_num": 1.0}})
    assert other.status_code != 503, other.text


def test_a_result_that_could_not_be_recorded_holds_closure(real_client: TestClient, file_engine, monkeypatch):
    """The QE's fail meets an infrastructure failure (500, then the open breaker's 503). Closure must not
    proceed as if the fail had never been sent; it holds until the result is resubmitted and recorded."""
    c = real_client
    _to_monitoring(c)
    _release_quality(c)
    assert _ingest(c, [_reading(i, _healthy(i)) for i in range(33)]).status_code == 200
    _advance(c, 29)
    monkeypatch.setattr(REGISTRY["submit_evidence"], "handler", _boom)
    codes = [_submit(c, "first_piece_quality", QE, {"value_text": "fail"}).status_code for _ in range(4)]
    assert codes == [500, 500, 500, 503]
    monkeypatch.undo()

    _advance(c, 2)
    assert _state(c) != WorkflowState.VERIFIED_RECOVERY.value
    assert any("was not recorded" in b for b in _blocks(c)), _blocks(c)

    # The breaker cools down; the QE resubmits and the result is recorded. The hold lifts (the pass stands).
    with Session(file_engine) as s:
        cb = s.get(CircuitBreakerState, f"submit_evidence@{INC}")
        cb.opened_at = utcnow() - timedelta(seconds=cb.cooldown_s + 1)
        s.add(cb)
        s.commit()
    assert _submit(c, "first_piece_quality", QE, {"value_text": "pass"}).status_code == 200
    assert not any("was not recorded" in b for b in _blocks(c)), _blocks(c)


# ── #18: evidence time ────────────────────────────────────────────────────────
def test_a_future_stamped_pass_cannot_outrank_the_real_fail(real_client: TestClient):
    c = real_client
    _to_monitoring(c)
    rid = _evidence(c)["first_piece_quality"]["id"]
    ahead = _iso(utcnow() + timedelta(minutes=4, seconds=50))     # inside the 5-minute skew allowance
    r = _post(c, "/api/tools/submit_evidence", QE, json={"incident_id": INC, "args": {
        "requirement_id": rid, "value_text": "pass", "evidence_timestamp": ahead}})
    assert r.status_code == 200, r.text
    fail = _submit(c, "first_piece_quality", QE, {"value_text": "fail"})
    assert fail.status_code == 200, fail.text
    assert fail.json()["data"]["status"] == "REJECTED"
    assert _evidence(c)["first_piece_quality"]["status"] == "REJECTED"

    _post(c, f"/api/approvals/{_approvals(c)['quality_release']['id']}/decide", QE, json={"decision": "approve"})
    assert _ingest(c, [_reading(i, _healthy(i)) for i in range(31)]).status_code == 200
    _advance(c, 31)
    assert _state(c) != WorkflowState.VERIFIED_RECOVERY.value


def test_a_fail_received_after_a_pass_decides_even_if_observed_earlier(real_client: TestClient, file_engine):
    c = real_client
    _to_monitoring(c)
    rid = _evidence(c)["first_piece_quality"]["id"]
    with Session(file_engine) as s:   # signed off an hour ago, so a reading two minutes old postdates it
        backdate_repair(s, s.get(Incident, INC))
        s.commit()
    assert _submit(c, "first_piece_quality", QE, {"value_text": "pass"}).status_code == 200
    earlier = _iso(utcnow() - timedelta(minutes=2))
    r = _post(c, "/api/tools/submit_evidence", QE, json={"incident_id": INC, "args": {
        "requirement_id": rid, "value_text": "fail", "evidence_timestamp": earlier}})
    assert r.status_code == 200, r.text
    assert _evidence(c)["first_piece_quality"]["status"] == "REJECTED"


# ── #27-#29, #33, #31: upload replay ──────────────────────────────────────────
_HEADER = "machine_code,event_time,cycle_no,vibration_rms,temp_c,cycle_time,scrap,fault,action\n"


def _upload(repair_at, readings: list[tuple]) -> str:
    """An export: the original F27 five minutes before ``repair_at``, the repair, then (cycle, time, vib) rows."""
    rows = [_HEADER,
            f"L4-CONV,{_iso(repair_at - timedelta(minutes=5))},,7.4,84,12.9,3.0,F27,\n",
            f"L4-CONV,{_iso(repair_at)},,,,,,,coupling_alignment\n"]
    for cycle, at, vib in readings:
        rows.append(f"L4-CONV,{_iso(at)},{cycle},{vib},{round(63 - 0.3 * cycle, 2)},12.2,1.5,,\n")
    return "".join(rows)


def _clean(repair_at, n: int = 35) -> list[tuple]:
    return [(cyc, repair_at + timedelta(minutes=cyc), _healthy(cyc)) for cyc in range(1, n + 1)]


def _mission(session: Session, content: str, name: str = "export.csv") -> Incident:
    out = create_mission_from_upload(session, name, content, uploaded_by=principal(session, SUP))
    return session.get(Incident, out["incident_id"])


def _first_run(session: Session, content: str) -> dict:
    return run_uploaded_verification(session, _mission(session, content), principal(session, SUP))


def test_an_old_export_is_refused(session: Session):
    repair = utcnow() - MAX_UPLOAD_AGE - timedelta(days=3)
    res = _first_run(session, _upload(repair, _clean(repair)))
    assert res["ran"] is False and "days old" in res["reason"], res


def test_an_export_whose_cycle_numbers_and_times_disagree_is_refused(session: Session):
    """Cycle 1 is the newest reading by time and is out of limits; sorting by cycle hid it."""
    repair = utcnow() - timedelta(hours=2)
    rows = [(cyc, repair + timedelta(minutes=60 if cyc == 1 else cyc), 6.5 if cyc == 1 else _healthy(cyc))
            for cyc in range(1, 33)]
    res = _first_run(session, _upload(repair, rows))
    assert res["ran"] is False and "disagree" in res["reason"], res


def test_an_export_with_a_hole_in_time_is_refused(session: Session):
    # Inside the age bound end to end: a five-day hole in a one-minute export.
    repair = utcnow() - timedelta(days=6)
    rows = [(cyc, repair + timedelta(days=0 if cyc <= 15 else 5, minutes=cyc), _healthy(cyc))
            for cyc in range(1, 36)]
    res = _first_run(session, _upload(repair, rows))
    assert res["ran"] is False and "hole in the data" in res["reason"], res


def test_an_export_with_a_future_repair_is_refused(session: Session):
    repair = utcnow() + timedelta(days=1)
    res = _first_run(session, _upload(repair, _clean(repair)))
    assert res["ran"] is False and "future" in res["reason"], res


def _replay_with_quality(session: Session, inc: Incident) -> dict:
    sup, tech, qe = principal(session, SUP), principal(session, TECH), principal(session, QE)
    first = run_uploaded_verification(session, inc, sup)
    assert first["outcome"] == "awaiting_evidence", first
    svc, cid = RecoveryService(session), inc.current_contract_id
    svc.submit_evidence(inc, tech, requirement_id=req_id(session, cid, "technician_completion"),
                        completed=True)
    svc.submit_evidence(inc, tech, requirement_id=req_id(session, cid, "post_alignment_measurement"),
                        value_num=3.6, unit="mm/s")
    svc.submit_evidence(inc, qe, requirement_id=req_id(session, cid, "first_piece_quality"), value_text="pass")
    svc.record_approval(inc, qe, requirement_id=appr_id(session, cid, "quality_release"), reason="first piece ok")
    return run_uploaded_verification(session, inc, sup)


def test_in_demo_mode_a_clean_recent_upload_can_close(session: Session):
    """The control for the next test: the same upload closes in demo mode, labelled a historical replay."""
    repair = utcnow() - timedelta(hours=1)
    inc = _mission(session, _upload(repair, _clean(repair)))
    res = _replay_with_quality(session, inc)
    assert res["outcome"] == "verified" and inc.state == WorkflowState.VERIFIED_RECOVERY, res


def test_outside_demo_mode_an_upload_cannot_close(session: Session, monkeypatch):
    monkeypatch.setenv("VRA_DEMO_MODE", "0")
    repair = utcnow() - timedelta(hours=1)
    inc = _mission(session, _upload(repair, _clean(repair)))
    res = _replay_with_quality(session, inc)
    assert inc.state != WorkflowState.VERIFIED_RECOVERY
    assert any("historical replay" in b for b in res.get("closure_blocks") or []), res
    assert "historical replay" in res["message"]


def test_the_held_replay_message_names_what_is_outstanding(session: Session):
    """#31: the old message told the user to add a quality release to the upload, which nothing reads."""
    repair = utcnow() - timedelta(hours=1)
    inc = _mission(session, _upload(repair, _clean(repair)))
    sup, tech = principal(session, SUP), principal(session, TECH)
    run_uploaded_verification(session, inc, sup)
    svc, cid = RecoveryService(session), inc.current_contract_id
    svc.submit_evidence(inc, tech, requirement_id=req_id(session, cid, "technician_completion"),
                        completed=True)
    svc.submit_evidence(inc, tech, requirement_id=req_id(session, cid, "post_alignment_measurement"),
                        value_num=3.6, unit="mm/s")
    res = run_uploaded_verification(session, inc, sup)
    assert inc.state != WorkflowState.VERIFIED_RECOVERY
    assert "upload must also include" not in res["message"]


def test_an_imported_intervention_is_audited_with_actor_and_file(session: Session):
    repair = utcnow() - timedelta(hours=1)
    inc = _mission(session, _upload(repair, _clean(repair)), name="line4-export.csv")
    run_uploaded_verification(session, inc, principal(session, SUP))
    events = session.exec(select(AuditEvent).where(AuditEvent.incident_id == inc.id)
                          .where(AuditEvent.type == AuditEventType.INTERVENTION_IMPORTED)).all()
    assert len(events) == 1
    assert events[0].actor == SUP and events[0].detail["file"] == "line4-export.csv"


# ── #4/#5: stuck-sensor detection ─────────────────────────────────────────────
_STUCK = {
    "glitch every 12th": [3.30 if i % 12 == 11 else 3.10 for i in range(31)],
    "reset, then glitch every 12th": [4.8] + [3.30 if i % 12 == 11 else 3.10 for i in range(31)],
    "dither 3.10/3.12": [3.10 if i % 2 else 3.12 for i in range(31)],
    "dither 3.10/3.11/3.12": [[3.10, 3.11, 3.12][i % 3] for i in range(31)],
    "dither 3.100/3.111": [3.100 if i % 2 else 3.111 for i in range(31)],
}


@pytest.mark.parametrize("name", list(_STUCK))
def test_a_mostly_stuck_vibration_sensor_is_untrusted(name):
    assert classify_sensor(_STUCK[name], metric="vibration").status == "UNTRUSTED"


def test_a_healthy_vibration_series_stays_trusted():
    assert classify_sensor([_healthy(i) for i in range(31)], metric="vibration").status == "TRUSTED"


def test_a_glitching_stuck_sensor_holds_closure(real_client: TestClient):
    c = real_client
    _to_monitoring(c)
    _release_quality(c)
    assert _ingest(c, [_reading(i, v) for i, v in enumerate(_STUCK["glitch every 12th"])]).status_code == 200
    _advance(c, 31)
    assert _state(c) != WorkflowState.VERIFIED_RECOVERY.value
    trust = _get(c, f"/api/incidents/{INC}/sensor-trust")
    assert trust["status"] == "UNTRUSTED", trust


# ── nit: a waiver cannot defer the verification window itself ─────────────────
def test_a_waiver_on_stable_cycles_is_refused(real_client: TestClient):
    c = real_client
    _to_monitoring(c)
    r = _post(c, f"/api/incidents/{INC}/recovery-debt/grant", SUP,
              json={"waived_condition_keys": ["stable_cycles"], "reason": "probe", "expires_in_minutes": 90})
    assert r.status_code in (400, 409) and "cannot be waived" in r.text, r.text


# ── siblings: client fields that shadowed server-known ones ───────────────────
def test_ask_cannot_claim_another_role(real_client: TestClient):
    c = real_client
    _to_monitoring(c)
    r = _post(c, f"/api/incidents/{INC}/ask", TECH, json={"question": "can we close?", "role": "plant_admin"})
    assert r.status_code == 403, r.text
    assert _post(c, f"/api/incidents/{INC}/ask", TECH, json={"question": "status?"}).status_code == 200


def test_a_notification_is_marked_read_only_by_its_recipient(real_client: TestClient, file_engine):
    with Session(file_engine) as s:
        mine = Notification(tenant_id="northstar", plant_id="PLANT-NS", to_role=Role.QUALITY_ENGINEER,
                            kind="evidence_required", title="first piece")
        other_plant = Notification(tenant_id="northstar", plant_id="PLANT-ELSEWHERE", to_role=Role.TECHNICIAN,
                                   kind="evidence_required", title="elsewhere")
        s.add(mine)
        s.add(other_plant)
        s.commit()
        mine_id, other_id = mine.id, other_plant.id
    c = real_client
    assert _post(c, f"/api/notifications/{mine_id}/read", TECH).status_code == 403
    assert _post(c, f"/api/notifications/{mine_id}/read", EDGE).status_code == 403
    assert _post(c, f"/api/notifications/{other_id}/read", TECH).status_code == 404
    assert _post(c, f"/api/notifications/{mine_id}/read", QE).status_code == 200


def test_the_tool_route_refuses_an_incident_id_that_disagrees_with_the_arguments(real_client: TestClient):
    c = real_client
    _to_monitoring(c)
    rid = _evidence(c)["first_piece_quality"]["id"]
    r = _post(c, "/api/tools/submit_evidence", QE, json={"incident_id": "INC-2841", "args": {
        "requirement_id": rid, "value_text": "pass"}})
    assert r.status_code == 422, r.text
    assert _evidence(c)["first_piece_quality"]["status"] != "VALIDATED"


def test_a_lost_submission_holds_only_the_contract_it_was_for(session: Session, monkeypatch):
    """A submission lost on the first contract cannot hold the contingency contract forever: it can no longer
    be resubmitted, and the new contract asks for its own evidence."""
    from app.gateway.gateway import GatewayError
    from app.services.closure_invariant import check_closure
    from tests.helpers import to_monitoring

    def unrecorded_submissions(_session, contract):
        return [b for b in check_closure(_session, contract).blocks if "was not recorded" in b]

    svc, inc, c1 = to_monitoring(session)
    monkeypatch.setattr(REGISTRY["submit_evidence"], "handler", _boom)
    with pytest.raises(GatewayError):
        svc.submit_evidence(inc, principal(session, QE), requirement_id=req_id(session, c1.id, "first_piece_quality"),
                            value_text="fail")
    monkeypatch.undo()
    assert unrecorded_submissions(session, c1)
    svc.advance(inc, 17)                       # the relapse reopens it onto a contingency contract
    svc.approve_contingency(inc, principal(session, SUP))
    c2 = svc._contract(inc)
    assert c2.id != c1.id and unrecorded_submissions(session, c2) == []
