"""Idempotency ledger for write actions — once-only effects keyed by an idempotency key."""

from __future__ import annotations

import hashlib
import json
from typing import Optional

from sqlmodel import Session

from app.config import get_settings
from app.domain.models import IdempotencyRecord

_settings = get_settings()


def scope_for(*, tool_name: str, principal: str, incident_id: Optional[str], args: dict) -> str:
    """What a key is bound to: the tool, the caller, the incident and the validated arguments."""
    fingerprint = json.dumps({"principal": principal, "incident": incident_id, "args": args},
                             sort_keys=True, default=str)
    return f"{tool_name}:{hashlib.sha256(fingerprint.encode()).hexdigest()[:32]}"


def record_id(*, principal: str, tool_name: str, key: str) -> str:
    """Where a key is stored: per principal and per tool (ADR 0006, rule f). The same key from two principals
    is two records, so one person can never occupy the key another person's request will use. The JSON array
    encoding is unambiguous, so a collision across principals is impossible by construction."""
    return json.dumps([principal, tool_name, key], separators=(",", ":"))


def lookup(session: Session, *, principal: str, tool_name: str, key: str) -> Optional[IdempotencyRecord]:
    return session.get(IdempotencyRecord, record_id(principal=principal, tool_name=tool_name, key=key))


def remember(session: Session, *, principal: str, tool_name: str, key: str, scope: str, result_ref: str,
             detail: dict) -> IdempotencyRecord:
    rec = IdempotencyRecord(
        id=record_id(principal=principal, tool_name=tool_name, key=key), tenant_id=_settings.tenant_id,
        scope=scope, result_ref=result_ref, detail=detail,
    )
    session.add(rec)
    session.flush()
    return rec
