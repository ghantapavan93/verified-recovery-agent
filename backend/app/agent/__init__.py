"""The bounded Recovery Agent.

It proposes a recovery contract in a fixed sequence of steps
(perceive→retrieve→hypothesize→draft→self_critique→decide; observe/reflect while monitoring).
With no model configured, the proposal is a deterministic template. See docs/AGENT_GRAPH.md.
The deterministic evaluator and the policy gateway decide and act, never the agent.
"""

from app.agent.confidence import confidence_label, recovery_confidence
from app.agent.graph import DraftResult, RecoveryAgentGraph
from app.agent.trace import latest_confidence, list_traces, record_trace

__all__ = [
    "RecoveryAgentGraph",
    "DraftResult",
    "record_trace",
    "list_traces",
    "latest_confidence",
    "recovery_confidence",
    "confidence_label",
]
