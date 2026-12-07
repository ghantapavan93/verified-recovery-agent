"""The deterministic Recovery Contract evaluator.

Given a contract's normalised conditions + the observations in its active verification window +
human/quality evidence, it computes each condition's status and an overall verdict. **No LLM is
involved.** The model may explain a verdict; only this code produces one.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from sqlmodel import Session, select

from app.domain.base import utcnow
from app.domain.enums import CompareOp, ConditionKind, ConditionStatus
from app.domain.models import (
    RecoveryCondition,
    RecoveryContract,
    RecoveryObservation,
)
from app.services.closure_gate import telemetry_basis
from app.services.closure_invariant import ClosureVerdict, closure_invariant, load_ledger
from app.services.fault_codes import normalize_fault_code
from app.services.windows import get_active_window

CS = ConditionStatus


@dataclass
class EvaluationResult:
    verdict: str  # monitoring | violated | verified | insufficient_evidence
    summary: str
    observed_cycles: int = 0
    stable_streak: int = 0
    required_stable_cycles: int = 0
    technical_pass: bool = False
    awaiting_quality: bool = False
    violated_keys: list[str] = field(default_factory=list)
    blocked_keys: list[str] = field(default_factory=list)
    conditions: list[dict] = field(default_factory=list)
    # Why closure is refused even though the machine conditions may hold: failing or pre-repair evidence,
    # a withdrawn approval, synthetic cycles outside demo mode (services/closure_gate.py).
    closure_blocks: list[str] = field(default_factory=list)
    telemetry: dict = field(default_factory=dict)


def _cycle_seconds(contract: RecoveryContract) -> float:
    return float((contract.verification_window or {}).get("cycle_seconds", 12.2)) or 12.2


def _deadline_cycles(cond: RecoveryCondition, contract: RecoveryContract) -> Optional[int]:
    if cond.deadline_value is None:
        return None
    if cond.deadline_kind == "cycles":
        return int(cond.deadline_value)
    if cond.deadline_kind == "minutes":
        return int((cond.deadline_value * 60.0) / _cycle_seconds(contract))
    return None


# Condition keys that map to a first-class observation column. Any other key — a machine-class signal
# like ``melt_temperature`` / ``injection_pressure`` / ``oil_temperature`` — is read from ``obs.raw``.
# This is what makes the evaluator genuinely machine-agnostic: it honours whatever metric keys a
# profile's contract declares, not just the four conveyor columns.
_COLUMN_FOR_KEY: dict[str, str] = {
    "vibration_rms": "vibration",
    "cycle_time": "cycle_time",
    "scrap": "scrap_pct",
    "temperature": "temperature",
    "temperature_trend": "temperature",
}


def signal_value(obs: RecoveryObservation, key: str) -> Optional[float]:
    """Resolve a condition key to a numeric reading on an observation — a first-class column when one
    exists, otherwise the machine-class signal carried in ``obs.raw``. None when the cycle carries no
    reading for that signal."""
    col = _COLUMN_FOR_KEY.get(key)
    if col is not None:
        return getattr(obs, col, None)
    v = (obs.raw or {}).get(key)
    return float(v) if isinstance(v, (int, float)) else None


def is_stable_observation(obs: RecoveryObservation, conditions: list[RecoveryCondition]) -> bool:
    """A cycle is 'stable' iff it satisfies every continuous machine/production condition and has no
    fault recurrence. Used to count consecutive stable cycles.

    Generic over the contract's conditions (key + op resolved via ``signal_value``), not the four
    conveyor metrics — so a press or pump contract's signals gate the streak too. Trend/count
    (DECLINING/COUNT_GTE) and quality conditions are not point-in-time stability checks; skip them."""
    # ANY active fault makes a cycle non-stable — "30 stable cycles" must mean genuinely fault-free, not
    # merely free of the one originating fault. A new/secondary fault during the window (a real risk on
    # physical equipment) must reset the streak, even if the contract's NOT_RECUR names a different code.
    if normalize_fault_code(obs.fault_code):
        return False
    judgeable = judged = 0
    for c in conditions:
        if c.kind == ConditionKind.QUALITY or c.op in (
            CompareOp.COUNT_GTE, CompareOp.DECLINING, CompareOp.NOT_RECUR
        ):
            continue
        if c.op == CompareOp.WITHIN_PCT and not (c.baseline or 0):
            continue  # can't judge a percent-band without a baseline
        judgeable += 1
        val = signal_value(obs, c.key)
        if val is None:
            continue  # this signal isn't in this sample; coverage is enforced when the verdict is made
        if not math.isfinite(val) or not _passes(val, c):
            return False
        judged += 1
    # A sample that carries no usable reading at all is an evidence gap, not a stable cycle. Without this
    # a stream of empty samples would build the verification streak on its own. (A contract with no
    # continuous conditions is judged on fault recurrence alone.)
    return judgeable == 0 or judged > 0


def _evaluate_condition(
    session: Session,
    cond: RecoveryCondition,
    contract: RecoveryContract,
    observations: list[RecoveryObservation],
    window_stable: int,
    window_required: int,
    window_complete: bool,
    as_of: datetime,
    verdict: ClosureVerdict,
) -> tuple[ConditionStatus, Optional[float]]:
    obs = observations
    latest = obs[-1] if obs else None
    observed = len(obs)

    # Quality conditions are satisfied by validated evidence, not telemetry (judged by the invariant).
    if cond.kind == ConditionKind.QUALITY:
        return (CS.PASSED, 1.0) if verdict.quality_ok.get(cond.key) else (CS.BLOCKED, None)

    if cond.op == CompareOp.NOT_RECUR:
        # Both sides normalised (ADR 0006, rule c): "f27", " F27" and "F27" with a zero-width space are F27.
        target = normalize_fault_code(cond.fault_code)
        hits = [o for o in obs if target and normalize_fault_code(o.fault_code) == target]
        if hits:
            return CS.VIOLATED, float(len(hits))
        if window_complete:
            return CS.PASSED, 0.0
        return (CS.PASSING if obs else CS.PENDING), 0.0

    if cond.op == CompareOp.DECLINING:
        if len(obs) < 2 or latest is None:
            return CS.PENDING, (latest.temperature if latest else None)
        declining = obs[-1].temperature is not None and obs[0].temperature is not None and \
            obs[-1].temperature < obs[0].temperature
        deadline = _deadline_cycles(cond, contract)
        if deadline is not None and observed >= deadline and not declining:
            return CS.VIOLATED, latest.temperature
        if declining:
            # PASSED only when the invariant's per-cycle bound and trend hold over the counted cycles.
            done = window_complete and verdict.trend_ok.get(cond.key, False)
            return (CS.PASSED if done else CS.PASSING), latest.temperature
        return CS.PENDING, latest.temperature

    if cond.op == CompareOp.COUNT_GTE:  # stable_cycles
        cur = float(window_stable)
        if window_stable >= int(cond.threshold or window_required):
            return CS.PASSED, cur
        return (CS.PASSING if window_stable > 0 else CS.PENDING), cur

    # Scalar comparisons on the latest reading (machine-agnostic via signal_value: column or obs.raw).
    if latest is None:
        # No cycle observed yet: waiting for the first reading, not blocked by a missing one.
        return CS.PENDING, None
    value = signal_value(latest, cond.key)
    if value is None or not math.isfinite(value):
        return CS.BLOCKED, None
    passing = _passes(value, cond)

    deadline = _deadline_cycles(cond, contract)
    if deadline is not None and observed >= deadline:
        met_in_deadline = any(
            signal_value(o, cond.key) is not None and _passes(signal_value(o, cond.key), cond)
            for o in obs[:deadline]
        )
        if not met_in_deadline and not passing:
            return CS.VIOLATED, value
    if passing:
        if window_complete and _coverage_gap(obs, cond.key, window_stable):
            # The streak is long enough, but some cycles in it carried no reading for this signal. The
            # latest value alone does not prove the condition held for the whole window.
            return CS.BLOCKED, value
        return (CS.PASSED if window_complete else CS.PASSING), value
    return CS.PENDING, value


def _coverage_gap(obs: list[RecoveryObservation], key: str, streak: int) -> bool:
    """True when any cycle in the current stable streak has no finite reading for ``key``."""
    if streak <= 0:
        return False
    for o in obs[-streak:]:
        v = signal_value(o, key)
        if v is None or not math.isfinite(v):
            return True
    return False


def _passes(value: float, cond: RecoveryCondition) -> bool:
    """Does a reading satisfy a scalar condition? Covers every scalar op a profile can declare."""
    t = cond.threshold or 0
    if cond.op == CompareOp.LTE:
        return value <= t
    if cond.op == CompareOp.LT:
        return value < t
    if cond.op == CompareOp.GTE:
        return value >= t
    if cond.op == CompareOp.GT:
        return value > t
    if cond.op == CompareOp.EQ:
        return value == t
    if cond.op == CompareOp.WITHIN_PCT:
        base = cond.baseline or 0
        return bool(base) and abs(value - base) / base <= t
    return False


def evaluate(
    session: Session, contract: RecoveryContract, *, as_of: Optional[datetime] = None
) -> EvaluationResult:
    # ``as_of`` is the moment the verdict is computed — defaults to *now* so evidence freshness is
    # re-checked at the time of use (closure), not only at submission. Closure-bearing evidence that
    # has aged past its freshness budget no longer satisfies its condition (C2).
    as_of = as_of or utcnow()
    window = get_active_window(session, contract)
    observations = []
    if window is not None:
        observations = session.exec(
            select(RecoveryObservation)
            .where(RecoveryObservation.window_id == window.id)
            .order_by(RecoveryObservation.cycle_index)  # type: ignore[arg-type]
        ).all()
    # Closure is one invariant over the recorded ledger (ADR 0006). The counted streak, every hold and the
    # verified verdict come from it; this function only labels the conditions for display.
    verdict = closure_invariant(load_ledger(session, contract, as_of=as_of))
    stable, required, window_complete = verdict.counted, verdict.required, verdict.window_complete

    conditions = session.exec(
        select(RecoveryCondition).where(RecoveryCondition.contract_id == contract.id)
    ).all()

    violated: list[str] = []
    blocked: list[str] = []
    cond_views: list[dict] = []
    for cond in conditions:
        status, value = _evaluate_condition(
            session, cond, contract, observations, stable, required, window_complete, as_of, verdict
        )
        cond.status = status
        cond.current_value = value
        cond.evaluated_at = utcnow()
        session.add(cond)
        if status == CS.VIOLATED:
            violated.append(cond.key)
        if status == CS.BLOCKED and cond.kind != ConditionKind.QUALITY:
            blocked.append(cond.key)
        cond_views.append({
            "key": cond.key, "kind": cond.kind.value, "label": cond.label,
            "op": cond.op.value, "threshold": cond.threshold, "unit": cond.unit,
            "baseline": cond.baseline, "current_value": value, "status": status.value,
            "sensor_tag": cond.sensor_tag, "policy_ref": cond.policy_ref,
        })
    session.flush()

    closure_blocks = list(verdict.blocks)
    technical_pass = bool(observations) and window_complete and not verdict.blocks and not verdict.pending

    if violated:
        verdict_label = "violated"
        summary = f"Recovery contract violated: {', '.join(violated)}."
    elif verdict.ok:
        verdict_label = "verified"
        summary = "All conditions passed for the full window and quality release is approved."
    elif closure_blocks and window_complete:
        verdict_label = "monitoring"
        summary = "Closure blocked: " + "; ".join(closure_blocks) + "."
    elif technical_pass:
        verdict_label = "monitoring"
        summary = "All technical conditions met; awaiting quality release."
    else:
        verdict_label = "monitoring"
        summary = f"Monitoring: {stable}/{required} stable cycles."

    return EvaluationResult(
        verdict=verdict_label,
        summary=summary,
        observed_cycles=len(observations),
        stable_streak=stable,
        required_stable_cycles=required,
        technical_pass=technical_pass,
        awaiting_quality=technical_pass and not verdict.quality_released,
        violated_keys=violated,
        blocked_keys=blocked,
        conditions=cond_views,
        closure_blocks=closure_blocks,
        telemetry=telemetry_basis(list(observations), stable),
    )
