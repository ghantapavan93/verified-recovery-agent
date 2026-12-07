"""Sensor Trust Gate — a measurement you can't trust can't satisfy a hard recovery condition.

Classifies a sensor's samples as TRUSTED / DEGRADED / UNTRUSTED / UNKNOWN from deterministic checks on the
readings themselves: too few samples, impossible (out-of-physical-range) values, a flatline (stuck, stuck
with occasional glitches, or dithering within a narrow band) and excessive noise. Calibration records, sensor replacement and
tag-mapping changes are not modelled: nothing in the system records them (KNOWN_LIMITATIONS). Same philosophy as the
comparable-conditions ceiling (rule ccr-1.0): an **UNTRUSTED or UNKNOWN** sensor forces the recovery to
INSUFFICIENT_EVIDENCE rather than satisfying a hard condition. Read-only & advisory; the deterministic
evaluator still owns the verdict.

(Drift detection is deliberately omitted from the default checks: a recovering channel — vibration settling,
temperature declining — is *expected* to move, so a naive drift test would false-positive. Drift is only
meaningful for channels asserted stationary; that refinement is noted for a later pass.)
"""

from __future__ import annotations

from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, field
from statistics import mean, pstdev
from typing import Optional

from sqlmodel import Session, select

from app.domain.models import Incident, RecoveryContract, RecoveryObservation, RecoveryWindow

# physical plausibility per metric (PROTOTYPE_ASSUMPTION)
PLAUSIBLE: dict[str, tuple[float, float]] = {
    "vibration": (0.0, 50.0), "temperature": (-20.0, 250.0), "cycle_time": (0.1, 600.0),
    "scrap_pct": (0.0, 100.0), "bearing_precursor": (0.0, 10.0),
}
_TRUST_ORDER = {"UNTRUSTED": 0, "UNKNOWN": 1, "DEGRADED": 2, "TRUSTED": 3}
LIVE_METRICS = ("vibration", "temperature", "cycle_time")
# A machine-paced cycle time comes from the PLC and can repeat exactly, cycle after cycle. A constant value
# there is normal operation, not a stuck sensor, so the flatline check does not apply to it. Every other
# check (missing samples, impossible values, noise) still does.
_MAY_HOLD_CONSTANT = frozenset({"cycle_time"})
# Vibration RMS on a running machine is never still: over FLATLINE_RUN consecutive cycles a live sensor moves
# by more than one quantisation step. A run that stays within one step is a stuck sensor, or one dithering
# between two adjacent codes (3.10, 3.11, 3.10, ...). PROTOTYPE_ASSUMPTION: 0.01 mm/s resolution.
# Any other metric is flat only if it repeats one exact value across every sample: a temperature can settle
# and legitimately repeat at its sensor's resolution.
FLATLINE_STEP: dict[str, float] = {"vibration": 0.01}
FLATLINE_RUN = 12
# A contiguous run is not enough: a stuck sensor that glitches once every dozen cycles never shows twelve in a
# row. So vibration is also judged by share: if FLATLINE_SHARE of the counted samples sit inside one band
# FLATLINE_BAND wide, wherever they fall in the streak, the channel is stuck with glitches, or dithering over a
# few codes (3.10 / 3.11 / 3.12). A live sensor spreads wider. PROTOTYPE_ASSUMPTION: a running conveyor's
# vibration RMS varies by more than 0.03 mm/s over most of a 30-cycle window. A sensor that dithers over a
# wider band, or drifts slowly, still passes (KNOWN_LIMITATIONS).
FLATLINE_BAND: dict[str, float] = {"vibration": 0.03}
FLATLINE_SHARE = 0.8
_EPS = 1e-9


def densest_band_share(vals: Sequence[float], width: float) -> float:
    """The largest share of the samples that fit inside one band ``width`` wide, wherever they are in time."""
    if not vals:
        return 0.0
    ordered = sorted(vals)
    best = lo = 0
    for hi, v in enumerate(ordered):
        while v - ordered[lo] > width + _EPS:
            lo += 1
        best = max(best, hi - lo + 1)
    return best / len(ordered)


@dataclass
class SensorTrustResult:
    status: str                    # TRUSTED | DEGRADED | UNTRUSTED | UNKNOWN
    metric: str = ""
    checks: list[dict] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)


def longest_flat_run(vals: Sequence[float], step: float) -> int:
    """Length of the longest run of consecutive samples whose spread (max - min) is at most ``step``."""
    lows: deque[int] = deque()   # indexes of a non-decreasing run of values: the window minimum is first
    highs: deque[int] = deque()  # indexes of a non-increasing run of values: the window maximum is first
    best = start = 0
    for i, v in enumerate(vals):
        while lows and vals[lows[-1]] >= v:
            lows.pop()
        lows.append(i)
        while highs and vals[highs[-1]] <= v:
            highs.pop()
        highs.append(i)
        while vals[highs[0]] - vals[lows[0]] > step + _EPS:
            start += 1
            if lows[0] < start:
                lows.popleft()
            if highs[0] < start:
                highs.popleft()
        best = max(best, i - start + 1)
    return best


def _flatline(vals: list[float], metric: str) -> str:
    """Why the series reads as a stuck sensor, or "" if it does not."""
    if metric in _MAY_HOLD_CONSTANT:
        return ""
    step = FLATLINE_STEP.get(metric)
    if step is None:
        return "one value for every sample (stuck)" if max(vals) == min(vals) else ""
    run = longest_flat_run(vals, step)
    if run >= min(FLATLINE_RUN, len(vals)):
        return f"{run} consecutive samples within {step:g} (stuck or dithering)"
    band = FLATLINE_BAND.get(metric)
    share = densest_band_share(vals, band) if band is not None else 0.0
    if share >= FLATLINE_SHARE:
        inside = round(share * len(vals))
        return (f"{inside} of {len(vals)} samples within one {band:g} band (stuck with occasional glitches, "
                "or dithering)")
    return ""


def classify_sensor(
    samples: list,
    *,
    metric: str = "",
    plausible: Optional[tuple[float, float]] = None,
    min_samples: int = 8,
    noise_cv_max: float = 0.6,
) -> SensorTrustResult:
    vals = [float(v) for v in samples if v is not None]
    checks: list[dict] = []
    reasons: list[str] = []

    def chk(name: str, ok: bool, detail: str = "") -> bool:
        checks.append({"name": name, "ok": ok, "detail": detail})
        return ok

    if len(vals) < min_samples:
        return SensorTrustResult("UNKNOWN", metric,
                                 [{"name": "samples", "ok": False, "detail": f"{len(vals)} < {min_samples}"}],
                                 ["insufficient samples to assess the sensor"])

    lo, hi = plausible or PLAUSIBLE.get(metric, (-1e12, 1e12))
    impossible = [v for v in vals if v < lo or v > hi]
    chk("plausible_range", not impossible, f"{len(impossible)} outside [{lo}, {hi}]")
    flat_detail = _flatline(vals, metric)
    flat = bool(flat_detail)
    chk("not_flatline", not flat, flat_detail)
    m = mean(vals)
    sd = pstdev(vals)
    cv = (sd / abs(m)) if m else (0.0 if sd == 0 else 1e9)
    noisy = cv > noise_cv_max
    chk("noise", not noisy, f"cv={cv:.2f}")

    if impossible or flat:
        reasons.append("impossible values out of physical range" if impossible
                       else f"flatlined / stuck sensor: {flat_detail}")
        return SensorTrustResult("UNTRUSTED", metric, checks, reasons)
    if noisy:
        reasons.append("excessive noise")
        return SensorTrustResult("DEGRADED", metric, checks, reasons)
    return SensorTrustResult("TRUSTED", metric, checks, ["all checks passed"])


def _series(observations: list[RecoveryObservation], field_: str) -> list:
    return [getattr(o, field_) for o in observations]


def judge_window(counted: Sequence[RecoveryObservation], *,
                 window: Optional[Sequence[RecoveryObservation]] = None) -> list[SensorTrustResult]:
    """Classify each live sensor the machine reports, over the cycles that count toward closure.

    ``counted`` is the stable streak the closure rests on (the newest cycles), not the whole window: an
    early out-of-limit reading resets the streak, and it must not make a stuck sensor look alive. A metric
    with no reading anywhere in ``window`` (default: ``counted``) is not one of this machine's sensors (an
    injection press reports melt temperature and pressure instead), so it is skipped rather than called
    UNKNOWN. The closure gate and the sensor-trust view both use this, so they always agree.
    """
    reported = counted if window is None else window
    results = []
    for metric in LIVE_METRICS:
        if any(v is not None for v in _series(list(reported), metric)):
            results.append(classify_sensor(_series(list(counted), metric), metric=metric))
    return results


def assess_sensor_trust(session: Session, incident: Incident) -> dict:
    """Live read: classify the machine sensors over the counted streak of the active verification window and
    return the worst status (the gate is only as strong as its weakest trusted sensor). Read-only."""
    from app.services.closure_gate import counted_streak
    contract = (session.get(RecoveryContract, incident.current_contract_id)
                if incident.current_contract_id else None)
    if contract is None:
        return {"available": False, "incident_id": incident.id,
                "reason": "No recovery contract yet — sensor trust is available once monitoring begins."}
    win = session.exec(
        select(RecoveryWindow).where(RecoveryWindow.contract_id == contract.id)
        .order_by(RecoveryWindow.sequence.desc())  # type: ignore[attr-defined]
    ).first()
    obs = session.exec(
        select(RecoveryObservation).where(RecoveryObservation.window_id == win.id)
        .order_by(RecoveryObservation.cycle_index)  # type: ignore[attr-defined]
    ).all() if win else []

    if not obs:  # monitoring has not produced a cycle yet: too few samples on every sensor
        per_metric = [classify_sensor([], metric=m) for m in LIVE_METRICS]
    else:
        stable = counted_streak(session, contract, win, list(obs))
        per_metric = judge_window(list(obs)[-stable:] if stable else [], window=list(obs))
    if per_metric:
        worst = min(per_metric, key=lambda r: _TRUST_ORDER.get(r.status, 1))
        status, reasons = worst.status, worst.reasons
    else:
        status = "NOT_ASSESSED"
        reasons = ["this machine reports none of vibration, temperature or cycle time; "
                   "its own signals are judged by the contract conditions"]
    return {
        "available": True,
        "incident_id": incident.id,
        "status": status,
        # only a TRUSTED sensor may satisfy a hard condition; with nothing assessed the gate does not apply
        "satisfies_hard_conditions": status in ("TRUSTED", "NOT_ASSESSED"),
        "reasons": reasons,
        "per_metric": [{"metric": r.metric, "status": r.status, "reasons": r.reasons, "checks": r.checks}
                       for r in per_metric],
        "basis": ("Advisory & read-only. A measurement we can't trust can't satisfy a hard recovery "
                  "condition — an UNTRUSTED or UNKNOWN sensor caps the recovery at INSUFFICIENT_EVIDENCE "
                  "(same family as the comparable-conditions ceiling). Synthetic PROTOTYPE_ASSUMPTION."),
    }
