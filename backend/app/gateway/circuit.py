"""Circuit breaker (closed → open → half_open), one per tool and incident.

It counts only failures of the tool itself: an unexpected exception from the handler or a dependency it
calls. A business-rule refusal (evidence observed before the repair, out of order, a role mismatch) is the
tool working as designed, so it never counts: three refused submissions must not shut a tool for everyone.
And a breaker is scoped to one incident, so failures on one mission cannot block evidence on another.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Optional

from sqlmodel import Session

from app.config import get_settings
from app.domain.base import utcnow
from app.domain.models import CircuitBreakerState

_settings = get_settings()


def breaker_id(tool_name: str, scope: Optional[str]) -> str:
    return f"{tool_name}@{scope or '-'}"


def _get(session: Session, tool_name: str, scope: Optional[str]) -> CircuitBreakerState:
    key = breaker_id(tool_name, scope)
    cb = session.get(CircuitBreakerState, key)
    if cb is None:
        cb = CircuitBreakerState(id=key, tenant_id=_settings.tenant_id, state="closed")
        session.add(cb)
        session.flush()
    return cb


def allow(session: Session, tool_name: str, scope: Optional[str] = None) -> tuple[bool, str]:
    cb = _get(session, tool_name, scope)
    if cb.state == "open":
        if cb.opened_at and (utcnow() - cb.opened_at) > timedelta(seconds=cb.cooldown_s):
            cb.state = "half_open"
            session.add(cb)
            session.flush()
            return True, "half_open probe"
        return False, "circuit open"
    return True, cb.state


def on_success(session: Session, tool_name: str, scope: Optional[str] = None) -> None:
    cb = _get(session, tool_name, scope)
    cb.state = "closed"
    cb.failures = 0
    cb.opened_at = None
    session.add(cb)
    session.flush()


def on_failure(session: Session, tool_name: str, scope: Optional[str] = None) -> None:
    cb = _get(session, tool_name, scope)
    cb.failures += 1
    if cb.failures >= cb.threshold:
        cb.state = "open"
        cb.opened_at = utcnow()
    session.add(cb)
    session.flush()
