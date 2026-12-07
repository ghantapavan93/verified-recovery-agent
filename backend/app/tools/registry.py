"""Tool handlers + the registry. Handlers assume the gateway already authorised the call; they do the
work, enforce data-level invariants (e.g. evidence role match), and record semantic audit events.
"""

from __future__ import annotations

from datetime import timedelta

from sqlmodel import select

from app.domain.base import utcnow
from app.domain.enums import (
    ActionClass,
    ApprovalStatus,
    AuditEventType,
    EvidenceKind,
    EvidenceStatus,
    InterventionStatus,
    KnowledgeStatus,
    OutcomeType,
    Role,
    WorkflowState,
)
from app.domain.models import (
    ApprovalDecision,
    ApprovalRequirement,
    Component,
    EvidenceItem,
    EvidenceRequirement,
    Incident,
    Intervention,
    KnowledgeCandidate,
    Machine,
    RecoveryContract,
    RecoveryObservation,
)
from app.gateway.actions import (
    ALL_ROLES,
    READ_ROLES,
    ToolContext,
    ToolError,
    ToolSpec,
)
from app.services import metrics, quality
from app.services.closure_gate import repair_anchor, work_floor
from app.services.evaluator import evaluate
from app.services.evidence import (
    completion_text,
    decisive_item,
    items_newest_first,
    observed_at,
    unit_problem,
    validate_item,
)
from app.services.windows import get_active_window
from app.tools.schemas import (
    GrantRecoveryDebtInput,
    IncidentInput,
    InterventionInput,
    KnowledgeInput,
    MachineInput,
    OrderInput,
    PublishDecisionInput,
    QualityInput,
    RecordApprovalInput,
    ReopenInput,
    RequestEvidenceInput,
    SearchRequirementsInput,
    SubmitEvidenceInput,
    ToolOutput,
)
from app.workflow.audit import record_audit

TECH_ROLES = frozenset({Role.TECHNICIAN, Role.SUPERVISOR, Role.PLANT_ADMIN})
APPROVER_ROLES = frozenset({Role.SUPERVISOR, Role.QUALITY_ENGINEER, Role.PLANT_ADMIN})
# Tolerated clock difference between a handheld device and the server for evidence timestamps.
MAX_CLOCK_SKEW = timedelta(minutes=5)


# ── READ tools ───────────────────────────────────────────────────────────────
def _h_get_intervention(ctx: ToolContext) -> ToolOutput:
    itv = ctx.session.get(Intervention, ctx.input.intervention_id)
    if itv is None:
        raise ToolError(f"intervention {ctx.input.intervention_id} not found", code="not_found")
    return ToolOutput(data={
        "id": itv.id, "kind": itv.kind, "title": itv.title, "status": itv.status.value,
        "sequence": itv.sequence, "hypothesis": itv.hypothesis,
        "completed_at": itv.completed_at.isoformat() if itv.completed_at else None,
        "measurements": itv.measurements,
    }, source="evidence-system", data_timestamp=itv.completed_at)


def _h_machine_metrics(ctx: ToolContext) -> ToolOutput:
    data = metrics.machine_recovery_metrics(ctx.port, ctx.input.machine_id)
    return ToolOutput(data=data, source=data["source"], freshness_s=data["freshness_s"])


def _h_production_metrics(ctx: ToolContext) -> ToolOutput:
    data = metrics.production_recovery_metrics(ctx.session, ctx.port, ctx.input.order_id)
    return ToolOutput(data=data, source=data["source"])


def _h_quality_status(ctx: ToolContext) -> ToolOutput:
    data = quality.quality_status(ctx.port, machine_id=ctx.input.machine_id, order_id=ctx.input.order_id)
    return ToolOutput(data=data, source=data["source"])


def _h_active_order(ctx: ToolContext) -> ToolOutput:
    po = ctx.port.get_active_production_order(ctx.input.machine_id)
    if po is None:
        return ToolOutput(ok=False, data={}, source="SyntheticMesPort")
    return ToolOutput(data=po.model_dump(mode="json"), source=po.source)


def _h_affected_lots(ctx: ToolContext) -> ToolOutput:
    lots = ctx.port.get_affected_lots(ctx.input.order_id)
    return ToolOutput(data={"lots": [lot.model_dump(mode="json") for lot in lots]},
                      source="SyntheticMesPort")


def _h_worker_evidence(ctx: ToolContext) -> ToolOutput:
    ev = ctx.port.get_worker_evidence(ctx.input.incident_id)
    return ToolOutput(data={"evidence": [e.model_dump(mode="json") for e in ev]},
                      source="SyntheticMesPort")


def _h_search_requirements(ctx: ToolContext) -> ToolOutput:
    from app.rag import search

    results = search(ctx.session, ctx.input.query, machine_model=ctx.input.machine_model,
                     component=ctx.input.component, plant_scope=ctx.principal.plant_id)
    return ToolOutput(data={"results": [r.__dict__ for r in results]}, source="rag")


def _h_search_historical(ctx: ToolContext) -> ToolOutput:
    incident = ctx.session.get(Incident, ctx.input.incident_id)
    if incident is None:
        raise ToolError("incident not found", code="not_found")
    data = ctx.reasoning.compare_historical_interventions(session=ctx.session, incident=incident)
    return ToolOutput(data=data, source="reasoning+rag")


# ── WRITE tools ──────────────────────────────────────────────────────────────
def _h_request_evidence(ctx: ToolContext) -> ToolOutput:
    inp: RequestEvidenceInput = ctx.input
    reqs = ctx.session.exec(
        select(EvidenceRequirement).where(EvidenceRequirement.contract_id == inp.contract_id)
    ).all()
    requested = []
    for r in reqs:
        if inp.requirement_keys and r.key not in inp.requirement_keys:
            continue
        if r.status == EvidenceStatus.MISSING:
            r.status = EvidenceStatus.REQUESTED
            r.due_at = utcnow() + timedelta(hours=2)
            ctx.session.add(r)
            requested.append(r.key)
    record_audit(ctx.session, type=AuditEventType.EVIDENCE_REQUESTED, correlation_id=ctx.correlation_id,
                 actor=ctx.principal.username, role=ctx.principal.role,
                 summary=f"Requested {len(requested)} evidence item(s): {', '.join(requested)}",
                 incident_id=ctx.incident_id, contract_id=inp.contract_id,
                 detail={"requested": requested})
    ctx.session.flush()
    return ToolOutput(data={"requested": requested}, source="workflow", ref=inp.contract_id)


def _contest_if_closed(ctx: ToolContext, incident_id: str, contract_id: str, what: str) -> None:
    """A contradicting result recorded after VERIFIED_RECOVERY is stored, never refused (ADR 0006). The
    certificate then reads "contested", the audit trail says so, and the supervisor is told."""
    from app.services import notifications as notify

    incident = ctx.session.get(Incident, incident_id)
    if incident is None or incident.state != WorkflowState.VERIFIED_RECOVERY:
        return
    record_audit(ctx.session, type=AuditEventType.EVIDENCE_SUBMITTED, correlation_id=ctx.correlation_id,
                 actor=ctx.principal.username, role=ctx.principal.role,
                 summary=(f"Recovery certificate contested: {what} recorded after the incident closed as "
                          "VERIFIED_RECOVERY"),
                 incident_id=incident_id, contract_id=contract_id, detail={"contested": True, "what": what})
    notify.dispatch(ctx.session, to_role=Role.SUPERVISOR, kind="contested",
                    title=f"Verified recovery contested — {incident_id}",
                    body=f"{what} was recorded after closure. Review the certificate and decide whether to reopen.",
                    incident=incident, action_path=f"/missions/{incident_id}?tab=outcome")


def _record_completion(ctx: ToolContext, contract: RecoveryContract) -> None:
    """Mirror the deciding completion sign-off onto the intervention: completed when the technician confirmed
    it, back in progress when the newest sign-off says the work is not done. An intervention imported from an
    uploaded export keeps the time the export records."""
    itv = ctx.session.get(Intervention, contract.intervention_id) if contract.intervention_id else None
    incident = ctx.session.get(Incident, contract.incident_id)
    if itv is None or (incident is not None and (incident.intake or {}).get("source_filename")):
        return
    anchor = repair_anchor(ctx.session, contract)
    itv.status = InterventionStatus.COMPLETED if anchor is not None else InterventionStatus.IN_PROGRESS
    itv.completed_at = anchor
    ctx.session.add(itv)


def _h_submit_evidence(ctx: ToolContext) -> ToolOutput:
    inp: SubmitEvidenceInput = ctx.input
    req = ctx.session.get(EvidenceRequirement, inp.requirement_id)
    if req is None:
        raise ToolError("evidence requirement not found", code="not_found")
    if ctx.principal.role != req.assigned_role:
        raise ToolError(
            f"evidence requires role {req.assigned_role.value}, not {ctx.principal.role.value}",
            code="role_mismatch",
        )
    now = utcnow()
    if inp.evidence_timestamp is not None and inp.evidence_timestamp > now + MAX_CLOCK_SKEW:
        # A future timestamp would read as zero seconds old forever and never go stale.
        raise ToolError(
            f"evidence timestamp {inp.evidence_timestamp.isoformat()} is in the future",
            code="invalid_timestamp",
        )
    # A timestamp inside the skew allowance but ahead of the server clock is clamped to receipt: a reading
    # cannot describe the plant later than the moment it arrived. Unclamped, a pass stamped a few minutes
    # ahead stayed "newest" and made the real result that followed it look out of order.
    observed = min(inp.evidence_timestamp, now) if inp.evidence_timestamp is not None else now
    is_completion = req.kind == EvidenceKind.COMPLETION
    if is_completion:
        if inp.completed is None or inp.value_text or inp.value_num is not None:
            raise ToolError(
                f"'{req.key}' is a completion sign-off: send completed (true or false), with any remarks in "
                "notes, not free text",
                code="schema",
            )
        value_text = completion_text(inp.completed, inp.notes)
    else:
        if inp.completed is not None or inp.notes:
            raise ToolError(f"completed and notes apply only to a completion sign-off, not '{req.key}'",
                            code="schema")
        wrong_unit = unit_problem(req, inp.unit)
        if wrong_unit is not None:
            # The value is meaningless against the limit in another unit: the sender's input error, refused
            # before anything is stored (a content refusal, like a malformed request).
            raise ToolError(wrong_unit, code="schema")
        value_text = inp.value_text
    contract = ctx.session.get(RecoveryContract, req.contract_id)
    floor = work_floor(ctx.session, contract) if contract is not None else None
    if floor is None:
        raise ToolError(
            f"'{req.key}' verifies corrective work that is not approved yet; approve the work first",
            code="work_not_approved",
        )
    if is_completion:
        if observed < floor:
            raise ToolError(
                f"completion observed at {observed.isoformat()} predates the approval of the work it confirms "
                f"({floor.isoformat()})",
                code="before_repair",
            )
    else:
        anchor = repair_anchor(ctx.session, contract)
        if anchor is None:
            # Evidence verifies a finished repair. Until the technician confirms the work is completed there
            # is no "after the repair" for a reading to describe.
            raise ToolError(
                f"'{req.key}' verifies work the technician has not confirmed as completed; submit the "
                "completion sign-off first",
                code="work_not_completed",
            )
        if observed < anchor:
            # Evidence for a recovery has to describe the machine after the repair. A reading taken before it
            # (even one in spec) says nothing about whether the repair worked.
            raise ToolError(
                f"evidence observed at {observed.isoformat()} predates the repair it would verify "
                f"(completed {anchor.isoformat()}); submit a reading taken after the work",
                code="before_repair",
            )
    prior = items_newest_first(ctx.session, req.id)
    # Strictly increasing receipt order per requirement, so ties on the observation time still resolve
    # to the later submission even if the clock does not advance between two requests.
    received = max(now, max(it.received_at for it in prior) + timedelta(microseconds=1)) if prior else now
    item = EvidenceItem(
        tenant_id=ctx.principal.tenant_id, plant_id=ctx.principal.plant_id,
        requirement_id=req.id, contract_id=req.contract_id, incident_id=req.incident_id,
        kind=req.kind, submitted_by=ctx.principal.username, submitted_role=ctx.principal.role,
        value_num=inp.value_num, value_text=value_text, unit=inp.unit,
        source=inp.source or ctx.principal.username, source_kind="human",
        evidence_timestamp=observed, received_at=received,
        file_ref=inp.file_ref,
    )
    validate_item(item, req)
    current = decisive_item(ctx.session, req.id)
    if current is not None and observed < observed_at(current) and item.status != EvidenceStatus.REJECTED:
        # The newest observation decides a requirement. An older pass arriving later must not replace it
        # (a back-dated pass would hide a newer fail), so it is refused rather than stored. An older FAIL
        # arriving later is stored and decides (evidence.decisive_item): a contradicting result is never
        # turned away for its timestamp.
        raise ToolError(
            f"evidence observed at {observed.isoformat()} is older than the result that currently decides "
            f"'{req.key}' ({observed_at(current).isoformat()}); submit a new observation to correct it",
            code="out_of_order",
        )
    ctx.session.add(item)
    req.status = item.status
    ctx.session.add(req)
    if is_completion and contract is not None:
        ctx.session.flush()
        _record_completion(ctx, contract)
    window = get_active_window(ctx.session, contract) if contract is not None else None
    if item.status == EvidenceStatus.REJECTED and window is not None and window.stable_streak:
        # A failing result recorded during the window contradicts the stable cycles so far: they no longer
        # count, and the machine has to hold for a full window again after it.
        ctx.session.add(window)
        record_audit(ctx.session, type=AuditEventType.EVIDENCE_SUBMITTED, correlation_id=ctx.correlation_id,
                     actor="system", role=Role.SYSTEM,
                     summary=(f"Stable-cycle count reset from {window.stable_streak} to 0: '{req.key}' "
                              f"failed during the verification window ({item.conflict_reason})"),
                     incident_id=req.incident_id, contract_id=req.contract_id,
                     detail={"requirement": req.key, "streak_before": window.stable_streak,
                             "window": window.id})
        window.stable_streak = 0
    record_audit(ctx.session, type=AuditEventType.EVIDENCE_SUBMITTED, correlation_id=ctx.correlation_id,
                 actor=ctx.principal.username, role=ctx.principal.role,
                 summary=f"Evidence '{req.key}' submitted ({item.status.value}, {item.freshness_s}s old)",
                 incident_id=req.incident_id, contract_id=req.contract_id,
                 detail={"requirement": req.key, "valid": item.valid, "status": item.status.value,
                         "freshness_s": item.freshness_s, "conflict": item.conflict_reason})
    if item.status == EvidenceStatus.REJECTED:
        _contest_if_closed(ctx, req.incident_id, req.contract_id,
                           f"a failing '{req.key}' result ({item.conflict_reason})")
    ctx.session.flush()
    return ToolOutput(ok=item.valid, data={"status": item.status.value, "valid": item.valid,
                                           "freshness_s": item.freshness_s,
                                           "conflict_reason": item.conflict_reason},
                      source="human", ref=item.id, freshness_s=item.freshness_s)


def _h_record_approval(ctx: ToolContext) -> ToolOutput:
    inp: RecordApprovalInput = ctx.input
    req = ctx.session.get(ApprovalRequirement, inp.requirement_id)
    if req is None:
        raise ToolError("approval requirement not found", code="not_found")
    if ctx.principal.role != req.required_role:
        raise ToolError(
            f"approval requires role {req.required_role.value}, not {ctx.principal.role.value}",
            code="role_denied",
        )
    if req.key == "quality_release" and inp.decision == "approve":
        # A release has to rest on a passing result that exists when it is given.
        for ev_req in ctx.session.exec(
            select(EvidenceRequirement).where(EvidenceRequirement.contract_id == req.contract_id)
            .where(EvidenceRequirement.required_before == "quality_release")
        ).all():
            item = decisive_item(ctx.session, ev_req.id)
            if item is None or not (item.valid and item.status == EvidenceStatus.VALIDATED):
                state = "missing" if item is None else item.status.value
                raise ToolError(
                    f"cannot release quality: the latest {ev_req.key} result is {state}",
                    code="evidence_required",
                )
    decision = ApprovalDecision(
        tenant_id=ctx.principal.tenant_id, requirement_id=req.id, contract_id=req.contract_id,
        incident_id=req.incident_id, decided_by=ctx.principal.username, decided_role=ctx.principal.role,
        decision=inp.decision, reason=inp.reason, policy_ref=req.policy_ref,
        idempotency_key=ctx.idempotency_key or f"approval-{req.id}",
    )
    ctx.session.add(decision)
    req.status = ApprovalStatus.APPROVED if inp.decision == "approve" else ApprovalStatus.REJECTED
    ctx.session.add(req)
    record_audit(ctx.session, type=AuditEventType.APPROVAL_RECORDED, correlation_id=ctx.correlation_id,
                 actor=ctx.principal.username, role=ctx.principal.role,
                 summary=f"Approval '{req.key}' {req.status.value} by {ctx.principal.role.value}",
                 incident_id=req.incident_id, contract_id=req.contract_id,
                 detail={"approval": req.key, "decision": inp.decision, "reason": inp.reason,
                         "grants": req.grants, "denies": req.denies})
    if inp.decision == "reject":
        _contest_if_closed(ctx, req.incident_id, req.contract_id, f"a rejection of '{req.key}'")
    ctx.session.flush()
    return ToolOutput(data={"approval": req.key, "status": req.status.value}, source="human", ref=decision.id)


# A published decision is what the host MES shows as the incident's outcome, so it may only restate the
# workflow state the deterministic evaluator already produced. Nobody (agent or human) can announce a
# recovery ahead of it: that would be model- or user-controlled closure through the back door.
_DECISION_STATES: dict[str, frozenset[WorkflowState]] = {
    "verified_recovery": frozenset({WorkflowState.VERIFIED_RECOVERY}),
    "reopened": frozenset({WorkflowState.INCIDENT_REOPENED, WorkflowState.CONTINGENCY_AWAITING_APPROVAL,
                           WorkflowState.CONTINGENCY_IN_PROGRESS}),
    "escalated": frozenset({WorkflowState.ESCALATED}),
}


def _policy_publish_decision(ctx: ToolContext) -> tuple[bool, str]:
    inp: PublishDecisionInput = ctx.input
    incident = ctx.session.get(Incident, inp.incident_id)
    if incident is None:
        return False, "unknown incident"
    if inp.decision_type == "conditional":
        ok = incident.outcome_type == OutcomeType.CONDITIONAL
        return ok, ("conditional outcome recorded" if ok
                    else f"no conditional outcome recorded; incident is {incident.state.value}")
    allowed = _DECISION_STATES[inp.decision_type]
    if incident.state not in allowed:
        need = ", ".join(sorted(s.value for s in allowed))
        reason = f"'{inp.decision_type}' requires workflow state {need}; incident is {incident.state.value}"
        contract = (ctx.session.get(RecoveryContract, incident.current_contract_id)
                    if incident.current_contract_id else None)
        if contract is not None:
            ev = evaluate(ctx.session, contract)
            position = [f"{ev.stable_streak} of {ev.required_stable_cycles} stable cycles"]
            quality_pending = [c["key"] for c in ev.conditions
                               if c["kind"] == "QUALITY" and c["status"] != "PASSED"]
            if quality_pending:
                position.append("quality evidence pending: " + ", ".join(quality_pending))
            elif ev.awaiting_quality:
                position.append("quality release pending")
            if ev.blocked_keys:
                position.append("blocked on " + ", ".join(ev.blocked_keys))
            if ev.closure_blocks:
                position.append("closure blocked: " + "; ".join(ev.closure_blocks))
            reason += ". Evaluator: " + "; ".join(position)
        return False, reason
    return True, "decision matches workflow state"


def _h_publish_decision(ctx: ToolContext) -> ToolOutput:
    inp: PublishDecisionInput = ctx.input
    result = ctx.port.publish_recovery_decision(
        incident_id=inp.incident_id,
        decision={"type": inp.decision_type, "summary": inp.summary},
        correlation_id=ctx.correlation_id,
    )
    record_audit(ctx.session, type=AuditEventType.DECISION_PUBLISHED, correlation_id=ctx.correlation_id,
                 actor=ctx.principal.username, role=ctx.principal.role,
                 summary=f"Published recovery decision: {inp.decision_type}",
                 incident_id=inp.incident_id, detail={"decision_type": inp.decision_type, "ref": result.ref})
    ctx.session.flush()
    return ToolOutput(data={"published": inp.decision_type}, source="MesPort", ref=result.ref)


def _policy_reopen(ctx: ToolContext) -> tuple[bool, str]:
    incident = ctx.session.get(Incident, ctx.input.incident_id)
    if incident is None or incident.current_contract_id is None:
        return False, "no active contract"
    contract = ctx.session.get(RecoveryContract, incident.current_contract_id)
    result = evaluate(ctx.session, contract)
    if result.verdict != "violated":
        return False, "recovery is not in a violated state; reopening not permitted"
    return True, "violation confirmed"


def _h_reopen_incident(ctx: ToolContext) -> ToolOutput:
    from app.workflow.reopening import reopen_with_contingency

    incident = ctx.session.get(Incident, ctx.input.incident_id)
    contract = ctx.session.get(RecoveryContract, incident.current_contract_id)
    result = evaluate(ctx.session, contract)
    v2 = reopen_with_contingency(ctx.session, ctx.port, incident, contract,
                                 violated_keys=result.violated_keys,
                                 actor=ctx.principal.username, role=ctx.principal.role)
    return ToolOutput(data={"new_contract": v2.id, "violated": result.violated_keys},
                      source="workflow", ref=v2.id)


def derive_knowledge_candidate(session, incident: Incident) -> dict:
    """Derive a knowledge candidate's content from the incident's *own* facts (M-C).

    The lesson is built from the fault, the machine's model, which intervention failed vs. held, the
    replaced component, the relapse cycle (read from the first faulted observation), and the verified
    window — so it generalises to any machine/fault rather than being hardcoded to the Northstar
    F27 / CDX-220 / BR-6205 case. Returns the content-bearing ``KnowledgeCandidate`` fields.
    """
    interventions = session.exec(
        select(Intervention).where(Intervention.incident_id == incident.id)
        .order_by(Intervention.sequence)  # type: ignore[arg-type]
    ).all()

    # The contract whose verification passed binds the intervention that *held*; an earlier
    # (lower-sequence) intervention is the one that did not.
    contract = (session.get(RecoveryContract, incident.current_contract_id)
                if incident.current_contract_id else None)
    success = (session.get(Intervention, contract.intervention_id)
               if (contract and contract.intervention_id) else None)
    if success is None and interventions:
        success = interventions[-1]
    failed = next((i for i in interventions if success and i.sequence < success.sequence), None)

    machine = session.get(Machine, incident.machine_id)
    model = (machine.machine_model if machine else "") or ""
    component = (session.get(Component, success.component_id)
                 if (success and success.component_id) else None)

    fault = incident.fault_code or "the fault"
    required_stable = (int((contract.verification_window or {}).get("required_stable_cycles", 30))
                       if contract else 30)

    # Relapse cycle — read from the first observation that carried a fault, not assumed.
    observations = session.exec(
        select(RecoveryObservation).where(RecoveryObservation.incident_id == incident.id)
        .order_by(RecoveryObservation.cycle_index)  # type: ignore[arg-type]
    ).all()
    faulted = next((o for o in observations if o.fault_code), None)
    recurrence_cycle = faulted.cycle_index if faulted else None

    def _action(itv, default: str) -> str:
        if itv is None:
            return default
        return (itv.kind or "").replace("_", " ").strip() or (itv.title or default)

    failed_action = _action(failed, "the initial intervention")
    success_action = _action(success, "a follow-up intervention")
    root_cause = (component.kind if component else "") or "the affected component"
    remedy_noun = (component.name if component else "") or root_cause
    part_suffix = f" ({component.part_number})" if (component and component.part_number) else ""
    where = f"On {model} machines, " if model else ""

    if failed is not None:
        title = f"{fault} recurrence after {failed_action} → {success_action}"
        window_phrase = (f"within ~{recurrence_cycle} cycles " if recurrence_cycle is not None else "")
        lesson = (f"{where}{fault} recurrence {window_phrase}after a {failed_action} indicates "
                  f"{root_cause} degradation; replace the {remedy_noun}{part_suffix} and verify over "
                  f"{required_stable} stable cycles.")
    else:
        title = f"{fault} recovered by {success_action}"
        lesson = (f"{where}{fault} was recovered by {success_action}{part_suffix}; verify over "
                  f"{required_stable} stable cycles before closing the work order.")
    if not where:  # sentence now starts with the fault code — capitalise it
        lesson = lesson[:1].upper() + lesson[1:]

    conditions: dict = {"fault": incident.fault_code, "required_stable_cycles": required_stable}
    if recurrence_cycle is not None:
        conditions["recurrence_cycle"] = recurrence_cycle

    return {
        "title": title,
        "lesson": lesson,
        "component": (component.kind if component else "") or "",
        "applicable_models": [model] if model else [],
        "conditions": conditions,
        "supporting_evidence": [i.id for i in interventions],
        "failed_intervention": failed.id if failed else "",
        "successful_intervention": success.id if success else "",
    }


def _h_create_knowledge(ctx: ToolContext) -> ToolOutput:
    incident = ctx.session.get(Incident, ctx.input.incident_id)
    if incident is None:
        raise ToolError("incident not found", code="not_found")
    kc = KnowledgeCandidate(
        tenant_id=incident.tenant_id, plant_id=incident.plant_id, incident_id=incident.id,
        status=KnowledgeStatus.PENDING_REVIEW, reviewer_role=Role.QUALITY_ENGINEER,
        review_due=utcnow() + timedelta(days=30),
        **derive_knowledge_candidate(ctx.session, incident),
    )
    ctx.session.add(kc)
    record_audit(ctx.session, type=AuditEventType.KNOWLEDGE_CANDIDATE_CREATED,
                 correlation_id=ctx.correlation_id, actor=ctx.principal.username, role=ctx.principal.role,
                 summary="Knowledge candidate created — PENDING expert review (not approved guidance).",
                 incident_id=incident.id, detail={"status": kc.status.value})
    ctx.session.flush()
    return ToolOutput(data={"status": kc.status.value, "title": kc.title}, source="workflow", ref=kc.id)


def _policy_grant_debt(ctx: ToolContext) -> tuple[bool, str]:
    """A recovery debt may only be granted on an in-flight incident, with no active debt already, waiving
    conditions that exist and are *waivable* (never a relapse / quality / safety)."""
    from app.services.recovery_debt import active_debt, validate_waivable

    inp = ctx.input
    incident = ctx.session.get(Incident, inp.incident_id)
    if incident is None or incident.current_contract_id is None:
        return False, "no active contract for this incident"
    if incident.state in (WorkflowState.VERIFIED_RECOVERY, WorkflowState.ESCALATED, WorkflowState.CANCELLED):
        return False, f"cannot grant a recovery debt on a {incident.state.value} incident"
    if active_debt(ctx.session, incident) is not None:
        return False, "an active recovery debt already exists for this incident"
    contract = ctx.session.get(RecoveryContract, incident.current_contract_id)
    problems = validate_waivable(ctx.session, contract, inp.waived_condition_keys)
    if problems:
        return False, "; ".join(f"{p['key']}: {p['reason']}" for p in problems)
    return True, "waiver permitted"


def _h_grant_recovery_debt(ctx: ToolContext) -> ToolOutput:
    from app.domain.enums import RecoveryDebtStatus
    from app.domain.models import RecoveryDebt

    inp = ctx.input
    incident = ctx.session.get(Incident, inp.incident_id)
    contract = ctx.session.get(RecoveryContract, incident.current_contract_id)
    debt = RecoveryDebt(
        tenant_id=ctx.principal.tenant_id, plant_id=ctx.principal.plant_id,
        incident_id=incident.id, contract_id=contract.id, status=RecoveryDebtStatus.ACTIVE,
        waived_condition_keys=inp.waived_condition_keys, reason=inp.reason,
        restrictions=inp.restrictions, monitoring_requirement=inp.monitoring_requirement,
        follow_up=inp.follow_up, granted_by=ctx.principal.username, granted_role=ctx.principal.role,
        granted_at=utcnow(), expires_at=utcnow() + timedelta(minutes=inp.expires_in_minutes),
    )
    ctx.session.add(debt)
    record_audit(ctx.session, type=AuditEventType.RECOVERY_DEBT_GRANTED, correlation_id=ctx.correlation_id,
                 actor=ctx.principal.username, role=ctx.principal.role,
                 summary=(f"Recovery debt granted — conditional operation waiving "
                          f"{', '.join(inp.waived_condition_keys)} for {inp.expires_in_minutes} min."),
                 incident_id=incident.id, contract_id=contract.id,
                 detail={"debt_id": debt.id, "waived": inp.waived_condition_keys,
                         "restrictions": inp.restrictions, "expires_in_minutes": inp.expires_in_minutes,
                         "monitoring": inp.monitoring_requirement, "follow_up": inp.follow_up,
                         "reason": inp.reason})
    ctx.session.flush()
    return ToolOutput(data={"debt_id": debt.id, "status": debt.status.value,
                            "expires_at": debt.expires_at.isoformat()}, source="workflow", ref=debt.id)


# ── Registry ─────────────────────────────────────────────────────────────────
def _spec(name, action_class, roles, in_model, is_write, handler, summary, *, policy=None,
          requires_human=False) -> ToolSpec:
    return ToolSpec(name=name, action_class=action_class, allowed_roles=roles, input_model=in_model,
                    output_model=ToolOutput, is_write=is_write, handler=handler, summary=summary,
                    policy=policy, requires_human=requires_human)


_R = ActionClass.READ_ONLY
_A = ActionClass.REVERSIBLE_AUTOMATIC
_P = ActionClass.APPROVAL_REQUIRED

REGISTRY: dict[str, ToolSpec] = {
    "get_intervention_record": _spec("get_intervention_record", _R, READ_ROLES, InterventionInput, False, _h_get_intervention, "Read a recorded intervention."),
    "get_machine_recovery_metrics": _spec("get_machine_recovery_metrics", _R, READ_ROLES, MachineInput, False, _h_machine_metrics, "Machine metrics vs baseline."),
    "get_production_recovery_metrics": _spec("get_production_recovery_metrics", _R, READ_ROLES, OrderInput, False, _h_production_metrics, "Production metrics for an order."),
    "get_quality_status": _spec("get_quality_status", _R, READ_ROLES, QualityInput, False, _h_quality_status, "Quality hold status."),
    "get_active_production_order": _spec("get_active_production_order", _R, READ_ROLES, MachineInput, False, _h_active_order, "Active production order for a machine."),
    "get_affected_lots": _spec("get_affected_lots", _R, READ_ROLES, OrderInput, False, _h_affected_lots, "Lots affected by an order."),
    "get_worker_evidence": _spec("get_worker_evidence", _R, READ_ROLES, IncidentInput, False, _h_worker_evidence, "Human-submitted worker evidence."),
    "search_recovery_requirements": _spec("search_recovery_requirements", _R, READ_ROLES, SearchRequirementsInput, False, _h_search_requirements, "Filtered retrieval over manuals/policy."),
    "search_historical_interventions": _spec("search_historical_interventions", _R, READ_ROLES, IncidentInput, False, _h_search_historical, "Compare past interventions."),
    "request_missing_evidence": _spec("request_missing_evidence", _A, ALL_ROLES | {Role.AGENT}, RequestEvidenceInput, True, _h_request_evidence, "Create evidence requests."),
    "submit_evidence": _spec("submit_evidence", _A, TECH_ROLES | {Role.QUALITY_ENGINEER}, SubmitEvidenceInput, True, _h_submit_evidence, "Submit a measurement / result.", requires_human=True),
    "record_human_approval": _spec("record_human_approval", _P, APPROVER_ROLES, RecordApprovalInput, True, _h_record_approval, "Record a human approval/rejection.", requires_human=True),
    "publish_recovery_decision": _spec("publish_recovery_decision", _A, ALL_ROLES | {Role.AGENT}, PublishDecisionInput, True, _h_publish_decision, "Publish a recovery decision event (must match the workflow state).", policy=_policy_publish_decision),
    "reopen_incident": _spec("reopen_incident", _A, ALL_ROLES | {Role.AGENT}, ReopenInput, True, _h_reopen_incident, "Reopen + activate contingency (only when violated).", policy=_policy_reopen),
    "create_knowledge_candidate": _spec("create_knowledge_candidate", _A, ALL_ROLES | {Role.AGENT}, KnowledgeInput, True, _h_create_knowledge, "Create a PENDING-review knowledge candidate."),
    "grant_recovery_debt": _spec("grant_recovery_debt", _P, frozenset({Role.SUPERVISOR, Role.QUALITY_ENGINEER, Role.PLANT_ADMIN}), GrantRecoveryDebtInput, True, _h_grant_recovery_debt, "Grant a time-boxed conditional-recovery waiver (concession).", policy=_policy_grant_debt, requires_human=True),
}


def get_tool(name: str) -> ToolSpec | None:
    return REGISTRY.get(name)
