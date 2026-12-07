"""Recovery Mission Intake API — Bring-Your-Own-Plant-Data.

Stateless, read-only analysis of an uploaded plant export: detect schema, propose a contract mapping,
report data readiness, and reconstruct the incident. Nothing is written and no machine is touched here;
this is the front of the mission funnel. Confirmed mappings + a started mission come next.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlmodel import Session

from app.auth import Principal, get_principal
from app.db import get_session
from app.domain.base import utcnow
from app.domain.enums import Role
from app.domain.models import Incident
from app.services.intake import analyze_upload

router = APIRouter(prefix="/api/intake", tags=["intake"])


class AnalyzeBody(BaseModel):
    filename: str = "upload.csv"
    content: str = Field(..., description="Raw file text — CSV, JSON array, or JSONL.")
    profile_id: Optional[str] = Field(default=None, description="Reuse a saved Mapping Profile instead of proposing.")


@router.get("/profiles")
def profiles(session: Session = Depends(get_session)) -> dict:
    """Saved Plant Data Mapping Profiles — pick one to reuse a confirmed mapping on a similar export."""
    from app.services.intake_mission import list_profiles

    return list_profiles(session)


def _saved(session: Session, profile_id: Optional[str]) -> Optional[list[dict]]:
    if not profile_id:
        return None
    from app.services.intake_mission import get_profile_mappings

    saved = get_profile_mappings(session, profile_id)
    if saved is None:
        raise HTTPException(404, "mapping profile not found")
    return saved


@router.post("/analyze")
def analyze(body: AnalyzeBody, session: Session = Depends(get_session)) -> dict:
    """Analyze an uploaded plant export → mapping + Data Readiness Report + incident reconstruction.
    The AI/heuristic proposes (or a saved profile is reused); the user confirms before a mission is created."""
    return analyze_upload(body.filename, body.content, saved_profile=_saved(session, body.profile_id))


@router.post("/create-mission")
def create_mission(body: AnalyzeBody, session: Session = Depends(get_session),
                   principal: Principal = Depends(get_principal)) -> dict:
    """Turn an uploaded export into a live, persisted Recovery Mission: map → reconstruct → persist a
    Mapping Profile → create a real Incident (with the intake analysis attached) → stamp a provenance audit.
    The new mission then flows through the spine + deterministic surfaces (it has no contract/verdict yet).
    It writes an incident, so it needs an identified person (outside demo mode a missing header is a 401);
    the audit names who uploaded it."""
    from app.services.intake_mission import create_mission_from_upload

    if not principal.is_human:
        raise HTTPException(status_code=403,
                            detail=f"creating a mission from an upload requires a person, not {principal.role.value}")
    out = create_mission_from_upload(session, body.filename, body.content,
                                     saved_profile=_saved(session, body.profile_id), uploaded_by=principal)
    if out.get("created"):
        session.commit()
    return out


@router.post("/missions/{incident_id}/run-verification")
def run_verification(incident_id: str, session: Session = Depends(get_session),
                     principal: Principal = Depends(get_principal)) -> dict:
    """The last mile: replay an uploaded mission's telemetry through the deterministic evaluator.

    Records the repair the upload states, drafts a Recovery Contract via the real orchestrator, records the
    caller's own contract review, and stops for the technician's evidence. Run again once it is in: the
    readings observed after the repair are replayed and the *deterministic evaluator* renders the verdict
    (for the sample it rejects closure: F27 recurs at cycle 17, so the mission reopens). It never submits
    anyone else's evidence or approval, and never fabricates a quality release the upload lacks."""
    from app.services.uploaded_verification import run_uploaded_verification

    if principal.role not in (Role.SUPERVISOR, Role.PLANT_ADMIN):
        # It records the contract review and drives the window, so it needs the person who could do both.
        raise HTTPException(status_code=403,
                            detail=f"running verification on an upload requires a supervisor, not {principal.role.value}")
    incident = session.get(Incident, incident_id)
    if incident is None:
        raise HTTPException(status_code=404, detail="mission not found")
    out = run_uploaded_verification(session, incident, principal)
    if out.get("ran"):
        session.commit()
    return out


# A deliberately *messy* Northstar export: non-canonical column names, the original F27 before the repair, the
# repair itself (an "action" row with its time), a recurrence at cycle 17, and NO quality/approval columns. So
# the demo shows the mapping studio working, readiness/reconstruction honestly blocking verification ("quality
# approval is missing"), and the replay refusing the pre-repair row.
_SAMPLE = "machine_code,event_time,vibration_rms,temp_c,cycle_no,fault,action,operator\n"


def _sample_csv(now: datetime | None = None) -> str:
    """The sample export, dated relative to ``now``: the repair an hour ago, then a reading a minute. A replay
    refuses an export older than ``uploaded_verification.MAX_UPLOAD_AGE``, so a fixed date would go stale."""
    repair = (now or utcnow()).replace(second=0, microsecond=0) - timedelta(hours=1)

    def clock(minutes: int) -> str:
        return (repair + timedelta(minutes=minutes)).isoformat(timespec="seconds")

    rows = [_SAMPLE,
            f"L4-CONV,{clock(-5)},7.4,84.0,,F27,,A.Ortiz\n",          # the original fault
            f"L4-CONV,{clock(0)},,,,,coupling_alignment,A.Ortiz\n"]   # the repair, as recorded
    for c in range(1, 31):
        faulted = c == 17
        vib = 7.4 if faulted else round(3.10 + ((c % 5) - 2) * 0.05, 2)
        temp = max(63 - 0.9 * c, 24)
        fault = "F27" if faulted else ""
        rows.append(f"L4-CONV,{clock(c)},{vib},{round(temp, 1)},{c},{fault},,A.Ortiz\n")
    return "".join(rows)


@router.get("/sample")
def sample() -> dict:
    """A messy Northstar incident export to try the intake flow without your own data."""
    return {"filename": "northstar-line4-export.csv", "content": _sample_csv(),
            "note": ("Deliberately messy: non-canonical headers, the original F27 before the recorded repair, an F27 "
                     "recurrence at cycle 17, and no quality/approval columns.")}
