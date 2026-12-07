"""Helpers the write paths share with closure: observation provenance labels, the repair anchor a submission
is checked against, and the telemetry basis shown on the verdict and certificate.

Closure itself is decided in one place, ``closure_invariant.closure_invariant`` (ADR 0006). The gateway and
the cycle engine apply some of the same rules at write time; the invariant re-applies all of them at closure.
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlmodel import Session, select

from app.domain.enums import EvidenceKind, EvidenceStatus
from app.domain.models import (
    ApprovalDecision,
    ApprovalRequirement,
    EvidenceRequirement,
    Intervention,
    RecoveryContract,
    RecoveryObservation,
    RecoveryWindow,
)
from app.services.evidence import decisive_item

# Observation source labels. Ingested readings carry their own source (e.g. "ingested", "upload:<file>").
SYNTHETIC_SOURCE = "SyntheticMesPort"
GAP_SOURCE = "telemetry_gap"

# Evidence phases the evaluator re-checks at closure. Quality-release evidence is checked through the
# contract's QUALITY conditions and the quality-release rule (services/quality.py).
_CLOSURE_PHASES = ("monitoring", "closure")


UPLOAD_SOURCE_PREFIX = "upload:"

# Gateway tools through which a person reports a result or a decision that closure rests on.
_SUBMISSION_TOOLS = frozenset({"submit_evidence", "record_human_approval"})


def is_synthetic(obs: RecoveryObservation) -> bool:
    return obs.source == SYNTHETIC_SOURCE


def is_uploaded(obs: RecoveryObservation) -> bool:
    return (obs.source or "").startswith(UPLOAD_SOURCE_PREFIX)


def _counts_outside_demo(obs: RecoveryObservation) -> bool:
    """Outside demo mode only telemetry posted by the integration role counts toward closure: not generated
    cycles, and not an uploaded export, which is a historical replay that can show a relapse but not prove a
    recovery happening now."""
    return not (is_synthetic(obs) or is_uploaded(obs))


def is_gap(obs: RecoveryObservation) -> bool:
    return obs.source == GAP_SOURCE


def work_floor(session: Session, contract: RecoveryContract) -> Optional[datetime]:
    """The earliest moment the technician's completion sign-off can describe: when the work was approved.

    For a contingency contract (one with a ``contingency`` approval) that is the latest approval of the
    contingency; ``None`` while it is not approved (or its latest decision is a rejection). Otherwise it is
    when the intervention was proposed (the contract only exists once the diagnosis was accepted), falling
    back to the contract's creation.
    """
    contingency = session.exec(
        select(ApprovalRequirement).where(ApprovalRequirement.contract_id == contract.id)
        .where(ApprovalRequirement.required_before == "contingency")
    ).first()
    if contingency is not None:
        latest = _latest_decision(session, contingency.id)
        if latest is None or latest.decision != "approve":
            return None
        return latest.decided_at
    intervention = session.get(Intervention, contract.intervention_id) if contract.intervention_id else None
    if intervention is not None and intervention.proposed_at is not None:
        return intervention.proposed_at
    return contract.created_at


def completion_requirement(session: Session, contract: RecoveryContract) -> Optional[EvidenceRequirement]:
    return session.exec(
        select(EvidenceRequirement).where(EvidenceRequirement.contract_id == contract.id)
        .where(EvidenceRequirement.kind == EvidenceKind.COMPLETION)
    ).first()


def repair_anchor(session: Session, contract: RecoveryContract) -> Optional[datetime]:
    """When the repair this contract verifies counts as completed: the moment the system received the
    technician's completion sign-off that currently decides the requirement, if it confirms the work is done.

    The receipt time, not the sign-off's own stamp: the stamp is the caller's choice (checked only against
    ``work_floor``), so it must not be able to pull earlier evidence or cycles after the repair. ``None``
    while there is no confirmed sign-off (none yet, or the newest says the work is not completed). A
    contract without a completion requirement falls back to ``work_floor``. Every other piece of evidence
    has to be observed at or after this moment, and only cycles recorded at or after it count, so a new
    sign-off restarts the stable count (closure_invariant.counted_cycles).
    """
    req = completion_requirement(session, contract)
    if req is None:
        return work_floor(session, contract)
    item = decisive_item(session, req.id)
    if item is None or not (item.valid and item.status == EvidenceStatus.VALIDATED):
        return None
    return item.received_at


def _latest_decision(session: Session, requirement_id: str) -> Optional[ApprovalDecision]:
    return session.exec(
        select(ApprovalDecision).where(ApprovalDecision.requirement_id == requirement_id)
        .order_by(ApprovalDecision.decided_at.desc())  # type: ignore[attr-defined]
    ).first()


def counted_streak(session: Session, contract: RecoveryContract, window: RecoveryWindow,
                   observations: list[RecoveryObservation]) -> int:
    """How many of the window's newest cycles count toward closure: the closure invariant's count (ADR 0006).
    Kept for the sensor-trust view, which judges the sensors over the cycles that close."""
    from app.services.closure_invariant import check_closure

    return check_closure(session, contract).counted


def telemetry_basis(observations: list[RecoveryObservation], streak: int) -> dict:
    """Where the cycles behind the stable streak came from, for the verdict, the outcome and the certificate."""
    counted = observations[-streak:] if streak > 0 else []
    synthetic = sum(1 for o in counted if is_synthetic(o))
    uploaded = sum(1 for o in counted if is_uploaded(o))
    return {
        "observed_cycles": len(observations),
        "synthetic_cycles": sum(1 for o in observations if is_synthetic(o)),
        "gap_cycles": sum(1 for o in observations if is_gap(o)),
        "counted_cycles": len(counted),
        "counted_synthetic_cycles": synthetic,
        # Rows replayed from an uploaded export: a historical replay, counted only in demo mode.
        "counted_uploaded_cycles": uploaded,
        "basis": ("synthetic" if counted and synthetic == len(counted)
                  else "uploaded" if counted and uploaded == len(counted)
                  else "mixed" if synthetic or uploaded else "recorded" if counted else "none"),
    }
