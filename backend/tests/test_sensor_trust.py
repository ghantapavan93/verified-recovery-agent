"""Sensor Trust Gate — TRUSTED / DEGRADED / UNTRUSTED / UNKNOWN, and the invariant that an untrusted or
unknown sensor can't satisfy a hard recovery condition (caps an otherwise-VERIFIED recovery to INSUFFICIENT)."""

from __future__ import annotations

from sqlmodel import select

from app.domain.models import Incident, RecoveryObservation, RecoveryWindow
from app.seed.northstar import IDS
from app.services.disposition import assess_disposition
from app.services.sensor_trust import FLATLINE_RUN, assess_sensor_trust, classify_sensor, longest_flat_run
from app.workflow.demo import run_scenario
from tests.helpers import to_quality_released


def test_classify_healthy_series_is_trusted():
    assert classify_sensor([3.0, 3.1, 3.05, 3.2, 3.0, 3.15, 3.1, 3.05], metric="vibration").status == "TRUSTED"


def test_classify_flatline_is_untrusted():
    assert classify_sensor([3.1] * 10, metric="vibration").status == "UNTRUSTED"


def test_a_constant_machine_paced_cycle_time_is_not_a_stuck_sensor():
    # The PLC paces the cycle, so the same cycle time every cycle is normal; it must not hold closure.
    assert classify_sensor([12.25] * 30, metric="cycle_time").status == "TRUSTED"
    assert classify_sensor([12.25] * 29 + [999.0], metric="cycle_time").status == "UNTRUSTED"


def test_classify_impossible_value_is_untrusted():
    assert classify_sensor([3.0, 3.1, 3.05, 3.2, 3.0, 3.15, 3.1, 999.0], metric="vibration").status == "UNTRUSTED"


def test_classify_few_samples_is_unknown():
    assert classify_sensor([3.1, 3.2], metric="vibration").status == "UNKNOWN"


def test_a_vibration_sensor_dithering_between_two_adjacent_codes_is_untrusted():
    # Non-zero variance, but one quantisation step for the whole series: a stuck sensor, not a signal.
    r = classify_sensor([3.10, 3.11] * 16, metric="vibration")
    assert r.status == "UNTRUSTED" and "stuck or dithering" in r.reasons[0]


def test_a_stuck_run_inside_a_live_series_is_untrusted():
    live = [3.0, 3.1, 3.05, 3.2, 3.0, 3.15, 3.1, 3.05]
    assert classify_sensor(live + [3.10] * FLATLINE_RUN, metric="vibration").status == "UNTRUSTED"
    assert classify_sensor(live + [3.10] * (FLATLINE_RUN - 1) + live, metric="vibration").status == "TRUSTED"


def test_a_slowly_settling_vibration_is_not_a_flatline():
    # The demo plant settles by 0.003 mm/s a cycle: at most 4 consecutive cycles stay within one step.
    settling = [round(3.20 - 0.003 * i, 3) for i in range(1, 37)]
    assert longest_flat_run(settling, 0.01) < FLATLINE_RUN
    assert classify_sensor(settling, metric="vibration").status == "TRUSTED"


def test_longest_flat_run():
    assert longest_flat_run([], 0.01) == 0
    assert longest_flat_run([1.0, 1.0, 1.0], 0.0) == 3
    assert longest_flat_run([1.0, 1.5, 1.505, 1.51, 2.0], 0.01) == 3
    assert longest_flat_run([3.10, 3.11, 3.12, 3.11], 0.01) == 3  # 3.11, 3.12, 3.11


def test_a_settled_temperature_may_repeat_at_its_resolution():
    # Only vibration has a run-length test; any other metric is stuck only if one value fills the series.
    assert classify_sensor([64.0, 63.5] + [63.0] * 20, metric="temperature").status == "TRUSTED"
    assert classify_sensor([63.0] * 20, metric="temperature").status == "UNTRUSTED"


def test_hero_sensors_are_trusted(session):
    run_scenario(session, log=lambda *a: None)
    inc = session.get(Incident, IDS["incident"])
    assert assess_sensor_trust(session, inc)["status"] == "TRUSTED"


def test_untrusted_sensor_blocks_verified_in_disposition(session):
    _svc, inc, c2 = to_quality_released(session, cycles=30)
    base = assess_disposition(session, inc)   # baseline, sensors trusted: every gate passes, not closed yet
    assert base["gates_pass"] is True and base["disposition"] == "IN_PROGRESS"
    win = session.exec(select(RecoveryWindow).where(RecoveryWindow.contract_id == c2.id)
                       .order_by(RecoveryWindow.sequence.desc())).first()
    for o in session.exec(select(RecoveryObservation).where(RecoveryObservation.window_id == win.id)).all():
        o.vibration = 3.1   # flatline the vibration sensor → stuck/untrusted
        session.add(o)
    session.commit()
    d = assess_disposition(session, inc)
    assert d["sensor_trust"]["status"] == "UNTRUSTED"
    assert d["disposition"] == "INSUFFICIENT_EVIDENCE" and d["can_close"] is False
    assert d["gates_pass"] is False


def test_a_machine_without_the_assessed_sensors_is_not_assessed_and_not_held(session):
    """An injection press reports melt temperature and pressure, not vibration: nothing to call UNKNOWN."""
    from app.services.sensor_trust import judge_window

    class _Obs:
        vibration = None
        temperature = None
        cycle_time = None

    assert judge_window([_Obs() for _ in range(30)]) == []
