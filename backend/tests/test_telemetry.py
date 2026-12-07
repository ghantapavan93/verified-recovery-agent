"""Real-data telemetry seam tests (Phase 10).

Proves the same deterministic evaluator runs on real ingested readings, not just the synthetic plant:
ingested samples are read in sequence order by the verification window (each window keeps its own cursor,
ADR 0006) and become the recorded observations.
"""

from __future__ import annotations

from sqlmodel import select

from app.adapters.synthetic import SyntheticMesPort
from app.domain.base import utcnow
from app.domain.models import ObservationReading, RecoveryObservation, RecoveryWindow, TelemetrySample
from app.seed.northstar import IDS
from app.services.telemetry import (
    StreamTelemetrySource,
    SyntheticTelemetrySource,
    resolve_source,
)
from app.services.windows import get_active_window
from tests.helpers import to_monitoring


def _ingest(session, machine_id, readings):
    for i, r in enumerate(readings, start=1):
        session.add(TelemetrySample(tenant_id=IDS["tenant"], machine_id=machine_id, seq=i,
                                    received_at=utcnow(), **r))
    session.flush()


def test_resolve_source_prefers_ingested_when_present(session):
    port = SyntheticMesPort(session)
    window = RecoveryWindow(id="WIN-T", tenant_id=IDS["tenant"], incident_id=IDS["incident"], contract_id="RC-X",
                            opened_at=utcnow())
    assert isinstance(resolve_source(session, port, IDS["machine"], window), SyntheticTelemetrySource)
    _ingest(session, IDS["machine"], [{"vibration": 3.5, "cycle_time": 12.3, "scrap_pct": 1.5}])
    assert isinstance(resolve_source(session, port, IDS["machine"], window), StreamTelemetrySource)


def test_ingested_telemetry_drives_the_verification_window(session):
    svc, inc, c1 = to_monitoring(session)
    readings = [
        {"vibration": 3.50, "temperature": 70.0, "cycle_time": 12.30, "scrap_pct": 1.5, "fault_code": None},
        {"vibration": 3.48, "temperature": 69.0, "cycle_time": 12.29, "scrap_pct": 1.5, "fault_code": None},
        {"vibration": 3.46, "temperature": 68.0, "cycle_time": 12.28, "scrap_pct": 1.4, "fault_code": None},
    ]
    _ingest(session, inc.machine_id, readings)

    result = svc.advance(inc, 3)
    assert result["outcome"] == "monitoring"

    window = get_active_window(session, c1)
    obs = session.exec(
        select(RecoveryObservation).where(RecoveryObservation.window_id == window.id)
        .order_by(RecoveryObservation.cycle_index)  # type: ignore[arg-type]
    ).all()
    assert len(obs) == 3
    # The recorded observations are the REAL ingested values, not synthetic ScenarioPhysics output.
    assert [round(o.vibration, 2) for o in obs] == [3.50, 3.48, 3.46]
    assert obs[0].temperature == 70.0 and obs[2].scrap_pct == 1.4

    # The window read each ingested sample exactly once, in sequence order.
    links = session.exec(select(ObservationReading).where(ObservationReading.window_id == window.id)
                         .order_by(ObservationReading.seq)).all()  # type: ignore[arg-type]
    assert [(lk.kind, lk.seq) for lk in links] == [("reading", 1), ("reading", 2), ("reading", 3)]
