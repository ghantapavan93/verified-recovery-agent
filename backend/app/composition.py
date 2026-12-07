"""Composition root — the one place the object graph is assembled from configuration.

Driving adapters (the HTTP API, the CLI, the demo) ask the composition root for a wired service
instead of constructing ports themselves. So "which adapter / which model" is a single decision in a
single file (the essence of hexagonal architecture). To take this prototype to a real deployment you
change *only* this module:

  • `build_port`     → return `MesApiPort(authorized_client)` instead of `SyntheticMesPort`
  • `build_reasoning`→ return a hosted ReasoningProvider when credentials exist (deterministic fallback)

Nothing in the domain, evaluator, gateway, workflow, or UI changes.
"""

from __future__ import annotations

from sqlmodel import Session

from app.adapters.synthetic import SyntheticMesPort
from app.ports import MesPort, ReasoningProvider
from app.reasoning import get_reasoning_provider
from app.workflow.recovery_service import RecoveryService


def build_port(session: Session) -> MesPort:
    """The host-MES adapter. Swap for `MesApiPort(client)` in an authorized real deployment."""
    return SyntheticMesPort(session)


def build_reasoning() -> ReasoningProvider:
    """The reasoning provider (deterministic by default; a hosted model when configured)."""
    return get_reasoning_provider()


def build_recovery_service(session: Session) -> RecoveryService:
    """Assemble the orchestrator with its ports — the wiring every driving adapter shares."""
    return RecoveryService(session, port=build_port(session), reasoning=build_reasoning())
