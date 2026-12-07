"""Statuses shown to people come from backend facts.

1. "Verified" appears only once the workflow has closed the incident. At the cycle before the closing one
   every gate can already pass, but no surface may say verified yet.
2. Waiting is never shown as a failure. Right after monitoring starts there is no reading yet: that is a
   neutral "waiting for first reading", not a blocked (red) stage. Red is kept for real failures, such as a
   rejected measurement.
"""

from __future__ import annotations

from sqlmodel import Session

from app.api.serializers import outcome_view
from app.domain.enums import ConditionStatus, WorkflowState
from app.services.disposition import assess_disposition
from app.services.evaluator import evaluate
from app.services.mission_spine import assess_mission
from tests.helpers import principal, req_id, to_monitoring, to_quality_released


def _stages(spine: dict) -> dict:
    return {s["name"]: s for s in spine["stages"]}


def test_verified_appears_at_the_closing_cycle_and_not_one_before(session: Session):
    # Cycle N-1: 30 stable cycles, first piece passed, quality released. Every gate passes.
    svc, inc, contract = to_quality_released(session)
    session.refresh(inc)
    assert inc.state == WorkflowState.MONITORING_RECOVERY
    assert evaluate(session, contract).verdict == "verified"  # the gates pass...

    disp = assess_disposition(session, inc)  # ...but nothing is verified until the incident closes
    assert disp["disposition"] == "IN_PROGRESS"
    assert disp["can_close"] is False and disp["gates_pass"] is True
    assert disp["reasons"][0] == "Every release gate passes; the incident closes at the next clean evaluated cycle."
    spine = assess_mission(session, inc)
    assert spine["outcome"] != "VERIFIED" and spine["complete"] is False
    stages = _stages(spine)
    assert stages["Release Decision"]["status"] == "active"
    assert stages["Release Decision"]["summary"] == "All gates pass · closes on the next clean cycle"
    assert stages["Qualification Record"]["status"] == "pending"
    assert outcome_view(session, inc)["state"] == WorkflowState.MONITORING_RECOVERY.value

    # Cycle N: the evaluator confirms, the workflow closes the incident, and every surface agrees.
    svc.advance(inc, 1)
    session.refresh(inc)
    assert inc.state == WorkflowState.VERIFIED_RECOVERY
    disp = assess_disposition(session, inc)
    assert disp["disposition"] == "VERIFIED" and disp["can_close"] is True
    spine = assess_mission(session, inc)
    assert spine["outcome"] == "VERIFIED" and spine["complete"] is True
    assert all(s["status"] == "done" for s in spine["stages"])
    assert outcome_view(session, inc)["state"] == WorkflowState.VERIFIED_RECOVERY.value


def test_monitoring_with_no_reading_yet_is_waiting_not_blocked(session: Session):
    _svc, inc, contract = to_monitoring(session)
    ev = evaluate(session, contract)
    assert ev.observed_cycles == 0
    assert ev.blocked_keys == []  # nothing is missing yet: there is nothing to read
    assert all(c["status"] != ConditionStatus.BLOCKED.value for c in ev.conditions if c["kind"] != "QUALITY")

    spine = assess_mission(session, inc)
    assert all(s["status"] != "blocked" for s in spine["stages"])
    stages = _stages(spine)
    assert stages["Evidence Plan"]["status"] == "done"
    assert stages["Verification"]["status"] == "active"
    assert stages["Verification"]["summary"] == "Waiting for first reading"


def test_evidence_not_yet_submitted_is_waiting_not_blocked(session: Session):
    from app.domain.models import Incident
    from app.seed.northstar import IDS
    from app.workflow.recovery_service import RecoveryService

    svc = RecoveryService(session)
    inc = session.get(Incident, IDS["incident"])
    svc.draft_contract(inc)
    svc.review_contract(inc, principal(session, "s.vega"))
    stages = _stages(assess_mission(session, inc))
    assert stages["Evidence Plan"]["status"] == "active"
    assert stages["Evidence Plan"]["summary"] == "Collecting required evidence"


def test_a_rejected_measurement_is_shown_as_a_failure(session: Session):
    from app.domain.models import Incident
    from app.seed.northstar import IDS
    from app.workflow.recovery_service import RecoveryService

    svc = RecoveryService(session)
    inc = session.get(Incident, IDS["incident"])
    contract = svc.draft_contract(inc)
    svc.review_contract(inc, principal(session, "s.vega"))
    svc.submit_evidence(inc, principal(session, "a.lang"),
                        requirement_id=req_id(session, contract.id, "technician_completion"), completed=True)
    svc.submit_evidence(inc, principal(session, "a.lang"),
                        requirement_id=req_id(session, contract.id, "post_alignment_measurement"),
                        value_num=9.9, unit="mm/s")
    stages = _stages(assess_mission(session, inc))
    assert stages["Evidence Plan"]["status"] == "blocked"
    assert stages["Evidence Plan"]["summary"] == "Evidence rejected"
