"""Closure holds: a conditional or unproven recovery is never closed as verified (ADR 0005).

Every condition can pass while the recovery still is not verified:

* an ACTIVE recovery-debt waiver means production runs under a concession. Closure waits until the waiver
  is settled (its condition verified); an expired waiver escalates instead;
* a sensor that is stuck or otherwise untrusted over the window cannot prove a hard condition.

The incident stays in monitoring, every surface says why, and a request to publish "verified_recovery"
is refused with a 409 that names the hold.
"""

from __future__ import annotations

import pytest
from sqlmodel import Session, select

from app.closure_eval import _DitherPhysics, _ResetThenStuckPhysics, _StuckVibrationPhysics
from app.domain.enums import RecoveryDebtStatus, WorkflowState
from app.domain.models import RecoveryObservation, RecoveryWindow
from app.gateway import execute as gateway_execute
from app.gateway.gateway import GatewayError
from app.services.certificate import build_certificate
from app.services.disposition import assess_disposition
from app.services.mission_spine import assess_mission
from app.services.recovery_debt import settle_recovery_debt
from tests.helpers import principal, to_quality_released
from tests.test_recovery_debt import _grant


def _stages(spine: dict) -> dict:
    return {s["name"]: s for s in spine["stages"]}


def _publish_verified(session: Session, inc, username: str = "s.vega"):
    return gateway_execute(
        session, tool_name="publish_recovery_decision",
        raw_args={"incident_id": inc.id, "decision_type": "verified_recovery", "summary": "line looks fine"},
        principal=principal(session, username), correlation_id=inc.correlation_id, incident_id=inc.id)


def _assert_held_and_nothing_says_verified(session: Session, inc, *, reason_fragment: str) -> dict:
    session.refresh(inc)
    assert inc.state == WorkflowState.MONITORING_RECOVERY
    disp = assess_disposition(session, inc)
    assert disp["disposition"] != "VERIFIED" and disp["can_close"] is False and disp["gates_pass"] is False
    assert disp["verdict"] != "verified"
    assert any(reason_fragment in r for r in disp["reasons"]), disp["reasons"]
    spine = assess_mission(session, inc)
    assert spine["outcome"] != "VERIFIED" and spine["complete"] is False
    assert _stages(spine)["Qualification Record"]["status"] != "done"
    # Held, not "reopened": the earlier relapse is history; this window is complete and held.
    assert build_certificate(session, inc)["status"] == "held"
    with pytest.raises(GatewayError) as refused:
        _publish_verified(session, inc)
    assert refused.value.status_code == 409
    assert reason_fragment in str(refused.value)
    return disp


def test_an_active_waiver_holds_closure_until_it_is_settled(session: Session):
    svc, inc, _c2 = to_quality_released(session, cycles=30)  # every gate passes on its own
    assert _grant(session, inc, principal(session, "s.vega"), waived=["temperature_trend"]).ok

    out = svc.advance(inc, 3)
    assert out["outcome"] == "monitoring"
    assert any("recovery-debt waiver" in b for b in out["closure_blocks"])
    disp = _assert_held_and_nothing_says_verified(session, inc, reason_fragment="recovery-debt waiver")
    assert disp["disposition"] == "CONDITIONAL"

    # The waived condition has verified, so the waiver can be settled; the next cycle closes.
    debt = settle_recovery_debt(session, inc, actor="s.vega")
    assert debt.status == RecoveryDebtStatus.SETTLED
    assert svc.advance(inc, 1)["outcome"] == "verified"
    session.refresh(inc)
    assert inc.state == WorkflowState.VERIFIED_RECOVERY
    assert assess_disposition(session, inc)["disposition"] == "VERIFIED"
    assert build_certificate(session, inc)["status"] == "certified"


def test_a_stuck_sensor_holds_closure(session: Session):
    svc, inc, c2 = to_quality_released(session, cycles=30)
    window = session.exec(select(RecoveryWindow).where(RecoveryWindow.contract_id == c2.id)
                          .order_by(RecoveryWindow.sequence.desc())).first()
    for obs in session.exec(select(RecoveryObservation).where(RecoveryObservation.window_id == window.id)).all():
        obs.vibration = 3.10  # the sensor has reported one value for the whole window
        session.add(obs)
    session.flush()
    svc.port.physics = _StuckVibrationPhysics()

    out = svc.advance(inc, 3)
    assert out["outcome"] == "monitoring"
    assert any("vibration sensor is untrusted" in b for b in out["closure_blocks"])
    disp = _assert_held_and_nothing_says_verified(session, inc, reason_fragment="vibration sensor is untrusted")
    assert disp["disposition"] == "INSUFFICIENT_EVIDENCE"


def test_an_expired_waiver_escalates_rather_than_closing(session: Session):
    from datetime import timedelta

    from app.domain.base import utcnow
    from app.services.recovery_debt import active_debt, sweep_recovery_debt

    svc, inc, _c2 = to_quality_released(session, cycles=30)
    _grant(session, inc, principal(session, "s.vega"), waived=["temperature_trend"])
    svc.advance(inc, 1)
    debt = active_debt(session, inc)
    debt.expires_at = utcnow() - timedelta(minutes=1)
    session.add(debt)
    session.flush()
    # Nothing sweeps on a timer (KNOWN_LIMITATIONS): until the sweep runs, the expired waiver still holds,
    # and the hold says it expired rather than calling it active.
    out = svc.advance(inc, 1)
    session.refresh(inc)
    assert inc.state != WorkflowState.VERIFIED_RECOVERY
    held = [b for b in out["closure_blocks"] if "waiver" in b]
    assert held and "expired" in held[0] and "breached" in held[0] and "is active" not in held[0]
    sweep_recovery_debt(session, inc)
    session.refresh(inc)
    assert inc.state == WorkflowState.ESCALATED
    assert assess_disposition(session, inc)["disposition"] == "ESCALATION_REQUIRED"


def test_holds_do_not_apply_mid_window_to_a_healthy_start(session: Session):
    """Too few samples read as an UNKNOWN sensor; that must not show as a hold before the window completes."""
    from tests.helpers import to_monitoring

    svc, inc, _c1 = to_monitoring(session)
    out = svc.advance(inc, 3)
    assert out["closure_blocks"] == []


@pytest.mark.parametrize("physics", [_ResetThenStuckPhysics(), _DitherPhysics()],
                         ids=["one reset reading, then stuck", "dithering 3.10 / 3.11"])
def test_a_stuck_sensor_holds_closure_even_when_the_window_varies(session: Session, physics):
    """Sensor trust is judged on the counted streak, with a run-length flatline test.

    One out-of-limit reading restarts the count and gives the window as a whole some variance; a sensor
    dithering between two adjacent codes never has zero variance. Neither proves the bearing recovered.
    """
    svc, inc, _c2 = to_quality_released(session, cycles=0)
    svc.port.physics = physics
    out = svc.advance(inc, 32)
    assert out["outcome"] == "monitoring"
    assert any("vibration sensor is untrusted" in b for b in out["closure_blocks"]), out["closure_blocks"]
    _assert_held_and_nothing_says_verified(session, inc, reason_fragment="vibration sensor is untrusted")
