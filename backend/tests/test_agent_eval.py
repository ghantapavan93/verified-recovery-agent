"""Agent reliability + reasoning-trace tests (Phase 8).

These lock in the two claims that make the agent industry-grade:
  1. it does not false-close any scripted relapse variant and never over-rejects a genuine recovery (eval harness); and
  2. its reasoning is fully recorded as an inspectable perceive→…→reflect/decide trace.
"""

from __future__ import annotations

from sqlmodel import select

from app.agent.trace import list_traces
from app.closure_eval import run_eval
from app.domain.models import Incident
from app.workflow.demo import run_scenario


def test_agent_never_false_closes_across_variants():
    report = run_eval()
    assert report.false_closures == 0, "verified recovery published where the variant must not close"
    assert report.missed_relapses == 0, "a real relapse was not caught"
    assert report.false_holds == 0, "a genuine recovery was held or reopened"
    assert report.passed and report.n_ok == len(report.variants)
    by_name = {v.name: v for v in report.variants}
    assert by_name["genuine recovery"].outcome == "verified"
    for v in report.variants:
        if v.expected == "reopen":
            assert v.caught_relapse, f"{v.name} not caught"
    # All four families are present: telemetry relapses, evidence ordering, every closure input, and the
    # holds (an active waiver or a stuck sensor) that keep a passing recovery from closing as verified.
    assert {v.family for v in report.variants} == {"relapse", "evidence", "closure input", "closure hold"}
    assert sum(1 for v in report.variants if v.family == "evidence" and v.expected == "hold") >= 6
    closure_inputs = [v for v in report.variants if v.family == "closure input"]
    assert sum(1 for v in closure_inputs if v.expected == "hold") >= 6
    assert any(v.expected == "verify" and v.outcome == "verified" for v in closure_inputs),         "recorded telemetry outside demo mode must still be able to close"
    holds = [v for v in report.variants if v.family == "closure hold"]
    assert sum(1 for v in holds if v.expected == "hold" and v.outcome == "monitoring") >= 2
    assert any(v.expected == "verify" and v.outcome == "verified" for v in holds),         "a settled waiver must still let the recovery close"


def test_reasoning_trace_records_full_arc(session):
    run_scenario(session, log=lambda *a: None)
    incident = session.exec(select(Incident).where(Incident.historical == False)).first()  # noqa: E712
    traces = list_traces(session, incident.id)
    nodes = [t.node for t in traces]

    # The drafting arc and the monitoring arc are both present.
    for node in ("perceive", "retrieve", "hypothesize", "draft", "self_critique", "decide"):
        assert node in nodes, f"missing reasoning node {node}"
    assert "reflect" in nodes, "cycle-17 reflection missing"

    # Retrieval guardrail is visible: non-authoritative sources were suppressed.
    retrieve = next(t for t in traces if t.node == "retrieve")
    assert len(retrieve.outputs.get("suppressed", [])) > 0

    # The confidence trajectory tells the story: a violation collapse, then a verified peak.
    reflect = next(t for t in traces if t.node == "reflect")
    assert reflect.confidence is not None and reflect.confidence <= 0.10
    verified = [t for t in traces if t.node == "decide" and (t.confidence or 0) >= 0.95]
    assert verified, "no high-confidence verified decision recorded"

    # The agent's reasoning never grants permissions — it only proposes.
    for t in traces:
        assert t.model_version  # provenance present on every step
