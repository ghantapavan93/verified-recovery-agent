"""Next step — the one answer to "who must act next, and what do they do?" for an incident.

The mission screen used to compute this three ways (the action bar, the mission spine and the worker brief)
and could show three different answers at once. Every surface now reads it from here: the mission summary's
``next_action``, the worker brief and the spine's ``who_next``.

Read-only. It describes the lifecycle state plus the two facts the state alone does not carry: whether the
evidence monitoring needs is in, and whether the evaluator is waiting only on the quality release.
"""

from __future__ import annotations

from typing import Optional

from sqlmodel import Session

from app.domain.enums import WorkflowState
from app.domain.models import Incident, RecoveryContract
from app.services.evaluator import evaluate
from app.services.evidence import missing_required

# headline / what_happened / what (to do now) / who, per lifecycle state.
_BY_STATE: dict[str, dict[str, str]] = {
    "ALERT_TRIAGED": {"headline": "The agent is sizing up a new alert",
                      "what_happened": "An upstream monitor flagged a repeating fault and the agent is diagnosing it.",
                      "what": "Wait for the agent's proposed fix.", "who": "Agent"},
    "INTERVENTION_PROPOSED": {"headline": "A fix has been proposed — your OK is needed",
                              "what_happened": "The agent diagnosed the fault and proposed an intervention.",
                              "what": "Review the diagnosis and accept it if it looks right.", "who": "Supervisor"},
    "INTERVENTION_RECORDED": {"headline": "Fix recorded — the recovery contract comes next",
                              "what_happened": "The intervention is logged.",
                              "what": "Draft the recovery contract: the conditions that prove recovery.",
                              "who": "Agent"},
    "RECOVERY_CONTRACT_DRAFTED": {"headline": "Recovery contract ready for review",
                                  "what_happened": "The agent wrote the conditions that prove recovery.",
                                  "what": "Review and approve the recovery contract.", "who": "Supervisor"},
    "INCIDENT_REOPENED": {"headline": "The first fix did NOT hold — fault came back",
                          "what_happened": "Early cycles looked fine, then the fault recurred. The incident reopened.",
                          "what": "Approve the contingency (bearing replacement).", "who": "Supervisor"},
    "CONTINGENCY_AWAITING_APPROVAL": {"headline": "Second fix proposed — your OK is needed",
                                      "what_happened": "The agent recommends the bearing-replacement contingency.",
                                      "what": "Approve to reserve the part and assign a technician.",
                                      "who": "Supervisor"},
    "CONTINGENCY_IN_PROGRESS": {"headline": "Bearing replacement underway",
                                "what_happened": "The contingency is approved and in progress.",
                                "what": "Complete the work and submit the measurement.", "who": "Technician"},
    "VERIFIED_RECOVERY": {"headline": "Recovery confirmed",
                          "what_happened": "All conditions passed for the full window and quality released.",
                          "what": "Complete — the verified recovery and its record are logged.", "who": ""},
    "ESCALATED": {"headline": "Escalated to plant supervision",
                  "what_happened": "Recovery could not be verified within policy.",
                  "what": "Plant supervision takes it from here.", "who": "Supervisor"},
    "INSUFFICIENT_EVIDENCE": {"headline": "Evidence is stale or missing",
                              "what_happened": "The evaluator cannot decide on the evidence it has.",
                              "what": "Provide fresh evidence for the items the contract lists as blocked.",
                              "who": "Technician"},
    "CANCELLED": {"headline": "Cancelled", "what_happened": "", "what": "No action.", "who": ""},
}

_EVIDENCE_STATES = {WorkflowState.RECOVERY_CONTRACT_REVIEWED, WorkflowState.AWAITING_REQUIRED_EVIDENCE,
                    WorkflowState.READY_FOR_MONITORING}

_DEFAULT = {"headline": "Recovery in progress", "what_happened": "",
            "what": "Watch the verification window; no human action yet.", "who": "Agent"}


def _names(missing) -> str:
    """Human labels for missing requirements ("technician completion sign-off"), never raw keys."""
    def one(m) -> str:
        label = (m.label or m.key.replace("_", " ")).strip()
        return label[:1].lower() + label[1:]
    return ", ".join(one(m) for m in missing)


def next_step(session: Session, incident: Incident, *, disposition: Optional[str] = None) -> dict[str, str]:
    """``{"headline", "what_happened", "what", "who"}``. ``who`` is empty when nobody needs to act.

    ``disposition`` is the release disposition when the caller already has it (the spine does); an
    ``ESCALATION_REQUIRED`` disposition hands the incident to plant supervision whatever the state says.
    """
    if disposition == "ESCALATION_REQUIRED":
        return {"headline": "Escalation required", "what_happened": "A release gate cannot be met within policy.",
                "what": "Resolve the escalation.", "who": "Plant supervision"}

    state = incident.state
    contract = (session.get(RecoveryContract, incident.current_contract_id)
                if incident.current_contract_id else None)

    if state in _EVIDENCE_STATES and contract is not None:
        missing = missing_required(session, contract.id, "monitoring")
        if missing:
            names = _names(missing)
            return {"headline": "Measurements needed before monitoring",
                    "what_happened": "The contract is approved; monitoring cannot start without its evidence.",
                    "what": f"Submit the required evidence: {names}.", "who": "Technician"}
        return {"headline": "Evidence is in — ready to monitor",
                "what_happened": "The contract is approved and its required evidence is present.",
                "what": "Start recovery monitoring.", "who": "Supervisor"}

    if state == WorkflowState.CONTINGENCY_IN_PROGRESS and contract is not None:
        # The job cannot be completed before its evidence is in (complete_contingency refuses), so the next
        # step names the evidence first and offers completion only once nothing is missing.
        missing = missing_required(session, contract.id, "monitoring")
        if missing:
            names = _names(missing)
            return {"headline": "Bearing replacement underway",
                    "what_happened": "The contingency is approved; the technician is doing the work.",
                    "what": f"Submit the required evidence: {names}.", "who": "Technician"}
        return {"headline": "Bearing replacement evidence is in",
                "what_happened": "The post-replacement measurement and sign-off are recorded.",
                "what": "Complete the bearing replacement.", "who": "Technician"}

    if state == WorkflowState.MONITORING_RECOVERY and contract is not None:
        ev = evaluate(session, contract)
        if ev.verdict == "verified":
            return {"headline": "Every condition holds",
                    "what_happened": "The window is complete and quality has released.",
                    "what": ("Release gates complete; the next evaluated cycle closes the incident "
                             "(the comparable-conditions gate has the final say)."),
                    "who": ""}
        window_done = bool(ev.required_stable_cycles) and ev.stable_streak >= ev.required_stable_cycles
        if window_done and ev.closure_blocks and not ev.violated_keys:
            waiver = any("recovery-debt waiver" in b for b in ev.closure_blocks)
            return {"headline": "Closure held",
                    "what_happened": "The stable window is complete, but closure is blocked: "
                                     + "; ".join(ev.closure_blocks) + ".",
                    "what": ("Settle the waiver once its condition verifies, or let it expire and escalate."
                             if waiver else "Resolve what blocks closure; the incident stays open until then."),
                    "who": "Supervisor"}
        unmet = [c for c in ev.conditions if c["status"] != "PASSED"]
        only_quality_left = window_done and not ev.violated_keys and all(c["kind"] == "QUALITY" for c in unmet)
        if ev.awaiting_quality or only_quality_left:
            return {"headline": "Recovered — waiting on quality release",
                    "what_happened": "The stable window is complete and every machine and production condition passed.",
                    "what": "Check the first piece and record the quality release.", "who": "Quality engineer"}
        return {"headline": "Watching the machine actually recover",
                "what_happened": "Each cycle is checked against the contract.",
                "what": "Watch the verification window; closing needs a full run of stable cycles.",
                "who": "Agent"}

    return dict(_BY_STATE.get(state.value, _DEFAULT))


def who_next_line(step: dict[str, str]) -> str:
    """One line for compact surfaces: ``"Supervisor — Review and approve the recovery contract."``"""
    return f"{step['who']} — {step['what']}" if step["who"] else step["what"]
