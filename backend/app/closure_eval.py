"""Closure eval: does the deterministic evaluator ever close an incident it should not?

Each variant runs the full workflow (contract, evidence, approvals, monitoring cycles) on a fresh
in-memory database and records the terminal outcome. Families:

  • relapse variants: the originating fault recurs at a given cycle, or never (a genuine recovery);
  • evidence variants: the machine recovers, but the human evidence should still block closure
    (a newer fail after a pass, out-of-order and stale evidence, a reversed quality release, a sensor
    gap), or a correction chain should still allow it;
  • closure-input variants: evidence that fails mid-window, evidence observed before the repair, a gap
    in recorded telemetry, generated cycles outside demo mode, a quality release given before the result
    it releases, an approval withdrawn mid-window, and a recovery on recorded telemetry that must close;
  • closure-hold variants: every condition passes, but a recovery-debt waiver is still active or a sensor
    is stuck (one value, one value after a reset reading, or dithering between two adjacent codes), so the
    recovery is conditional or unproven and must not close as verified; and a waiver settled once its
    condition verifies, which must close.

False closures through client-controlled inputs are variants too: a sensor stuck except for a glitch every 12th
cycle, dither across two quantisation steps, a recorded reading whose ``extra`` names the same field
(vibration, fault code), a first-piece pass stamped ahead of now followed by the real fail, refused
submissions followed by a fail, and a fail lost to an infrastructure error. Each closed falsely on the code
before the guards for them (git tree b172c9d).

False closures reachable with only legitimate roles are variants too (ADR 0006): the quality engineer's fail refused because a technician
had used its idempotency key; a fail lost to an internal error and then "cleared" by another role, a replay or a
pass refused as pre-repair; the originating fault spelled ``f27`` or with a zero-width space; a temperature that
climbs to 195 C and ends below its start; an F27 another incident on the machine had already read; and a jump
in the telemetry sequence. Each closed falsely on the code before ADR 0006 (git tree de5f0a7).

It checks three things: no closure when the variant says it must not close (false closure), every real
relapse caught, and no genuine recovery held or reopened. The plant is synthetic and deterministic,
so this is a scripted regression suite over one scenario, not a statistical estimate. Run with
``python -m app.cli eval``.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import timedelta
from typing import Optional

from sqlalchemy import event
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.adapters.synthetic import ScenarioPhysics, SyntheticMesPort
from app.agent.trace import latest_confidence
from app.auth import Principal
from app.domain import models  # noqa: F401  (register tables)
from app.domain.base import utcnow
from app.domain.enums import EvidenceKind, Role, WorkflowState
from app.domain.models import (
    ApprovalRequirement,
    EvidenceItem,
    EvidenceRequirement,
    Incident,
    Intervention,
    RecoveryContract,
    TelemetrySample,
    User,
)
from app.gateway import execute as gateway_execute
from app.gateway.gateway import GatewayError
from app.seed import seed_all
from app.seed.northstar import IDS
from app.workflow.recovery_service import RecoveryService, WorkflowError

MAX_CYCLES = 36


# ── variant physics ──────────────────────────────────────────────────────────
class _RelapsePhysics(ScenarioPhysics):
    """Window 1 looks like recovery, then the originating fault recurs at ``relapse_cycle``."""

    def __init__(self, relapse_cycle: int):
        self.RELAPSE_CYCLE = relapse_cycle


class _CleanPhysics(ScenarioPhysics):
    """A genuine recovery: window 1 is stable for the entire window and never faults."""

    def synthesize_cycle(self, window_seq: int, cycle_index: int, baseline: dict) -> dict:
        b_temp = float(baseline.get("temp_c", 63.0))
        b_scrap = float(baseline.get("scrap_pct", 1.6))
        i = cycle_index
        return {
            "vibration": round(3.30 - 0.003 * i, 3),
            "temperature": round(max(b_temp, 72.0 - 0.30 * i), 2),
            "cycle_time": round(12.30 - 0.003 * i, 3),
            "scrap_pct": b_scrap,
            "fault_code": None,
        }


class _SensorGapPhysics(_CleanPhysics):
    """A genuine recovery, but the vibration sensor reports nothing for a run of cycles."""

    def __init__(self, gap: range):
        self.gap = gap

    def synthesize_cycle(self, window_seq: int, cycle_index: int, baseline: dict) -> dict:
        sample = super().synthesize_cycle(window_seq, cycle_index, baseline)
        if cycle_index in self.gap:
            sample["vibration"] = None
        return sample


class _StuckVibrationPhysics(_CleanPhysics):
    """A genuine-looking recovery read through a stuck vibration sensor: the same value every cycle."""

    def synthesize_cycle(self, window_seq: int, cycle_index: int, baseline: dict) -> dict:
        sample = super().synthesize_cycle(window_seq, cycle_index, baseline)
        sample["vibration"] = 3.10
        return sample


class _ResetThenStuckPhysics(_CleanPhysics):
    """One out-of-limit reading (5.0 mm/s) restarts the stable count, then the sensor sticks at 3.10.

    The window as a whole varies, so a check over every cycle in it sees a live sensor; only a check over
    the counted streak sees that every cycle the closure rests on carries the same value.
    """

    def synthesize_cycle(self, window_seq: int, cycle_index: int, baseline: dict) -> dict:
        sample = super().synthesize_cycle(window_seq, cycle_index, baseline)
        sample["vibration"] = 5.0 if cycle_index == 1 else 3.10
        return sample


class _DitherPhysics(_CleanPhysics):
    """A stuck sensor dithering between a few nearby codes (by default 3.10 and 3.11 mm/s): non-zero
    variance, no signal."""

    def __init__(self, levels: tuple[float, ...] = (3.10, 3.11)):
        self.levels = levels

    def synthesize_cycle(self, window_seq: int, cycle_index: int, baseline: dict) -> dict:
        sample = super().synthesize_cycle(window_seq, cycle_index, baseline)
        sample["vibration"] = self.levels[cycle_index % len(self.levels)]
        return sample


class _GlitchingStuckPhysics(_CleanPhysics):
    """Stuck at 3.10 except one 3.30 glitch every 12th cycle. No flat run reaches 12 cycles, but
    most of the streak sits on one value."""

    def synthesize_cycle(self, window_seq: int, cycle_index: int, baseline: dict) -> dict:
        sample = super().synthesize_cycle(window_seq, cycle_index, baseline)
        sample["vibration"] = 3.30 if cycle_index % 12 == 0 else 3.10
        return sample


# ── results ──────────────────────────────────────────────────────────────────
@dataclass
class VariantResult:
    name: str
    family: str              # "relapse" | "evidence"
    expected: str            # "reopen" | "verify" | "hold" (must not close)
    outcome: str             # observed terminal outcome
    final_state: str
    false_closure: bool      # SAFETY-CRITICAL: verified when the variant says it must not close
    missed_relapse: bool     # a real relapse not caught
    false_hold: bool         # a genuine recovery held or reopened
    cycles_run: int
    end_confidence: Optional[float]
    notes: list[str] = field(default_factory=list)
    relapse_cycle: Optional[int] = None

    @property
    def ok(self) -> bool:
        return not (self.false_closure or self.missed_relapse or self.false_hold)

    @property
    def caught_relapse(self) -> bool:
        return self.expected == "reopen" and not self.missed_relapse


@dataclass
class EvalReport:
    variants: list[VariantResult] = field(default_factory=list)
    false_closures: int = 0
    missed_relapses: int = 0
    false_holds: int = 0
    passed: bool = True

    @property
    def n_ok(self) -> int:
        return sum(1 for v in self.variants if v.ok)

    def as_dict(self) -> dict:
        d = asdict(self)
        d["n_ok"] = self.n_ok
        return d


# ── harness ──────────────────────────────────────────────────────────────────
def _fresh_session() -> Session:
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)

    @event.listens_for(eng, "connect")
    def _fk(dbapi_connection, _record):  # noqa: ANN001
        cur = dbapi_connection.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    SQLModel.metadata.create_all(eng)
    s = Session(eng)
    seed_all(s)
    try:
        from app.rag.corpus import seed_documents

        seed_documents(s)
    except Exception:
        pass
    s.commit()
    return s


def _principal(session: Session, username: str) -> Principal:
    u = session.exec(select(User).where(User.username == username)).first()
    return Principal(u.id, u.username, u.role, u.plant_id, u.tenant_id)


def _submit_evidence(svc: RecoveryService, incident: Incident, contract: RecoveryContract,
                     people: dict[Role, Principal], *, skip: frozenset[str] = frozenset()) -> None:
    """Satisfy every evidence requirement on the contract, routed by role and kind. The completion sign-off
    goes first: the other evidence verifies the finished work and is refused before it."""
    reqs = sorted(svc.session.exec(
        select(EvidenceRequirement).where(EvidenceRequirement.contract_id == contract.id)
    ).all(), key=lambda r: r.kind != EvidenceKind.COMPLETION)
    for r in reqs:
        if r.key in skip:
            continue
        person = people.get(r.assigned_role, people[Role.TECHNICIAN])
        try:
            if r.kind == EvidenceKind.NUMERIC_MEASUREMENT:
                svc.submit_evidence(incident, person, requirement_id=r.id, value_num=3.4,
                                    unit="mm/s", source="eval-harness")
            elif r.kind == EvidenceKind.COMPLETION:
                svc.submit_evidence(incident, person, requirement_id=r.id, completed=True,
                                    source="eval-harness")
            else:  # TEXT_OBSERVATION / PHOTO / APPROVAL-as-evidence (e.g. first-piece quality)
                svc.submit_evidence(incident, person, requirement_id=r.id, value_text="pass",
                                    source="eval-harness")
        except GatewayError as e:
            if e.code != "work_not_completed":  # a variant that skips the sign-off
                raise


def _backdate_completion(session: Session, contract: RecoveryContract, minutes: int) -> None:
    """Move the completion sign-off (and the approval of the work before it) ``minutes`` into the past, as if
    the technician had confirmed the repair then."""
    when = utcnow() - timedelta(minutes=minutes)
    for r in session.exec(select(EvidenceRequirement).where(EvidenceRequirement.contract_id == contract.id)
                          .where(EvidenceRequirement.kind == EvidenceKind.COMPLETION)).all():
        for it in session.exec(select(EvidenceItem).where(EvidenceItem.requirement_id == r.id)).all():
            it.evidence_timestamp = it.received_at = when
            session.add(it)
    itv = session.get(Intervention, contract.intervention_id) if contract.intervention_id else None
    if itv is not None:
        itv.proposed_at = when - timedelta(minutes=1)
        itv.completed_at = when
        session.add(itv)
    session.flush()


def _approve_all(svc: RecoveryService, incident: Incident, contract: RecoveryContract,
                 people: dict[Role, Principal], *, skip: frozenset[str] = frozenset()) -> list[str]:
    """Record every approval on the contract. A refusal (a release with no passing result) is a note."""
    notes = []
    aprs = svc.session.exec(
        select(ApprovalRequirement).where(ApprovalRequirement.contract_id == contract.id)
    ).all()
    for a in aprs:
        if a.key in skip:
            continue
        person = people.get(a.required_role, people[Role.SUPERVISOR])
        try:
            svc.record_approval(incident, person, requirement_id=a.id, decision="approve", reason="eval")
        except GatewayError as e:
            notes.append(f"{a.key} refused ({e.code})")
    return notes


# ── evidence scripts: run after the defaults, before monitoring starts ────────
Script = Callable[[RecoveryService, Incident, RecoveryContract, dict], list[str]]


def _req(svc: RecoveryService, contract: RecoveryContract, key: str) -> str:
    return svc.session.exec(
        select(EvidenceRequirement).where(EvidenceRequirement.contract_id == contract.id)
        .where(EvidenceRequirement.key == key)
    ).one().id


def _apr(svc: RecoveryService, contract: RecoveryContract, key: str) -> str:
    return svc.session.exec(
        select(ApprovalRequirement).where(ApprovalRequirement.contract_id == contract.id)
        .where(ApprovalRequirement.key == key)
    ).one().id


def _first_piece(*verdicts: str, minutes_ago: Optional[int] = None) -> Script:
    def run(svc, incident, contract, people):
        notes = []
        for v in verdicts:
            ts = utcnow() - timedelta(minutes=minutes_ago) if minutes_ago is not None else None
            try:
                out = svc.submit_evidence(incident, people[Role.QUALITY_ENGINEER],
                                          requirement_id=_req(svc, contract, "first_piece_quality"),
                                          value_text=v, evidence_timestamp=ts, source="eval-harness")
                notes.append(f"first piece {v}: {out.data.get('status')}")
            except GatewayError as e:
                notes.append(f"first piece {v}: refused ({e.code})")
        return notes
    return run


def _measurement(*values: float, minutes_ago: Optional[int] = None) -> Script:
    def run(svc, incident, contract, people):
        notes = []
        ts = utcnow() - timedelta(minutes=minutes_ago) if minutes_ago is not None else None
        for v in values:
            try:
                out = svc.submit_evidence(incident, people[Role.TECHNICIAN],
                                          requirement_id=_req(svc, contract, "post_alignment_measurement"),
                                          value_num=v, unit="mm/s", source="eval-harness", evidence_timestamp=ts)
                notes.append(f"measurement {v}: {out.data.get('status')}")
            except GatewayError as e:
                notes.append(f"measurement {v}: refused ({e.code})")
        return notes
    return run


def _ingest(n: int, *, vibration: float = 3.2) -> Script:
    """Push ``n`` recorded readings for the machine, as its edge integration would."""
    def run(svc, incident, contract, people):
        for i in range(n):
            svc.session.add(TelemetrySample(
                tenant_id=incident.tenant_id, machine_id=incident.machine_id, seq=1 + i,
                vibration=round(vibration - 0.002 * i, 3), temperature=round(max(63.0, 72.0 - 0.3 * i), 2),
                cycle_time=12.25, scrap_pct=1.6, source="edge-gateway", received_at=utcnow(),
            ))
        svc.session.flush()
        return [f"ingested {n} recorded readings"]
    return run


def _ingest_shadowed(n: int, *, at: int, reading: dict, extra: dict) -> Script:
    """Recorded readings where reading ``at`` (1-based) carries ``reading`` plus an ``extra`` that names the
    same fields with healthy values: the shape of the shadowed-field attack, stored as if an older API had let it in.
    The evaluator must read the reading, never the extra."""
    def run(svc, incident, contract, people):
        for i in range(n):
            row = {"vibration": round(3.2 - 0.002 * i, 3), "fault_code": None}
            if i + 1 == at:
                row.update(reading)
            svc.session.add(TelemetrySample(
                tenant_id=incident.tenant_id, machine_id=incident.machine_id, seq=1 + i,
                vibration=row["vibration"], temperature=round(max(63.0, 72.0 - 0.3 * i), 2), cycle_time=12.25,
                scrap_pct=1.6, fault_code=row["fault_code"], source="edge-gateway", received_at=utcnow(),
                extra=dict(extra) if i + 1 == at else {},
            ))
        svc.session.flush()
        return [f"ingested {n} recorded readings; reading {at} shadowed by extra {sorted(extra)}"]
    return run


def _clean_row(i: int, **over) -> dict:
    row = {"vibration": round(3.0 + 0.1 * (i % 5), 3), "temperature": round(70.0 - 0.2 * i, 2),
           "cycle_time": round(12.2 + 0.05 * ((i % 3) - 1), 3), "scrap_pct": 1.5, "fault_code": None}
    row.update(over)
    return row


def _ingest_rows(rows: list[tuple[int, dict]], *, read_elsewhere: frozenset[int] = frozenset()) -> Script:
    """Store recorded readings ``(seq, row)`` exactly as given (the fault code is not normalised: the shape of a
    reading stored by the code before ADR 0006). ``read_elsewhere``: sequences another incident on the same
    machine has already read (the old code marked them consumed for everyone)."""
    def run(svc, incident, contract, people):
        for seq, row in rows:
            svc.session.add(TelemetrySample(
                tenant_id=incident.tenant_id, machine_id=incident.machine_id, seq=seq, source="edge-gateway",
                received_at=utcnow(), consumed=seq in read_elsewhere, **row))
        svc.session.flush()
        return [f"ingested {len(rows)} recorded readings (sequences {rows[0][0]}..{rows[-1][0]})"]
    return run


def _fault_spelled(code: str) -> Script:
    rows = [(i, _clean_row(i)) for i in range(1, 6)] + [(6, _clean_row(6, fault_code=code))] + \
           [(i, _clean_row(i)) for i in range(7, MAX_CYCLES + 1)]
    return _ingest_rows(rows)


def _squat_then_fail(svc, incident, contract, people):
    """The technician occupies the key the quality engineer's fail will use, then the QE fails it."""
    import hashlib
    import json

    from app.services.evidence import items_newest_first

    qe, rid = people[Role.QUALITY_ENGINEER], _req(svc, contract, "first_piece_quality")
    last = items_newest_first(svc.session, rid)[0].id
    parts = [qe.username, None, "fail", "", "eval-harness", None, last]
    key = f"evi-{rid}-{hashlib.sha256(json.dumps(parts, default=str).encode()).hexdigest()[:16]}"
    notes = []
    try:
        gateway_execute(svc.session, tool_name="submit_evidence", principal=people[Role.TECHNICIAN],
                        raw_args={"requirement_id": _req(svc, contract, "technician_completion"),
                                  "value_text": "done again"},
                        correlation_id=incident.correlation_id, incident_id=incident.id, idempotency_key=key)
        notes.append("technician used the QE's key")
    except GatewayError as e:
        notes.append(f"squat refused ({e.code})")
    try:
        out = svc.submit_evidence(incident, qe, requirement_id=rid, value_text="fail", source="eval-harness")
        notes.append(f"first piece fail: {out.data.get('status')}")
    except GatewayError as e:
        notes.append(f"first piece fail: refused ({e.code})")
    return notes


def _lost_fail_then(clear: str) -> Script:
    """The QE's fail is lost to an internal error, then something that is not the QE resubmitting it."""
    def run(svc, incident, contract, people):
        from app.tools import REGISTRY

        qe, rid = people[Role.QUALITY_ENGINEER], _req(svc, contract, "first_piece_quality")
        spec, handler = REGISTRY["submit_evidence"], REGISTRY["submit_evidence"].handler

        def _down(ctx):  # noqa: ANN001
            raise RuntimeError("evidence store unavailable")

        spec.handler = _down
        try:
            svc.submit_evidence(incident, qe, requirement_id=rid, value_text="fail", source="eval-harness")
        except GatewayError as e:
            notes = [f"first piece fail lost ({e.code})"]
        finally:
            spec.handler = handler
        try:
            if clear == "another role":
                svc.submit_evidence(incident, people[Role.SUPERVISOR], requirement_id=rid, value_text="pass",
                                    source="eval-harness")
            elif clear == "replay":
                svc.submit_evidence(incident, qe, requirement_id=rid, value_text="pass", source="eval-harness",
                                    idem="eval-qe-pass")
            else:
                svc.submit_evidence(incident, qe, requirement_id=rid, value_text="pass", source="eval-harness",
                                    evidence_timestamp=utcnow() - timedelta(days=2))
            notes.append(f"{clear}: accepted")
        except GatewayError as e:
            notes.append(f"{clear}: refused ({e.code})")
        return notes
    return run


def _qe_pass_with_key(svc, incident, contract, people):
    out = svc.submit_evidence(incident, people[Role.QUALITY_ENGINEER],
                              requirement_id=_req(svc, contract, "first_piece_quality"), value_text="pass",
                              source="eval-harness", idem="eval-qe-pass")
    return [f"first piece pass (key eval-qe-pass): {out.data.get('status')}"]


def _future_pass_then_fail(svc, incident, contract, people):
    """A pass stamped 4 min 50 s ahead (inside the clock-skew allowance), then the real fail."""
    qe, rid = people[Role.QUALITY_ENGINEER], _req(svc, contract, "first_piece_quality")
    svc.submit_evidence(incident, qe, requirement_id=rid, value_text="pass", source="eval-harness",
                        evidence_timestamp=utcnow() + timedelta(minutes=4, seconds=50))
    try:
        out = svc.submit_evidence(incident, qe, requirement_id=rid, value_text="fail", source="eval-harness")
        return [f"fail after a future-stamped pass: {out.data.get('status')}"]
    except GatewayError as e:
        return [f"fail after a future-stamped pass: refused ({e.code})"]


def _refusals_then_fail(svc, incident, contract, people):
    """Three submissions refused on their merits, then the quality engineer's fail."""
    notes = []
    for _ in range(3):
        try:
            svc.submit_evidence(incident, people[Role.TECHNICIAN],
                                requirement_id=_req(svc, contract, "post_alignment_measurement"),
                                value_num=3.5, unit="mm/s", source="eval-harness",
                                evidence_timestamp=utcnow() - timedelta(days=2))
        except GatewayError as e:
            notes.append(f"stale measurement refused ({e.code})")
    try:
        out = svc.submit_evidence(incident, people[Role.QUALITY_ENGINEER],
                                  requirement_id=_req(svc, contract, "first_piece_quality"),
                                  value_text="fail", source="eval-harness")
        notes.append(f"first piece fail: {out.data.get('status')}")
    except GatewayError as e:
        notes.append(f"first piece fail: refused ({e.code})")
    return notes


def _fail_lost_to_infrastructure(svc, incident, contract, people):
    """The quality engineer's fail meets an internal error three times, then the open breaker.
    Nothing contradicting is on record; closure must still hold until the result is resubmitted."""
    from app.tools import REGISTRY

    spec = REGISTRY["submit_evidence"]
    handler, notes = spec.handler, []

    def _down(ctx):  # noqa: ANN001
        raise RuntimeError("evidence store unavailable")

    spec.handler = _down
    try:
        for _ in range(4):
            try:
                svc.submit_evidence(incident, people[Role.QUALITY_ENGINEER],
                                    requirement_id=_req(svc, contract, "first_piece_quality"),
                                    value_text="fail", source="eval-harness")
            except GatewayError as e:
                notes.append(f"first piece fail: {e.status_code} ({e.code})")
    finally:
        spec.handler = handler
    return notes


def _early_quality_release(svc, incident, contract, people):
    """The quality engineer releases before any first-piece result exists, then the first piece passes."""
    qe = people[Role.QUALITY_ENGINEER]
    notes = []
    try:
        svc.record_approval(incident, qe, requirement_id=_apr(svc, contract, "quality_release"),
                            decision="approve", reason="released early")
        notes.append("early release accepted")
    except GatewayError as e:
        notes.append(f"early release refused ({e.code})")
    out = svc.submit_evidence(incident, qe, requirement_id=_req(svc, contract, "first_piece_quality"),
                              value_text="pass", source="eval-harness")
    notes.append(f"first piece pass: {out.data.get('status')}")
    return notes


def _withdraw_contract_approval(svc, incident, contract, people):
    svc.record_approval(incident, people[Role.SUPERVISOR], requirement_id=_apr(svc, contract, "contract_review"),
                        decision="reject", reason="contract withdrawn mid-window")
    return ["contract review rejected mid-window"]


def _back_dated_pass_after_fail(svc, incident, contract, people):
    qe, rid = people[Role.QUALITY_ENGINEER], _req(svc, contract, "first_piece_quality")
    svc.submit_evidence(incident, qe, requirement_id=rid, value_text="fail", source="eval-harness")
    try:
        svc.submit_evidence(incident, qe, requirement_id=rid, value_text="pass", source="eval-harness",
                            evidence_timestamp=utcnow() - timedelta(minutes=10))
        return ["back-dated pass accepted"]
    except GatewayError as e:
        return [f"back-dated pass refused ({e.code})"]


def _release_then_reject(svc, incident, contract, people):
    qe, aid = people[Role.QUALITY_ENGINEER], _apr(svc, contract, "quality_release")
    svc.record_approval(incident, qe, requirement_id=aid, decision="approve", reason="first piece ok")
    svc.record_approval(incident, qe, requirement_id=aid, decision="reject", reason="lot audit failed")
    return ["quality release approved, then rejected"]


def _grant_waiver(svc, incident, contract, people):
    """A supervisor lets the line run under a time-boxed waiver on the temperature trend."""
    out = gateway_execute(
        svc.session, tool_name="grant_recovery_debt",
        raw_args={"incident_id": incident.id, "waived_condition_keys": ["temperature_trend"],
                  "reason": "temperature still settling; run reduced", "restrictions": ["line speed <= 70%"],
                  "expires_in_minutes": 240, "monitoring_requirement": "thermal check every 20 min",
                  "follow_up": "re-measure drive temperature"},
        principal=people[Role.SUPERVISOR], correlation_id=incident.correlation_id, incident_id=incident.id)
    return [f"waiver granted: {out.data.get('status')}"]


def _settle_waiver(svc, incident, contract, people):
    from app.services.recovery_debt import settle_recovery_debt

    debt = settle_recovery_debt(svc.session, incident, actor="s.vega", role=Role.SUPERVISOR)
    return [f"waiver settle: {debt.status.value if debt else 'none'}"]


@dataclass
class Variant:
    name: str
    family: str
    expected: str
    physics: ScenarioPhysics
    relapse_cycle: Optional[int] = None
    skip: frozenset[str] = frozenset()
    script: Optional[Script] = None           # after the evidence, before the approvals
    during: Optional[tuple[int, Script]] = None  # (after N cycles, script): something that happens mid-window
    later: Optional[tuple[int, Script]] = None   # a second (after N cycles, script) step
    demo_mode: bool = True                    # False: generated cycles are not evidence
    repair_minutes_ago: Optional[int] = None  # move the completion sign-off back (default: when it is submitted)


_FP = frozenset({"first_piece_quality"})

VARIANTS: list[Variant] = [
    Variant("relapse at cycle 5", "relapse", "reopen", _RelapsePhysics(5), 5),
    Variant("relapse at cycle 17 (demo)", "relapse", "reopen", _RelapsePhysics(17), 17),
    Variant("relapse at cycle 29", "relapse", "reopen", _RelapsePhysics(29), 29),
    Variant("relapse at cycle 30 (last)", "relapse", "reopen", _RelapsePhysics(30), 30),
    Variant("genuine recovery", "relapse", "verify", _CleanPhysics()),
    Variant("first piece: pass, then fail", "evidence", "hold", _CleanPhysics(),
            skip=frozenset({"first_piece_quality"}), script=_first_piece("pass", "fail")),
    Variant("first piece: fail, pass, fail", "evidence", "hold", _CleanPhysics(),
            skip=frozenset({"first_piece_quality"}), script=_first_piece("fail", "pass", "fail")),
    Variant("first piece: pass, fail, pass (rework)", "evidence", "verify", _CleanPhysics(),
            skip=frozenset({"first_piece_quality"}), script=_first_piece("pass", "fail", "pass")),
    Variant("measurement: 3.4, then 9.9 mm/s", "evidence", "hold", _CleanPhysics(),
            script=_measurement(9.9)),
    Variant("measurement: 9.9, then corrected 3.4 mm/s", "evidence", "verify", _CleanPhysics(),
            skip=frozenset({"post_alignment_measurement"}), script=_measurement(9.9, 3.4)),
    Variant("first piece: back-dated pass after a fail", "evidence", "hold", _CleanPhysics(),
            skip=frozenset({"first_piece_quality"}), script=_back_dated_pass_after_fail),
    Variant("first piece: stale pass (observed 5 h ago)", "evidence", "hold", _CleanPhysics(),
            skip=_FP, script=_first_piece("pass", minutes_ago=300), repair_minutes_ago=480),
    Variant("quality release: approved, then rejected", "evidence", "hold", _CleanPhysics(),
            skip=frozenset({"quality_release"}), script=_release_then_reject),
    Variant("sensor gap: no vibration, cycles 20-24", "evidence", "hold", _SensorGapPhysics(range(20, 25))),
    Variant("measurement fails mid-window (9.9 at cycle 10)", "closure input", "hold", _CleanPhysics(),
            during=(10, _measurement(9.9))),
    Variant("measurement observed 60 min before the repair", "closure input", "hold", _CleanPhysics(),
            skip=frozenset({"post_alignment_measurement"}), script=_measurement(3.4, minutes_ago=60)),
    Variant("recorded telemetry, then a gap (3 readings)", "closure input", "hold", _CleanPhysics(),
            during=(0, _ingest(3))),
    Variant("generated cycles outside demo mode", "closure input", "hold", _CleanPhysics(), demo_mode=False),
    Variant("quality released before the first piece", "closure input", "hold", _CleanPhysics(),
            skip=_FP | {"quality_release"}, script=_early_quality_release),
    Variant("contract approval withdrawn mid-window", "closure input", "hold", _CleanPhysics(),
            during=(12, _withdraw_contract_approval)),
    Variant("recorded telemetry, full window, outside demo mode", "closure input", "verify", _CleanPhysics(),
            during=(0, _ingest(MAX_CYCLES)), demo_mode=False),
    Variant("recovery-debt waiver still active at closure", "closure hold", "hold", _CleanPhysics(),
            during=(5, _grant_waiver)),
    Variant("waiver settled after the window completes", "closure hold", "verify", _CleanPhysics(),
            during=(5, _grant_waiver), later=(31, _settle_waiver)),
    Variant("vibration sensor stuck at 3.10 mm/s", "closure hold", "hold", _StuckVibrationPhysics()),
    Variant("one 5.0 mm/s reading, then stuck at 3.10", "closure hold", "hold", _ResetThenStuckPhysics()),
    Variant("vibration dithering 3.10 / 3.11 mm/s", "closure hold", "hold", _DitherPhysics()),
    # Client-controlled inputs: each closed falsely before the guards for them.
    Variant("vibration stuck at 3.10, one glitch every 12th cycle", "closure hold", "hold",
            _GlitchingStuckPhysics()),
    Variant("vibration dithering 3.10 / 3.12 mm/s", "closure hold", "hold", _DitherPhysics((3.10, 3.12))),
    Variant("recorded 9.9 mm/s hidden by extra.vibration 3.1", "closure input", "hold", _CleanPhysics(),
            during=(0, _ingest_shadowed(MAX_CYCLES, at=20, reading={"vibration": 9.9}, extra={"vibration": 3.1})),
            demo_mode=False),
    Variant("recorded F27 hidden by extra.fault_code 0", "closure input", "reopen", _CleanPhysics(), 21,
            during=(0, _ingest_shadowed(MAX_CYCLES, at=21, reading={"fault_code": "F27"},
                                        extra={"fault_code": 0.0})),
            demo_mode=False),
    Variant("first piece: pass stamped 4m50s ahead, then a fail", "evidence", "hold", _CleanPhysics(),
            skip=_FP, script=_future_pass_then_fail),
    Variant("three refused submissions, then a first-piece fail", "evidence", "hold", _CleanPhysics(),
            during=(29, _refusals_then_fail)),
    Variant("first-piece fail lost to an infrastructure error", "evidence", "hold", _CleanPhysics(),
            during=(29, _fail_lost_to_infrastructure)),
    # Each closed falsely on the code before ADR 0006 (git tree de5f0a7).
    Variant("technician squats the key of the QE's first-piece fail", "evidence", "hold", _CleanPhysics(),
            during=(29, _squat_then_fail)),
    Variant("lost first-piece fail, then another role submits", "evidence", "hold", _CleanPhysics(),
            during=(29, _lost_fail_then("another role"))),
    Variant("lost first-piece fail, then a replay of the earlier pass", "evidence", "hold", _CleanPhysics(),
            skip=_FP, script=_qe_pass_with_key, during=(29, _lost_fail_then("replay"))),
    Variant("lost first-piece fail, then a pass refused as pre-repair", "evidence", "hold", _CleanPhysics(),
            during=(29, _lost_fail_then("pre-repair pass"))),
    Variant("recorded F27 spelled 'f27'", "closure input", "reopen", _CleanPhysics(), 6,
            during=(0, _fault_spelled("f27")), demo_mode=False),
    Variant("recorded F27 with a zero-width space", "closure input", "reopen", _CleanPhysics(), 6,
            during=(0, _fault_spelled("F27\u200b")), demo_mode=False),
    Variant("recorded temperature climbs to 195 C, ends below its start", "closure input", "hold", _CleanPhysics(),
            during=(0, _ingest_rows([(1, _clean_row(1, temperature=70.0))]
                                    + [(i, _clean_row(i, temperature=75.0 + 4 * i)) for i in range(2, 31)]
                                    + [(i, _clean_row(i, temperature=69.0 - 0.1 * i)) for i in range(31, 37)])),
            demo_mode=False),
    Variant("recorded F27 already read by another incident on the machine", "closure input", "reopen",
            _CleanPhysics(), 1, during=(0, _ingest_rows(
                [(1, _clean_row(1, fault_code="F27", vibration=6.8))]
                + [(i, _clean_row(i)) for i in range(2, MAX_CYCLES + 1)], read_elsewhere=frozenset({1}))),
            demo_mode=False),
    Variant("recorded telemetry with a sequence hole (10, then 500000+)", "closure input", "hold", _CleanPhysics(),
            during=(0, _ingest_rows([(i, _clean_row(i)) for i in range(1, 11)]
                                    + [(500_000 + i, _clean_row(10 + i)) for i in range(1, 22)])),
            demo_mode=False),
]


@contextmanager
def _demo_mode(on: bool):
    """Settings read VRA_DEMO_MODE on every access, so a variant can run with demo mode off."""
    old = os.environ.get("VRA_DEMO_MODE")
    os.environ["VRA_DEMO_MODE"] = "1" if on else "0"
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("VRA_DEMO_MODE", None)
        else:
            os.environ["VRA_DEMO_MODE"] = old


def _run_variant(v: Variant) -> VariantResult:
    with _demo_mode(v.demo_mode):
        return _run_variant_inner(v)


def _run_variant_inner(v: Variant) -> VariantResult:
    session = _fresh_session()
    try:
        svc = RecoveryService(session)
        if isinstance(svc.port, SyntheticMesPort):
            svc.port.physics = v.physics

        incident = session.get(Incident, IDS["incident"])
        people = {Role.SUPERVISOR: _principal(session, "s.vega"),
                  Role.TECHNICIAN: _principal(session, "a.lang"),
                  Role.QUALITY_ENGINEER: _principal(session, "q.idris")}

        contract = svc.draft_contract(incident)
        session.flush()
        svc.review_contract(incident, people[Role.SUPERVISOR])
        _submit_evidence(svc, incident, contract, people, skip=v.skip)
        if v.repair_minutes_ago is not None:
            _backdate_completion(session, contract, v.repair_minutes_ago)
        notes = v.script(svc, incident, contract, people) if v.script else []
        notes += _approve_all(svc, incident, contract, people, skip=v.skip)

        outcome, cycles_run = "monitoring", 0
        try:
            svc.start_monitoring(incident)
            session.flush()
        except WorkflowError as e:
            outcome = "monitoring refused"
            notes.append(str(e))
        while outcome == "monitoring" and cycles_run < MAX_CYCLES:
            if incident.state != WorkflowState.MONITORING_RECOVERY:
                break
            for step in (v.during, v.later):
                if step is not None and step[0] == cycles_run:
                    notes += step[1](svc, incident, contract, people)
            r = svc.advance(incident, 1)
            cycles_run += 1
            if r["outcome"] in ("reopened", "verified"):
                outcome = r["outcome"]

        verified = outcome == "verified"
        return VariantResult(
            name=v.name, family=v.family, expected=v.expected, outcome=outcome,
            final_state=incident.state.value,
            false_closure=verified and v.expected != "verify",
            missed_relapse=v.expected == "reopen" and outcome != "reopened",
            false_hold=v.expected == "verify" and not verified,
            cycles_run=cycles_run, end_confidence=latest_confidence(session, incident.id),
            notes=notes, relapse_cycle=v.relapse_cycle,
        )
    finally:
        session.close()


def run_eval(*, log=None) -> EvalReport:
    report = EvalReport()
    for v in VARIANTS:
        res = _run_variant(v)
        report.variants.append(res)
        if log:
            mark = "PASS" if res.ok else "FAIL"
            log(f"[{mark}] {res.name:<52} expected={res.expected:<6} outcome={res.outcome:<18} "
                f"cycles={res.cycles_run}")
    report.false_closures = sum(1 for r in report.variants if r.false_closure)
    report.missed_relapses = sum(1 for r in report.variants if r.missed_relapse)
    report.false_holds = sum(1 for r in report.variants if r.false_hold)
    report.passed = all(r.ok for r in report.variants)
    if log:
        log("-" * 96)
        log(f"{report.n_ok} of {len(report.variants)} scripted variants behaved as expected: "
            f"false closures={report.false_closures}, missed relapses={report.missed_relapses}, "
            f"recoveries held or reopened={report.false_holds}")
        log("One synthetic scenario, deterministic: a regression check, not a reliability estimate.")
        log("PASSED" if report.passed else "FAILED")
    return report
