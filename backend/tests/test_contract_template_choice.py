"""The contract template follows the workflow, not the model's pick of intervention.

An outside review found that a hosted model choosing ``bearing_replacement`` on the first
triage made the agent draft the V2 contingency contract: its objective records a V1 failure
that never happened, and it has no ``contract_review`` approval, so monitoring could start
without the supervisor approving the contract. Only the real contingency (sequence 2,
created by reopening) gets V2.
"""

from __future__ import annotations

from app.domain.models import Incident, Intervention
from app.reasoning.deterministic import DeterministicReasoningProvider
from app.seed.northstar import IDS


def _spec(session, *, kind: str, sequence: int):
    inc = session.get(Incident, IDS["incident"])
    itv = session.get(Intervention, IDS["intervention_1"])
    proposed = Intervention(
        tenant_id=itv.tenant_id, plant_id=itv.plant_id, incident_id=inc.id, machine_id=itv.machine_id,
        sequence=sequence, kind=kind, title="t", description="d", hypothesis="h", status=itv.status,
    )
    return DeterministicReasoningProvider().extract_recovery_requirements(
        incident=inc, intervention=proposed, retrieved=[])


def test_a_first_intervention_gets_v1_even_when_it_is_a_bearing_replacement(session):
    spec = _spec(session, kind="bearing_replacement", sequence=1)
    assert spec.version == 1
    assert "cycle 17" not in spec.objective
    assert "contract_review" in {a.key for a in spec.approval_requirements}


def test_the_contingency_intervention_gets_v2(session):
    spec = _spec(session, kind="bearing_replacement", sequence=2)
    assert spec.version == 2
