"""Evidence validation: freshness, validity rules, and requirement satisfaction.

A condition can only be satisfied by **fresh, valid, role-appropriate** evidence. Stale telemetry or
a wrong-role submission cannot satisfy a requirement — enforced here, asserted by tests.
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlmodel import Session, select

from app.domain.base import utcnow
from app.domain.enums import EvidenceKind, EvidenceStatus
from app.domain.models import EvidenceItem, EvidenceRequirement


def compute_freshness(item: EvidenceItem) -> int:
    if item.evidence_timestamp is None:
        return 0
    base = item.received_at or utcnow()
    return max(int((base - item.evidence_timestamp).total_seconds()), 0)


def validate_item(item: EvidenceItem, requirement: EvidenceRequirement) -> EvidenceItem:
    """Set ``freshness_s``, ``valid`` and ``status`` on a submitted item per the requirement."""
    item.freshness_s = compute_freshness(item)

    # Role must match the requirement's assigned role (defence in depth; gateway also checks).
    if item.submitted_role != requirement.assigned_role:
        item.valid = False
        item.status = EvidenceStatus.REJECTED
        item.conflict_reason = (
            f"submitted by role {item.submitted_role.value}, requires {requirement.assigned_role.value}"
        )
        return item

    # Freshness gate
    if requirement.freshness_max_s is not None and item.freshness_s > requirement.freshness_max_s:
        item.valid = False
        item.status = EvidenceStatus.EXPIRED
        item.conflict_reason = (
            f"stale: {item.freshness_s}s old > max {requirement.freshness_max_s}s"
        )
        return item

    # Validity rule. A completion sign-off is always a confirmation, whatever rule an older contract stored
    # for it: free text such as "NOT completed - could not access coupling" must never count as one.
    rule = requirement.validity_rule or {}
    rtype = "confirmation" if requirement.kind == EvidenceKind.COMPLETION else rule.get("type", "present")
    ok = True
    reason = ""
    if rtype == "confirmation":
        ok = confirms_completion(item.value_text)
        reason = "" if ok else "the technician did not confirm the work is completed"
    elif rtype == "numeric":
        v = item.value_num
        lo, hi = rule.get("min"), rule.get("max")
        if v is None:
            ok, reason = False, "no numeric value"
        elif lo is not None and v < lo:
            ok, reason = False, f"{v} < min {lo}"
        elif hi is not None and v > hi:
            ok, reason = False, f"{v} > max {hi}"
    elif rtype == "pass_fail":
        expect = rule.get("expect", "pass")
        got = (item.value_text or "").strip().lower() or ("pass" if item.value_num == 1 else "fail")
        ok = got == expect
        reason = "" if ok else f"expected {expect}, got {got}"
    elif rtype == "approval":
        got = (item.value_text or "").strip().lower()
        ok = got in {"approve", "approved", "yes", "true"}
        reason = "" if ok else "not an approval"
    elif rtype == "present":
        ok = bool((item.value_text or "").strip()) or item.value_num is not None or bool(item.file_ref)
        reason = "" if ok else "empty submission"
    else:
        ok, reason = False, f"unknown validity rule {rtype!r}"

    item.valid = ok
    item.status = EvidenceStatus.VALIDATED if ok else EvidenceStatus.REJECTED
    if not ok:
        item.conflict_reason = reason
    return item


def unit_problem(requirement: EvidenceRequirement, unit: Optional[str]) -> Optional[str]:
    """Why a measurement's unit does not fit its requirement, or None.

    A numeric rule that names a unit (``{"type": "numeric", ..., "unit": "mm/s"}``) accepts that unit only,
    spelled exactly: 3.6 in/s is about 91 mm/s, so comparing the bare number with a mm/s limit would pass a
    reading 25 times over it. There is no conversion table: the person measuring converts. A rule with no
    unit (contracts drafted before units were recorded) accepts any.
    """
    want = (requirement.validity_rule or {}).get("unit")
    if requirement.kind != EvidenceKind.NUMERIC_MEASUREMENT or not want:
        return None
    got = (unit or "").strip()
    if got == want:
        return None
    if not got:
        return f"'{requirement.key}' is measured in {want}; send the unit with the value"
    return (f"unit '{got}' does not match '{requirement.key}', which is measured in {want}; convert the reading "
            f"to {want} and submit it again")


COMPLETED = "completed"
NOT_COMPLETED = "not completed"


def completion_text(completed: bool, notes: str = "") -> str:
    """How a structured completion sign-off is stored: the verdict on the first line, the notes after it."""
    head = COMPLETED if completed else NOT_COMPLETED
    notes = (notes or "").strip()
    return f"{head}\n{notes}" if notes else head


def confirms_completion(value_text: Optional[str]) -> bool:
    """True only for a sign-off stored by ``completion_text(True, ...)``: its first line is exactly "completed"."""
    return (value_text or "").split("\n", 1)[0] == COMPLETED


def is_fresh_at(item: EvidenceItem, requirement: EvidenceRequirement, as_of: datetime) -> bool:
    """Re-check an item's freshness at *use* time, not only at submission.

    Closes a time-of-check/time-of-use gap (C2): evidence validated as fresh when received can age
    past its freshness budget before it is used to *close* a contract. The same budget
    (``freshness_max_s``) is re-evaluated against ``as_of`` (closure time), so stale-at-closure
    evidence no longer satisfies a requirement even though it passed the submission-time gate. A
    requirement with no freshness budget is always fresh.
    """
    if requirement.freshness_max_s is None:
        return True
    ts = observed_at(item)
    if ts is None:
        return True
    age_s = max((as_of - ts).total_seconds(), 0.0)
    return age_s <= requirement.freshness_max_s


def observed_at(item: EvidenceItem) -> datetime:
    """When the evidence describes the plant: the observation time, never later than when it was received.

    Every ordering and every before/after comparison uses this. A device clock running ahead cannot make a
    result look newer than the moment the system learned of it."""
    if item.evidence_timestamp is None:
        return item.received_at
    if item.received_at is None:
        return item.evidence_timestamp
    return min(item.evidence_timestamp, item.received_at)


def items_newest_first(session: Session, requirement_id: str) -> list[EvidenceItem]:
    """Every item for a requirement, newest observation first (ties: the later submission first)."""
    items = session.exec(select(EvidenceItem).where(EvidenceItem.requirement_id == requirement_id)).all()
    return sorted(items, key=lambda it: (observed_at(it), it.received_at), reverse=True)


def decisive_item(session: Session, requirement_id: str) -> Optional[EvidenceItem]:
    """The item that decides a requirement: the newest observation, whatever its verdict.

    A newer failing or expired item is never skipped in favour of an older pass. Skipping it let a
    first piece that passed and was then re-inspected as failed still release quality and close the
    incident. A correction supersedes a result only by being a newer observation; the gateway refuses
    a passing submission that is older than the item that currently decides (``out_of_order``). A failing
    one received later decides regardless of its timestamp.
    """
    items = items_newest_first(session, requirement_id)
    if not items:
        return None
    newest = items[0]
    # A failing result that reached the system after the newest observation was received contradicts it, even
    # if its own timestamp is older: the later-received fail decides until a newer observation follows it.
    later_fails = [it for it in items
                   if it.status == EvidenceStatus.REJECTED and it.received_at > newest.received_at]
    return max(later_fails, key=lambda it: it.received_at) if later_fails else newest


def satisfying_item(
    session: Session,
    requirement_id: str,
    *,
    requirement: Optional[EvidenceRequirement] = None,
    as_of: Optional[datetime] = None,
) -> Optional[EvidenceItem]:
    """The decisive item if it satisfies the requirement, else None. Never falls back to an older item."""
    it = decisive_item(session, requirement_id)
    if it is None or not (it.valid and it.status == EvidenceStatus.VALIDATED):
        return None
    # C2: when evaluating *for use* (closure), re-check freshness as of that moment: a once-fresh item
    # that has since aged past its budget must not silently satisfy the requirement.
    if as_of is not None and requirement is not None and not is_fresh_at(it, requirement, as_of):
        return None
    return it


def requirement_satisfied(
    session: Session, requirement: EvidenceRequirement, *, as_of: Optional[datetime] = None
) -> bool:
    return satisfying_item(session, requirement.id, requirement=requirement, as_of=as_of) is not None


def missing_required(session: Session, contract_id: str, phase: str) -> list[EvidenceRequirement]:
    """Requirements for ``phase`` (monitoring|closure|quality_release) not yet satisfied."""
    reqs = session.exec(
        select(EvidenceRequirement)
        .where(EvidenceRequirement.contract_id == contract_id)
        .where(EvidenceRequirement.required_before == phase)
    ).all()
    return [r for r in reqs if not requirement_satisfied(session, r)]
