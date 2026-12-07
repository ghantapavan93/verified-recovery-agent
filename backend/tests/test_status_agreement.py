"""Invariant: every surface agrees on whether a recovery is verified.

For each way an incident can end (verified, insufficient evidence, escalated, cancelled), and for the two
ways closure can be held with every condition passing (an active waiver, a stuck sensor), the incident
state, the status label, the next-step headline, the Qualification Record and the certificate must agree.
"Verified" appears on one of them exactly when the incident is in VERIFIED_RECOVERY.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta

import pytest
from sqlmodel import Session, select

from app.closure_eval import _StuckVibrationPhysics
from app.domain.base import utcnow
from app.domain.enums import Role, WorkflowState
from app.domain.models import Incident, RecoveryObservation, RecoveryWindow
from app.seed.northstar import IDS
from app.services.certificate import build_certificate
from app.services.disposition import assess_disposition
from app.services.mission_spine import assess_mission
from app.services.next_step import next_step
from app.services.recovery_debt import active_debt, sweep_recovery_debt
from app.workflow.state_machine import transition
from tests.helpers import principal, to_quality_released
from tests.test_recovery_debt import _grant
from tests.test_recovery_policy import _diverge


def _verified(session: Session) -> Incident:
    svc, inc, _c = to_quality_released(session, cycles=30)
    svc.advance(inc, 1)
    return inc


def _insufficient_evidence(session: Session) -> Incident:
    svc, inc, c2 = to_quality_released(session, cycles=30)
    _diverge(session, c2.id)  # operating conditions not comparable: the ceiling withholds certification
    svc.advance(inc, 1)
    return inc


def _escalated_on_expired_waiver(session: Session) -> Incident:
    svc, inc, _c = to_quality_released(session, cycles=30)
    _grant(session, inc, principal(session, "s.vega"), waived=["temperature_trend"])
    svc.advance(inc, 1)
    debt = active_debt(session, inc)
    debt.expires_at = utcnow() - timedelta(minutes=1)
    session.add(debt)
    session.flush()
    sweep_recovery_debt(session, inc)
    return inc


def _cancelled(session: Session) -> Incident:
    inc = session.get(Incident, IDS["incident"])
    transition(session, inc, WorkflowState.CANCELLED, actor="s.vega", role=Role.SUPERVISOR,
               reason="duplicate alert")
    session.flush()
    return inc


def _held_by_waiver(session: Session) -> Incident:
    svc, inc, _c = to_quality_released(session, cycles=30)
    _grant(session, inc, principal(session, "s.vega"), waived=["temperature_trend"])
    svc.advance(inc, 2)
    return inc


def _held_by_stuck_sensor(session: Session) -> Incident:
    svc, inc, c2 = to_quality_released(session, cycles=30)
    window = session.exec(select(RecoveryWindow).where(RecoveryWindow.contract_id == c2.id)
                          .order_by(RecoveryWindow.sequence.desc())).first()
    for obs in session.exec(select(RecoveryObservation).where(RecoveryObservation.window_id == window.id)).all():
        obs.vibration = 3.10
        session.add(obs)
    session.flush()
    svc.port.physics = _StuckVibrationPhysics()
    svc.advance(inc, 2)
    return inc


SCENARIOS: dict[str, tuple[Callable[[Session], Incident], WorkflowState]] = {
    "verified": (_verified, WorkflowState.VERIFIED_RECOVERY),
    "insufficient evidence": (_insufficient_evidence, WorkflowState.INSUFFICIENT_EVIDENCE),
    "escalated (waiver expired)": (_escalated_on_expired_waiver, WorkflowState.ESCALATED),
    "cancelled": (_cancelled, WorkflowState.CANCELLED),
    "held: active waiver": (_held_by_waiver, WorkflowState.MONITORING_RECOVERY),
    "held: stuck sensor": (_held_by_stuck_sensor, WorkflowState.MONITORING_RECOVERY),
}


def _surfaces(session: Session, inc: Incident) -> dict[str, bool]:
    """Whether each surface says "verified"."""
    disp = assess_disposition(session, inc)
    spine = assess_mission(session, inc)
    stages = {s["name"]: s for s in spine.get("stages", [])}
    record = stages.get("Qualification Record", {})
    cert = build_certificate(session, inc)
    return {
        "status label (disposition)": disp.get("disposition") == "VERIFIED",
        "close allowed": bool(disp.get("can_close")),
        "mission outcome": spine.get("outcome") == "VERIFIED",
        "mission complete": bool(spine.get("complete")),
        "next-step headline": next_step(session, inc)["headline"] == "Recovery confirmed",
        "qualification record issued": record.get("status") == "done"
        and record.get("summary") == "Qualification Record issued",
        "certificate certified": cert.get("status") == "certified"
        and cert.get("verdict") == "VERIFIED_RECOVERY",
    }


@pytest.mark.parametrize("name", list(SCENARIOS))
def test_every_surface_agrees_with_the_incident_state(session: Session, name: str):
    build, expected_state = SCENARIOS[name]
    inc = build(session)
    session.refresh(inc)

    verified = inc.state == WorkflowState.VERIFIED_RECOVERY
    disagree = {surface: says for surface, says in _surfaces(session, inc).items() if says != verified}
    assert not disagree, f"{name}: state {inc.state.value}, but these surfaces disagree: {disagree}"
    assert inc.state == expected_state
