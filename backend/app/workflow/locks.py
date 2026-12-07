"""Per-incident serialisation of workflow writes inside one process.

Two concurrent requests that advance the same incident used to read the same window state and both
write "cycle N+1". The lock serialises them so the second request reads what the first committed. It
is held for the whole request, including the commit.

The lock only covers one process. Across worker processes, ``cycle_engine.advance_cycle`` also claims
each cycle with a conditional UPDATE, so a lost race becomes a 409 instead of a duplicate cycle.

Routes take the lock before they look the incident up, so the registry is reference-counted: an
entry lives only while a request holds or waits for it, and an unknown ID leaves nothing behind.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager

_registry_guard = threading.Lock()
_locks: dict[str, threading.Lock] = {}
# How many requests hold or wait for each lock. An entry is dropped when its count reaches zero, so
# the registry holds only incidents in use right now, not every ID a client ever sent.
_users: dict[str, int] = {}


@contextmanager
def incident_lock(incident_id: str) -> Iterator[None]:
    with _registry_guard:
        lock = _locks.setdefault(incident_id, threading.Lock())
        _users[incident_id] = _users.get(incident_id, 0) + 1
    try:
        with lock:
            yield
    finally:
        with _registry_guard:
            _users[incident_id] -= 1
            if _users[incident_id] == 0:
                del _users[incident_id]
                del _locks[incident_id]
