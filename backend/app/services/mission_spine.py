"""Recovery Mission Spine — one mission object, seven stages.

The cure for "a collection of dashboards": this projects an incident onto a single seven-stage spine —
Intake → Reconstruction → Recovery Contract → Evidence Plan → Verification → Release Decision →
Qualification Record — and answers, at a glance, the four questions a plant always has:

    where does the mission stand · what is blocking it · who must act next · why isn't it VERIFIED yet.

It is a read-only projection of facts the system already records (lifecycle state + interventions +
contract + the deterministic evaluator + disposition). It decides nothing and changes no state.
"""

from __future__ import annotations

from sqlmodel import Session, select

from app.domain.enums import EvidenceStatus, InterventionStatus, WorkflowState
from app.domain.models import EvidenceRequirement, Incident, Intervention, RecoveryContract, RecoveryWindow
from app.services.disposition import assess_disposition
from app.services.evaluator import evaluate
from app.services.evidence import decisive_item, requirement_satisfied
from app.services.next_step import next_step, who_next_line

STAGES = ["Intake", "Reconstruction", "Recovery Contract", "Evidence Plan",
          "Verification", "Release Decision", "Qualification Record"]


def _evidence_state(session: Session, contract: RecoveryContract, monitoring_started: bool) -> tuple[bool, bool]:
    """(present, failed) for the contract's evidence.

    present: every monitoring-phase requirement is met. Before monitoring this is the same check that gates
    ``start_monitoring`` (validated and fresh); once the window is open, freshness was already enforced at the
    gate, so the newest result only has to be validated. failed: the newest result of any requirement was
    rejected, which is a real failure and the only evidence state shown in red.
    """
    reqs = session.exec(select(EvidenceRequirement).where(EvidenceRequirement.contract_id == contract.id)).all()
    decisive = {r.id: decisive_item(session, r.id) for r in reqs}
    failed = any(it is not None and it.status == EvidenceStatus.REJECTED for it in decisive.values())
    monitoring_reqs = [r for r in reqs if r.required_before == "monitoring"]
    if monitoring_started:
        present = all(
            decisive[r.id] is not None and decisive[r.id].valid and decisive[r.id].status == EvidenceStatus.VALIDATED
            for r in monitoring_reqs
        )
    else:
        present = all(requirement_satisfied(session, r) for r in monitoring_reqs)
    return present, failed


def assess_mission(session: Session, incident: Incident) -> dict:
    # Reconstruction is "done" once a supervisor has accepted the diagnosis (the intervention is recorded, not
    # merely proposed by the agent) OR the incident was reconstructed from an uploaded export.
    has_intervention = (
        session.exec(select(Intervention).where(Intervention.incident_id == incident.id)
                     .where(Intervention.status != InterventionStatus.PROPOSED)).first() is not None
        or bool(getattr(incident, "intake", None))
    )
    contract = (session.get(RecoveryContract, incident.current_contract_id)
                if incident.current_contract_id else None)
    has_contract = contract is not None
    ev = evaluate(session, contract) if contract else None
    disp = assess_disposition(session, incident) if contract else None

    monitoring_started = bool(contract) and session.exec(
        select(RecoveryWindow).where(RecoveryWindow.contract_id == contract.id)
    ).first() is not None
    evidence_ok, evidence_failed = (_evidence_state(session, contract, monitoring_started)
                                    if contract else (False, False))
    closed = incident.state == WorkflowState.VERIFIED_RECOVERY
    window_complete = bool(ev) and ev.stable_streak >= ev.required_stable_cycles
    disposition = disp["disposition"] if (disp and disp.get("available")) else "IN_PROGRESS"
    can_close = bool(disp and disp.get("can_close"))
    decided = disposition in ("VERIFIED", "FAILED", "ESCALATION_REQUIRED")
    contract_reviewed = has_contract and incident.state != WorkflowState.RECOVERY_CONTRACT_DRAFTED

    done = [
        True,                                              # Intake
        has_intervention,                                  # Reconstruction
        contract_reviewed,                                 # Recovery Contract (drafted + reviewed)
        bool(has_contract and evidence_ok),                # Evidence Plan
        window_complete,                                   # Verification
        decided,                                           # Release Decision (a terminal decision reached)
        bool(disposition == "VERIFIED" and can_close),     # Qualification Record
    ]
    current = next((i for i, d in enumerate(done) if not d), len(STAGES))  # len = complete
    complete = current == len(STAGES)

    # Red means a real failure: rejected evidence, a violated condition, a reading missing a judged signal, a
    # failed or escalated disposition, or closure refused. Waiting (for evidence, a first reading, a quality
    # release, or the closing cycle) is shown as in progress, never as blocked.
    blocked = (
        evidence_failed
        or bool(ev and (ev.violated_keys or ev.blocked_keys))
        or disposition in ("FAILED", "ESCALATION_REQUIRED")
        or incident.state == WorkflowState.INSUFFICIENT_EVIDENCE
    )
    if ev and ev.stable_streak > ev.required_stable_cycles:  # the closing cycle counts too: no "31/30"
        cyc = f"{ev.required_stable_cycles} stable cycles required · {ev.stable_streak} counted"
    else:
        cyc = f"{ev.stable_streak}/{ev.required_stable_cycles} stable cycles" if ev else ""

    summaries = [
        "Incident captured" + (f" · {incident.fault_code}" if incident.fault_code else ""),
        ("Intervention diagnosed & recorded" if has_intervention
         else "Diagnosis proposed · awaiting acceptance" if incident.state == WorkflowState.INTERVENTION_PROPOSED
         else "Awaiting agent triage / diagnosis"),
        ("Recovery Contract reviewed" if contract_reviewed else "Contract drafted — awaiting review") if has_contract else "No contract yet",
        (("Required evidence present & fresh" if evidence_ok
          else "Evidence rejected" if evidence_failed else "Collecting required evidence")
         if has_contract else "Pending contract"),
        ("Pending monitoring" if not (ev and monitoring_started)
         else "Waiting for first reading" if ev.observed_cycles == 0
         else f"Window complete · {cyc}" if window_complete else cyc),
        # A release decision exists only once the window is complete (or the incident failed or escalated);
        # before that, "In Progress" would read as a decision under way.
        ("All gates pass · closes on the next clean cycle" if (disp and disp.get("gates_pass") and not closed)
         else "Awaiting quality release" if disposition == "AWAITING_QUALITY"
         else disposition.replace("_", " ").title() if (disp and disp.get("available")
                                                         and (decided or window_complete or closed))
         else "Pending decision"),
        "Qualification Record issued" if (disposition == "VERIFIED" and can_close) else "Pending verified release",
    ]

    def status(i: int) -> str:
        if done[i]:
            return "done"
        if i == current:
            return "blocked" if blocked else "active"
        return "pending"

    stages = [{"index": i, "name": STAGES[i], "status": status(i), "summary": summaries[i]} for i in range(len(STAGES))]

    # who must act next: the same answer the action bar and the worker brief give (services/next_step.py)
    who = who_next_line(next_step(session, incident, disposition=disposition))

    if disposition == "VERIFIED":
        what_blocks = "Nothing — all release gates passed."
    elif not has_contract:
        what_blocks = ("No recovery contract yet: nothing defines recovery for this incident."
                       if has_intervention else "No diagnosis accepted yet, so there is nothing to verify.")
    elif not monitoring_started:
        what_blocks = ("Monitoring has not started: " + summaries[3].lower() + "."
                       if not evidence_ok else "Monitoring has not started: the contract is ready for it.")
    else:
        what_blocks = disp["reasons"][0] if (disp and disp.get("reasons")) else "Gathering stable cycles & evidence."

    # Progress through the seven stages, with the verification stage filled by the counted cycles. It falls
    # back only when the incident reopens: the earlier recovery was not real, and the stages are redone.
    partial = (min(ev.stable_streak / ev.required_stable_cycles, 1.0)
               if (ev and current == 4 and ev.required_stable_cycles) else 0.0)
    progress = 100 if complete else int(round(100 * (current + partial) / len(STAGES)))

    return {
        "available": True,
        "incident_id": incident.id,
        "current_index": current,
        "current_stage": STAGES[min(current, len(STAGES) - 1)],
        "complete": complete,
        "outcome": disposition,
        "can_close": can_close,
        "reopened_count": incident.reopened_count,
        "what_blocks": what_blocks,
        "progress": progress,
        "who_next": who,
        "why_not_verified": (disp["reasons"] if (disp and disposition != "VERIFIED") else []),
        "stages": stages,
        "basis": ("A read-only projection of the incident lifecycle + the deterministic evaluator + "
                  "disposition. It sequences the existing surfaces into one mission; it changes no state "
                  "and decides nothing."),
    }
