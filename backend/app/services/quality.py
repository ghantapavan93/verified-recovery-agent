"""Quality status + release enforcement.

Quality release is **only** satisfied by an explicit quality-engineer approval plus a passed
first-piece check. The model can never auto-release quality (PROHIBITED action class).
"""

from __future__ import annotations

from sqlmodel import Session, select

from app.adapters.mes_port import MesPort
from app.domain.enums import ApprovalStatus, ConditionKind, ConditionStatus, Role
from app.domain.models import ApprovalDecision, ApprovalRequirement, EvidenceRequirement, RecoveryCondition
from app.services.evidence import decisive_item


def quality_status(port: MesPort, *, machine_id: str, order_id: str | None) -> dict:
    q = port.get_quality_status(machine_id=machine_id, order_id=order_id)
    return {
        "order_id": q.order_id,
        "machine_id": q.machine_id,
        "on_hold": q.on_hold,
        "lots_on_hold": q.lots_on_hold,
        "open_checks": q.open_checks,
        "last_result": q.last_result,
        "source": q.source,
    }


def quality_release_satisfied(session: Session, contract_id: str) -> tuple[bool, str]:
    """True iff a quality-engineer approval for ``quality_release`` exists AND first-piece passed."""
    req = session.exec(
        select(ApprovalRequirement)
        .where(ApprovalRequirement.contract_id == contract_id)
        .where(ApprovalRequirement.key == "quality_release")
    ).first()
    if req is None:
        return False, "no quality_release approval requirement on contract"
    if req.status != ApprovalStatus.APPROVED:
        return False, "quality release not yet approved by quality engineer"

    # The latest decision is the one that counts; an older approval does not survive a newer denial.
    decision = session.exec(
        select(ApprovalDecision)
        .where(ApprovalDecision.requirement_id == req.id)
        .order_by(ApprovalDecision.decided_at.desc())  # type: ignore[attr-defined]
    ).first()
    if decision is None or decision.decision != "approve" or decision.decided_role != Role.QUALITY_ENGINEER:
        return False, "quality release approval must be made by a quality engineer"

    # The release must come after the result it releases. An approval given before the first-piece result
    # existed, or before a newer re-inspection, did not see that result and does not release it.
    for ev_req in session.exec(
        select(EvidenceRequirement)
        .where(EvidenceRequirement.contract_id == contract_id)
        .where(EvidenceRequirement.required_before == "quality_release")
    ).all():
        item = decisive_item(session, ev_req.id)
        if item is None:
            return False, f"no {ev_req.key} result for the quality release to rest on"
        if decision.decided_at < item.received_at:
            return False, f"quality release predates the latest {ev_req.key} result; release it again"

    # Fail CLOSED: a quality release must verify against an actual quality condition, and that condition
    # must be fully PASSED (not merely PASSING mid-window). Generalised off the machine-specific
    # "first_piece" key to any QUALITY-kind condition, so a contract can't quietly release with no check.
    quality_conds = session.exec(
        select(RecoveryCondition)
        .where(RecoveryCondition.contract_id == contract_id)
        .where(RecoveryCondition.kind == ConditionKind.QUALITY)
    ).all()
    if not quality_conds:
        return False, "contract has no quality condition to release against"
    if not all(c.status == ConditionStatus.PASSED for c in quality_conds):
        return False, "quality condition(s) not fully passed"
    return True, "quality release satisfied"
