"""ORM → JSON view builders for the frontend. The frontend consumes backend truth only."""

from __future__ import annotations

from typing import Optional

from sqlmodel import Session, select

from app.domain.enums import WorkflowState
from app.domain.models import (
    ApprovalDecision,
    ApprovalRequirement,
    AuditEvent,
    EvidenceRequirement,
    Incident,
    Intervention,
    KnowledgeCandidate,
    Machine,
    MaterialLot,
    ProductionOrder,
    RecoveryCondition,
    RecoveryContract,
    RecoveryObservation,
    RecoveryWindow,
)
from app.seed.northstar import DEGRADED
from app.services.evaluator import evaluate
from app.services.evidence import decisive_item, missing_required
from app.services.next_step import next_step

# Mission-rail stage + UX metadata per workflow state.
_STATE_META: dict[str, dict] = {
    WorkflowState.ALERT_TRIAGED.value: {"group": "requires_decision", "stage": "diagnosis"},
    WorkflowState.INTERVENTION_PROPOSED.value: {"group": "requires_decision", "stage": "diagnosis"},
    WorkflowState.INTERVENTION_RECORDED.value: {"group": "requires_decision", "stage": "intervention"},
    WorkflowState.RECOVERY_CONTRACT_DRAFTED.value: {"group": "requires_decision", "stage": "contract"},
    WorkflowState.RECOVERY_CONTRACT_REVIEWED.value: {"group": "awaiting_evidence", "stage": "contract"},
    WorkflowState.AWAITING_REQUIRED_EVIDENCE.value: {"group": "awaiting_evidence", "stage": "evidence"},
    WorkflowState.READY_FOR_MONITORING.value: {"group": "requires_decision", "stage": "monitoring"},
    WorkflowState.MONITORING_RECOVERY.value: {"group": "monitoring", "stage": "monitoring"},
    WorkflowState.RECOVERY_CONDITION_PENDING.value: {"group": "monitoring", "stage": "monitoring"},
    WorkflowState.RECOVERY_CONDITION_FAILED.value: {"group": "reopened", "stage": "monitoring"},
    WorkflowState.INSUFFICIENT_EVIDENCE.value: {"group": "awaiting_evidence", "stage": "evidence"},
    WorkflowState.RECOVERY_FAILED.value: {"group": "reopened", "stage": "monitoring"},
    WorkflowState.INCIDENT_REOPENED.value: {"group": "reopened", "stage": "verification"},
    WorkflowState.CONTINGENCY_AWAITING_APPROVAL.value: {"group": "requires_decision", "stage": "verification"},
    WorkflowState.CONTINGENCY_IN_PROGRESS.value: {"group": "monitoring", "stage": "verification"},
    WorkflowState.VERIFIED_RECOVERY.value: {"group": "verified", "stage": "outcome"},
    WorkflowState.ESCALATED.value: {"group": "escalated", "stage": "outcome"},
    WorkflowState.CANCELLED.value: {"group": "escalated", "stage": "outcome"},
}



def _iso(dt):
    return dt.isoformat() if dt else None


def state_meta(state: WorkflowState) -> dict:
    return _STATE_META.get(state.value, {"group": "monitoring", "stage": "monitoring"})


def _machine(session: Session, machine_id: str) -> Machine | None:
    return session.get(Machine, machine_id)


def mission_summary(session: Session, incident: Incident) -> dict:
    meta = state_meta(incident.state)
    contract = session.get(RecoveryContract, incident.current_contract_id) if incident.current_contract_id else None
    missing = len(missing_required(session, contract.id, "monitoring")) if contract else 0
    machine = _machine(session, incident.machine_id)
    order = session.get(ProductionOrder, incident.order_id) if incident.order_id else None
    progress = _recovery_progress(incident, contract, session)
    step = next_step(session, incident)
    return {
        "id": incident.id,
        "title": incident.title,
        "objective": contract.objective if contract else "Define and verify recovery.",
        "machine": {"id": machine.id, "code": machine.code, "name": machine.name} if machine else None,
        "order": {"id": order.id, "product": order.product, "qty_remaining": order.qty_remaining} if order else None,
        "state": incident.state.value,
        "state_group": meta["group"],
        "stage": meta["stage"],
        "severity": incident.severity.value,
        "next_action": step["what"],
        "owner": step["who"] or "—",
        "missing_evidence": missing,
        "reopened_count": incident.reopened_count,
        "fault_code": incident.fault_code,
        "origin_alert_id": incident.origin_alert_id,
        "contract_no": contract.contract_no if contract else None,
        "contract_version": contract.version if contract else None,
        "recovery_progress": progress,
        "opened_at": _iso(incident.opened_at),
        "updated_at": _iso(incident.updated_at),
        "is_active": incident.state not in (WorkflowState.VERIFIED_RECOVERY, WorkflowState.CANCELLED),
    }


def _recovery_progress(incident: Incident, contract, session: Session) -> int:
    """How far the mission has come through the seven spine stages, 0–100 (services/mission_spine.py).

    Not a probability and not the agent's confidence. It rises with each stage and with the counted cycles
    of the verification window, and falls back only when the incident reopens. The statistically grounded
    figure (zero-failure demonstration + SPRT) lives in the Recovery Confidence tab.
    """
    from app.services.mission_spine import assess_mission

    return int(assess_mission(session, incident)["progress"])


def _worker_brief(incident: Incident, session: Session) -> dict:
    """Plain-language brief for operators: what happened and what to do now (from ``next_step``)."""
    step = next_step(session, incident)
    return {"headline": step["headline"], "what_happened": step["what_happened"],
            "what_to_do_now": step["what"], "who": step["who"] or "—"}


def mission_detail(session: Session, incident: Incident) -> dict:
    summary = mission_summary(session, incident)
    interventions = session.exec(
        select(Intervention).where(Intervention.incident_id == incident.id).order_by(Intervention.sequence)  # type: ignore[arg-type]
    ).all()
    rail = _progress_rail(session, incident)
    summary.update({
        "interventions": [{
            "id": i.id, "sequence": i.sequence, "kind": i.kind, "title": i.title,
            "status": i.status.value, "hypothesis": i.hypothesis,
            "completed_at": _iso(i.completed_at),
        } for i in interventions],
        "progress_rail": rail,
        "worker_brief": _worker_brief(incident, session),
        "agent_responsibility": "Define recovery, gather evidence, observe the real trajectory, and decide closure. Never controls the machine.",
        "human_responsibility": "Perform physical work, submit measurements, and grant approvals.",
        "environment": "synthetic-demo",
        # Upload-origin missions can be replayed through the deterministic evaluator (the last mile).
        "from_upload": bool(getattr(incident, "intake", None)),
        "has_contract": bool(incident.current_contract_id),
        "telemetry_rows": len((getattr(incident, "intake", None) or {}).get("telemetry_series", [])),
    })
    return summary


_RAIL_STATUS = {"done": "complete", "active": "active", "blocked": "blocked", "pending": "upcoming"}


def _progress_rail(session: Session, incident: Incident) -> list[dict]:
    """The header stepper: the same seven stages, with the same status, as the mission spine."""
    from app.services.mission_spine import assess_mission

    return [{"stage": s["name"], "status": _RAIL_STATUS.get(s["status"], "upcoming")}
            for s in assess_mission(session, incident)["stages"]]


def condition_views(session: Session, contract: RecoveryContract) -> dict:
    result = evaluate(session, contract)
    conds = session.exec(select(RecoveryCondition).where(RecoveryCondition.contract_id == contract.id)).all()
    groups = {"machine": [], "production": [], "quality": []}
    for c in conds:
        groups[c.kind.value.lower()].append({
            "key": c.key, "label": c.label, "op": c.op.value, "threshold": c.threshold,
            "unit": c.unit, "baseline": c.baseline, "current_value": c.current_value,
            "status": c.status.value, "sensor_tag": c.sensor_tag, "fault_code": c.fault_code,
            "deadline_kind": c.deadline_kind, "deadline_value": c.deadline_value,
            "policy_ref": c.policy_ref, "rationale": (c.detail or {}).get("rationale", ""),
        })
    return {"groups": groups, "evaluation": result.__dict__}


def contract_view(session: Session, contract: RecoveryContract) -> dict:
    cv = condition_views(session, contract)
    ev_reqs = session.exec(select(EvidenceRequirement).where(EvidenceRequirement.contract_id == contract.id)).all()
    ap_reqs = session.exec(select(ApprovalRequirement).where(ApprovalRequirement.contract_id == contract.id)).all()
    return {
        "id": contract.id, "contract_no": contract.contract_no, "version": contract.version,
        "status": contract.status, "objective": contract.objective, "drafted_by": contract.drafted_by,
        "policy_version": contract.policy_version, "workflow_version": contract.workflow_version,
        "incident_id": contract.incident_id, "superseded_by": contract.superseded_by,
        "conditions": cv["groups"], "evaluation": cv["evaluation"],
        "verification_window": contract.verification_window,
        "closure_policy": contract.closure_policy, "reopening_policy": contract.reopening_policy,
        "escalation_policy": contract.escalation_policy,
        "evidence_requirements": [_ev_req(session, r) for r in ev_reqs],
        "approval_requirements": [_ap_req(session, r) for r in ap_reqs],
    }


def _ev_req(session: Session, r: EvidenceRequirement) -> dict:
    latest = decisive_item(session, r.id)  # the item that decides the requirement, not merely the last valid one
    return {
        "id": r.id, "key": r.key, "label": r.label, "kind": r.kind.value,
        "assigned_role": r.assigned_role.value, "reason_required": r.reason_required,
        "required_before": r.required_before, "freshness_max_s": r.freshness_max_s,
        "status": r.status.value, "blocks_conditions": r.blocks_conditions,
        "due_at": _iso(r.due_at), "unit": (r.validity_rule or {}).get("unit"),
        "submitted": None if latest is None else {
            "id": latest.id, "value_num": latest.value_num, "value_text": latest.value_text,
            "unit": latest.unit, "source": latest.source, "submitted_by": latest.submitted_by,
            "submitted_role": latest.submitted_role.value, "valid": latest.valid,
            "status": latest.status.value, "freshness_s": latest.freshness_s,
            "conflict_reason": latest.conflict_reason, "at": _iso(latest.evidence_timestamp),
        },
    }


def _ap_req(session: Session, r: ApprovalRequirement) -> dict:
    decision = session.exec(
        select(ApprovalDecision).where(ApprovalDecision.requirement_id == r.id)
        .order_by(ApprovalDecision.decided_at.desc())  # type: ignore[attr-defined]
    ).first()
    return {
        "id": r.id, "key": r.key, "label": r.label, "required_role": r.required_role.value,
        "required_before": r.required_before, "grants": r.grants, "denies": r.denies,
        "status": r.status.value, "policy_ref": r.policy_ref,
        "decision": None if decision is None else {
            "decided_by": decision.decided_by, "decided_role": decision.decided_role.value,
            "decision": decision.decision, "reason": decision.reason, "at": _iso(decision.decided_at),
        },
    }


def evidence_view(session: Session, incident: Incident) -> dict:
    contract = session.get(RecoveryContract, incident.current_contract_id) if incident.current_contract_id else None
    if contract is None:
        return {"groups": {}, "requirements": []}
    reqs = session.exec(select(EvidenceRequirement).where(EvidenceRequirement.contract_id == contract.id)).all()
    reqs_v = [_ev_req(session, r) for r in reqs]
    groups: dict[str, list] = {}
    for rv in reqs_v:
        status = rv["status"]
        groups.setdefault(status, []).append(rv)
    return {"contract_id": contract.id, "groups": groups, "requirements": reqs_v}


def timeline_view(session: Session, incident: Incident) -> dict:
    audits = session.exec(
        select(AuditEvent).where(AuditEvent.incident_id == incident.id).order_by(AuditEvent.seq)  # type: ignore[arg-type]
    ).all()
    obs = session.exec(
        select(RecoveryObservation).where(RecoveryObservation.incident_id == incident.id)
        .order_by(RecoveryObservation.at)  # type: ignore[arg-type]
    ).all()
    events = [{
        "kind": "audit", "seq": a.seq, "type": a.type.value, "summary": a.summary,
        "actor": a.actor, "role": a.role.value if a.role else None, "at": _iso(a.created_at),
        "prev_state": a.prev_state.value if a.prev_state else None,
        "new_state": a.new_state.value if a.new_state else None, "detail": a.detail,
    } for a in audits]
    cycles = [{
        "kind": "cycle", "cycle_index": o.cycle_index, "window": o.window_id, "at": _iso(o.at),
        "vibration": o.vibration, "temperature": o.temperature, "cycle_time": o.cycle_time,
        "scrap_pct": o.scrap_pct, "fault_code": o.fault_code, "source": o.source,
        "freshness_s": o.freshness_s,
        # A recurrence = an observation carrying the incident's *originating* fault, not a literal "F27".
        "is_recurrence": bool(o.fault_code) and o.fault_code == incident.fault_code,
    } for o in obs]
    return {"events": events, "cycles": cycles}


def _counted_cycles(session: Session, contract: RecoveryContract, streak: int) -> list[RecoveryObservation]:
    """The observations behind the stable streak: the last ``streak`` cycles of the contract's latest window."""
    if streak <= 0:
        return []
    window = session.exec(
        select(RecoveryWindow).where(RecoveryWindow.contract_id == contract.id)
        .order_by(RecoveryWindow.sequence.desc())  # type: ignore[attr-defined]
    ).first()
    if window is None:
        return []
    rows = session.exec(
        select(RecoveryObservation).where(RecoveryObservation.window_id == window.id)
        .order_by(RecoveryObservation.cycle_index.desc())  # type: ignore[attr-defined]
        .limit(streak)
    ).all()
    return list(reversed(rows))


def _mean(rows: list[RecoveryObservation], attr: str) -> Optional[float]:
    vals = [getattr(o, attr) for o in rows if getattr(o, attr) is not None]
    return round(sum(vals) / len(vals), 2) if vals else None


def outcome_view(session: Session, incident: Incident) -> dict:
    contract = session.get(RecoveryContract, incident.current_contract_id) if incident.current_contract_id else None
    interventions = session.exec(
        select(Intervention).where(Intervention.incident_id == incident.id).order_by(Intervention.sequence)  # type: ignore[arg-type]
    ).all()
    lots = session.exec(select(MaterialLot).where(MaterialLot.order_id == incident.order_id)).all() if incident.order_id else []
    kc = session.exec(select(KnowledgeCandidate).where(KnowledgeCandidate.incident_id == incident.id)).first()
    result = evaluate(session, contract) if contract else None
    quality_ok = result.verdict == "verified" if result else False
    counted = _counted_cycles(session, contract, result.stable_streak) if (contract and result) else []
    return {
        "incident_id": incident.id, "state": incident.state.value,
        "outcome_type": incident.outcome_type.value if incident.outcome_type else None,
        "summary": incident.outcome_summary,
        # Before: the readings the alert reported. After: the mean over the cycles the verdict counted.
        "before": {"vibration": DEGRADED["vibration"], "temperature": DEGRADED["temperature"],
                   "cycle_time": DEGRADED["cycle_time"], "scrap_pct": DEGRADED["scrap_pct"],
                   "fault": f"{incident.fault_code or 'fault'} recurring"},
        "after": {"vibration": _mean(counted, "vibration"), "temperature": _mean(counted, "temperature"),
                  "cycle_time": _mean(counted, "cycle_time"), "scrap_pct": _mean(counted, "scrap_pct"),
                  "fault": (f"{incident.fault_code or 'fault'} absent for {len(counted)} counted cycles"
                            if counted else "no counted cycles yet")},
        "stable_cycles": result.stable_streak if result else 0,
        "required_stable_cycles": result.required_stable_cycles if result else 30,
        # Where the counted cycles came from. "synthetic" means demo-mode generated data, labelled as such.
        "telemetry": result.telemetry if result else {},
        "closure_blocks": result.closure_blocks if result else [],
        "reopened_count": incident.reopened_count,
        "interventions": [{"sequence": i.sequence, "kind": i.kind, "title": i.title,
                           "status": i.status.value, "failed": i.sequence == 1 and incident.reopened_count > 0}
                          for i in interventions],
        "lots": [{"id": lot.id, "qty": lot.qty, "disposition": lot.disposition.value} for lot in lots],
        "quality_released": quality_ok,
        "policy_version": contract.policy_version if contract else None,
        "knowledge_candidate": knowledge_view(kc) if kc else None,
        "closed_at": _iso(incident.closed_at),
    }


def knowledge_view(kc: KnowledgeCandidate) -> dict:
    return {
        "id": kc.id, "title": kc.title, "lesson": kc.lesson, "component": kc.component,
        "applicable_models": kc.applicable_models, "conditions": kc.conditions,
        "supporting_evidence": kc.supporting_evidence, "failed_intervention": kc.failed_intervention,
        "successful_intervention": kc.successful_intervention, "status": kc.status.value,
        "reviewer_role": kc.reviewer_role.value, "review_due": _iso(kc.review_due),
        "pending_review": kc.status.value == "PENDING_REVIEW",
        "incident_id": kc.incident_id, "reviewed_by": kc.reviewed_by,
        "reviewed_at": _iso(kc.reviewed_at), "review_reason": kc.review_reason,
    }


def audit_view(session: Session, incident: Incident) -> list[dict]:
    audits = session.exec(
        select(AuditEvent).where(AuditEvent.incident_id == incident.id).order_by(AuditEvent.seq)  # type: ignore[arg-type]
    ).all()
    return [{
        "seq": a.seq, "type": a.type.value, "summary": a.summary, "actor": a.actor,
        "role": a.role.value if a.role else None, "at": _iso(a.created_at),
        "policy_version": a.policy_version, "workflow_version": a.workflow_version,
        "model_version": a.model_version, "prev_state": a.prev_state.value if a.prev_state else None,
        "new_state": a.new_state.value if a.new_state else None, "detail": a.detail,
        "entry_hash": (a.entry_hash or "")[:12], "prev_hash": (a.prev_hash or "")[:12],
    } for a in audits]


def forecast_view(session: Session, incident: Incident) -> dict:
    """Recovery Forecaster — the live prediction of whether this repair will hold (advisory)."""
    import dataclasses

    from app.services.forecaster import forecast as _forecast

    if not incident.current_contract_id:
        return {"available": False, "incident_id": incident.id}
    contract = session.get(RecoveryContract, incident.current_contract_id)
    if contract is None:
        return {"available": False, "incident_id": incident.id}
    return {"incident_id": incident.id, **dataclasses.asdict(_forecast(session, contract))}


def signature_view(session: Session, incident: Incident) -> dict:
    """Expected Recovery Signature — advisory intervention-consistency: did the line recover the way THIS
    intervention should have caused it to? Read-only; never the closure verdict."""
    import dataclasses

    from app.services.recovery_signature import score_signature

    if not incident.current_contract_id:
        return {"available": False, "incident_id": incident.id}
    contract = session.get(RecoveryContract, incident.current_contract_id)
    if contract is None:
        return {"available": False, "incident_id": incident.id}
    return {"available": True, "incident_id": incident.id,
            **dataclasses.asdict(score_signature(session, contract))}


def notification_view(n) -> dict:
    return {
        "id": n.id, "incident_id": n.incident_id, "to_role": n.to_role.value,
        "channel": n.channel, "kind": n.kind, "title": n.title, "body": n.body,
        "status": n.status, "action_path": n.action_path, "at": _iso(n.created_at),
    }


_NODE_LABEL = {
    "perceive": "Perceive", "retrieve": "Retrieve", "hypothesize": "Hypothesize",
    "draft": "Draft contract", "self_critique": "Policy checklist", "decide": "Decide",
    "observe": "Observe", "reflect": "Reflect",
}


def _alert_dict(a) -> dict:
    return {
        "id": a.id, "source": a.source, "kind": a.kind, "machine_id": a.machine_id,
        "order_id": a.order_id, "fault_code": a.fault_code,
        "severity": a.severity.value if hasattr(a.severity, "value") else str(a.severity),
        "message": a.message, "signals": a.signals or {}, "detected_at": _iso(a.detected_at),
        "status": a.status, "resulted_in_incident": a.resulted_in_incident,
    }


def machine_profiles_view() -> dict:
    """The machine-agnostic Recovery Contract catalog — proves the engine is not conveyor-specific."""
    from app.services.machine_profiles import PROFILES

    return {
        "profiles": [
            {
                "equipment_class": p.equipment_class, "label": p.label, "machine_models": p.machine_models,
                "summary": p.summary, "required_stable_cycles": p.required_stable_cycles,
                "cycle_seconds": p.cycle_seconds, "fault_codes": p.fault_codes,
                "condition_count": len(p.conditions),
                "signals": [
                    {"key": c.key, "label": c.label, "op": c.op.value, "unit": c.unit,
                     "threshold": c.threshold, "kind": c.kind.value}
                    for c in p.conditions
                ],
            }
            for p in PROFILES.values()
        ],
    }


def integration_view(session: Session) -> dict:
    """ISA-95 hierarchy + Unified-Namespace topics + the connector catalog (how real plant data
    sources map onto the system's seams). Documented, not a live connection."""
    from app.domain.models import Machine
    from app.integration import CONNECTORS, ISA95_LEVELS, asset_path, sparkplug_topic, uns_topic
    from app.seed.northstar import IDS

    machine = session.get(Machine, IDS["machine"])
    example: dict = {}
    if machine is not None:
        path = asset_path(session, machine)
        signals = ["vibration", "temperature", "cycle_time", "scrap"]
        example = {
            "machine": machine.code,
            "isa95_path": path.segments(),
            "uns_topics": [uns_topic(session, machine, s) for s in signals],
            "sparkplug_topic": sparkplug_topic(session, machine),
        }
    return {
        "isa95_levels": ISA95_LEVELS,
        "example": example,
        "connectors": [
            {"key": c.key, "label": c.label, "protocol": c.protocol, "direction": c.direction,
             "feeds": c.feeds, "description": c.description, "status": c.status}
            for c in CONNECTORS
        ],
        "note": ("The agent is the reasoning layer above the MES / Unified Namespace. Connectors are "
                 "documented seams, not live connections in this synthetic prototype — and none can "
                 "carry a machine-control command."),
    }


def open_alerts_view(session: Session) -> list[dict]:
    from app.domain.models import UpstreamAlert

    alerts = session.exec(
        select(UpstreamAlert).where(UpstreamAlert.status == "open").order_by(UpstreamAlert.detected_at)  # type: ignore[arg-type]
    ).all()
    return [_alert_dict(a) for a in alerts]


def diagnosis_view(session: Session, incident: Incident) -> dict:
    """The agent's triage diagnosis for an incident, drawn from its reasoning trace + the proposed
    intervention. Returns ``available: False`` for incidents that did not originate from an alert."""
    from app.agent.trace import list_traces
    from app.domain.models import Intervention, UpstreamAlert

    traces = list_traces(session, incident.id)
    by_node = {}
    for t in traces:
        by_node[t.node] = t  # keep the latest of each node

    propose = by_node.get("propose")
    if propose is None:
        return {"available": False, "incident_id": incident.id,
                "origin_alert_id": incident.origin_alert_id}

    classify = by_node.get("classify")
    hypo = by_node.get("hypothesize")
    retrieve = by_node.get("retrieve")
    itv = session.exec(
        select(Intervention).where(Intervention.incident_id == incident.id)
        .order_by(Intervention.sequence)  # type: ignore[arg-type]
    ).first()
    alert = session.get(UpstreamAlert, incident.origin_alert_id) if incident.origin_alert_id else None
    accepted = incident.state not in (WorkflowState.ALERT_TRIAGED, WorkflowState.INTERVENTION_PROPOSED)

    return {
        "available": True,
        "incident_id": incident.id,
        "origin_alert_id": incident.origin_alert_id,
        "alert": _alert_dict(alert) if alert else None,
        "degradation_kind": (classify.outputs or {}).get("degradation_kind") if classify else None,
        "root_causes": (hypo.outputs or {}).get("root_causes", []) if hypo else [],
        "recommended_intervention": (propose.outputs or {}).get("recommended_intervention"),
        "contingency": (propose.outputs or {}).get("contingency"),
        "diagnostic_confidence": (propose.outputs or {}).get("diagnostic_confidence"),
        "citations": retrieve.citations if retrieve else [],
        "perceived": (by_node.get("perceive").outputs if by_node.get("perceive") else {}),
        "proposed_intervention": ({"id": itv.id, "kind": itv.kind, "title": itv.title,
                                   "status": itv.status.value} if itv else None),
        "accepted": accepted,
        "state": incident.state.value,
        "model_version": propose.model_version,
        # The record of the model call behind this diagnosis; None when no model was called.
        "model_call": (classify.outputs or {}).get("model_call") if classify else None,
    }


def reasoning_view(session: Session, incident: Incident) -> dict:
    """The agent's bounded reasoning trace — perceive→…→reflect — fully inspectable."""
    from app.agent.trace import latest_confidence, list_traces

    traces = list_traces(session, incident.id)
    steps = [{
        "seq": t.seq, "node": t.node, "node_label": _NODE_LABEL.get(t.node, t.node.title()),
        "title": t.title, "rationale": t.rationale,
        "inputs": t.inputs, "outputs": t.outputs, "citations": t.citations,
        "confidence": t.confidence, "revision": t.revision,
        "contract_id": t.contract_id, "model_version": t.model_version,
        "prompt_version": t.prompt_version, "at": _iso(t.created_at),
    } for t in traces]
    return {
        "incident_id": incident.id,
        "provider": traces[-1].model_version if traces else None,
        "prompt_version": traces[-1].prompt_version if traces else None,
        "confidence": latest_confidence(session, incident.id),
        "step_count": len(steps),
        "steps": steps,
        # One entry per model call made while reasoning (empty with the deterministic provider).
        "model_calls": [{"seq": t.seq, "node": t.node, **(t.outputs or {})["model_call"]}
                        for t in traces if isinstance((t.outputs or {}).get("model_call"), dict)],
        "note": ("The model proposes and explains; a deterministic evaluator judges recovery and a "
                 "policy gateway authorises every action. Reasoning here never grants permissions."),
    }
