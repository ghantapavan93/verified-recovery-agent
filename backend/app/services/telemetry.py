"""Telemetry source abstraction — the real-data seam.

The cycle engine consumes one sample per cycle from a ``TelemetrySource``:

* readings received in the window's stream since it opened (``POST /api/telemetry`` by the integration
  role, or an upload replay's own rows), served in sequence order after the window's own cursor by
  ``StreamTelemetrySource``. Every window on a machine reads every reading (ADR 0006); a missing run of
  sequence numbers is served as a hole, recorded as a gap cycle;
* otherwise, in demo mode only and only for a window that has not used real readings, the deterministic
  ``ScenarioPhysics`` plant, labelled ``SyntheticMesPort`` on every cycle;
* otherwise a gap: a cycle with no readings, which is never stable and so restarts the count.

A window that ran out of real readings is never topped up with generated ones, and outside demo mode
nothing is generated at all.
"""

from __future__ import annotations

import abc
from datetime import datetime
from typing import Optional

from sqlmodel import Session, select

from app.adapters.synthetic import ScenarioPhysics
from app.domain.base import utcnow
from app.domain.models import RecoveryObservation, RecoveryWindow, TelemetrySample
from app.services.closure_gate import GAP_SOURCE, SYNTHETIC_SOURCE

# The first-class readings of a cycle. They come from the reading's own fields, never from ``extra``.
STANDARD_SAMPLE_KEYS = frozenset({
    "vibration", "temperature", "cycle_time", "scrap_pct", "fault_code", "bearing_precursor",
})
# Names an ``extra`` signal may not take: the standard readings, the condition keys that resolve to them
# (``evaluator._COLUMN_FOR_KEY``), and the metadata the server stores alongside a sample. An extra named
# "vibration" or "fault_code" would otherwise shadow the real reading the evaluator closes on.
RESERVED_SIGNAL_KEYS = STANDARD_SAMPLE_KEYS | frozenset({
    "vibration_rms", "scrap", "temperature_trend", "fault", "observed_at", "at", "received_at", "seq",
    "source", "consumed", "cycle", "cycle_index", "upload_incident_id", "upload_cycle",
})


def is_reserved_signal(key: str) -> bool:
    return key.strip().lower() in RESERVED_SIGNAL_KEYS


# Synthetic samples are generated in-process, so they're effectively "just now" — a small, honest
# constant rather than a claim of real-sensor freshness.
_SYNTHETIC_FRESHNESS_S = 2
_SYNTHETIC_LABEL = SYNTHETIC_SOURCE


class TelemetrySource(abc.ABC):
    @abc.abstractmethod
    def next_sample(self, *, machine_id: str, window_seq: int, cycle_index: int, baseline: dict) -> dict:
        """Return one cycle's reading: vibration/temperature/cycle_time/scrap_pct/fault_code (+extras)."""
        ...

    def provenance(self) -> tuple[str, int]:
        """``(source label, freshness seconds)`` for the most recently served sample.

        Honest provenance: synthetic data is labelled as such; ingested data carries its *real* source
        and *real* age. The cycle engine stamps these onto the observation instead of the old hardcoded
        ``("SyntheticMesPort", 2)`` — which lied on ingested data (the product's own
        "can we trust the evidence?" thesis applied to its data layer)."""
        return (_SYNTHETIC_LABEL, _SYNTHETIC_FRESHNESS_S)


class SyntheticTelemetrySource(TelemetrySource):
    """Deterministic synthetic plant (the demo default)."""

    def __init__(self, physics: ScenarioPhysics | None = None):
        self.physics = physics or ScenarioPhysics()

    def next_sample(self, *, machine_id: str, window_seq: int, cycle_index: int, baseline: dict) -> dict:
        return self.physics.synthesize_cycle(window_seq, cycle_index, baseline)


LIVE_STREAM = "live"


def upload_stream(incident_id: str) -> str:
    return f"upload:{incident_id}"


def is_upload_sample(sample: TelemetrySample) -> bool:
    return (sample.source or "").startswith("upload:")


def sample_stream(sample: TelemetrySample) -> str:
    """The stream a stored reading belongs to: the machine's live stream, or one upload's own rows."""
    if is_upload_sample(sample):
        return upload_stream(str((sample.extra or {}).get("upload_incident_id") or ""))
    return LIVE_STREAM


def window_stream(incident) -> str:
    """The stream a window reads (ADR 0006): a mission created from an upload reads only that upload's rows;
    every other mission reads the machine's live stream. The two never mix."""
    if (getattr(incident, "intake", None) or {}).get("telemetry_series"):
        return upload_stream(incident.id)
    return LIVE_STREAM


def stream_samples(session: Session, machine_id: str, stream: str) -> list[TelemetrySample]:
    """Every stored reading in ``stream`` for the machine, in sequence order."""
    q = select(TelemetrySample).where(TelemetrySample.machine_id == machine_id)
    if stream == LIVE_STREAM:
        q = q.where(TelemetrySample.source.not_like("upload:%"))  # type: ignore[attr-defined]
    else:
        q = q.where(TelemetrySample.source.like("upload:%"))  # type: ignore[attr-defined]
    rows = session.exec(q.order_by(TelemetrySample.seq)).all()  # type: ignore[arg-type]
    return [r for r in rows if sample_stream(r) == stream]


def last_live_seq(session: Session, machine_id: str) -> int:
    """The highest sequence number the machine's integration has posted (uploads number their own rows)."""
    from sqlalchemy import func

    return int(session.exec(
        select(func.max(TelemetrySample.seq)).where(TelemetrySample.machine_id == machine_id)
        .where(TelemetrySample.source.not_like("upload:%"))  # type: ignore[attr-defined]
    ).one() or 0)


def start_cursor(samples: list[TelemetrySample], opened_at: Optional[datetime]) -> int:
    """Where a window starts reading: the highest sequence received before it opened (0 if none). A hole
    that straddles the opening is then a hole the window sees."""
    if opened_at is None:
        return 0
    return max((s.seq for s in samples if s.received_at is not None and s.received_at < opened_at), default=0)


def window_cursor(session: Session, window: RecoveryWindow, samples: list[TelemetrySample]) -> int:
    """The highest sequence this window has read or recorded as missing."""
    from sqlalchemy import func

    from app.domain.models import ObservationReading

    seen = session.exec(
        select(func.max(ObservationReading.seq)).where(ObservationReading.window_id == window.id)
    ).one()
    return int(seen) if seen is not None else start_cursor(samples, window.opened_at)


class StreamTelemetrySource(TelemetrySource):
    """Serves a window the next reading of its stream, after the window's own cursor (ADR 0006, rules a-b).

    Readings are fanned out: every window on the machine reads every reading received after it opened, so
    one incident never reads a reading away from another. When the next stored reading is not ``cursor + 1``
    the missing run is served as a hole, which the cycle engine records as a gap cycle.
    """

    def __init__(self, session: Session, window: RecoveryWindow, machine_id: str, stream: str):
        self.session = session
        self.window = window
        self.machine_id = machine_id
        self.stream = stream
        samples = stream_samples(session, machine_id, stream)
        cursor = window_cursor(session, window, samples)
        opened = window.opened_at
        pending = [s for s in samples if s.seq > cursor
                   and (opened is None or (s.received_at is not None and s.received_at >= opened))]
        self.cursor = cursor
        self.next_row: Optional[TelemetrySample] = pending[0] if pending else None
        self.served: Optional[TelemetrySample] = None
        self.hole: Optional[tuple[int, int]] = None

    def has_data(self) -> bool:
        return self.next_row is not None

    def next_sample(self, *, machine_id: str, window_seq: int, cycle_index: int, baseline: dict) -> dict:
        row = self.next_row
        if row is None:
            raise NoTelemetryAvailable(machine_id)
        if row.seq != self.cursor + 1:
            self.hole = (self.cursor + 1, row.seq - 1)
            return {}
        self.served = row
        # Machine-class signals first, the standard readings last: nothing in ``extra`` can replace a
        # reading, and server metadata stored there (an upload's observed_at) is never read as a signal.
        signals = {k: v for k, v in (row.extra or {}).items()
                   if not is_reserved_signal(k) and isinstance(v, (int, float)) and not isinstance(v, bool)}
        return {
            **signals,
            "vibration": row.vibration, "temperature": row.temperature, "cycle_time": row.cycle_time,
            "scrap_pct": row.scrap_pct, "fault_code": row.fault_code,
        }

    def provenance(self) -> tuple[str, int]:
        if self.hole is not None:
            return (GAP_SOURCE, 0)
        row = self.served
        if row is None:
            return ("ingested", 0)
        label = row.source or "ingested"
        if row.received_at is None:
            return (label, 0)
        return (label, max(int((utcnow() - row.received_at).total_seconds()), 0))

    def link(self, obs_id: str):
        """The ObservationReading row for the cycle just served."""
        from app.domain.models import ObservationReading

        if self.hole is not None:
            return ObservationReading(obs_id=obs_id, window_id=self.window.id, stream=self.stream, kind="hole",
                                      seq=self.hole[1], hole_from=self.hole[0])
        assert self.served is not None
        return ObservationReading(obs_id=obs_id, window_id=self.window.id, stream=self.stream, kind="reading",
                                  sample_id=self.served.id, seq=self.served.seq)


class GapTelemetrySource(TelemetrySource):
    """A cycle elapsed with no reading. Recorded as such (no values), so it can never count as stable."""

    def next_sample(self, *, machine_id: str, window_seq: int, cycle_index: int, baseline: dict) -> dict:
        return {}

    def provenance(self) -> tuple[str, int]:
        return (GAP_SOURCE, 0)


class NoTelemetryAvailable(RuntimeError):
    pass


def window_has_recorded_data(session: Session, window: RecoveryWindow) -> bool:
    """True once the window has read at least one real (ingested or uploaded) reading."""
    return session.exec(
        select(RecoveryObservation).where(RecoveryObservation.window_id == window.id)
        .where(RecoveryObservation.source.not_in([SYNTHETIC_SOURCE, GAP_SOURCE]))  # type: ignore[attr-defined]
    ).first() is not None


def resolve_source(session: Session, port, machine_id: str, window: RecoveryWindow, *, stream: str = LIVE_STREAM,
                   demo_mode: bool = True) -> TelemetrySource:
    """The window's next reading (or hole) in its stream; else synthetic (demo mode, never-real window); else a gap."""
    recorded = StreamTelemetrySource(session, window, machine_id, stream)
    if recorded.has_data():
        return recorded
    if not demo_mode or window_has_recorded_data(session, window):
        return GapTelemetrySource()
    return SyntheticTelemetrySource(getattr(port, "physics", None))
