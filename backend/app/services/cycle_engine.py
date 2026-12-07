"""Cycle engine: ingest the next post-intervention telemetry sample into a verification window.

In synthetic mode the sample comes from :class:`ScenarioPhysics`; in a real deployment it would be a
reading streamed from an edge gateway. Either way the engine persists a :class:`RecoveryObservation`,
refreshes the machine's cached live readings, updates the consecutive-stable-cycle streak, and
returns a fresh deterministic evaluation.
"""

from __future__ import annotations

from sqlalchemy import update
from sqlmodel import Session

from app.adapters.mes_port import MesPort
from app.config import get_settings
from app.domain.base import utcnow
from app.domain.models import (
    Incident,
    Machine,
    RecoveryContract,
    RecoveryObservation,
    RecoveryWindow,
)
from app.services.evaluator import EvaluationResult, evaluate
from app.services.fault_codes import normalize_fault_code
from app.services.telemetry import StreamTelemetrySource, is_reserved_signal, resolve_source, window_stream
from app.services.windows import get_active_window

# Sample keys promoted to first-class observation columns (telemetry.STANDARD_SAMPLE_KEYS); anything else
# (a machine-class signal such as melt_temperature / injection_pressure / oil_temperature) is carried in
# obs.raw, where the evaluator's signal_value() resolves it. This is what lets a press/pump stream verify
# through the same engine as the conveyor. Reserved names never reach obs.raw.


class ConcurrentAdvance(RuntimeError):
    """Another writer advanced the same verification window first."""


def advance_cycle(
    session: Session,
    port: MesPort,
    contract: RecoveryContract,
) -> tuple[RecoveryObservation, EvaluationResult]:
    window = get_active_window(session, contract)
    if window is None:
        raise RuntimeError("no active verification window — start monitoring first")

    next_index = window.observed_cycles + 1
    # Claim this cycle index atomically. If another writer advanced the window after we read it, the
    # UPDATE matches no row and we stop rather than record a second "cycle N".
    claimed = session.execute(
        update(RecoveryWindow)
        .where(RecoveryWindow.id == window.id)  # type: ignore[arg-type]
        .where(RecoveryWindow.observed_cycles == window.observed_cycles)  # type: ignore[arg-type]
        .values(observed_cycles=next_index)
        .execution_options(synchronize_session=False)
    ).rowcount
    if claimed != 1:
        raise ConcurrentAdvance(f"window {window.id} was advanced concurrently; retry")
    incident = session.get(Incident, contract.incident_id)
    machine_id = incident.machine_id if incident else ""
    demo_mode = get_settings().demo_mode
    # The window's next reading in its own stream (or a hole); else (demo mode only) the synthetic plant;
    # else a gap. Every window on the machine reads every reading (ADR 0006).
    source = resolve_source(session, port, machine_id, window, stream=window_stream(incident),
                            demo_mode=demo_mode)
    sample = source.next_sample(
        machine_id=machine_id, window_seq=window.sequence, cycle_index=next_index,
        baseline=window.baseline or {},
    )
    # Honest provenance: stamp the *actual* source + freshness of this sample (ingested data is no
    # longer mislabelled "SyntheticMesPort" with a fictional 2 s age).
    src_label, src_freshness = source.provenance()
    # Machine-class signals beyond the standard columns travel in obs.raw for the evaluator to read.
    extra_signals = {k: v for k, v in sample.items() if not is_reserved_signal(k)}

    obs = RecoveryObservation(
        tenant_id=contract.tenant_id,
        incident_id=contract.incident_id,
        contract_id=contract.id,
        window_id=window.id,
        cycle_index=next_index,
        at=utcnow(),
        vibration=sample.get("vibration"),
        temperature=sample.get("temperature"),
        cycle_time=sample.get("cycle_time"),
        scrap_pct=sample.get("scrap_pct"),
        fault_code=normalize_fault_code(sample.get("fault_code")),
        bearing_precursor=sample.get("bearing_precursor"),
        source=src_label,
        freshness_s=src_freshness,
        raw=extra_signals,
    )
    session.add(obs)
    if isinstance(source, StreamTelemetrySource):
        session.add(source.link(obs.id))

    # Refresh the machine's cached live readings (what get_machine_snapshot returns).
    machine = session.get(Machine, machine_id)
    if machine is not None:
        machine.live = {
            "vibration": sample.get("vibration"),
            "temperature": sample.get("temperature"),
            "cycle_time": sample.get("cycle_time"),
            "scrap_pct": sample.get("scrap_pct"),
            "fault_code": obs.fault_code,
            "at": obs.at.isoformat(),
            "freshness_s": src_freshness,
        }
        session.add(machine)

    window.observed_cycles = next_index
    window.status = "monitoring"
    if window.started_at is None:
        window.started_at = obs.at
    session.add(window)
    session.flush()

    # The streak is computed by the closure invariant over the whole ledger (ADR 0006); the window keeps a
    # copy for display only.
    result = evaluate(session, contract)
    window.stable_streak = result.stable_streak
    session.add(window)
    session.flush()
    return obs, result


def contract_machine_id(session: Session, contract: RecoveryContract) -> str:
    incident = session.get(Incident, contract.incident_id)
    return incident.machine_id if incident else ""
