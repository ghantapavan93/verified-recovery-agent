"""The Agent Action Gateway pipeline.

    reasoning output → schema → identity → plant scope → role → risk class → policy →
    human-approval → idempotency → circuit-breaker → audit → execute → result validation → transition

Agent-proposed side effects (contract drafts, evidence, approvals, waivers, reopening, closure,
knowledge candidates, ``/api/tools/*``) flow through :func:`execute`; the other writes are role-checked
in their routes instead (``docs/KNOWN_LIMITATIONS.md``). Denials and executions are audited. A tool
failure marks its proposal ``failed`` and records a ``TOOL_EXECUTED`` (error) audit row — the failed
attempt is kept as evidence, by design. It never advances workflow state: ``execute`` itself never calls
``transition`` (the orchestrator transitions only *after* a successful ``execute`` returns), so a raised
failure means no state change happens.
"""

from __future__ import annotations

from typing import Optional

from pydantic import ValidationError
from sqlmodel import Session

from app import security_events
from app.auth import Principal
from app.config import get_settings
from app.db import run_after_rollback
from app.domain.base import utcnow
from app.domain.enums import ActionClass, AuditEventType, ToolStatus
from app.domain.models import (
    ActionProposal,
    ApprovalRequirement,
    EvidenceRequirement,
    Incident,
    Machine,
    ProductionOrder,
    RecoveryContract,
    SubmissionAttempt,
    ToolExecution,
)
from app.gateway import circuit, idempotency
from app.gateway.actions import PROHIBITED_ACTIONS, ToolContext, ToolError
from app.tools import REGISTRY
from app.tools.schemas import ToolOutput
from app.workflow.audit import record_audit

_settings = get_settings()


class GatewayError(Exception):
    def __init__(self, message: str, *, status_code: int = 400, code: str = "error", stage: str = ""):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.stage = stage


# Tool errors that mean "not now, in this state" (409) rather than "this request is malformed" (400).
_CONFLICT_CODES = frozenset({"role_mismatch", "role_denied", "out_of_order", "work_not_approved",
                             "work_not_completed", "evidence_required"})

# Tools through which a person reports a result or a decision that closure rests on. Every call to one that
# names a requirement leaves a SubmissionAttempt row, whatever becomes of it (ADR 0006, rule e).
SUBMISSION_TOOLS = frozenset({"submit_evidence", "record_human_approval"})


def record_attempt(session: Session, *, tool_name: str, principal: Optional[Principal], requirement_id,
                   incident_id: Optional[str], outcome: str, stage: str = "", code: str = "", ref: str = "",
                   after_rollback: bool = False) -> None:
    """Write the attempt now and, for a refusal or failure, again if the request rolls back."""
    if tool_name not in SUBMISSION_TOOLS or not isinstance(requirement_id, str) or not requirement_id:
        return
    at = utcnow()

    def _write(s: Session) -> None:
        s.add(SubmissionAttempt(
            tenant_id=principal.tenant_id if principal else _settings.tenant_id, incident_id=incident_id,
            requirement_id=requirement_id[:64], tool=tool_name, actor=principal.username if principal else "",
            role=principal.role.value if principal else "", plant_id=principal.plant_id if principal else "",
            at=at, outcome=outcome, stage=stage, code=code, ref=ref or ""))

    _write(session)
    if after_rollback:
        run_after_rollback(session, _write)

def _resolve_target_plant(session: Session, inp, incident_id: Optional[str]) -> Optional[str]:
    if incident_id:
        inc = session.get(Incident, incident_id)
        if inc:
            return inc.plant_id
    for attr, model, plant_attr in [
        ("machine_id", Machine, "plant_id"),
        ("order_id", ProductionOrder, "plant_id"),
        ("contract_id", RecoveryContract, "plant_id"),
    ]:
        val = getattr(inp, attr, None)
        if val:
            row = session.get(model, val)
            if row:
                return getattr(row, plant_attr)
    for attr, model in [("requirement_id", EvidenceRequirement), ("requirement_id", ApprovalRequirement)]:
        val = getattr(inp, attr, None)
        if val:
            row = session.get(model, val)
            if row:
                inc = session.get(Incident, row.incident_id)
                return inc.plant_id if inc else None
    return None


def _incident_of(session: Session, inp) -> Optional[str]:
    """The incident the tool's arguments act on, read from the arguments themselves."""
    direct = getattr(inp, "incident_id", None)
    if direct:
        return direct
    for model in (EvidenceRequirement, ApprovalRequirement):
        req_id = getattr(inp, "requirement_id", None)
        row = session.get(model, req_id) if req_id else None
        if row is not None:
            return row.incident_id
    contract_id = getattr(inp, "contract_id", None)
    contract = session.get(RecoveryContract, contract_id) if contract_id else None
    return contract.incident_id if contract is not None else None


def incident_for_call(session: Session, tool_name: str, raw_args: dict) -> Optional[str]:
    """The incident a tool call would act on, from its arguments, or None if they do not name one."""
    spec = REGISTRY.get(tool_name)
    if spec is None:
        return None
    try:
        return _incident_of(session, spec.input_model.model_validate(raw_args))
    except ValidationError:
        return None


def _deny(session: Session, *, correlation_id: str, principal: Principal, tool_name: str,
          incident_id: Optional[str], stage: str, reason: str, status_code: int = 403,
          extra: Optional[dict] = None, requirement_id: Optional[str] = None) -> None:
    def _record(s: Session) -> None:
        record_audit(s, type=AuditEventType.ACTION_DENIED, correlation_id=correlation_id,
                     actor=principal.username if principal else "unknown",
                     role=principal.role if principal else None,
                     summary=f"DENIED [{stage}] {tool_name}: {reason}",
                     incident_id=incident_id,
                     detail={"tool": tool_name, "stage": stage, "reason": reason, **(extra or {})})

    _record(session)
    # The raise below rolls the request back; keep the denial on record regardless.
    run_after_rollback(session, _record)
    record_attempt(session, tool_name=tool_name, principal=principal, requirement_id=requirement_id,
                   incident_id=incident_id, outcome="refused", stage=stage, code=stage, after_rollback=True)
    # First-class security event (detection stream) — classified by pipeline stage. A prohibited-action
    # attempt or a cross-plant attempt surfaces as 'critical'. Never changes the verdict; only records.
    security_events.emit_denial(stage=stage, tool=tool_name, reason=reason, principal=principal,
                                correlation_id=correlation_id)
    session.flush()
    raise GatewayError(reason, status_code=status_code, code="denied", stage=stage)


def _record_failure(session: Session, *, tool_name: str, correlation_id: str, principal: Principal,
                    incident_id: Optional[str], summary: str, detail: dict, counts: bool) -> None:
    """Audit a failed attempt, in this transaction and again after a rollback, so the audit trail never
    forgets it. ``counts`` is true only for a failure of the tool itself (an unexpected exception), which is
    also counted against the incident's breaker; a business-rule refusal is audited but never counted."""
    def _record(s: Session) -> None:
        if counts:
            circuit.on_failure(s, tool_name, incident_id)
        record_audit(s, type=AuditEventType.TOOL_EXECUTED, correlation_id=correlation_id,
                     actor=principal.username, role=principal.role, summary=summary,
                     incident_id=incident_id, detail=detail)

    _record(session)
    run_after_rollback(session, _record)
    record_attempt(session, tool_name=tool_name, principal=principal, requirement_id=detail.get("requirement_id"),
                   incident_id=incident_id, outcome="refused", stage="execute", code=str(detail.get("code", "")),
                   after_rollback=True)


def execute(
    session: Session,
    *,
    tool_name: str,
    raw_args: dict,
    principal: Principal,
    correlation_id: str,
    incident_id: Optional[str] = None,
    idempotency_key: Optional[str] = None,
    port=None,
    reasoning=None,
) -> ToolOutput:
    # ── risk class: hard-prohibited names never run, even if no such tool exists ──
    if tool_name in PROHIBITED_ACTIONS:
        _deny(session, correlation_id=correlation_id, principal=principal, tool_name=tool_name,
              incident_id=incident_id, stage="risk_class",
              reason="prohibited action class (physical/safety control is never permitted)")

    spec = REGISTRY.get(tool_name)
    if spec is None:
        raise GatewayError(f"unknown tool '{tool_name}'", status_code=404, code="unknown_tool")
    if spec.action_class == ActionClass.PROHIBITED:
        _deny(session, correlation_id=correlation_id, principal=principal, tool_name=tool_name,
              incident_id=incident_id, stage="risk_class", reason="tool is PROHIBITED")

    # ── 1. schema validation ──────────────────────────────────────────────────
    try:
        inp = spec.input_model.model_validate(raw_args)
    except ValidationError as e:
        record_attempt(session, tool_name=tool_name, principal=principal,
                       requirement_id=(raw_args or {}).get("requirement_id"), incident_id=incident_id,
                       outcome="refused", stage="schema", code="schema", after_rollback=True)
        raise GatewayError(f"invalid arguments: {e.errors()}", status_code=422, code="schema",
                           stage="schema") from e
    # The incident the call is audited, locked and rate-limited under must be the one its arguments act on.
    # A caller-supplied incident_id that disagrees with the arguments would put the audit trail, the breaker
    # and the attempt ledger on the wrong mission.
    acts_on = _incident_of(session, inp)
    if incident_id and acts_on and acts_on != incident_id:
        raise GatewayError(f"the arguments act on incident {acts_on}, not {incident_id}", status_code=422,
                           code="schema", stage="schema")
    incident_id = incident_id or acts_on
    subject = {"requirement_id": getattr(inp, "requirement_id", None)}
    rid = subject["requirement_id"]

    proposal = ActionProposal(
        tenant_id=_settings.tenant_id, plant_id=principal.plant_id if principal else _settings.plant_id,
        incident_id=incident_id, correlation_id=correlation_id,
        proposed_by=principal.username if principal else "unknown", tool_name=tool_name,
        action_class=spec.action_class, args=raw_args, idempotency_key=idempotency_key or "",
        status="proposed", risk_reason=spec.summary,
    )
    session.add(proposal)
    session.flush()
    record_audit(session, type=AuditEventType.ACTION_PROPOSED, correlation_id=correlation_id,
                 actor=proposal.proposed_by, role=principal.role if principal else None,
                 summary=f"Proposed {tool_name} [{spec.action_class.value}]", incident_id=incident_id,
                 detail={"tool": tool_name, "class": spec.action_class.value})

    # ── 2. identity ───────────────────────────────────────────────────────────
    if principal is None:
        _deny(session, correlation_id=correlation_id, principal=principal, tool_name=tool_name, requirement_id=rid,
              incident_id=incident_id, stage="identity", reason="no authenticated principal",
              status_code=401)

    # ── 3. plant scope ────────────────────────────────────────────────────────
    target_plant = _resolve_target_plant(session, inp, incident_id)
    if target_plant and target_plant != principal.plant_id:
        _deny(session, correlation_id=correlation_id, principal=principal, tool_name=tool_name, requirement_id=rid,
              incident_id=incident_id, stage="plant_scope",
              reason=f"principal plant {principal.plant_id} may not act on {target_plant}")

    # ── 4. role authorization ─────────────────────────────────────────────────
    if principal.role not in spec.allowed_roles:
        _deny(session, correlation_id=correlation_id, principal=principal, tool_name=tool_name, requirement_id=rid,
              incident_id=incident_id, stage="role",
              reason=f"role {principal.role.value} not permitted for {tool_name}")

    # ── 5. risk classification (record) ───────────────────────────────────────
    record_audit(session, type=AuditEventType.ACTION_CLASSIFIED, correlation_id=correlation_id,
                 actor=proposal.proposed_by, role=principal.role,
                 summary=f"Classified {tool_name} as {spec.action_class.value}", incident_id=incident_id)

    # ── 6. policy validation ──────────────────────────────────────────────────
    ctx = ToolContext(session=session, port=port, reasoning=reasoning, principal=principal,
                      correlation_id=correlation_id, incident_id=incident_id, input=inp,
                      idempotency_key=idempotency_key)
    if spec.policy is not None:
        ok, reason = spec.policy(ctx)
        if not ok:
            _deny(session, correlation_id=correlation_id, principal=principal, tool_name=tool_name, requirement_id=rid,
                  incident_id=incident_id, stage="policy", reason=reason, status_code=409)

    # ── 7. human-approval validation ──────────────────────────────────────────
    if (spec.requires_human or spec.action_class == ActionClass.APPROVAL_REQUIRED) and not principal.is_human:
        _deny(session, correlation_id=correlation_id, principal=principal, tool_name=tool_name, requirement_id=rid,
              incident_id=incident_id, stage="human_approval",
              reason="this action requires a human principal")

    # ── 8. idempotency (writes) ───────────────────────────────────────────────
    # A key replays only the request it was first used for: same tool, caller, incident and arguments.
    # Reusing it for anything else is refused; replaying another tool's result as success would tell the
    # caller an action happened that never ran.
    idem_scope = idempotency.scope_for(tool_name=tool_name, principal=principal.username,
                                       incident_id=incident_id, args=ctx.input.model_dump(mode="json"))
    if spec.is_write and idempotency_key:
        prior = idempotency.lookup(session, principal=principal.username, tool_name=tool_name,
                                   key=idempotency_key)
        if prior is not None:
            if prior.scope != idem_scope:
                _deny(session, correlation_id=correlation_id, principal=principal, tool_name=tool_name, requirement_id=rid,
                      incident_id=incident_id, stage="idempotency",
                      reason="idempotency key already used for a different request", status_code=409)
            # Audited: the request reached the tool and was answered with its recorded result. A replay is
            # neutral for closure (ADR 0006, rule e): it neither records a new result nor clears a hold.
            record_attempt(session, tool_name=tool_name, principal=principal, requirement_id=rid,
                           incident_id=incident_id, outcome="replay", stage="idempotency", ref=prior.result_ref)
            record_audit(session, type=AuditEventType.TOOL_EXECUTED, correlation_id=correlation_id,
                         actor=principal.username, role=principal.role,
                         summary=f"Replayed {tool_name} (same request; recorded result returned)",
                         incident_id=incident_id,
                         detail={"tool": tool_name, "ref": prior.result_ref, "source": "idempotent-replay",
                                 **subject})
            session.flush()
            return ToolOutput(ok=True, data=prior.detail, source="idempotent-replay", ref=prior.result_ref)

    # ── 9. circuit breaker ────────────────────────────────────────────────────
    allowed, cb_reason = circuit.allow(session, tool_name, incident_id)
    if not allowed:
        # Recorded with what it would have acted on: closure holds until the same role's next attempt on the
        # requirement is recorded (ADR 0006, rule e).
        _deny(session, correlation_id=correlation_id, principal=principal, tool_name=tool_name, requirement_id=rid,
              incident_id=incident_id, stage="circuit_breaker", reason=cb_reason, status_code=503,
              extra=subject)

    # ── 10/11. execute ────────────────────────────────────────────────────────
    texec = ToolExecution(
        tenant_id=_settings.tenant_id, proposal_id=proposal.id, incident_id=incident_id,
        correlation_id=correlation_id, tool_name=tool_name, actor=principal.username,
        role=principal.role, input_data=raw_args, started_at=utcnow(),
    )
    try:
        with session.begin_nested():  # savepoint: a handler's partial writes roll back atomically on failure
            out: ToolOutput = spec.handler(ctx)
    except ToolError as e:
        texec.status = ToolStatus.ERROR
        texec.error_type = e.code
        texec.finished_at = utcnow()
        session.add(texec)
        proposal.status = "failed"
        session.add(proposal)
        _record_failure(session, tool_name=tool_name, correlation_id=correlation_id, principal=principal,
                        incident_id=incident_id, summary=f"{tool_name} failed: {e}",
                        detail={"tool": tool_name, "error": str(e), "code": e.code, **subject}, counts=False)
        session.flush()
        raise GatewayError(str(e), status_code=409 if e.code in _CONFLICT_CODES else 400,
                           code=e.code, stage="execute") from e
    except Exception as e:  # unexpected — record the failed attempt, resolve the proposal, do not transition
        texec.status = ToolStatus.ERROR
        texec.error_type = type(e).__name__
        texec.finished_at = utcnow()
        session.add(texec)
        proposal.status = "failed"      # never leave a write proposal stuck in "proposed"
        session.add(proposal)
        _record_failure(session, tool_name=tool_name, correlation_id=correlation_id, principal=principal,
                        incident_id=incident_id, summary=f"{tool_name} errored: {type(e).__name__}",
                        detail={"tool": tool_name, "error": str(e), "code": "internal", **subject}, counts=True)
        session.flush()
        raise GatewayError(f"tool execution error: {e}", status_code=500, code="internal",
                           stage="execute") from e

    # ── 12. result validation ─────────────────────────────────────────────────
    out = spec.output_model.model_validate(out.model_dump())
    circuit.on_success(session, tool_name, incident_id)

    # ── 13. persist execution + idempotency ───────────────────────────────────
    texec.status = ToolStatus.SUCCESS if out.ok else ToolStatus.ERROR
    texec.output_data = out.model_dump(mode="json")
    texec.data_source = out.source
    texec.data_timestamp = out.data_timestamp
    texec.freshness_s = out.freshness_s
    texec.idempotency_key = idempotency_key
    texec.finished_at = utcnow()
    texec.duration_ms = int((texec.finished_at - texec.started_at).total_seconds() * 1000)
    session.add(texec)

    if spec.is_write and idempotency_key:
        idempotency.remember(session, principal=principal.username, tool_name=tool_name, key=idempotency_key,
                             scope=idem_scope, result_ref=out.ref or "", detail=out.data)
    record_attempt(session, tool_name=tool_name, principal=principal, requirement_id=rid, incident_id=incident_id,
                   outcome="recorded", stage="execute", ref=out.ref or "")

    proposal.status = "executed"
    session.add(proposal)
    record_audit(session, type=AuditEventType.TOOL_EXECUTED, correlation_id=correlation_id,
                 actor=principal.username, role=principal.role,
                 summary=f"Executed {tool_name} ({texec.status.value})", incident_id=incident_id,
                 detail={"tool": tool_name, "ref": out.ref, "source": out.source, **subject})
    session.flush()
    return out
