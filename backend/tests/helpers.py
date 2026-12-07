"""Reusable flow helpers for tests."""

from __future__ import annotations

from datetime import timedelta

from sqlmodel import Session, select

from app.auth import Principal
from app.domain.base import utcnow
from app.domain.enums import EvidenceKind
from app.domain.models import (
    ApprovalDecision,
    ApprovalRequirement,
    EvidenceItem,
    EvidenceRequirement,
    Incident,
    Intervention,
    RecoveryContract,
    User,
)
from app.seed.northstar import IDS
from app.workflow.recovery_service import RecoveryService


def principal(session: Session, username: str) -> Principal:
    u = session.exec(select(User).where(User.username == username)).first()
    return Principal(u.id, u.username, u.role, u.plant_id, u.tenant_id)


def req_id(session: Session, contract_id: str, key: str) -> str:
    r = session.exec(select(EvidenceRequirement).where(EvidenceRequirement.contract_id == contract_id)
                     .where(EvidenceRequirement.key == key)).first()
    return r.id


def appr_id(session: Session, contract_id: str, key: str) -> str:
    r = session.exec(select(ApprovalRequirement).where(ApprovalRequirement.contract_id == contract_id)
                     .where(ApprovalRequirement.key == key)).first()
    return r.id


def to_monitoring(session: Session) -> tuple[RecoveryService, Incident, RecoveryContract]:
    """Draft → evidence → approve → start monitoring. Returns at MONITORING_RECOVERY (window 1)."""
    svc = RecoveryService(session)
    inc = session.get(Incident, IDS["incident"])
    sup = principal(session, "s.vega")
    tech = principal(session, "a.lang")
    c1 = svc.draft_contract(inc)
    svc.review_contract(inc, sup)
    svc.submit_evidence(inc, tech, requirement_id=req_id(session, c1.id, "technician_completion"),
                        completed=True)
    svc.submit_evidence(inc, tech, requirement_id=req_id(session, c1.id, "post_alignment_measurement"),
                        value_num=3.6, unit="mm/s")
    svc.record_approval(inc, sup, requirement_id=appr_id(session, c1.id, "contract_review"))
    svc.start_monitoring(inc)
    return svc, inc, c1


def to_reopened(session: Session) -> tuple[RecoveryService, Incident]:
    svc, inc, _c1 = to_monitoring(session)
    svc.advance(inc, 17)  # triggers reopen at cycle 17
    session.refresh(inc)
    return svc, inc


def to_window2_stable(session: Session, cycles: int = 30) -> tuple[RecoveryService, Incident, RecoveryContract]:
    svc, inc = to_reopened(session)
    sup = principal(session, "s.vega")
    tech = principal(session, "a.lang")
    svc.approve_contingency(inc, sup)
    c2 = svc._contract(inc)
    svc.submit_evidence(inc, tech, requirement_id=req_id(session, c2.id, "technician_completion_2"),
                        completed=True)
    svc.submit_evidence(inc, tech, requirement_id=req_id(session, c2.id, "bearing_post_measurement"),
                        value_num=3.1, unit="mm/s")
    svc.complete_contingency(inc)
    svc.advance(inc, cycles)
    return svc, inc, c2


def to_quality_released(session: Session, cycles: int = 30) -> tuple[RecoveryService, Incident, RecoveryContract]:
    """Reach a verified-ELIGIBLE state on the bearing contract: ``cycles`` stable cycles + first-piece +
    quality release, but NOT yet finalized — so ``finalize`` can be called/observed under the ceiling.
    The evaluator verdict is 'verified'; only finalize() (the comparable-conditions gate) decides closure."""
    svc, inc, c2 = to_window2_stable(session, cycles=cycles)
    qual = principal(session, "q.idris")
    svc.submit_evidence(inc, qual, requirement_id=req_id(session, c2.id, "first_piece_quality"),
                        value_text="pass")
    svc.record_approval(inc, qual, requirement_id=appr_id(session, c2.id, "quality_release"),
                        reason="first-piece passed; lots dispositioned")
    return svc, inc, c2


def backdate_repair(session: Session, incident: Incident, *, hours: float = 1.0,
                    contract: RecoveryContract | None = None) -> None:
    """Move the repair a test's evidence is anchored to back in time, so the test can submit readings
    observed earlier than "now" that still postdate the work: the technician's completion sign-off on the
    contract (the incident's current one by default), and before it the approval of the work (the
    intervention's proposal, or for a contingency the approval of that work)."""
    when = utcnow() - timedelta(hours=hours)
    contract = contract or session.get(RecoveryContract, incident.current_contract_id)
    for apr in session.exec(select(ApprovalRequirement).where(ApprovalRequirement.contract_id == contract.id)
                            .where(ApprovalRequirement.required_before == "contingency")).all():
        for d in session.exec(select(ApprovalDecision).where(ApprovalDecision.requirement_id == apr.id)).all():
            d.decided_at = when - timedelta(minutes=1)
            session.add(d)
    for req in session.exec(select(EvidenceRequirement).where(EvidenceRequirement.contract_id == contract.id)
                            .where(EvidenceRequirement.kind == EvidenceKind.COMPLETION)).all():
        for it in session.exec(select(EvidenceItem).where(EvidenceItem.requirement_id == req.id)).all():
            it.evidence_timestamp = it.received_at = when
            session.add(it)
    itv = session.get(Intervention, contract.intervention_id) if contract.intervention_id else None
    if itv is not None:
        itv.proposed_at = when - timedelta(minutes=1)
        if itv.completed_at is not None:
            itv.completed_at = when
        session.add(itv)
    session.flush()


def replay_upload(session: Session, incident: Incident) -> dict:
    """Run an uploaded mission's replay the way people do: the supervisor starts it, it stops for the
    technician's evidence, the technician submits their own, and the supervisor runs it again."""
    from app.services.uploaded_verification import run_uploaded_verification

    sup = principal(session, "s.vega")
    first = run_uploaded_verification(session, incident, sup)
    assert first["outcome"] == "awaiting_evidence", first
    tech, svc = principal(session, "a.lang"), RecoveryService(session)
    cid = incident.current_contract_id
    svc.submit_evidence(incident, tech, requirement_id=req_id(session, cid, "technician_completion"),
                        completed=True)
    svc.submit_evidence(incident, tech, requirement_id=req_id(session, cid, "post_alignment_measurement"),
                        value_num=3.6, unit="mm/s")
    return run_uploaded_verification(session, incident, sup)
