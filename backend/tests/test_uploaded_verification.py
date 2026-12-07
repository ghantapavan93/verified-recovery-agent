"""The last mile: an uploaded mission's telemetry, replayed through the *deterministic evaluator*.

The sample export records the original F27, the repair (an action row with its time), then F27 recurring at
cycle 17. The evaluator — not the reconstruction heuristic — must independently reject closure and reopen the
mission. The replay acts for nobody else: the technician's evidence comes from the technician, the repair and
every reading keep the upload's own time, and a reading observed before the repair is refused.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlmodel import Session, select

from app.api.intake_routes import _sample_csv
from app.domain.base import utcnow
from app.domain.enums import AuditEventType, InterventionStatus, WorkflowState
from app.domain.models import AuditEvent, EvidenceItem, Incident, Intervention, RecoveryContract, TelemetrySample
from app.services.intake_mission import create_mission_from_upload
from app.services.uploaded_verification import run_uploaded_verification
from tests.helpers import principal, replay_upload


def _mission(session: Session, content: str | None = None, name: str = "northstar.csv") -> Incident:
    out = create_mission_from_upload(session, name, content or _sample_csv(),
                                     uploaded_by=principal(session, "s.vega"))
    return session.get(Incident, out["incident_id"])


def test_the_replay_stops_for_the_technician_and_submits_nothing_for_them(session: Session):
    inc = _mission(session)
    res = run_uploaded_verification(session, inc, principal(session, "s.vega"))

    assert res["ran"] is True and res["outcome"] == "awaiting_evidence"
    assert "technician must submit" in res["message"]
    assert inc.state == WorkflowState.AWAITING_REQUIRED_EVIDENCE
    contract = session.get(RecoveryContract, inc.current_contract_id)
    assert session.exec(select(EvidenceItem).where(EvidenceItem.contract_id == contract.id)).all() == []
    # Nobody but the caller and the agent acted: no technician appears anywhere in the audit.
    actors = {e.actor for e in session.exec(select(AuditEvent).where(AuditEvent.incident_id == inc.id)).all()}
    assert "a.lang" not in actors and "s.vega" in actors


def test_uploaded_telemetry_is_rejected_by_the_evaluator(session: Session):
    inc = _mission(session)
    res = replay_upload(session, inc)

    assert res["ran"] is True
    assert res["verdict_by"] == "deterministic-evaluator"
    assert res["outcome"] == "reopened"            # the engine rejected closure
    assert res["relapse_cycle"] == 17              # F27 recurred exactly where the upload shows it
    assert res["telemetry_rows"] == 30             # the 30 cycles after the repair; the pre-repair F27 refused
    assert res["readings_refused"] == 1
    assert "before the recorded repair" in res["message"]
    # the mission landed at the honest next human gate — not auto-closed
    assert inc.state == WorkflowState.CONTINGENCY_AWAITING_APPROVAL
    # the evidence in the audit is the technician's own, submitted by the technician
    submitted = session.exec(select(AuditEvent).where(AuditEvent.incident_id == inc.id)
                             .where(AuditEvent.type == AuditEventType.EVIDENCE_SUBMITTED)).all()
    assert submitted and {e.actor for e in submitted} == {"a.lang"}


def test_the_repair_and_the_readings_keep_the_uploads_own_time(session: Session):
    now = utcnow()
    inc = _mission(session, _sample_csv(now))
    replay_upload(session, inc)
    itv = session.exec(select(Intervention).where(Intervention.incident_id == inc.id)
                       .order_by(Intervention.sequence)).first()
    assert itv.kind == "coupling_alignment" and itv.status == InterventionStatus.COMPLETED
    # As the export records it (an hour before ``now``, to the minute), not the time of the replay.
    assert itv.completed_at == now.replace(second=0, microsecond=0) - timedelta(hours=1)
    replayed = session.exec(select(TelemetrySample).where(TelemetrySample.machine_id == inc.machine_id)).all()
    mine = [s for s in replayed if (s.extra or {}).get("upload_incident_id") == inc.id]
    assert mine and all(datetime.fromisoformat(s.extra["observed_at"]) > itv.completed_at for s in mine)


def test_an_upload_that_records_no_repair_is_not_verified(session: Session):
    csv = ("machine_code,event_time,vibration_rms,temp_c,cycle_no,fault\n"
           + "".join(f"L4-CONV,2026-01-01T08:{c:02d}:00,3.1,60,{c},{'F27' if c == 17 else ''}\n"
                     for c in range(1, 31)))
    inc = _mission(session, csv, "no-repair.csv")
    res = run_uploaded_verification(session, inc, principal(session, "s.vega"))
    assert res["ran"] is False and "records no intervention" in res["reason"]
    assert session.exec(select(Intervention).where(Intervention.incident_id == inc.id)).first() is None
    assert inc.current_contract_id is None


def test_readings_from_before_the_repair_are_refused_not_counted(session: Session):
    """F27 at t0, the repair at t0+30 min, then clean readings. The first fault is the original fault, not a
    recurrence; it is refused and named, and only the post-repair readings are replayed. Dated relative to
    now: an export older than MAX_UPLOAD_AGE is refused outright (test_review4_breaks)."""
    t0 = utcnow().replace(second=0, microsecond=0) - timedelta(hours=2)

    def at(minutes: int) -> str:
        return (t0 + timedelta(minutes=minutes)).isoformat(timespec="seconds")

    csv = ("machine_code,event_time,vibration_rms,temp_c,cycle_no,fault,action\n"
           f"L4-CONV,{at(0)},7.4,84,,F27,\n"
           f"L4-CONV,{at(30)},,,,,coupling_alignment\n"
           + "".join(f"L4-CONV,{at(60 + c)},3.1{c % 5},63,{c},,\n" for c in range(1, 40)))
    inc = _mission(session, csv, "pre-repair-fault.csv")
    res = replay_upload(session, inc)
    assert res["readings_refused"] == 1 and "before the recorded repair" in res["message"]
    assert res["relapse_cycle"] is None and res["outcome"] != "reopened"
    assert res["telemetry_rows"] == 39


def test_verification_creates_a_real_contract_testing_the_fault(session: Session):
    inc = _mission(session)
    run_uploaded_verification(session, inc, principal(session, "s.vega"))
    contract = session.get(RecoveryContract, inc.current_contract_id)
    assert contract is not None  # persist_contract refuses a contract that can't detect the F27 relapse


def test_uploaded_samples_stay_in_their_own_stream(session: Session):
    """An upload's rows live in the stream ``upload:<incident>``. A live window on the same machine reads the
    live stream only, so it can never read (or be cleared by) another mission's uploaded rows."""
    from app.services.telemetry import LIVE_STREAM, stream_samples, upload_stream

    inc = _mission(session)
    replay_upload(session, inc)
    uploaded = stream_samples(session, inc.machine_id, upload_stream(inc.id))
    assert uploaded, "the upload's rows are kept as evidence"
    assert [s.seq for s in uploaded] == list(range(1, len(uploaded) + 1))  # numbered 1..n in their own stream
    live = stream_samples(session, inc.machine_id, LIVE_STREAM)
    assert not {s.id for s in uploaded} & {s.id for s in live}


def test_verification_is_idempotent_once_monitoring_has_run(session: Session):
    inc = _mission(session)
    replay_upload(session, inc)
    again = run_uploaded_verification(session, inc, principal(session, "s.vega"))
    assert again["ran"] is False
    assert "already" in again["reason"].lower()


def test_unsupported_fault_blocks_honestly(session: Session):
    csv = ("machine_code,event_time,vibration_rms,temp_c,cycle_no,fault\n"
           "L4-CONV,2026-01-01T08:01:00,3.0,60,1,E99\n")
    inc = _mission(session, csv, "other.csv")
    res = run_uploaded_verification(session, inc, principal(session, "s.vega"))
    assert res["ran"] is False
    assert "machine profile" in res["reason"].lower()
