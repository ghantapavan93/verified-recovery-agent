"""Closure as one invariant over the recorded ledger (ADR 0006).

``load_ledger`` reads everything closure may rest on, once, into frozen dataclasses. ``closure_invariant`` is
a pure function of that snapshot: it reads nothing else and writes nothing. The evaluator's ``verified``
verdict is exactly ``closure_invariant(...).ok``, and ``state_machine.transition`` re-loads the ledger and
re-runs it before any move into VERIFIED_RECOVERY. Nothing else decides closure.

VERIFIED_RECOVERY may be written only if, for this incident's own window:

(a) every counted cycle is backed by a stored reading in this window's stream, received after the window
    opened, whose values are the cycle's values (outside demo mode; in demo mode a streak may instead be
    made entirely of labelled generated cycles);
(b) the counted readings have consecutive sequence numbers, and every reading the stream has received since
    the window opened has been read;
(c) no counted cycle carries any fault code, and the originating fault (normalised) appears nowhere in the
    window or in any reading the stream received since it opened;
(d) every condition holds on every counted cycle: each scalar condition has a finite, plausible, passing
    value; DECLINING is a per-cycle bound plus a falling trend over the streak;
(e) for each evidence requirement and approval, the newest attempt by the assigned role is recorded (a
    refusal of its own content and an idempotent replay are ignored), and what it recorded passes;
plus the rules carried over from the earlier closure gate: evidence observed after the repair (when the
server received the technician's confirmed completion sign-off, whose own stamp must postdate the start of
the work), only cycles recorded at or after that receipt, closure evidence fresh at ``as_of``, only cycles
after a rejected result or a withdrawn approval recorded during the window, every approval
standing approved, the quality release given by the quality engineer after the decisive first-piece result,
no active recovery-debt waiver, every sensor trusted over the counted streak, and no uploaded rows outside
demo mode. Rule (f), idempotency keys scoped per principal and tool, is enforced where keys are stored
(``gateway/idempotency.py``).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional

from sqlmodel import Session, select

from app.config import get_settings
from app.domain.base import utcnow
from app.domain.enums import CompareOp, ConditionKind, EvidenceKind, EvidenceStatus, RecoveryDebtStatus, Role
from app.domain.models import (
    ApprovalDecision,
    ApprovalRequirement,
    EvidenceItem,
    EvidenceRequirement,
    Incident,
    Intervention,
    ObservationReading,
    RecoveryCondition,
    RecoveryContract,
    RecoveryDebt,
    RecoveryObservation,
    RecoveryWindow,
    SubmissionAttempt,
)
from app.services.evidence import confirms_completion
from app.services.fault_codes import normalize_fault_code
from app.services.sensor_trust import PLAUSIBLE, judge_window

SYNTHETIC_SOURCE = "SyntheticMesPort"
GAP_SOURCE = "telemetry_gap"
UPLOAD_SOURCE_PREFIX = "upload:"

# Refusals of an attempt's own content: that person's input error, not a lost result (rule e).
CONTENT_REFUSALS = frozenset({"schema", "invalid_timestamp", "before_repair"})
_CLOSURE_PHASES = ("monitoring", "closure")
_STANDARD = ("vibration", "temperature", "cycle_time", "scrap_pct")
_COLUMN_FOR_KEY = {"vibration_rms": "vibration", "cycle_time": "cycle_time", "scrap": "scrap_pct",
                   "temperature": "temperature", "temperature_trend": "temperature"}
_SCALAR_OPS = frozenset({CompareOp.LTE, CompareOp.LT, CompareOp.GTE, CompareOp.GT, CompareOp.EQ,
                         CompareOp.WITHIN_PCT})


# ── the ledger ───────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class SampleFacts:
    id: str
    seq: int
    received_at: datetime
    vibration: Optional[float]
    temperature: Optional[float]
    cycle_time: Optional[float]
    scrap_pct: Optional[float]
    fault_code: Optional[str]


@dataclass(frozen=True)
class CycleFacts:
    """One verification cycle. Attribute names match RecoveryObservation (sensor_trust reads them)."""
    cycle_index: int
    at: datetime
    source: str
    vibration: Optional[float]
    temperature: Optional[float]
    cycle_time: Optional[float]
    scrap_pct: Optional[float]
    fault_code: Optional[str]
    raw: dict
    link_kind: Optional[str] = None      # "reading" | "hole" | None (no stored reading)
    sample_id: Optional[str] = None
    seq: Optional[int] = None

    @property
    def synthetic(self) -> bool:
        return self.source == SYNTHETIC_SOURCE

    @property
    def uploaded(self) -> bool:
        return (self.source or "").startswith(UPLOAD_SOURCE_PREFIX)

    @property
    def gap(self) -> bool:
        return self.source == GAP_SOURCE or self.link_kind == "hole"


@dataclass(frozen=True)
class ConditionFacts:
    id: str
    key: str
    kind: ConditionKind
    op: CompareOp
    threshold: Optional[float]
    baseline: Optional[float]
    fault_code: Optional[str]


@dataclass(frozen=True)
class ItemFacts:
    id: str
    submitted_role: Role
    status: EvidenceStatus
    valid: bool
    evidence_timestamp: Optional[datetime]
    received_at: datetime
    conflict_reason: str
    value_text: str = ""

    @property
    def observed_at(self) -> datetime:
        if self.evidence_timestamp is None:
            return self.received_at
        return min(self.evidence_timestamp, self.received_at)


@dataclass(frozen=True)
class AttemptFacts:
    order: int
    at: datetime
    actor: str
    role: str
    plant_id: str
    outcome: str     # recorded | refused | replay
    stage: str
    code: str


@dataclass(frozen=True)
class EvidenceFacts:
    id: str
    key: str
    assigned_role: Role
    required_before: str
    freshness_max_s: Optional[int]
    condition_id: Optional[str]
    blocks_conditions: tuple[str, ...]
    items: tuple[ItemFacts, ...]
    attempts: tuple[AttemptFacts, ...]
    completion: bool = False     # the technician's completion sign-off: the repair anchor


@dataclass(frozen=True)
class DecisionFacts:
    decided_role: Role
    decision: str
    decided_at: datetime


@dataclass(frozen=True)
class ApprovalFacts:
    id: str
    key: str
    required_role: Role
    required_before: str
    decisions: tuple[DecisionFacts, ...]   # oldest first
    attempts: tuple[AttemptFacts, ...]


@dataclass(frozen=True)
class DebtFacts:
    id: str
    expires_at: datetime
    waived: tuple[str, ...]


@dataclass(frozen=True)
class Ledger:
    as_of: datetime
    demo_mode: bool
    incident_id: str
    plant_id: str
    originating_faults: frozenset[str]
    contract_created_at: datetime
    intervention_proposed_at: Optional[datetime]
    required: int
    window_opened_at: Optional[datetime]
    cycles: tuple[CycleFacts, ...]
    stream_samples: tuple[SampleFacts, ...]   # every reading in the window's stream received since it opened
    conditions: tuple[ConditionFacts, ...]
    evidence: tuple[EvidenceFacts, ...]
    approvals: tuple[ApprovalFacts, ...]
    debts: tuple[DebtFacts, ...]


@dataclass(frozen=True)
class ClosureVerdict:
    ok: bool
    counted: int
    required: int
    window_complete: bool
    blocks: tuple[str, ...]          # holds: closure must wait even if every condition passes
    pending: tuple[str, ...]         # not there yet: the window, the trend, a quality condition
    quality_released: bool
    quality_reason: str
    counted_cycles: tuple[CycleFacts, ...] = field(default=())
    trend_ok: dict = field(default_factory=dict)
    quality_ok: dict = field(default_factory=dict)


# ── loading (the only part that touches the database) ─────────────────────────
def load_ledger(session: Session, contract: RecoveryContract, *, as_of: Optional[datetime] = None) -> Ledger:
    from app.services.telemetry import stream_samples, window_stream
    from app.services.windows import get_active_window

    as_of = as_of or utcnow()
    incident = session.get(Incident, contract.incident_id)
    window = get_active_window(session, contract)
    conditions = session.exec(select(RecoveryCondition).where(RecoveryCondition.contract_id == contract.id)).all()
    faults = {normalize_fault_code(c.fault_code) for c in conditions
              if c.op == CompareOp.NOT_RECUR and c.fault_code}
    if incident is not None and incident.fault_code:
        faults.add(normalize_fault_code(incident.fault_code))

    cycles: list[CycleFacts] = []
    samples: list[SampleFacts] = []
    if window is not None:
        links = {lk.obs_id: lk for lk in session.exec(
            select(ObservationReading).where(ObservationReading.window_id == window.id)).all()}
        for o in session.exec(select(RecoveryObservation).where(RecoveryObservation.window_id == window.id)
                              .order_by(RecoveryObservation.cycle_index)).all():  # type: ignore[arg-type]
            lk = links.get(o.id)
            cycles.append(CycleFacts(
                cycle_index=o.cycle_index, at=o.at, source=o.source or "", vibration=o.vibration,
                temperature=o.temperature, cycle_time=o.cycle_time, scrap_pct=o.scrap_pct,
                fault_code=o.fault_code, raw=dict(o.raw or {}),
                link_kind=lk.kind if lk else None, sample_id=lk.sample_id if lk else None,
                seq=lk.seq if lk else None))
        if incident is not None:
            for s in stream_samples(session, incident.machine_id, window_stream(incident)):
                if window.opened_at is None or (s.received_at is not None and s.received_at >= window.opened_at):
                    samples.append(SampleFacts(s.id, s.seq, s.received_at or as_of, s.vibration, s.temperature,
                                               s.cycle_time, s.scrap_pct, s.fault_code))

    def attempts(requirement_id: str) -> tuple[AttemptFacts, ...]:
        rows = session.exec(select(SubmissionAttempt).where(SubmissionAttempt.requirement_id == requirement_id)
                            .order_by(SubmissionAttempt.at, SubmissionAttempt.id)).all()  # type: ignore[arg-type]
        return tuple(AttemptFacts(r.id or 0, r.at, r.actor, r.role, r.plant_id, r.outcome, r.stage, r.code)
                     for r in rows)

    evidence = []
    for r in session.exec(select(EvidenceRequirement).where(EvidenceRequirement.contract_id == contract.id)).all():
        items = session.exec(select(EvidenceItem).where(EvidenceItem.requirement_id == r.id)).all()
        evidence.append(EvidenceFacts(
            r.id, r.key, r.assigned_role, r.required_before, r.freshness_max_s, r.condition_id,
            tuple(r.blocks_conditions or ()),
            tuple(ItemFacts(i.id, i.submitted_role, i.status, bool(i.valid), i.evidence_timestamp, i.received_at,
                            i.conflict_reason or "", i.value_text or "") for i in items),
            attempts(r.id), completion=r.kind == EvidenceKind.COMPLETION))
    approvals = []
    for a in session.exec(select(ApprovalRequirement).where(ApprovalRequirement.contract_id == contract.id)).all():
        decisions = session.exec(select(ApprovalDecision).where(ApprovalDecision.requirement_id == a.id)
                                 .order_by(ApprovalDecision.decided_at)).all()  # type: ignore[arg-type]
        approvals.append(ApprovalFacts(
            a.id, a.key, a.required_role, a.required_before,
            tuple(DecisionFacts(d.decided_role, d.decision, d.decided_at) for d in decisions), attempts(a.id)))
    debts = session.exec(select(RecoveryDebt).where(RecoveryDebt.incident_id == contract.incident_id)
                         .where(RecoveryDebt.status == RecoveryDebtStatus.ACTIVE)).all()
    itv = session.get(Intervention, contract.intervention_id) if contract.intervention_id else None
    return Ledger(
        as_of=as_of, demo_mode=get_settings().demo_mode, incident_id=contract.incident_id,
        plant_id=incident.plant_id if incident is not None else "",
        originating_faults=frozenset(f for f in faults if f),
        contract_created_at=contract.created_at,
        intervention_proposed_at=itv.proposed_at if itv is not None else None,
        required=window.required_stable_cycles if window is not None else int(
            (contract.verification_window or {}).get("required_stable_cycles", 30)),
        window_opened_at=window.opened_at if window is not None else None,
        cycles=tuple(cycles), stream_samples=tuple(samples),
        conditions=tuple(ConditionFacts(c.id, c.key, c.kind, c.op, c.threshold, c.baseline, c.fault_code)
                         for c in conditions),
        evidence=tuple(evidence), approvals=tuple(approvals),
        debts=tuple(DebtFacts(d.id, d.expires_at, tuple(d.waived_condition_keys or ())) for d in debts),
    )


def check_closure(session: Session, contract: RecoveryContract, *, as_of: Optional[datetime] = None) -> ClosureVerdict:
    return closure_invariant(load_ledger(session, contract, as_of=as_of))


# ── the invariant (pure) ──────────────────────────────────────────────────────
def value_of(cycle: CycleFacts, key: str) -> Optional[float]:
    col = _COLUMN_FOR_KEY.get(key)
    if col is not None:
        return getattr(cycle, col)
    v = (cycle.raw or {}).get(key)
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def tolerance(x: float) -> float:
    """How far a DECLINING reading may sit above an earlier one: sensor noise, not a rise."""
    return max(0.5, 0.01 * abs(x))


def passes(value: float, c: ConditionFacts) -> bool:
    t = c.threshold or 0.0
    if c.op == CompareOp.LTE:
        return value <= t
    if c.op == CompareOp.LT:
        return value < t
    if c.op == CompareOp.GTE:
        return value >= t
    if c.op == CompareOp.GT:
        return value > t
    if c.op == CompareOp.EQ:
        return value == t
    if c.op == CompareOp.WITHIN_PCT:
        base = c.baseline or 0.0
        return bool(base) and abs(value - base) / base <= t
    return False


def plausible(column: str, value: float) -> bool:
    lo, hi = PLAUSIBLE.get(column, (-math.inf, math.inf))
    return math.isfinite(value) and lo <= value <= hi


def _same_reading(cycle: CycleFacts, sample: SampleFacts) -> bool:
    return (all(getattr(cycle, k) == getattr(sample, k) for k in _STANDARD)
            and normalize_fault_code(cycle.fault_code) == normalize_fault_code(sample.fault_code))


def _cycle_problem(cycle: CycleFacts, ledger: Ledger, samples: dict[str, SampleFacts],
                   scalar: list[ConditionFacts]) -> Optional[str]:
    """Why ``cycle`` cannot count, or None (rules a, c, d per cycle)."""
    if cycle.gap:
        return "a gap"
    if cycle.synthetic:
        if not ledger.demo_mode:
            return "generated"
    else:
        if cycle.uploaded and not ledger.demo_mode:
            return "uploaded"
        if cycle.link_kind != "reading" or cycle.sample_id not in samples:
            return "not backed by a reading received in this window's stream"
        if not _same_reading(cycle, samples[cycle.sample_id]):
            return "differs from the reading it was built from"
    if normalize_fault_code(cycle.fault_code):
        return "faulted"
    for col in _STANDARD:
        v = getattr(cycle, col)
        if v is not None and not plausible(col, v):
            return f"{col} {v} is physically implausible"
    for c in scalar:
        v = value_of(cycle, c.key)
        if v is None or not math.isfinite(v) or not passes(v, c):
            return f"{c.key} not met"
    return None


def counted_cycles(ledger: Ledger) -> list[CycleFacts]:
    """The newest cycles that count toward closure: the longest run, ending at the newest cycle, in which
    every cycle passes every per-cycle check, consecutive readings have consecutive sequence numbers, the
    kind of evidence does not change (generated or recorded), DECLINING never rises, every cycle comes after
    the last rejected result or withdrawn approval recorded during the window, and every cycle was recorded
    at or after the repair anchor (no confirmed sign-off, no cycles)."""
    samples = {s.id: s for s in ledger.stream_samples}
    # A WITHIN_PCT condition with no baseline stays in: ``passes`` fails it on every cycle (fail closed).
    scalar = [c for c in ledger.conditions if c.kind != ConditionKind.QUALITY and c.op in _SCALAR_OPS]
    declining = [c for c in ledger.conditions if c.op == CompareOp.DECLINING]
    ceiling: dict[str, Optional[float]] = {}
    for c in declining:
        first = next((value_of(cy, c.key) for cy in ledger.cycles if value_of(cy, c.key) is not None), None)
        ceiling[c.key] = first
    conflict = conflict_since(ledger)
    anchor = repair_anchor(ledger)

    run: list[CycleFacts] = []      # newest first while building
    later_max: dict[str, float] = {c.key: -math.inf for c in declining}
    for cy in reversed(ledger.cycles):
        if conflict is not None and cy.at <= conflict:
            break
        if anchor is None or cy.at < anchor:
            break
        if _cycle_problem(cy, ledger, samples, scalar) is not None:
            break
        if run and run[-1].synthetic != cy.synthetic:
            break
        if run and not cy.synthetic and run[-1].seq != (cy.seq or 0) + 1:
            break
        ok = True
        for c in declining:
            t = value_of(cy, c.key)
            top = ceiling[c.key]
            if t is None or top is None or t > top + tolerance(top) or later_max[c.key] > t + tolerance(t):
                ok = False
                break
        if not ok:
            break
        for c in declining:
            later_max[c.key] = max(later_max[c.key], value_of(cy, c.key))  # type: ignore[arg-type]
        run.append(cy)
    return list(reversed(run))


def conflict_since(ledger: Ledger) -> Optional[datetime]:
    """When the system last learned, during the window, of a rejected result or of a withdrawn approval of
    the work or the contract (any approval except the quality release): only cycles after it count. Cycles
    run while the contract stood rejected are not verification under that contract."""
    opened = ledger.window_opened_at
    if opened is None:
        return None
    inside = [it.received_at for ev in ledger.evidence for it in ev.items
              if it.status == EvidenceStatus.REJECTED and (it.received_at >= opened or it.observed_at >= opened)]
    inside += [d.decided_at for ap in ledger.approvals if ap.key != "quality_release"
               for d in ap.decisions if d.decision != "approve" and d.decided_at >= opened]
    return max(inside) if inside else None


def decisive(items: tuple[ItemFacts, ...]) -> Optional[ItemFacts]:
    """The newest observation decides; a fail received after it decides instead (evidence.decisive_item)."""
    if not items:
        return None
    ordered = sorted(items, key=lambda it: (it.observed_at, it.received_at), reverse=True)
    newest = ordered[0]
    later_fails = [it for it in ordered if it.status == EvidenceStatus.REJECTED and it.received_at > newest.received_at]
    return max(later_fails, key=lambda it: it.received_at) if later_fails else newest


def work_floor(ledger: Ledger) -> Optional[datetime]:
    """When the work was approved: the latest contingency approval for a contingency contract (None unless it
    approves), else when the intervention was proposed, else the contract's creation."""
    contingency = next((a for a in ledger.approvals if a.required_before == "contingency"), None)
    if contingency is not None:
        latest = contingency.decisions[-1] if contingency.decisions else None
        return latest.decided_at if latest is not None and latest.decision == "approve" else None
    return ledger.intervention_proposed_at or ledger.contract_created_at


def confirmed(ev: EvidenceFacts, it: Optional[ItemFacts]) -> bool:
    """The deciding item passes: validated, from the assigned role, and for a completion sign-off an explicit
    confirmation that the work is completed."""
    return (it is not None and it.valid and it.status == EvidenceStatus.VALIDATED
            and it.submitted_role == ev.assigned_role
            and (not ev.completion or confirms_completion(it.value_text)))


def repair_anchor(ledger: Ledger) -> Optional[datetime]:
    """When the repair counts as completed: the moment the deciding completion sign-off was received, if it
    confirms the work is done (None otherwise). The receipt, not the sign-off's own stamp, which the caller
    chooses. A contract without a completion requirement falls back to ``work_floor``. Evidence must be
    observed at or after it, and only cycles recorded at or after it count: a new sign-off restarts the
    count."""
    completion = next((ev for ev in ledger.evidence if ev.completion), None)
    if completion is None:
        return work_floor(ledger)
    it = decisive(completion.items)
    return it.received_at if confirmed(completion, it) else None  # type: ignore[union-attr]


def unrecorded_attempt(attempts: tuple[AttemptFacts, ...], role: Role, plant_id: str) -> Optional[AttemptFacts]:
    """Rule (e): the newest attempt by the assigned role, from this plant, that was neither a replay nor
    refused for its own content, when it was not recorded. Other roles' attempts never count."""
    counted = [a for a in attempts if a.role == role.value and (not plant_id or a.plant_id == plant_id)
               and a.outcome != "replay" and not (a.outcome == "refused" and a.code in CONTENT_REFUSALS)]
    if counted and counted[-1].outcome != "recorded":
        return counted[-1]
    return None


def _fresh_at(item: ItemFacts, freshness_max_s: Optional[int], as_of: datetime) -> bool:
    if freshness_max_s is None:
        return True
    return max((as_of - item.observed_at).total_seconds(), 0.0) <= freshness_max_s


def _hold_text(what: str, a: AttemptFacts) -> str:
    return (f"{what}: the newest attempt by the {a.role.replace('_', ' ')} ({a.actor}, "
            f"{a.at.isoformat(timespec='seconds')}) was not recorded ({a.code or a.stage}); closure waits until "
            "they submit again and it is recorded")


def closure_invariant(ledger: Ledger) -> ClosureVerdict:
    blocks: list[str] = []
    pending: list[str] = []

    # telemetry (rules a-d)
    counted = counted_cycles(ledger)
    n = len(counted)
    complete = n >= ledger.required
    if not complete:
        pending.append(f"{n}/{ledger.required} stable cycles")
        anchor_at = repair_anchor(ledger)
        if anchor_at is not None and any(cy.at < anchor_at for cy in ledger.cycles):
            pending.append("only cycles recorded after the newest completion sign-off count")
    read = {cy.sample_id for cy in ledger.cycles if cy.link_kind == "reading"}
    unread = [s for s in ledger.stream_samples if s.id not in read]
    if unread:
        blocks.append(f"{len(unread)} reading(s) received since the window opened have not been read yet "
                      f"(from sequence {min(s.seq for s in unread)}); closure waits until the window has read them")
    faults = ledger.originating_faults
    seen = sorted({normalize_fault_code(x.fault_code) for x in (*ledger.cycles, *ledger.stream_samples)}
                  & faults)
    if seen:
        blocks.append(f"the originating fault {', '.join(seen)} was received after the window opened")
    if not ledger.demo_mode and ledger.cycles and ledger.cycles[-1].uploaded:
        blocks.append("uploaded readings are a historical replay; outside demo mode only telemetry posted by "
                      "the integration role can close recovery")

    trend_ok: dict[str, bool] = {}
    for c in ledger.conditions:
        if c.op == CompareOp.DECLINING:
            temps = [value_of(cy, c.key) for cy in counted]
            base = c.baseline
            falling = len(temps) >= 2 and temps[-1] < temps[0]  # type: ignore[operator]
            settled = bool(temps) and base is not None and all(abs(t - base) <= tolerance(base) for t in temps)  # type: ignore[operator]
            trend_ok[c.key] = falling or settled
            if complete and not trend_ok[c.key]:
                pending.append(f"{c.key}: not declining over the counted cycles")
        elif c.op == CompareOp.COUNT_GTE and n < int(c.threshold or ledger.required):
            pending.append(f"{c.key}: {n}/{int(c.threshold or ledger.required)} stable cycles")

    for c in ledger.conditions:
        if c.op == CompareOp.WITHIN_PCT and not c.baseline:
            blocks.append(f"{c.key}: no baseline to compare against; the condition cannot be met")

    # evidence (rule e, and the carried-over evidence rules)
    anchor = repair_anchor(ledger)
    floor = work_floor(ledger)
    quality_ok: dict[str, bool] = {}
    for ev in ledger.evidence:
        lost = unrecorded_attempt(ev.attempts, ev.assigned_role, ledger.plant_id)
        if lost is not None:
            blocks.append(_hold_text(ev.key, lost))
        it = decisive(ev.items)
        satisfied = confirmed(ev, it)
        if ev.required_before == "quality_release":
            fresh = satisfied and _fresh_at(it, ev.freshness_max_s, ledger.as_of)  # type: ignore[arg-type]
            if satisfied and (anchor is None or it.observed_at < anchor):  # type: ignore[union-attr]
                fresh = False
                blocks.append(f"{ev.key}: observed before the repair it is meant to verify")
            for cond in ledger.conditions:
                if cond.kind == ConditionKind.QUALITY and (cond.id == ev.condition_id or cond.key in ev.blocks_conditions):
                    quality_ok[cond.key] = bool(fresh)
            continue
        if ev.required_before not in _CLOSURE_PHASES:
            continue
        if it is None:
            blocks.append(f"{ev.key}: no evidence")
            continue
        if not satisfied:
            detail = it.conflict_reason or it.status.value.lower()
            blocks.append(f"{ev.key}: latest result {it.status.value} ({detail})")
            continue
        if ev.completion:
            if floor is None:
                blocks.append(f"{ev.key}: the corrective work it confirms is not approved")
            elif it.observed_at < floor:
                blocks.append(f"{ev.key}: confirms work before that work was approved")
        elif anchor is None:
            blocks.append(f"{ev.key}: the repair it verifies has no confirmed completion sign-off")
        elif it.observed_at < anchor:
            blocks.append(f"{ev.key}: observed before the repair it is meant to verify")
        if ev.required_before == "closure" and not _fresh_at(it, ev.freshness_max_s, ledger.as_of):
            blocks.append(f"{ev.key}: stale at closure")
    for cond in ledger.conditions:
        if cond.kind == ConditionKind.QUALITY:
            if not quality_ok.get(cond.key, False):
                pending.append(f"{cond.key}: no passing, fresh result from the assigned role")

    # approvals (rule e, and every approval standing approved)
    released, q_reason = False, "no quality_release approval requirement on contract"
    for ap in ledger.approvals:
        lost = unrecorded_attempt(ap.attempts, ap.required_role, ledger.plant_id)
        if lost is not None:
            blocks.append(_hold_text(f"approval {ap.key}", lost))
        latest = ap.decisions[-1] if ap.decisions else None
        if ap.key == "quality_release":
            released, q_reason = _quality_release(ledger, ap, latest)
            continue
        if latest is None:
            blocks.append(f"approval {ap.key}: not given")
        elif latest.decision != "approve" or latest.decided_role != ap.required_role:
            blocks.append(f"approval {ap.key}: latest decision is a rejection")

    # holds carried over from ADR 0005
    for d in ledger.debts:
        waived = ", ".join(d.waived)
        if ledger.as_of > d.expires_at:
            blocks.append(f"recovery-debt waiver {d.id} expired at {d.expires_at.isoformat()} before its waived "
                          f"condition was settled (waived: {waived}); it is breached and the incident must escalate")
        else:
            blocks.append(f"recovery-debt waiver {d.id} is active (waived: {waived}); settle it before closure")
    if complete:
        for trust in judge_window(counted, window=list(ledger.cycles)):
            if trust.status in ("UNTRUSTED", "UNKNOWN"):
                blocks.append(f"{trust.metric} sensor is {trust.status.lower()} ({'; '.join(trust.reasons)}); "
                              "an untrusted measurement cannot close recovery")

    ok = complete and not blocks and not pending and released
    return ClosureVerdict(ok=ok, counted=n, required=ledger.required, window_complete=complete,
                          blocks=tuple(blocks), pending=tuple(pending), quality_released=released,
                          quality_reason=q_reason, counted_cycles=tuple(counted), trend_ok=trend_ok,
                          quality_ok=quality_ok)


def _quality_release(ledger: Ledger, ap: ApprovalFacts, latest: Optional[DecisionFacts]) -> tuple[bool, str]:
    if latest is None or latest.decision != "approve":
        return False, "quality release not yet approved by quality engineer"
    if latest.decided_role != Role.QUALITY_ENGINEER or ap.required_role != Role.QUALITY_ENGINEER:
        return False, "quality release approval must be made by a quality engineer"
    for ev in ledger.evidence:
        if ev.required_before != "quality_release":
            continue
        it = decisive(ev.items)
        if it is None:
            return False, f"no {ev.key} result for the quality release to rest on"
        if latest.decided_at < it.received_at:
            return False, f"quality release predates the latest {ev.key} result; release it again"
    if not any(c.kind == ConditionKind.QUALITY for c in ledger.conditions):
        return False, "contract has no quality condition to release against"
    return True, "quality release satisfied"


def require_closure_allowed(session: Session, incident: Incident) -> None:
    """Raise unless the invariant allows ``incident`` to close now. Called by the state machine before any
    transition into VERIFIED_RECOVERY."""
    contract = session.get(RecoveryContract, incident.current_contract_id) if incident.current_contract_id else None
    if contract is None:
        raise ClosureRefused("no recovery contract to close")
    verdict = check_closure(session, contract)
    if not verdict.ok:
        reasons = list(verdict.blocks) + list(verdict.pending)
        if not verdict.quality_released:
            reasons.append(verdict.quality_reason)
        raise ClosureRefused("closure invariant refused: " + "; ".join(reasons))


class ClosureRefused(RuntimeError):
    pass


_ = (RecoveryWindow, timedelta)  # re-exported names used in type hints elsewhere
