"""Read views + gateway-mediated actions. All mutations go through the gateway or the orchestrator
(which itself routes side effects through the gateway)."""

from __future__ import annotations

import math
import re
from contextlib import ExitStack
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator
from sqlmodel import Session, select

from app.api import serializers as S
from app.auth import Principal, get_principal
from app.composition import build_port, build_reasoning, build_recovery_service
from app.config import get_settings
from app.db import get_session
from app.domain.enums import Role
from app.domain.models import ApprovalRequirement, EvidenceRequirement, Incident, RecoveryContract
from app.gateway import execute as gateway_execute
from app.services.closure_invariant import plausible
from app.services.fault_codes import is_well_formed, normalize_fault_code
from app.services.sensor_trust import PLAUSIBLE
from app.services.telemetry import is_reserved_signal
from app.workflow.locks import incident_lock
from app.workflow.recovery_service import RecoveryService

_STANDARD_SIGNALS = ("vibration", "temperature", "cycle_time", "scrap_pct")

router = APIRouter(prefix="/api", tags=["recovery"])
_settings = get_settings()


def _incident(session: Session, incident_id: str) -> Incident:
    inc = session.get(Incident, incident_id)
    if inc is None:
        raise HTTPException(404, f"incident {incident_id} not found")
    return inc


# Who may drive each step of a recovery. The integration principal may only post telemetry; the agent acts
# through the gateway, never through these routes.
# Every write route names who may call it; tests/test_role_matrix.py holds the whole table and fails when a
# route is added without an entry.
_SUPERVISION = (Role.SUPERVISOR, Role.PLANT_ADMIN)
_TECHNICIAN = (Role.TECHNICIAN,)
# Who may grant a recovery-debt waiver (tools/registry APPROVER_ROLES), and so settle one.
_WAIVER_ROLES = (Role.SUPERVISOR, Role.QUALITY_ENGINEER, Role.PLANT_ADMIN)
HUMAN_ROLES = (Role.TECHNICIAN, Role.SUPERVISOR, Role.QUALITY_ENGINEER, Role.PLANT_ADMIN)


def _require_role(principal: Principal, roles: tuple[Role, ...], action: str) -> None:
    if principal.role not in roles:
        allowed = " or ".join(r.value for r in roles)
        raise HTTPException(403, f"{action} requires {allowed}, not {principal.role.value}")


def _svc(session: Session) -> RecoveryService:
    # Constructed via the composition root so "which adapter / which model" lives in one place.
    return build_recovery_service(session)


# ── identity ─────────────────────────────────────────────────────────────────
@router.get("/me")
def me(principal: Principal = Depends(get_principal)) -> dict:
    from app.security import permissions_for

    return {"user_id": principal.user_id, "username": principal.username, "role": principal.role.value,
            "plant_id": principal.plant_id, "tenant_id": principal.tenant_id,
            "permissions": permissions_for(principal.role),
            "environment": _settings.environment, "demo_mode": _settings.demo_mode}


@router.get("/metrics")
def metrics(session: Session = Depends(get_session)) -> dict:
    """Operational SLIs (uptime, request/error counters, latency percentiles, status mix) + mission KPIs."""
    from app.observability import snapshot

    incidents = session.exec(select(Incident).where(Incident.historical == False)).all()  # noqa: E712
    terminal = {"VERIFIED_RECOVERY", "CANCELLED", "ESCALATED"}
    snap = snapshot()
    snap["missions"] = {
        "active": len([i for i in incidents if i.state.value not in terminal]),
        "verified": len([i for i in incidents if i.state.value == "VERIFIED_RECOVERY"]),
        "reopened_total": sum(i.reopened_count for i in incidents),
    }
    return snap


# ── reads ────────────────────────────────────────────────────────────────────
@router.get("/missions")
def missions(session: Session = Depends(get_session)) -> dict:
    incidents = session.exec(select(Incident).where(Incident.historical == False)).all()  # noqa: E712
    rows = [S.mission_summary(session, i) for i in incidents]
    session.commit()
    rows.sort(key=lambda r: (not r["is_active"], r["state"]))
    return {"missions": rows, "environment": _settings.environment}


@router.get("/missions/{incident_id}")
def mission(incident_id: str, session: Session = Depends(get_session)) -> dict:
    inc = _incident(session, incident_id)
    out = S.mission_detail(session, inc)
    session.commit()
    return out


@router.get("/incidents/{incident_id}/contract")
def incident_contract(incident_id: str, session: Session = Depends(get_session)) -> dict:
    inc = _incident(session, incident_id)
    if inc.current_contract_id is None:
        raise HTTPException(404, "no contract yet")
    contract = session.get(RecoveryContract, inc.current_contract_id)
    out = S.contract_view(session, contract)
    session.commit()
    return out


@router.get("/incidents/{incident_id}/contract-versions")
def contract_versions(incident_id: str, session: Session = Depends(get_session)) -> dict:
    inc = _incident(session, incident_id)
    contracts = session.exec(
        select(RecoveryContract).where(RecoveryContract.incident_id == inc.id).order_by(RecoveryContract.version)  # type: ignore[arg-type]
    ).all()
    out = [S.contract_view(session, c) for c in contracts]
    session.commit()
    return {"versions": out}


@router.get("/incidents/{incident_id}/evidence")
def evidence(incident_id: str, session: Session = Depends(get_session)) -> dict:
    inc = _incident(session, incident_id)
    out = S.evidence_view(session, inc)
    session.commit()
    return out


@router.get("/incidents/{incident_id}/timeline")
def timeline(incident_id: str, session: Session = Depends(get_session)) -> dict:
    inc = _incident(session, incident_id)
    return S.timeline_view(session, inc)


@router.get("/incidents/{incident_id}/outcome")
def outcome(incident_id: str, session: Session = Depends(get_session)) -> dict:
    inc = _incident(session, incident_id)
    out = S.outcome_view(session, inc)
    session.commit()
    return out


@router.get("/incidents/{incident_id}/audit")
def audit(incident_id: str, session: Session = Depends(get_session)) -> dict:
    from app.workflow.audit import verify_audit_chain

    inc = _incident(session, incident_id)
    return {"events": S.audit_view(session, inc),
            "integrity": verify_audit_chain(session, inc.correlation_id)}


@router.get("/incidents/{incident_id}/audit/verify")
def audit_verify(incident_id: str, session: Session = Depends(get_session)) -> dict:
    """Recompute the audit hash chain and report tamper-evidence (compliance/integrity check)."""
    from app.workflow.audit import verify_audit_chain

    inc = _incident(session, incident_id)
    return verify_audit_chain(session, inc.correlation_id)


@router.get("/notifications")
def notifications(session: Session = Depends(get_session),
                  principal: Principal = Depends(get_principal)) -> dict:
    from app.services import notifications as notify

    rows = notify.list_for(session, role=principal.role)
    return {"notifications": [S.notification_view(n) for n in rows],
            "unread": notify.unread_count(session, role=principal.role),
            "role": principal.role.value}


@router.post("/notifications/{notification_id}/read")
def notification_read(notification_id: str, session: Session = Depends(get_session),
                      principal: Principal = Depends(get_principal)) -> dict:
    from app.domain.models import Notification
    from app.services import notifications as notify

    _require_role(principal, HUMAN_ROLES, "marking a notification read")
    target = session.get(Notification, notification_id)
    if target is None or target.plant_id != principal.plant_id:
        raise HTTPException(404, "notification not found")
    if principal.role not in (target.to_role, Role.PLANT_ADMIN) and target.to_user != principal.username:
        # A notification is someone's task; only they (or a plant admin) may mark it handled.
        raise HTTPException(403, f"this notification is for {target.to_role.value}, not {principal.role.value}")
    note = notify.mark_read(session, notification_id)
    session.commit()
    return {"ok": True, "status": note.status}


@router.get("/incidents/{incident_id}/reasoning")
def reasoning(incident_id: str, session: Session = Depends(get_session)) -> dict:
    inc = _incident(session, incident_id)
    return S.reasoning_view(session, inc)


@router.get("/incidents/{incident_id}/forecast")
def forecast(incident_id: str, session: Session = Depends(get_session)) -> dict:
    """Recovery Forecaster — predicts whether the repair will hold, before the fault recurs (advisory)."""
    inc = _incident(session, incident_id)
    return S.forecast_view(session, inc)


@router.get("/incidents/{incident_id}/signature")
def signature(incident_id: str, session: Session = Depends(get_session)) -> dict:
    """Expected Recovery Signature — advisory intervention-consistency: did the line recover the way THIS
    intervention should have caused it to (vs. temporary suppression / changed conditions / noise)? The
    expected signature is derived from the contract's own conditions. Read-only; never changes the verdict."""
    inc = _incident(session, incident_id)
    return S.signature_view(session, inc)


@router.get("/incidents/{incident_id}/decision")
def decision(incident_id: str, session: Session = Depends(get_session)) -> dict:
    """Decision Intelligence — risk-adjusted cost/impact, recommended option, and an FMEA (advisory)."""
    from app.services.decision import decide

    inc = _incident(session, incident_id)
    return decide(session, inc)


@router.get("/incidents/{incident_id}/reliability")
def reliability(incident_id: str, session: Session = Depends(get_session)) -> dict:
    """Reliability statistics — how confident, mathematically, the recovery verdict is: the zero-failure
    reliability-demonstration test (confidence vs. stable cycles, cycles needed for a target), a window
    grade, and a bathtub-curve hazard read. Advisory — never changes the deterministic verdict."""
    from app.services.reliability_stats import assess

    inc = _incident(session, incident_id)
    return assess(session, inc)


@router.get("/incidents/{incident_id}/provenance")
def provenance(incident_id: str, session: Session = Depends(get_session)) -> dict:
    """Closure provenance — why the outcome was decided and whether it can be trusted: the deterministic
    conditions, trust-weighted evidence, human approvals, interventions, a proposed-vs-executed
    reconciliation, and audit-chain integrity. Read-only; assembled independently of the LLM."""
    from app.services.provenance import closure_provenance

    inc = _incident(session, incident_id)
    return closure_provenance(session, inc)


@router.get("/incidents/{incident_id}/certificate")
def certificate(incident_id: str, session: Session = Depends(get_session)) -> dict:
    """Return-to-Service (Recovery) Certificate — the exportable proof of recovery: verdict, conditions,
    trust-weighted evidence, human signatures, intervention-consistency, and the tamper-evident audit seal.
    Read-only; composed from the deterministic verdict + provenance (never the LLM)."""
    from app.services.certificate import build_certificate

    inc = _incident(session, incident_id)
    return build_certificate(session, inc)


@router.get("/incidents/{incident_id}/closure-risk")
def closure_risk(incident_id: str, session: Session = Depends(get_session)) -> dict:
    """False-Closure Risk Score — an explainable, advisory estimate of how likely closing *now* would be a
    false closure, with each contributing factor. Read-only; never gates closure (the evaluator owns it)."""
    from app.services.false_closure_risk import assess_false_closure_risk

    inc = _incident(session, incident_id)
    return assess_false_closure_risk(session, inc)


@router.get("/incidents/{incident_id}/oee-restoration")
def oee_restoration(incident_id: str, session: Session = Depends(get_session)) -> dict:
    """OEE-Restoration Verification — did the recovery restore OEE (Availability × Performance × Quality)
    to baseline, or just close the order? Recomputes A·P·Q over the verification window vs the machine
    baseline and flags which factor still lags. Read-only & advisory; the evaluator owns closure."""
    from app.services.oee_restoration import assess_oee_restoration

    inc = _incident(session, incident_id)
    return assess_oee_restoration(session, inc)


@router.get("/incidents/{incident_id}/disposition")
def disposition(incident_id: str, session: Session = Depends(get_session)) -> dict:
    """Recovery Disposition — the four-outcome decision made explicit: VERIFIED / CONDITIONAL / FAILED /
    INSUFFICIENT_EVIDENCE / ESCALATION_REQUIRED (else IN_PROGRESS), the hard closure invariants (each
    pass/fail), and the technician↔telemetry↔quality status matrix. Read-only; the evaluator owns closure."""
    from app.services.disposition import assess_disposition

    inc = _incident(session, incident_id)
    out = assess_disposition(session, inc)
    session.commit()  # evaluate() refreshes condition rows — persist them like the other evaluating GETs
    return out


@router.get("/incidents/{incident_id}/release-matrix")
def release_matrix(incident_id: str, session: Session = Depends(get_session)) -> dict:
    """Recovery Decision Room — the release decision as the eight domains a plant signs off (Equipment,
    Process, Quality, Comparability, Evidence, Freshness, Safety, Authorization), each pass/blocked with its
    blocking issue, plus the computed outcome. Read-only; a confidence score never substitutes for a domain."""
    from app.services.release_matrix import assess_release_matrix

    inc = _incident(session, incident_id)
    out = assess_release_matrix(session, inc)
    session.commit()
    return out


@router.get("/incidents/{incident_id}/evidence-plan")
def evidence_plan(incident_id: str, session: Session = Depends(get_session)) -> dict:
    """Evidence Value Planner — which missing evidence would most reduce decision uncertainty, ranked by
    decision impact, effort and estimated confidence gain. Advisory; the agent recommends, never collects."""
    from app.services.evidence_planner import plan_evidence

    inc = _incident(session, incident_id)
    out = plan_evidence(session, inc)
    session.commit()
    return out


@router.get("/incidents/{incident_id}/mission-spine")
def mission_spine(incident_id: str, session: Session = Depends(get_session)) -> dict:
    """Recovery Mission Spine — the incident as one seven-stage mission (Intake → Reconstruction → Contract
    → Evidence → Verification → Release Decision → Qualification Record) with where it stands, what's
    blocking, who must act next, and why it isn't VERIFIED. Read-only projection of the existing facts."""
    from app.services.mission_spine import assess_mission

    inc = _incident(session, incident_id)
    out = assess_mission(session, inc)
    session.commit()
    return out


class AskBody(BaseModel):
    question: str
    role: Optional[str] = None  # defaults to the caller's role


@router.post("/incidents/{incident_id}/ask")
def ask_mission(incident_id: str, body: AskBody, session: Session = Depends(get_session),
                principal: Principal = Depends(get_principal)) -> dict:
    """Conversational, role-adaptive Mission Q&A. The agent explains the mission grounded in the
    deterministic facts (spine + disposition + evaluator) and cites them; it decides nothing."""
    from app.services.mission_qa import answer

    _require_role(principal, HUMAN_ROLES, "asking about a mission")
    if body.role and body.role != principal.role.value:
        # The answer is phrased for the caller's role; a body field may not claim another one.
        raise HTTPException(403, f"you are signed in as {principal.role.value}; you cannot ask as {body.role}")
    inc = _incident(session, incident_id)
    out = answer(session, inc, body.question, principal.role)
    session.commit()
    return out


@router.get("/incidents/{incident_id}/twin")
def recovery_twin(incident_id: str, session: Session = Depends(get_session)) -> dict:
    """Recovery Twin — the recovery trajectory cycle by cycle (vibration/temperature/fault + the recomputed
    stable-cycle streak) across every verification window, for the scrubber. Read-only replay."""
    from app.services.recovery_twin import build_twin

    inc = _incident(session, incident_id)
    return build_twin(session, inc)


@router.get("/assets")
def assets(session: Session = Depends(get_session)) -> dict:
    """Every machine with a one-line recovery footprint — the picker for the Recovery Passport."""
    from app.services.recovery_passport import list_assets

    return list_assets(session)


@router.get("/assets/{machine_id}/passport")
def recovery_passport(machine_id: str, session: Session = Depends(get_session)) -> dict:
    """Recovery Passport — an asset's full verified-recovery history + lifetime stats (verified rate, reopens,
    and the headline 'false closures caught'). Read-only projection over the asset's incidents."""
    from app.services.recovery_passport import build_passport

    out = build_passport(session, machine_id)
    if not out.get("available"):
        raise HTTPException(404, out.get("reason", "asset not found"))
    return out


@router.get("/shift-handoff/preview")
def shift_handoff_preview(session: Session = Depends(get_session),
                          principal: Principal = Depends(get_principal)) -> dict:
    """The live state that would be handed off right now — open missions with who's next / what's blocking."""
    from app.services.shift_handoff import build_preview

    return build_preview(session, principal.plant_id)


class HandoffBody(BaseModel):
    from_shift: str = ""
    to_shift: str = ""
    notes: str = ""


@router.post("/shift-handoff")
def create_shift_handoff(body: HandoffBody, session: Session = Depends(get_session),
                         principal: Principal = Depends(get_principal)) -> dict:
    """Freeze the current open-mission state into a durable handoff record (documentation; no state change)."""
    from app.services.shift_handoff import create_handoff

    _require_role(principal, HUMAN_ROLES, "a shift handoff")
    out = create_handoff(session, principal, from_shift=body.from_shift, to_shift=body.to_shift, notes=body.notes)
    session.commit()
    return out


@router.get("/shift-handoffs")
def shift_handoffs(session: Session = Depends(get_session),
                   principal: Principal = Depends(get_principal)) -> dict:
    """Recent shift handoffs for this plant (most recent first)."""
    from app.services.shift_handoff import list_handoffs

    return list_handoffs(session, principal.plant_id)


@router.post("/shift-handoffs/{handoff_id}/ack")
def acknowledge_shift_handoff(handoff_id: str, session: Session = Depends(get_session),
                              principal: Principal = Depends(get_principal)) -> dict:
    """The incoming shift acknowledges receipt of a handoff."""
    from app.services.shift_handoff import acknowledge

    _require_role(principal, HUMAN_ROLES, "acknowledging a shift handoff")
    out = acknowledge(session, handoff_id, principal)
    if out is None:
        raise HTTPException(404, "handoff not found")
    session.commit()
    return out


@router.get("/incidents/{incident_id}/comparability")
def comparability(incident_id: str, session: Session = Depends(get_session)) -> dict:
    """Comparable-Conditions Gate — did before/after run under conditions we can responsibly compare?
    Returns COMPARABLE / PARTIALLY_COMPARABLE / NOT_COMPARABLE / UNKNOWN with a per-dimension breakdown.
    Read-only & advisory; guards against attributing a confound to the intervention."""
    from app.services.comparable_conditions import assess_comparability

    inc = _incident(session, incident_id)
    return assess_comparability(session, inc)


@router.get("/incidents/{incident_id}/recovery-debt")
def recovery_debt(incident_id: str, session: Session = Depends(get_session)) -> dict:
    """The conditional-recovery waiver (concession) on this incident, if any — status, waived condition(s),
    restrictions, expiry, monitoring, follow-up. Read-only."""
    from app.services.recovery_debt import debt_view

    inc = _incident(session, incident_id)
    return debt_view(session, inc)


class GrantDebtBody(BaseModel):
    waived_condition_keys: list[str]
    reason: str
    restrictions: list[str] = []
    expires_in_minutes: int = 90
    monitoring_requirement: str = ""
    follow_up: str = ""


@router.post("/incidents/{incident_id}/recovery-debt/grant")
def grant_recovery_debt(incident_id: str, body: GrantDebtBody, session: Session = Depends(get_session),
                        principal: Principal = Depends(get_principal)) -> dict:
    """Grant a time-boxed conditional-recovery waiver — routed through the Agent Action Gateway as an
    APPROVAL_REQUIRED action (an authorised human only; never waives a relapse/quality/safety).

    Under the incident lock, like every other write that closure depends on: a grant racing the closing
    advance either lands first (and holds closure) or sees the incident verified (and is refused)."""
    with incident_lock(incident_id):
        inc = _incident(session, incident_id)
        out = gateway_execute(session, tool_name="grant_recovery_debt",
                              raw_args={"incident_id": incident_id, **body.model_dump()}, principal=principal,
                              correlation_id=inc.correlation_id, incident_id=incident_id,
                              port=build_port(session), reasoning=build_reasoning())
        session.commit()
        return out.model_dump(mode="json")


@router.post("/incidents/{incident_id}/recovery-debt/settle")
def settle_recovery_debt_route(incident_id: str, session: Session = Depends(get_session),
                               principal: Principal = Depends(get_principal)) -> dict:
    """Settle the active waiver IFF the waived condition has now verified (deterministic). Read-back the debt."""
    from app.services.recovery_debt import debt_view, settle_recovery_debt

    _require_role(principal, _WAIVER_ROLES, "settling a recovery-debt waiver")
    with incident_lock(incident_id):
        inc = _incident(session, incident_id)
        settle_recovery_debt(session, inc, actor=principal.username, role=principal.role)
        session.commit()
        return debt_view(session, inc)


@router.get("/incidents/{incident_id}/sensor-trust")
def sensor_trust(incident_id: str, session: Session = Depends(get_session)) -> dict:
    """Sensor Trust Gate — TRUSTED / DEGRADED / UNTRUSTED / UNKNOWN per machine sensor, from deterministic
    checks (range, flatline including dither, noise) over the counted streak. An untrusted or unknown sensor
    can't satisfy a hard condition."""
    from app.services.sensor_trust import assess_sensor_trust

    inc = _incident(session, incident_id)
    return assess_sensor_trust(session, inc)


@router.get("/incidents/{incident_id}/lot-at-risk")
def lot_at_risk(incident_id: str, session: Session = Depends(get_session)) -> dict:
    """Lot-at-Risk — last-good / first-questionable cycle, affected window + lots + disposition, and the
    required quality action (a recommendation only; never auto-releases or quarantines product)."""
    from app.services.lot_at_risk import assess_lot_at_risk

    inc = _incident(session, incident_id)
    return assess_lot_at_risk(session, inc)


@router.get("/incidents/{incident_id}/operator-messages")
def operator_messages(incident_id: str, session: Session = Depends(get_session)) -> dict:
    """The structured operator messaging outbound message(s) applicable to this incident right now. Communication
    surface only — deep-links into the app, never tool execution. Read-only."""
    from app.integration.mes.operator_messages import MESSAGE_KINDS, operator_messages_for

    inc = _incident(session, incident_id)
    return {"messages": [m.model_dump(mode="json") for m in operator_messages_for(session, inc)], "kinds": MESSAGE_KINDS}


@router.get("/stakeholder-view")
def my_stakeholder_view(principal: Principal = Depends(get_principal)) -> dict:
    """The current principal's role-specific view."""
    from app.services.stakeholder_view import view_for_role

    return view_for_role(principal.role.value)


@router.get("/incidents/{incident_id}/sensitivity")
def sensitivity(incident_id: str, session: Session = Depends(get_session)) -> dict:
    """Counterfactual contract calibration — replays the deterministic verifier over the real trajectory
    at a sweep of verification-window lengths to find the minimum-safe window and which thresholds would
    have falsely closed before the relapse. Advisory — never changes the verdict."""
    from app.services.sensitivity import analyze

    inc = _incident(session, incident_id)
    return analyze(session, inc)


@router.get("/calibration")
def calibration(trials: int = 400) -> dict:
    """Calibration harness for the Expected Recovery Signature — Brier / reliability curve / ROC-AUC over
    seeded synthetic scenarios. Read-only, advisory, reproducible. Makes the advisory layer falsifiable
    (synthetic PROTOTYPE_ASSUMPTION — measures the signature's internal skill, not real plant recovery)."""
    from app.services.calibration import run_calibration

    return run_calibration(trials=min(max(trials, 100), 2000))


# ── front of the loop: upstream alerts + agent diagnosis ──────────────────────────
@router.get("/alerts")
def alerts(session: Session = Depends(get_session)) -> dict:
    return {"alerts": S.open_alerts_view(session), "environment": _settings.environment}


@router.get("/machine-profiles")
def machine_profiles() -> dict:
    """The machine-agnostic contract catalog (supported equipment classes)."""
    return S.machine_profiles_view()


@router.get("/troubleshoot")
def troubleshoot(fault_code: Optional[str] = None, machine_model: Optional[str] = None,
                 q: str = "", session: Session = Depends(get_session)) -> dict:
    """Grounded troubleshooting lookup: approved procedure + ranked causes + history + signals +
    captured lessons for a fault/machine — so a plant person finds the answer without hunting."""
    from app.services.troubleshooting import troubleshoot as _ts

    return _ts(session, fault_code=fault_code, machine_model=machine_model, query=q)


@router.get("/knowledge")
def knowledge(session: Session = Depends(get_session)) -> dict:
    """Institutional knowledge base — candidate + curated lessons from past recoveries."""
    from app.services.knowledge import list_candidates

    rows = [S.knowledge_view(k) for k in list_candidates(session)]
    return {"knowledge": rows,
            "pending": len([r for r in rows if r["status"] == "PENDING_REVIEW"]),
            "approved": len([r for r in rows if r["status"] == "APPROVED"])}


class ReviewBody(BaseModel):
    decision: str = "approve"  # approve | reject
    reason: str = ""

    @field_validator("decision")
    @classmethod
    def _decision_explicit(cls, v: str) -> str:
        if v not in ("approve", "reject"):
            raise ValueError("decision must be exactly 'approve' or 'reject'")
        return v


@router.post("/knowledge/{candidate_id}/review")
def review_knowledge(candidate_id: str, body: ReviewBody, session: Session = Depends(get_session),
                     principal: Principal = Depends(get_principal)) -> dict:
    """Curate a candidate lesson into institutional knowledge (reviewer-role-gated)."""
    from app.services.knowledge import review_knowledge as _review

    kc = _review(session, candidate_id, principal, decision=body.decision, reason=body.reason)
    session.commit()
    return {"ok": True, "status": kc.status.value, "reviewed_by": kc.reviewed_by}


@router.get("/governance")
def governance(session: Session = Depends(get_session)) -> dict:
    """Live governance & compliance posture: security, logging, auditability, reliability,
    control-framework alignment, and honest gaps."""
    from app.services.governance import posture

    return posture(session)


@router.get("/security")
def security(session: Session = Depends(get_session)) -> dict:
    """Live security posture: edge hardening (headers, rate limiting, body guard), keyed audit
    signing + integrity, the classified security-event detection stream, and honest gaps."""
    from app.services.security_posture import posture

    return posture(session)


@router.get("/integration")
def integration(session: Session = Depends(get_session)) -> dict:
    """ISA-95 hierarchy, Unified-Namespace topics, and the connector catalog."""
    return S.integration_view(session)


@router.get("/integration/shadow")
def shadow_scorecard() -> dict:
    """Shadow scorecard: runs the deterministic cores over labeled contract-v0.1 event bundles, compares
    each verdict to the labeled outcome, and reports agreement, a confusion matrix, Cohen's κ and
    false-closure detection. It writes nothing (writes_performed=0). The bundles are synthetic."""
    from app.services.shadow_scorecard import run_scorecard

    return run_scorecard()


@router.get("/incidents/{incident_id}/diagnosis")
def diagnosis(incident_id: str, session: Session = Depends(get_session)) -> dict:
    inc = _incident(session, incident_id)
    return S.diagnosis_view(session, inc)


@router.post("/alerts/{alert_id}/triage")
def triage_alert(alert_id: str, session: Session = Depends(get_session),
                 principal: Principal = Depends(get_principal)) -> dict:
    from app.adapters.mes_port import UpstreamAlertDTO
    from app.domain.models import UpstreamAlert

    _require_role(principal, _SUPERVISION, "triaging an alert")
    row = session.get(UpstreamAlert, alert_id)
    if row is None:
        raise HTTPException(404, f"alert {alert_id} not found")
    dto = UpstreamAlertDTO(
        id=row.id, source=row.source, kind=row.kind, machine_id=row.machine_id, order_id=row.order_id,
        fault_code=row.fault_code,
        severity=row.severity.value if hasattr(row.severity, "value") else str(row.severity),
        message=row.message, signals=row.signals or {}, detected_at=row.detected_at, status=row.status,
    )
    inc = _svc(session).triage_from_alert(dto)
    session.commit()
    return {"ok": True, "incident_id": inc.id, "state": inc.state.value,
            "diagnosis": S.diagnosis_view(session, inc)}


@router.post("/incidents/{incident_id}/diagnosis/accept")
def accept_diagnosis(incident_id: str, session: Session = Depends(get_session),
                     principal: Principal = Depends(get_principal)) -> dict:
    _require_role(principal, _SUPERVISION, "accepting a diagnosis")
    with incident_lock(incident_id):
        inc = _incident(session, incident_id)
        _svc(session).accept_diagnosis(inc, principal)
        session.commit()
        return {"ok": True, "state": inc.state.value}


# ── generic gateway tool call (every action passes the gateway) ───────────────
class ToolCall(BaseModel):
    args: dict = {}
    # Bounded like the other client-supplied keys: it names a lock and an audit row.
    incident_id: Optional[str] = Field(default=None, min_length=1, max_length=128)
    idempotency_key: Optional[str] = Field(default=None, max_length=200)


@router.post("/tools/{tool_name}")
def call_tool(tool_name: str, body: ToolCall, session: Session = Depends(get_session),
              principal: Principal = Depends(get_principal)) -> dict:
    from contextlib import nullcontext
    from uuid import uuid4

    from app.gateway import incident_for_call

    # The incident comes from the arguments when the body does not name it, so the call is locked, audited
    # and breaker-scoped under the mission it acts on (the gateway refuses a body that names another one).
    acts_on = incident_for_call(session, tool_name, body.args)
    incident_id = body.incident_id or acts_on
    # A body that names no incident is a 404 before any lock is taken. When the arguments act on a
    # different incident, the gateway's 422 for the mismatch is the more useful answer, so leave it that.
    if (body.incident_id and (acts_on is None or acts_on == body.incident_id)
            and session.get(Incident, body.incident_id) is None):
        raise HTTPException(404, f"incident {body.incident_id} not found")
    with incident_lock(incident_id) if incident_id else nullcontext():
        # Read the incident only once the lock is held, and drop anything cached before it: a call
        # racing the closing advance must see the state that advance committed, as the dedicated
        # grant route does.
        session.expire_all()
        inc = session.get(Incident, incident_id) if incident_id else None
        # A call with no incident runs unlocked, so it gets an audit chain of its own: a shared
        # "adhoc" chain made concurrent calls race for the same (correlation_id, seq) and fail with a 500.
        correlation = inc.correlation_id if inc else f"adhoc-{uuid4().hex}"
        out = gateway_execute(session, tool_name=tool_name, raw_args=body.args, principal=principal,
                              correlation_id=correlation, incident_id=incident_id,
                              idempotency_key=body.idempotency_key, port=build_port(session),
                              reasoning=build_reasoning())
        session.commit()
    return out.model_dump(mode="json")


# ── orchestrated human/agent actions ─────────────────────────────────────────
class AdvanceBody(BaseModel):
    # Bounded: each cycle is a DB write + a full re-evaluation, so an unbounded n is a cheap way to pin
    # a worker. 100 covers every step of the scripted scenario (the largest single step is 29).
    n: int = Field(default=1, ge=1, le=100)


class EvidenceBody(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    value_num: Optional[float] = None
    value_text: str = ""
    unit: str = ""
    source: str = ""
    # A completion sign-off: exactly true or false, with optional notes (never free text).
    completed: Optional[StrictBool] = None
    notes: str = Field(default="", max_length=2000)
    # One key per submission the person makes (the UI makes one each time the dialog opens): a network retry
    # replays, while a genuine re-inspection with the same result is a new submission. Without it the key is
    # derived from the content (recovery_service._default_key).
    idempotency_key: Optional[str] = Field(default=None, min_length=1, max_length=128)

    @field_validator("value_num", mode="before")
    @classmethod
    def _no_bool(cls, v):
        if isinstance(v, bool):
            raise ValueError("value_num must be a number, not a boolean")
        return v


class ApprovalBody(BaseModel):
    decision: str = "approve"  # approve | reject
    reason: str = ""

    @field_validator("decision")
    @classmethod
    def _decision_explicit(cls, v: str) -> str:
        if v not in ("approve", "reject"):
            raise ValueError("decision must be exactly 'approve' or 'reject'")
        return v


MAX_SEQUENCE = 2**53 - 1
# A machine's first batch may start anywhere up to here; a later batch may skip at most MAX_SEQUENCE_SKIP past
# the last reading received (a skip is a hole, recorded as a gap cycle). Together they keep a gateway from
# pushing a machine's sequence near MAX_SEQUENCE and locking its telemetry for good.
MAX_FIRST_SEQUENCE = 2**31
MAX_SEQUENCE_SKIP = 1_000_000
_SIGNAL_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")


class TelemetryReading(BaseModel):
    # NaN/Infinity are rejected at the edge: SQLite stores NaN as NULL, which would silently turn a bad
    # reading into a missing one. An unknown field (an ``observed_at`` the API does not store, a typo'd
    # signal) is rejected too, never silently dropped.
    model_config = ConfigDict(allow_inf_nan=False, extra="forbid")

    vibration: Optional[float] = None
    temperature: Optional[float] = None
    cycle_time: Optional[float] = None
    scrap_pct: Optional[float] = None
    fault_code: Optional[str] = Field(default=None, max_length=32)
    # Machine-class signals beyond the standard ones (melt_temperature, injection_pressure, ...).
    extra: dict[str, float] = Field(default_factory=dict, max_length=32)

    @field_validator("extra")
    @classmethod
    def _extra_is_only_extra(cls, v: dict[str, float]) -> dict[str, float]:
        bad = [k for k, x in v.items() if not math.isfinite(x)]
        if bad:
            raise ValueError(f"non-finite values for {bad}")
        # An extra signal named like a standard reading ("vibration", "fault_code") or like server metadata
        # ("observed_at") would shadow the value the evaluator closes on. It is refused, not merged.
        reserved = sorted(k for k in v if is_reserved_signal(k))
        if reserved:
            raise ValueError(f"extra may not carry reserved or standard field(s) {reserved}; "
                             "send a standard reading in its own field")
        malformed = sorted(k for k in v if not _SIGNAL_NAME.fullmatch(k))
        if malformed:
            raise ValueError(f"extra signal names must be lower_snake_case (max 64 characters): {malformed}")
        return v

    @field_validator("fault_code")
    @classmethod
    def _one_spelling(cls, v: Optional[str]) -> Optional[str]:
        # Stored normalised (ADR 0006, rule c): "f27", " F27" and "F27" + U+200B are all F27. A code that is not
        # ASCII letters, digits and _ . : / - once normalised is refused, so a look-alike letter from another
        # script cannot pass for a different code.
        code = normalize_fault_code(v)
        if not is_well_formed(code):
            raise ValueError("a fault code may contain only ASCII letters, digits and _ . : / -")
        return code

    @model_validator(mode="after")
    def _physically_plausible(self) -> TelemetryReading:
        bad = [f"{name}={value}" for name, value in (("vibration", self.vibration), ("temperature", self.temperature),
                                                     ("cycle_time", self.cycle_time), ("scrap_pct", self.scrap_pct))
               if value is not None and not plausible(name, value)]
        if bad:
            raise ValueError(f"physically implausible reading(s): {', '.join(bad)} (ranges: "
                             + ", ".join(f"{k} {lo:g} to {hi:g}" for k, (lo, hi) in PLAUSIBLE.items()
                                         if k in _STANDARD_SIGNALS) + ")")
        return self

    @model_validator(mode="after")
    def _carries_a_signal(self) -> TelemetryReading:
        if self.fault_code is None and not self.extra and all(
            x is None for x in (self.vibration, self.temperature, self.cycle_time, self.scrap_pct)
        ):
            raise ValueError("a reading must carry at least one signal or a fault code")
        return self


class TelemetryBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # The edge gateway numbers its readings. The first reading of this batch carries ``sequence_start``, the
    # next one ``sequence_start + 1``, and so on. A batch that starts at or below the last number received for
    # the machine is a replay or out of order, and is refused: the same readings never count twice.
    # Bounded so seq + batch length always fits a 64-bit column (2^53 - 1 also keeps it exact in JSON).
    sequence_start: int = Field(ge=1, le=MAX_SEQUENCE)
    readings: list[TelemetryReading] = Field(min_length=1, max_length=1000)


@router.post("/telemetry/{machine_id}")
def ingest_telemetry(machine_id: str, body: TelemetryBody, session: Session = Depends(get_session),
                     principal: Principal = Depends(get_principal)) -> dict:
    """Ingest real telemetry readings for a machine. Every open verification window on the machine reads
    them in sequence order instead of synthetic samples (a reading is never used up by one window); the
    same evaluator then verifies recovery on real data.
    This is the seam a real edge gateway or historian stream would feed. Only the integration principal
    may post here."""
    from app.domain.base import utcnow
    from app.domain.models import Machine, TelemetrySample
    from app.services.telemetry import last_live_seq

    if principal.role != Role.INTEGRATION:
        # Readings are what the evaluator closes on, so only the machine's integration may supply them.
        raise HTTPException(403, f"telemetry ingest requires the integration role, not {principal.role.value}")
    machine = session.get(Machine, machine_id)
    if machine is None:
        raise HTTPException(404, f"machine {machine_id} not found")
    # A batch lands under the lock of every incident on the machine (taken in id order, the only place that
    # holds more than one), so it is either received before a closing advance reads the stream or after the
    # incident has closed; never in between, where closure would rest on a stream it did not fully read. The
    # same locks serialise two batches for one machine, so the sequence check below cannot race itself.
    incident_ids = sorted(i.id for i in session.exec(select(Incident).where(Incident.machine_id == machine_id)).all())
    with ExitStack() as held:
        held.enter_context(incident_lock(f"machine:{machine_id}"))  # batches for a machine with no incident yet
        for incident_id in incident_ids:
            held.enter_context(incident_lock(incident_id))
        last = last_live_seq(session, machine_id)
        if body.sequence_start <= last:
            raise HTTPException(409, f"sequence {body.sequence_start} is not after the last reading received for "
                                     f"{machine_id} ({last}); a replayed or out-of-order batch is refused. "
                                     f"Next sequence: {last + 1}.")
        limit = MAX_FIRST_SEQUENCE if last == 0 else last + 1 + MAX_SEQUENCE_SKIP
        if body.sequence_start > limit:
            raise HTTPException(422, f"sequence {body.sequence_start} is too far ahead (at most {limit} "
                                     f"{'for a first batch' if last == 0 else f'after {last}'}). "
                                     f"Next sequence: {last + 1}.")
        for i, r in enumerate(body.readings):
            session.add(TelemetrySample(
                tenant_id=machine.tenant_id, machine_id=machine_id, seq=body.sequence_start + i,
                vibration=r.vibration, temperature=r.temperature, cycle_time=r.cycle_time,
                scrap_pct=r.scrap_pct, fault_code=r.fault_code, extra=r.extra, source="ingested",
                received_at=utcnow(),
            ))
        session.commit()
    return {"ok": True, "machine_id": machine_id, "ingested": len(body.readings),
            "next_seq": body.sequence_start + len(body.readings)}


@router.post("/incidents/{incident_id}/contract/draft")
def draft(incident_id: str, session: Session = Depends(get_session),
          principal: Principal = Depends(get_principal)) -> dict:
    _require_role(principal, _SUPERVISION, "asking the agent to draft a recovery contract")
    with incident_lock(incident_id):
        inc = _incident(session, incident_id)
        c = _svc(session).draft_contract(inc, requested_by=principal)
        session.commit()
        return {"ok": True, "contract_id": c.id, "state": inc.state.value}


@router.post("/incidents/{incident_id}/contract/review")
def review(incident_id: str, session: Session = Depends(get_session),
           principal: Principal = Depends(get_principal)) -> dict:
    _require_role(principal, _SUPERVISION, "reviewing a recovery contract")
    with incident_lock(incident_id):
        inc = _incident(session, incident_id)
        _svc(session).review_contract(inc, principal)
        session.commit()
        return {"ok": True, "state": inc.state.value}


@router.post("/evidence/{requirement_id}/submit")
def submit_evidence(requirement_id: str, body: EvidenceBody, session: Session = Depends(get_session),
                    principal: Principal = Depends(get_principal)) -> dict:
    req = session.get(EvidenceRequirement, requirement_id)
    if req is None:
        raise HTTPException(404, "evidence requirement not found")
    with incident_lock(req.incident_id):
        return _submit_evidence(session, principal, req, body)


def _submit_evidence(session: Session, principal: Principal, req: EvidenceRequirement,
                     body: EvidenceBody) -> dict:
    requirement_id = req.id
    inc = _incident(session, req.incident_id)
    out = _svc(session).submit_evidence(inc, principal, requirement_id=requirement_id,
                                        value_num=body.value_num, value_text=body.value_text,
                                        unit=body.unit, source=body.source,
                                        completed=body.completed, notes=body.notes,
                                        idem=body.idempotency_key)
    session.commit()
    return out.model_dump(mode="json")


@router.post("/approvals/{requirement_id}/decide")
def decide(requirement_id: str, body: ApprovalBody, session: Session = Depends(get_session),
           principal: Principal = Depends(get_principal)) -> dict:
    req = session.get(ApprovalRequirement, requirement_id)
    if req is None:
        raise HTTPException(404, "approval requirement not found")
    with incident_lock(req.incident_id):
        return _decide(session, principal, req, body)


def _decide(session: Session, principal: Principal, req: ApprovalRequirement, body: ApprovalBody) -> dict:
    requirement_id = req.id
    inc = _incident(session, req.incident_id)
    out = _svc(session).record_approval(inc, principal, requirement_id=requirement_id,
                                        decision=body.decision, reason=body.reason)
    session.commit()
    return out.model_dump(mode="json")


@router.post("/incidents/{incident_id}/monitoring/start")
def start_monitoring(incident_id: str, session: Session = Depends(get_session),
                     principal: Principal = Depends(get_principal)) -> dict:
    _require_role(principal, _SUPERVISION, "starting recovery monitoring")
    with incident_lock(incident_id):
        inc = _incident(session, incident_id)
        _svc(session).start_monitoring(inc, principal)
        session.commit()
        return {"ok": True, "state": inc.state.value}


@router.post("/incidents/{incident_id}/advance")
def advance(incident_id: str, body: AdvanceBody, session: Session = Depends(get_session),
            principal: Principal = Depends(get_principal)) -> dict:
    # Advancing stands in for production time passing (demo controllability); the supervisor running the
    # verification window drives it.
    _require_role(principal, _SUPERVISION, "advancing verification cycles")
    with incident_lock(incident_id):
        inc = _incident(session, incident_id)
        out = _svc(session).advance(inc, body.n)
        session.commit()
        return out


@router.post("/incidents/{incident_id}/contingency/approve")
def approve_contingency(incident_id: str, session: Session = Depends(get_session),
                        principal: Principal = Depends(get_principal)) -> dict:
    _require_role(principal, _SUPERVISION, "approving a contingency")
    with incident_lock(incident_id):
        inc = _incident(session, incident_id)
        _svc(session).approve_contingency(inc, principal)
        session.commit()
        return {"ok": True, "state": inc.state.value}


@router.post("/incidents/{incident_id}/contingency/complete")
def complete_contingency(incident_id: str, session: Session = Depends(get_session),
                         principal: Principal = Depends(get_principal)) -> dict:
    _require_role(principal, _TECHNICIAN, "completing the contingency work")
    with incident_lock(incident_id):
        inc = _incident(session, incident_id)
        _svc(session).complete_contingency(inc, principal)
        session.commit()
        return {"ok": True, "state": inc.state.value}
