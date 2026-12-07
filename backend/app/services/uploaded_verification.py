"""The last mile: replay an uploaded mission's telemetry through the deterministic evaluator.

Creating a mission from an upload (intake_mission.py) gets you as far as *reconstruction*. This drives it
the rest of the way, through the real :class:`RecoveryService` and under the same rules as a live mission:

1. **The repair comes from the upload.** The export must record the intervention and when it was done (an
   intervention/action column on a timestamped row). That row becomes the incident's intervention, with the
   upload's own time. Nothing is invented: an export that records no repair cannot be verified, and says so.
2. **Each person acts for themselves.** The caller (a supervisor) asks the agent to draft the contract and
   records their own contract review. Evidence assigned to the technician is left for the technician: the
   replay stops there and tells the caller who must act. Running it again once the evidence is in resumes.
3. **Only readings observed after the repair are replayed.** A row whose own timestamp predates the
   recorded intervention, or that has no timestamp, cannot show what the repair did; it is refused and
   listed in the result. The replayed readings keep their own time (``observed_at``); they are delivered to
   the window now, in time order.
4. **The timeline has to hold together** (``timeline_problem``). The whole replay is refused, before anything
   is drafted, when the recorded repair or any reading is dated in the future, when any replayed reading
   (the oldest as well as the newest) is more than ``MAX_UPLOAD_AGE`` old, when cycle numbers and timestamps
   disagree on the order the machine ran in, or when two consecutive readings are further apart than
   ``GAP_FACTOR`` times the export's usual spacing (a hole in the data is not a stretch of stable running).
   Every row has to name the same machine (``intake_mission.machine_scope_problem``).
5. **Outside demo mode an upload is a historical replay.** It can show a relapse and reopen the mission, but
   its rows never count toward closure (``closure_gate.counted_streak``): only telemetry posted by the
   integration role does. In demo mode they count, and the outcome and certificate label them.

The deterministic evaluator owns the verdict. For the sample export (F27 recurs at cycle 17) it rejects
closure and the mission reopens, then stops at the next human gate (contingency approval). Nothing fabricates
a quality release the upload doesn't contain, and no machine is touched.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from itertools import pairwise
from statistics import median
from typing import Optional

from sqlmodel import Session, select

from app.auth import Principal
from app.domain.base import utcnow
from app.domain.enums import ApprovalStatus, AuditEventType, InterventionStatus, WorkflowState
from app.domain.models import ApprovalRequirement, Incident, Intervention, TelemetrySample
from app.services.closure_invariant import plausible
from app.services.evidence import missing_required
from app.services.fault_codes import is_well_formed, normalize_fault_code
from app.services.telemetry import stream_samples, upload_stream
from app.workflow.audit import record_audit
from app.workflow.recovery_service import RecoveryService, WorkflowError

# The deterministic reasoning provider always drafts the F27 conveyor template; a non-F27 upload would need a
# machine profile to draft a contract that tests *its* fault. Bounded honestly until profile-driven drafting.
_SUPPORTED_FAULTS = {"F27"}

# Every replayed reading, the oldest included, must be younger than this when the replay runs: an old export
# says what the machine did then, not whether the repair holds now.
MAX_UPLOAD_AGE = timedelta(days=7)
# Two consecutive replayed readings further apart than this many times the export's median spacing are a hole
# in the data, not a stretch of stable running.
GAP_FACTOR = 5
# Same allowance as for evidence timestamps (tools/registry.MAX_CLOCK_SKEW).
_CLOCK_SKEW = timedelta(minutes=5)

# States in which the contract exists but monitoring has not started: a second run resumes from here.
_BEFORE_MONITORING = frozenset({
    WorkflowState.RECOVERY_CONTRACT_DRAFTED, WorkflowState.RECOVERY_CONTRACT_REVIEWED,
    WorkflowState.AWAITING_REQUIRED_EVIDENCE, WorkflowState.READY_FOR_MONITORING,
})


def _at(entry: dict) -> Optional[datetime]:
    raw = entry.get("at")
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None


def _is_reading(entry: dict) -> bool:
    return entry.get("fault") is not None or any(
        entry.get(k) is not None for k in ("vibration", "temperature", "cycle_time", "scrap_pct"))


def _recorded_repair(series: list[dict]) -> Optional[dict]:
    """The first row that records an intervention and when it happened, or None."""
    return next((e for e in series if e.get("intervention") and _at(e) is not None), None)


def timeline_problem(after: list[dict], repair_at: datetime, now: datetime) -> Optional[str]:
    """Why the upload's timeline cannot be replayed, or None. ``after`` are the readings after the repair."""
    if repair_at > now + _CLOCK_SKEW:
        return f"the recorded repair is dated {repair_at.isoformat()}, in the future"
    future = [e for e in after if _at(e) > now + _CLOCK_SKEW]
    if future:
        return f"{len(future)} reading(s) are dated in the future (first: {future[0]['at']})"
    if not after:
        return None
    newest = max(_at(e) for e in after)
    if now - newest > MAX_UPLOAD_AGE:
        return (f"the newest reading ({newest.isoformat()}) is more than {MAX_UPLOAD_AGE.days} days old; an old "
                "export cannot show whether the repair holds now")
    oldest = min(_at(e) for e in after)
    if now - oldest > MAX_UPLOAD_AGE:
        return (f"the oldest replayed reading ({oldest.isoformat()}) is more than {MAX_UPLOAD_AGE.days} days old; "
                "every replayed reading has to fall inside that span, so weeks of history cannot stand in for "
                "how the machine runs now")
    ordered = sorted(after, key=_at)
    for prev, cur in pairwise(ordered):
        pc, cc = prev.get("cycle"), cur.get("cycle")
        if pc is not None and cc is not None and cc < pc:
            return (f"cycle {cc} is stamped {cur['at']}, after cycle {pc} ({prev['at']}); cycle numbers and "
                    "timestamps disagree on the order the machine ran in")
    steps = [(_at(b) - _at(a)).total_seconds() for a, b in pairwise(ordered)]
    usual = median(steps) if len(steps) >= 2 else None
    if usual:
        for (a, b), step in zip(pairwise(ordered), steps, strict=True):
            if step > GAP_FACTOR * usual:
                return (f"{timedelta(seconds=step)} passes between {a['at']} and {b['at']}, more than {GAP_FACTOR} "
                        f"times the export's usual spacing ({timedelta(seconds=usual)}); a hole in the data is "
                        "not a stretch of stable running")
    return None


def _record_intervention(session: Session, incident: Incident, repair: dict, principal: Principal) -> Intervention:
    """The intervention the upload records, at the upload's own time. Reused if it is already recorded.
    The import itself is audited: who ran it, from which file."""
    existing = session.exec(select(Intervention).where(Intervention.incident_id == incident.id)).first()
    if existing is not None:
        return existing
    when = _at(repair)
    itv = Intervention(
        tenant_id=incident.tenant_id, plant_id=incident.plant_id, incident_id=incident.id,
        machine_id=incident.machine_id, sequence=1, kind=str(repair["intervention"])[:64],
        title=f"{repair['intervention']} (recorded in the uploaded export)",
        description=(f"The uploaded export records this intervention at {when.isoformat()}. It is taken from "
                     "the export as written; nobody in this system performed or confirmed it."),
        status=InterventionStatus.COMPLETED, proposed_at=when, completed_at=when,
    )
    session.add(itv)
    session.flush()
    filename = (incident.intake or {}).get("source_filename", "export")
    record_audit(session, type=AuditEventType.INTERVENTION_IMPORTED, correlation_id=incident.correlation_id,
                 actor=principal.username, role=principal.role, incident_id=incident.id,
                 summary=(f"Intervention '{itv.kind}' imported from the uploaded export {filename}, recorded "
                          f"there at {when.isoformat()}; nobody in this system performed or confirmed it"),
                 detail={"intervention_id": itv.id, "file": filename, "recorded_at": when.isoformat()})
    return itv


def _split_readings(series: list[dict], repair_at: datetime) -> tuple[list[dict], list[dict]]:
    """``(after, refused)``: readings observed after the repair, and the ones that cannot be shown to be."""
    after, refused = [], []
    for e in series:
        if not _is_reading(e):
            continue
        at = _at(e)
        (after if at is not None and at > repair_at else refused).append(e)
    return after, refused


def _refusal_note(refused: list[dict], repair_at: datetime) -> str:
    if not refused:
        return ""
    undated = [e for e in refused if _at(e) is None]
    early = [e for e in refused if _at(e) is not None]
    parts = []
    if early:
        cycles = ", ".join(str(e.get("cycle") if e.get("cycle") is not None else e["at"]) for e in early[:5])
        more = f" and {len(early) - 5} more" if len(early) > 5 else ""
        parts.append(f"{len(early)} reading(s) observed before the recorded repair ({repair_at.isoformat()}) "
                     f"were not replayed ({cycles}{more}): they cannot show what the repair did")
    if undated:
        parts.append(f"{len(undated)} reading(s) without a timestamp were not replayed: they cannot be placed "
                     "after the repair")
    return "; ".join(parts) + "."


def _ingest_series(session: Session, incident: Incident, readings: list[dict]) -> int:
    """Store the readings as this upload's own stream (ADR 0006): numbered 1..n in their own sequence space,
    tagged with this incident, keeping each row's own time as ``observed_at``. Only this mission's window
    reads them, and they never move the machine's live sequence."""
    src = f"upload:{(incident.intake or {}).get('source_filename', 'export')}"
    base = max((r.seq for r in stream_samples(session, incident.machine_id, upload_stream(incident.id))), default=0)
    delivered = utcnow()  # when the replay hands them to the window; the window admits these, never older ones
    for i, s in enumerate(readings, start=1):
        session.add(TelemetrySample(
            tenant_id=incident.tenant_id, machine_id=incident.machine_id, seq=base + i,
            vibration=s.get("vibration"), temperature=s.get("temperature"),
            cycle_time=s.get("cycle_time"), scrap_pct=s.get("scrap_pct"),
            fault_code=normalize_fault_code(s.get("fault")), source=src, received_at=delivered,
            extra={"upload_incident_id": incident.id, "upload_cycle": s.get("cycle"), "observed_at": s.get("at")},
        ))
    session.flush()
    return len(readings)


_SIGNALS = ("vibration", "temperature", "cycle_time", "scrap_pct", "fault")


def dedupe_readings(after: list[dict]) -> tuple[list[dict], int, Optional[str]]:
    """``(readings, duplicates dropped, problem)``. An export that lists the same reading twice (same time and
    cycle) counts it once. Two different readings for the same time and cycle cannot both be true: that is a
    problem, and the replay is refused."""
    seen: dict[tuple, dict] = {}
    out: list[dict] = []
    dropped = 0
    for e in after:
        key = (e.get("at"), e.get("cycle"))
        prior = seen.get(key)
        if prior is None:
            seen[key] = e
            out.append(e)
            continue
        if all(prior.get(k) == e.get(k) for k in _SIGNALS):
            dropped += 1
            continue
        return out, dropped, (f"two different readings are recorded for cycle {e.get('cycle')} at {e.get('at')}; "
                              "the export contradicts itself")
    return out, dropped, None


def reading_problem(after: list[dict]) -> Optional[str]:
    """A reading the evaluator could not trust: a physically implausible value, or a malformed fault code."""
    for e in after:
        for col in ("vibration", "temperature", "cycle_time", "scrap_pct"):
            v = e.get(col)
            if v is not None and not plausible(col, v):
                return f"cycle {e.get('cycle')} at {e.get('at')} has a physically implausible {col} ({v})"
        if not is_well_formed(normalize_fault_code(e.get("fault"))):
            return f"cycle {e.get('cycle')} at {e.get('at')} has a malformed fault code ({e.get('fault')!r})"
    return None


def _record_own_approvals(session: Session, svc: RecoveryService, incident: Incident, contract_id: str,
                          principal: Principal) -> None:
    """The caller's own monitoring-tier approvals (the contract review), recorded as the caller."""
    for appr in session.exec(
        select(ApprovalRequirement).where(ApprovalRequirement.contract_id == contract_id)
        .where(ApprovalRequirement.required_before == "monitoring")
    ).all():
        if appr.required_role == principal.role and appr.status != ApprovalStatus.APPROVED:
            svc.record_approval(incident, principal, requirement_id=appr.id,
                                reason="reviewed & approved the recovery contract for the uploaded data")


def _waiting_on(session: Session, contract_id: str) -> str:
    missing = missing_required(session, contract_id, "monitoring")
    by_role: dict[str, list[str]] = {}
    for req in missing:
        by_role.setdefault(req.assigned_role.value.replace("_", " "), []).append(req.label or req.key)
    return "; ".join(f"the {role} must submit {', '.join(items)}" for role, items in by_role.items())


def _message(outcome: str, relapse_cycle, stable: int, incident: Incident, blocks: list[str]) -> str:
    if outcome == "reopened":
        return (f"The deterministic evaluator replayed your uploaded telemetry and REJECTED closure: fault "
                f"{incident.fault_code} recurred at cycle {relapse_cycle}, resetting the stable-cycle streak. "
                f"The mission reopened — a contingency now awaits human approval. A closed work order was not "
                f"a recovered line.")
    if outcome == "verified":
        return ("The deterministic evaluator VERIFIED recovery on your uploaded telemetry — every condition "
                "held for the full window and quality was released.")
    if outcome == "insufficient_evidence":
        return ("All technical conditions held, but recovery could NOT be certified — operating conditions "
                "were not comparable, so the improvement can't be attributed to the intervention.")
    if outcome == "escalated":
        return "Recovery failed repeatedly on your uploaded telemetry and was escalated to plant supervision."
    held = (" Closure is held: " + "; ".join(blocks) + ".") if blocks else (
        " Verification stays open until the evaluator's conditions are met; the mission's Evidence and "
        "Recovery Contract tabs show what is outstanding.")
    return f"Replayed {stable} stable cycle(s) from your uploaded telemetry with no relapse.{held}"


def run_uploaded_verification(session: Session, incident: Incident, principal: Principal) -> dict:
    intake = incident.intake or {}
    series = intake.get("telemetry_series") or []
    if not series:
        return {"ran": False, "reason": "This mission has no uploaded telemetry to verify."}
    if incident.current_contract_id and incident.state not in _BEFORE_MONITORING:
        return {"ran": False, "reason": "This mission already has a contract under verification."}
    if not incident.current_contract_id and incident.state != WorkflowState.INTERVENTION_RECORDED:
        return {"ran": False, "reason": f"Cannot start verification from state {incident.state.value}."}
    if (incident.fault_code or "") not in _SUPPORTED_FAULTS:
        return {"ran": False, "reason": (
            f"Automatic contract drafting currently supports the F27 conveyor profile; this upload's fault "
            f"'{incident.fault_code or 'unknown'}' needs a machine profile (a known gap — "
            f"see docs/KNOWN_LIMITATIONS.md).")}

    repair = _recorded_repair(series)
    if repair is None:
        return {"ran": False, "reason": (
            "The upload records no intervention with a time, so there is no repair for its readings to verify. "
            "Add the intervention to the export (an intervention or action column on a timestamped row).")}
    repair_at = _at(repair)
    after, refused = _split_readings(series, repair_at)
    after, duplicates, problem = dedupe_readings(after)
    problem = problem or reading_problem(after) or timeline_problem(after, repair_at, utcnow())
    if problem:
        return {"ran": False, "reason": f"The upload cannot be replayed: {problem}. Nothing was recorded."}
    after.sort(key=_at)  # the order the machine ran in
    note = _refusal_note(refused, repair_at)
    if duplicates:
        note = (f"{duplicates} duplicated row(s) (same time and cycle as another) were counted once. " + note).strip()

    svc = RecoveryService(session)
    if not incident.current_contract_id:
        _record_intervention(session, incident, repair, principal)
        try:
            svc.draft_contract(incident, requested_by=principal)
        except (ValueError, WorkflowError) as e:
            return {"ran": False, "reason": f"Could not draft a recovery contract for this upload: {e}"}
        session.flush()
        svc.review_contract(incident, principal)
    contract_id = incident.current_contract_id
    _record_own_approvals(session, svc, incident, contract_id, principal)

    waiting = _waiting_on(session, contract_id)
    if waiting:
        session.refresh(incident)
        return {"ran": True, "outcome": "awaiting_evidence", "state": incident.state.value,
                "contract_id": contract_id, "telemetry_rows": 0, "cycles_replayed": 0, "stable_streak": 0,
                "readings_refused": len(refused), "verdict_by": "deterministic-gate",
                "message": (f"Contract drafted and reviewed. Monitoring waits for evidence nobody else may "
                            f"submit: {waiting}. Run the replay again once it is in. {note}").strip()}
    if not after:
        return {"ran": True, "outcome": "blocked", "state": incident.state.value, "contract_id": contract_id,
                "telemetry_rows": 0, "cycles_replayed": 0, "stable_streak": 0,
                "readings_refused": len(refused), "verdict_by": "deterministic-gate",
                "message": f"No reading in the upload was observed after the recorded repair. {note}".strip()}
    try:
        svc.start_monitoring(incident, principal)
    except WorkflowError as e:
        session.refresh(incident)
        return {"ran": True, "outcome": "blocked", "state": incident.state.value,
                "contract_id": contract_id, "telemetry_rows": 0, "cycles_replayed": 0, "stable_streak": 0,
                "readings_refused": len(refused), "verdict_by": "deterministic-gate",
                "message": f"Verification could not start on the uploaded data: {e}"}

    # Ingest only now: a window counts readings delivered after it opened, never ones queued before it.
    n = _ingest_series(session, incident, after)
    result = svc.advance(incident, n)
    session.refresh(incident)

    cycles = result.get("cycles", [])
    relapse_cycle = next((c["cycle"] for c in cycles if c.get("fault")), None)
    stable = cycles[-1]["stable_streak"] if cycles else 0
    blocks = list(result.get("closure_blocks") or [])
    return {
        "ran": True,
        "outcome": result["outcome"],
        "state": incident.state.value,
        "contract_id": contract_id,
        "telemetry_rows": n,
        "readings_refused": len(refused),
        "cycles_replayed": len(cycles),
        "stable_streak": stable,
        "relapse_cycle": relapse_cycle,
        "verdict_by": "deterministic-evaluator",
        "closure_blocks": blocks,
        "message": f"{_message(result['outcome'], relapse_cycle, stable, incident, blocks)} {note}".strip(),
    }
