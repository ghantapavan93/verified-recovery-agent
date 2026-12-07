"""Recovery orchestrator — the durable workflow's high-level operations.

State transitions are the workflow's own responsibility (audited via the state machine). Every
*operational side effect* (request evidence, submit evidence, record approval, reopen, publish,
create knowledge) is routed through the Agent Action Gateway so it is authorised, classified,
idempotent, and audited.
"""

from __future__ import annotations

import hashlib
import json
from typing import Optional

from sqlmodel import Session, select

from app.adapters.mes_port import MesPort
from app.adapters.synthetic import SyntheticMesPort
from app.agent.graph import RecoveryAgentGraph
from app.agent.trace import latest_confidence
from app.auth import Principal, agent_principal
from app.domain.base import utcnow
from app.domain.enums import (
    ApprovalStatus,
    AuditEventType,
    InterventionStatus,
    LotDisposition,
    Role,
    Severity,
    WorkflowState,
)
from app.domain.models import (
    AgentReasoningTrace,
    ApprovalDecision,
    ApprovalRequirement,
    Incident,
    Intervention,
    InventoryPart,
    MaterialLot,
    RecoveryContract,
    Technician,
)
from app.gateway import execute as gateway_execute
from app.reasoning import get_reasoning_provider
from app.seed.northstar import IDS
from app.services import cycle_engine
from app.services import notifications as notify
from app.services.evaluator import EvaluationResult, evaluate
from app.services.evidence import completion_text, items_newest_first, missing_required
from app.services.policy import should_escalate, should_reopen
from app.services.windows import open_window
from app.workflow.audit import record_audit
from app.workflow.contract_builder import persist_contract
from app.workflow.state_machine import transition


def _default_key(kind: str, requirement_id: str, *parts) -> str:
    """Idempotency key for a human submission when the caller supplies none.

    It covers the submitted content and the last different result on the requirement, so a network
    retry of the same submission is de-duplicated, but a corrected value, a changed decision, or the
    same value submitted again after a different result (pass, fail, pass) is a new submission. (A key of
    only requirement + user made a corrected measurement replay the first result forever; a key of
    content alone made a re-inspection that passed again replay the first pass and leave the fail
    deciding.)
    """
    digest = hashlib.sha256(json.dumps(parts, default=str).encode()).hexdigest()[:16]
    return f"{kind}-{requirement_id}-{digest}"


def _last_different_evidence(session: Session, requirement_id: str, value_num, value_text, unit) -> Optional[str]:
    """The newest earlier item whose content differs from this submission.

    Part of the default key: a retry of the same submission finds the same item and replays, while the
    same value submitted again after a different result (pass, fail, pass) finds the fail and is new.
    """
    submitted = (value_num, value_text or "", unit or "")
    for it in items_newest_first(session, requirement_id):
        if (it.value_num, it.value_text or "", it.unit or "") != submitted:
            return it.id
    return None


def _last_different_decision(session: Session, requirement_id: str, decision: str, reason: str) -> Optional[str]:
    """The newest earlier decision that differs from this one (same reasoning as the evidence key)."""
    for d in session.exec(
        select(ApprovalDecision).where(ApprovalDecision.requirement_id == requirement_id)
        .order_by(ApprovalDecision.decided_at.desc())  # type: ignore[attr-defined]
    ).all():
        if (d.decision, d.reason or "") != (decision, reason or ""):
            return d.id
    return None


def _lost_since_recorded(session: Session, requirement_id: str, username: str) -> Optional[int]:
    """The newest attempt by this person on the requirement that was lost (not recorded, not a replay, not
    refused for its own content) after their last recorded one, if any.

    Part of the default key. After a result was lost, the same person submitting the same content as their
    last recorded result is a new submission, not a replay of that older result: a replay never clears the
    hold the lost attempt placed on closure (ADR 0006, rule e), so without this the person could not lift it.
    Once the new submission is recorded, a retry of it no longer sees the lost attempt and replays as usual.
    """
    from app.domain.models import SubmissionAttempt
    from app.services.closure_invariant import CONTENT_REFUSALS

    lost: Optional[int] = None
    for a in session.exec(
        select(SubmissionAttempt).where(SubmissionAttempt.requirement_id == requirement_id)
        .where(SubmissionAttempt.actor == username)
        .order_by(SubmissionAttempt.at, SubmissionAttempt.id)  # type: ignore[arg-type]
    ).all():
        if a.outcome == "recorded":
            lost = None
        elif a.outcome == "refused" and a.code not in CONTENT_REFUSALS:
            lost = a.id
    return lost


class WorkflowError(Exception):
    def __init__(self, message: str, *, code: str = "workflow_error", status_code: int = 409):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


class RecoveryService:
    def __init__(self, session: Session, *, port: Optional[MesPort] = None, reasoning=None):
        self.session = session
        self.port = port or SyntheticMesPort(session)
        self.reasoning = reasoning or get_reasoning_provider()

    # ── helpers ───────────────────────────────────────────────────────────────
    def _agent(self, incident: Incident) -> Principal:
        return agent_principal(incident.plant_id, incident.tenant_id)

    def _contract(self, incident: Incident) -> RecoveryContract:
        c = self.session.get(RecoveryContract, incident.current_contract_id)
        if c is None:
            raise WorkflowError("incident has no active contract")
        return c

    def _current_intervention(self, incident: Incident) -> Intervention:
        itvs = self.session.exec(
            select(Intervention).where(Intervention.incident_id == incident.id)
            .order_by(Intervention.sequence.desc())  # type: ignore[attr-defined]
        ).all()
        if not itvs:
            raise WorkflowError("no intervention to verify")
        return itvs[0]

    def _gw(self, incident, tool, args, principal, *, idem=None):
        return gateway_execute(
            self.session, tool_name=tool, raw_args=args, principal=principal,
            correlation_id=incident.correlation_id, incident_id=incident.id,
            idempotency_key=idem, port=self.port, reasoning=self.reasoning,
        )

    def _graph(self) -> RecoveryAgentGraph:
        return RecoveryAgentGraph(self.session, port=self.port, reasoning=self.reasoning)

    def _incident_id_for(self, alert_id: str) -> str:
        """``INC-{numeric suffix}`` when that ID is free, so the seeded demo IDs stay readable. Two
        sources can share a suffix (``MON-A-100`` and ``MON-B-100``), and an alert can share one with
        an existing incident; then the ID gains a digest of the full alert id instead of colliding on
        the primary key."""
        readable = f"INC-{alert_id.split('-')[-1]}"
        if self.session.get(Incident, readable) is None:
            return readable
        digest = hashlib.sha256(alert_id.encode("utf-8")).hexdigest()
        for width in (8, 16, 64):
            candidate = f"{readable}-{digest[:width]}"
            if self.session.get(Incident, candidate) is None:
                return candidate
        raise WorkflowError(f"no free incident id for alert {alert_id}")

    # ── front of the loop: upstream alert → triage → proposed intervention ──────────
    def triage_from_alert(self, alert) -> Incident:
        """Ingest an upstream alert, run the agent's triage/diagnosis, and create an incident with a
        *proposed* intervention awaiting human acceptance. Idempotent on the alert id."""
        dedupe = f"alert-{alert.id}"
        existing = self.session.exec(
            select(Incident).where(Incident.dedupe_key == dedupe)
        ).first()
        if existing is not None:
            return existing  # idempotent: one alert → one incident

        from app.domain.models import Machine

        machine = self.session.get(Machine, alert.machine_id)
        try:
            severity = Severity(alert.severity)
        except ValueError:
            severity = Severity.S2
        incident = Incident(
            id=self._incident_id_for(alert.id),
            tenant_id=machine.tenant_id,
            plant_id=machine.plant_id,
            machine_id=alert.machine_id,
            order_id=alert.order_id,
            correlation_id=f"cor-{alert.id}",
            dedupe_key=dedupe,
            source_event_id=alert.id,
            origin_alert_id=alert.id,
            title=f"{machine.name} fault {alert.fault_code or ''} (alert {alert.id})".strip(),
            severity=severity,
            state=WorkflowState.ALERT_TRIAGED,
            fault_code=alert.fault_code,
            opened_at=utcnow(),
        )
        self.session.add(incident)
        self.session.flush()
        record_audit(self.session, type=AuditEventType.ALERT_INGESTED,
                     correlation_id=incident.correlation_id, actor=self.reasoning.id, role=Role.AGENT,
                     summary=f"Ingested upstream alert {alert.id} → incident {incident.id}",
                     incident_id=incident.id, plant_id=incident.plant_id,
                     detail={"alert_id": alert.id, "kind": alert.kind})

        # Agent triages + proposes (records its reasoning trace).
        diagnosis = self._graph().triage(incident, alert)
        rec = diagnosis["recommended_intervention"]
        proposal = Intervention(
            tenant_id=incident.tenant_id, plant_id=incident.plant_id, incident_id=incident.id,
            machine_id=incident.machine_id, component_id=rec.get("component_id"),
            sequence=1, kind=rec["kind"], title=rec["title"], description=rec["description"],
            hypothesis=rec.get("hypothesis", ""), status=InterventionStatus.PROPOSED,
            proposed_at=utcnow(),
        )
        self.session.add(proposal)
        self.session.flush()
        transition(self.session, incident, WorkflowState.INTERVENTION_PROPOSED,
                   actor=self.reasoning.id, role=Role.AGENT,
                   reason=f"agent proposed: {rec['title']}")
        record_audit(self.session, type=AuditEventType.DIAGNOSIS_PROPOSED,
                     correlation_id=incident.correlation_id, actor=self.reasoning.id, role=Role.AGENT,
                     summary=f"Diagnosis proposed: {rec['title']} (awaiting human acceptance)",
                     incident_id=incident.id, detail={"diagnosis": diagnosis},
                     model_version=self.reasoning.id, prompt_version=self.reasoning.prompt_version)
        self.port.acknowledge_alert(alert.id, incident_id=incident.id)
        notify.dispatch(self.session, to_role=Role.SUPERVISOR, kind="diagnosis_proposed",
                        title=f"Diagnosis ready for {incident.id}",
                        body=f"The agent triaged {alert.id} and proposed {rec['title']}. Your acceptance is needed.",
                        incident=incident, action_path=f"/missions/{incident.id}?tab=diagnosis")
        self.session.flush()
        return incident

    def accept_diagnosis(self, incident: Incident, principal: Principal) -> None:
        """A human (supervisor) accepts the agent's diagnosis; the proposed intervention is recorded.
        The agent never accepts its own diagnosis — this is the human-in-the-loop gate."""
        if incident.state != WorkflowState.INTERVENTION_PROPOSED:
            raise WorkflowError(f"cannot accept diagnosis from state {incident.state.value}")
        intervention = self._current_intervention(incident)
        tech = self.session.get(Technician, IDS["tech_lang"])
        intervention.technician_id = tech.id if tech else None
        # Accepting the diagnosis approves the work; it does not finish it. The intervention is completed
        # when the technician's completion sign-off confirms it (tools/registry._record_completion).
        intervention.status = InterventionStatus.IN_PROGRESS
        self.session.add(intervention)
        transition(self.session, incident, WorkflowState.INTERVENTION_RECORDED,
                   actor=principal.username, role=principal.role,
                   reason="supervisor accepted diagnosis; intervention recorded")
        record_audit(self.session, type=AuditEventType.DIAGNOSIS_ACCEPTED,
                     correlation_id=incident.correlation_id, actor=principal.username, role=principal.role,
                     summary=f"Diagnosis accepted; {intervention.title} recorded",
                     incident_id=incident.id)
        self.session.flush()

    # ── operations ────────────────────────────────────────────────────────────
    def draft_contract(self, incident: Incident, *, requested_by: Optional[Principal] = None) -> RecoveryContract:
        if incident.state != WorkflowState.INTERVENTION_RECORDED:
            raise WorkflowError(f"cannot draft from state {incident.state.value}")
        intervention = self._current_intervention(incident)
        # Run the bounded agent graph: perceive→retrieve→hypothesize→draft→self_critique→decide.
        # It records an inspectable reasoning trace; the deterministic evaluator stays authoritative.
        draft = self._graph().draft(incident, intervention)
        spec = draft.spec
        contract = persist_contract(self.session, incident, spec, drafted_by=self.reasoning.id)
        contract.status = "draft"
        # Backfill the contract id onto the draft-phase traces (recorded before the contract existed).
        for t in self.session.exec(
            select(AgentReasoningTrace)
            .where(AgentReasoningTrace.incident_id == incident.id)
            .where(AgentReasoningTrace.contract_id.is_(None))  # type: ignore[union-attr]
        ).all():
            t.contract_id = contract.id
            self.session.add(t)
        transition(self.session, incident, WorkflowState.RECOVERY_CONTRACT_DRAFTED,
                   actor=self.reasoning.id, role=Role.AGENT,
                   reason=f"contract {contract.contract_no} v{contract.version} drafted")
        record_audit(self.session, type=AuditEventType.CONTRACT_DRAFTED,
                     correlation_id=incident.correlation_id, actor=self.reasoning.id, role=Role.AGENT,
                     summary=f"Drafted recovery contract {contract.contract_no} v{contract.version}",
                     incident_id=incident.id, contract_id=contract.id,
                     detail={"requested_by": requested_by.username if requested_by else None,
                             "requested_by_role": requested_by.role.value if requested_by else None},
                     model_version=self.reasoning.id, prompt_version=self.reasoning.prompt_version)
        # Agent requests the missing required evidence (through the gateway).
        self._gw(incident, "request_missing_evidence", {"contract_id": contract.id},
                 self._agent(incident), idem=f"req-evi-{contract.id}")
        notify.dispatch(self.session, to_role=Role.SUPERVISOR, kind="approval_required",
                        title=f"Review recovery contract {contract.contract_no}",
                        body="The agent drafted the recovery conditions. Review and approve to begin monitoring.",
                        incident=incident, action_path=f"/missions/{incident.id}?tab=contract")
        notify.dispatch(self.session, to_role=Role.TECHNICIAN, kind="evidence_required",
                        title=f"Evidence required for {incident.id}",
                        body="Submit the post-intervention measurement and completion sign-off.",
                        incident=incident, action_path=f"/missions/{incident.id}?tab=evidence")
        self.session.flush()
        return contract

    def review_contract(self, incident: Incident, principal: Principal) -> None:
        transition(self.session, incident, WorkflowState.RECOVERY_CONTRACT_REVIEWED,
                   actor=principal.username, role=principal.role, reason="contract reviewed")
        transition(self.session, incident, WorkflowState.AWAITING_REQUIRED_EVIDENCE,
                   actor=principal.username, role=principal.role, reason="awaiting required evidence")
        self.session.flush()

    def submit_evidence(self, incident: Incident, principal: Principal, *, requirement_id: str,
                        value_num=None, value_text="", unit="", source="", evidence_timestamp=None,
                        file_ref=None, completed=None, notes="", idem=None):
        args = {
            "requirement_id": requirement_id, "value_num": value_num, "value_text": value_text,
            "unit": unit, "source": source,
            "evidence_timestamp": evidence_timestamp.isoformat() if evidence_timestamp else None,
            "file_ref": file_ref,
        }
        # A completion sign-off is stored as text built from the confirmation; the key compares that text.
        stored_text = value_text
        if completed is not None:
            args.update(completed=completed, notes=notes)
            stored_text = completion_text(completed, notes) if isinstance(completed, bool) else value_text
        return self._gw(incident, "submit_evidence", args, principal,
                        idem=idem or _default_key("evi", requirement_id, principal.username,
                                                value_num, stored_text, unit, source,
                                                evidence_timestamp.isoformat() if evidence_timestamp else None,
                                                _last_different_evidence(self.session, requirement_id,
                                                                         value_num, stored_text, unit),
                                                _lost_since_recorded(self.session, requirement_id,
                                                                     principal.username)))

    def record_approval(self, incident: Incident, principal: Principal, *, requirement_id: str,
                        decision="approve", reason="", idem=None):
        return self._gw(incident, "record_human_approval", {
            "requirement_id": requirement_id, "decision": decision, "reason": reason,
        }, principal, idem=idem or _default_key("appr", requirement_id, principal.username, decision, reason,
                                                _last_different_decision(self.session, requirement_id,
                                                                         decision, reason),
                                                _lost_since_recorded(self.session, requirement_id,
                                                                     principal.username)))

    def start_monitoring(self, incident: Incident, principal: Optional[Principal] = None) -> None:
        """Open the first verification window. ``principal`` is who asked; without one (headless runs,
        tests) the transitions are recorded as the system's."""
        contract = self._contract(incident)
        missing = missing_required(self.session, contract.id, "monitoring")
        if missing:
            raise WorkflowError(
                f"cannot start monitoring: missing evidence {[m.key for m in missing]}",
                code="missing_evidence",
            )
        review = self.session.exec(
            select(ApprovalRequirement).where(ApprovalRequirement.contract_id == contract.id)
            .where(ApprovalRequirement.key == "contract_review")
        ).first()
        if review is not None and review.status != ApprovalStatus.APPROVED:
            raise WorkflowError("cannot start monitoring: recovery contract not approved",
                                code="approval_required")
        from app.domain.models import Machine

        m = self.session.get(Machine, incident.machine_id)
        actor, role = (principal.username, principal.role) if principal else ("system", Role.SYSTEM)
        transition(self.session, incident, WorkflowState.READY_FOR_MONITORING,
                   actor=actor, role=role, reason="evidence + approval satisfied")
        transition(self.session, incident, WorkflowState.MONITORING_RECOVERY,
                   actor=actor, role=role, reason="recovery monitoring started")
        contract.status = "active"
        self.session.add(contract)
        open_window(self.session, incident_id=incident.id, contract=contract, sequence=1,
                    required_stable_cycles=max(10, int((contract.verification_window or {}).get(
                        "required_stable_cycles", 30))), baseline=m.baseline)
        self.session.flush()

    def advance(self, incident: Incident, n: int = 1) -> dict:
        contract = self._contract(incident)
        if incident.state != WorkflowState.MONITORING_RECOVERY:
            raise WorkflowError(f"cannot advance cycles from state {incident.state.value}")
        graph = self._graph()
        cycles = []
        outcome = "monitoring"
        last_result = None
        last_cycle = None
        for _ in range(n):
            try:
                _obs, result = cycle_engine.advance_cycle(self.session, self.port, contract)
            except cycle_engine.ConcurrentAdvance as exc:
                raise WorkflowError(str(exc), code="concurrent_update") from exc
            last_result, last_cycle = result, _obs.cycle_index
            cycles.append({"cycle": _obs.cycle_index, "verdict": result.verdict,
                           "stable_streak": result.stable_streak, "fault": _obs.fault_code,
                           "vibration": _obs.vibration, "temperature": _obs.temperature,
                           "cycle_time": _obs.cycle_time})
            if result.verdict == "violated" and should_reopen(contract, result):
                # Agent reflects (reasoning) *before* the gateway acts.
                graph.observe(incident, contract, result, cycle=_obs.cycle_index)
                # Policy: after enough failures, escalate to plant supervision instead of looping.
                if should_escalate(incident, contract, result):
                    self.escalate(incident, reason="recovery failed repeatedly")
                    outcome = "escalated"
                    break
                self._gw(incident, "reopen_incident", {"incident_id": incident.id},
                         self._agent(incident), idem=f"reopen-{incident.id}-{incident.reopened_count}")
                self.session.refresh(incident)
                notify.dispatch(self.session, to_role=Role.SUPERVISOR, kind="reopened",
                                title=f"Incident {incident.id} reopened",
                                body="Recovery was not proven — the fault recurred. A contingency needs your approval.",
                                incident=incident,
                                action_path=f"/missions/{incident.id}?tab=contingency")
                outcome = "reopened"
                break
            if result.verdict == "verified":
                graph.observe(incident, contract, result, cycle=_obs.cycle_index)
                self.finalize(incident)
                # finalize applies the comparable-conditions ceiling: it may certify VERIFIED or, when
                # conditions aren't comparable, block closure → INSUFFICIENT_EVIDENCE. Reflect the real state.
                outcome = "verified" if incident.state == WorkflowState.VERIFIED_RECOVERY else "insufficient_evidence"
                break
        if outcome == "monitoring" and last_result is not None:
            graph.observe(incident, contract, last_result, cycle=last_cycle)
        self.session.flush()
        return {"outcome": outcome, "cycles": cycles, "state": incident.state.value,
                "closure_blocks": last_result.closure_blocks if last_result is not None else [],
                "confidence": latest_confidence(self.session, incident.id)}

    def approve_contingency(self, incident: Incident, principal: Principal) -> None:
        contract = self._contract(incident)
        req = self.session.exec(
            select(ApprovalRequirement).where(ApprovalRequirement.contract_id == contract.id)
            .where(ApprovalRequirement.key == "release_contingency")
        ).first()
        if req is None:
            raise WorkflowError("no contingency approval requirement")
        self.record_approval(incident, principal, requirement_id=req.id,
                             reason="release bearing-replacement contingency")
        # Apply grants: reserve bearing, assign technician, mark intervention in progress.
        part = self.session.exec(
            select(InventoryPart).where(InventoryPart.part_number == IDS["bearing_part"])
        ).first()
        if part is not None:
            part.reserved += 1
            self.session.add(part)
        contingency = self._current_intervention(incident)
        tech = self.session.get(Technician, IDS["tech_ortiz"])
        contingency.technician_id = tech.id if tech else None
        contingency.status = InterventionStatus.IN_PROGRESS
        self.session.add(contingency)
        transition(self.session, incident, WorkflowState.CONTINGENCY_IN_PROGRESS,
                   actor=principal.username, role=principal.role,
                   reason="contingency approved; bearing reserved; technician assigned")
        self.session.flush()

    def complete_contingency(self, incident: Incident, principal: Optional[Principal] = None) -> None:
        contract = self._contract(incident)
        missing = missing_required(self.session, contract.id, "monitoring")
        if missing:
            raise WorkflowError(
                f"cannot complete contingency: missing evidence {[m.key for m in missing]}",
                code="missing_evidence",
            )
        from app.domain.models import Machine

        m = self.session.get(Machine, incident.machine_id)
        # Reset the machine's live readings to baseline-ish before the 2nd window starts.
        m.live = {**m.baseline, "vibration": m.baseline.get("vibration_mm_s"),
                  "temperature": m.baseline.get("temp_c"), "cycle_time": m.baseline.get("cycle_time_s"),
                  "scrap_pct": m.baseline.get("scrap_pct"), "fault_code": None,
                  "at": utcnow().isoformat(), "freshness_s": 2}
        self.session.add(m)
        actor, role = (principal.username, principal.role) if principal else ("system", Role.SYSTEM)
        transition(self.session, incident, WorkflowState.READY_FOR_MONITORING,
                   actor=actor, role=role, reason="contingency complete; evidence satisfied")
        transition(self.session, incident, WorkflowState.MONITORING_RECOVERY,
                   actor=actor, role=role, reason="second recovery window started")
        contract.status = "active"
        self.session.add(contract)
        open_window(self.session, incident_id=incident.id, contract=contract, sequence=2,
                    required_stable_cycles=max(10, int((contract.verification_window or {}).get(
                        "required_stable_cycles", 30))), baseline=m.baseline)
        self.session.flush()

    def finalize(self, incident: Incident) -> None:
        contract = self._contract(incident)
        result = evaluate(self.session, contract)
        if result.verdict != "verified":
            raise WorkflowError(f"cannot finalize: recovery not verified. {result.summary}")

        # Comparable-Conditions ceiling (rule ccr-1.0): even with every hard condition passed, recovery may
        # NOT be certified VERIFIED when operating conditions are not comparable — the improvement cannot be
        # attributed to the intervention. Block closure → INSUFFICIENT_EVIDENCE; create NO knowledge candidate.
        from app.domain.enums import OutcomeType
        from app.services.comparable_conditions import assess_comparability
        from app.services.recovery_policy import (
            ELIGIBLE,
            confounders_of,
            derive_effective_recovery_confidence,
        )
        from app.services.recovery_signature import score_signature

        comp = assess_comparability(self.session, incident)
        raw_conf = (score_signature(self.session, contract).alignment + 1.0) / 2.0
        policy = derive_effective_recovery_confidence(
            raw_conf, comp.get("classification", "UNKNOWN"), comp.get("confidence_multiplier", 0.5),
            ELIGIBLE, confounders=confounders_of(comp))
        if policy.policy_result != "VERIFIED":
            note = policy.notes[0] if policy.notes else "operating conditions not comparable."
            transition(self.session, incident, WorkflowState.INSUFFICIENT_EVIDENCE,
                       actor="system", role=Role.SYSTEM, reason=f"comparable-conditions ceiling — {note}")
            incident.outcome_type = OutcomeType.INSUFFICIENT_EVIDENCE
            incident.outcome_summary = f"Recovery NOT certified — {note}"
            self.session.add(incident)
            record_audit(self.session, type=AuditEventType.RECOVERY_INSUFFICIENT,
                         correlation_id=incident.correlation_id, actor="system", role=Role.SYSTEM,
                         summary="Closure blocked by the comparable-conditions ceiling; no knowledge candidate.",
                         incident_id=incident.id, contract_id=contract.id, detail=policy.as_provenance())
            notify.dispatch(self.session, to_role=Role.SUPERVISOR, kind="insufficient_evidence",
                            title=f"Recovery NOT certified — {incident.id}", body=incident.outcome_summary,
                            incident=incident, action_path=f"/missions/{incident.id}?tab=comparability")
            self.session.flush()
            return
        # Release held lots (quality already approved as part of 'verified').
        lots = self.session.exec(
            select(MaterialLot).where(MaterialLot.order_id == incident.order_id)
        ).all() if incident.order_id else []
        for lot in lots:
            if lot.disposition == LotDisposition.HOLD:
                lot.disposition = LotDisposition.RELEASED
                self.session.add(lot)
        contract.status = "fulfilled"
        self.session.add(contract)
        transition(self.session, incident, WorkflowState.VERIFIED_RECOVERY,
                   actor="system", role=Role.SYSTEM, reason="all conditions passed; quality released")
        incident.closed_at = utcnow()
        from app.domain.enums import OutcomeType

        incident.outcome_type = OutcomeType.VERIFIED
        incident.outcome_summary = result.summary
        self.session.add(incident)
        record_audit(self.session, type=AuditEventType.RECOVERY_VERIFIED,
                     correlation_id=incident.correlation_id, actor="system", role=Role.SYSTEM,
                     summary="Verified recovery published.", incident_id=incident.id,
                     contract_id=contract.id,
                     detail={"stable_cycles": result.stable_streak, **policy.as_provenance()})
        self._gw(incident, "publish_recovery_decision",
                 {"incident_id": incident.id, "decision_type": "verified_recovery",
                  "summary": result.summary}, self._agent(incident),
                 idem=f"publish-verified-{incident.id}")
        self._gw(incident, "create_knowledge_candidate", {"incident_id": incident.id},
                 self._agent(incident), idem=f"knowledge-{incident.id}")
        notify.dispatch(self.session, to_role=Role.SUPERVISOR, kind="verified",
                        title=f"Recovery verified — {incident.id}",
                        body="All conditions passed for the full window and quality released. The incident is closed.",
                        incident=incident, action_path=f"/missions/{incident.id}?tab=outcome")
        self.session.flush()

    def escalate(self, incident: Incident, *, reason: str) -> None:
        """Hand the incident to plant supervision (terminal). Used when policy says recovery has
        failed too many times — the agent stops looping and a human takes over."""
        transition(self.session, incident, WorkflowState.ESCALATED,
                   actor=self.reasoning.id, role=Role.AGENT, reason=reason)
        from app.domain.enums import OutcomeType

        incident.outcome_type = OutcomeType.ESCALATED
        incident.outcome_summary = f"Escalated to plant supervision: {reason}."
        self.session.add(incident)
        record_audit(self.session, type=AuditEventType.ESCALATED,
                     correlation_id=incident.correlation_id, actor=self.reasoning.id, role=Role.AGENT,
                     summary=f"Escalated to plant supervision: {reason}", incident_id=incident.id)
        notify.dispatch(self.session, to_role=Role.SUPERVISOR, kind="escalated",
                        title=f"Incident {incident.id} escalated",
                        body=f"Recovery could not be verified within policy ({reason}). Plant supervision must take over.",
                        incident=incident)
        notify.dispatch(self.session, to_role=Role.PLANT_ADMIN, kind="escalated",
                        title=f"Incident {incident.id} escalated", body=reason, incident=incident)
        self.session.flush()

    def current_evaluation(self, incident: Incident) -> EvaluationResult:
        return evaluate(self.session, self._contract(incident))
