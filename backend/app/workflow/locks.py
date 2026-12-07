"""Per-incident serialisation of workflow writes inside one process.

Two concurrent requests that advance the same incident used to read the same window state and both
write "cycle N+1". The lock serialises them so the second request reads what the first committed. It
is held for the whole request, including the commit.

The lock only covers one process. Across worker processes, ``cycle_engine.advance_cycle`` also claims
each cycle with a conditional UPDATE, so a lost race becomes a 409 instead of a duplicate cycle.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager

_registry_guard = threading.Lock()
_locks: dict[str, threading.Lock] = {}


@contextmanager
def incident_lock(incident_id: str) -> Iterator[None]:
    with _registry_guard:
        lock = _locks.setdefault(incident_id, threading.Lock())
    with lock:
        yield
