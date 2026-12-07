"""One "who acts next" answer per incident.

The review found the mission screen giving three answers at once: the action bar offered "Begin recovery
monitoring" while the measurement was missing, the spine said the quality engineer was next, and the worker
brief said the technician. The mission summary, the worker brief and the spine now all read
``services/next_step.py``; these tests pin that they agree at each step of the seeded scenario.
"""

from __future__ import annotations

from sqlmodel import Session

from app.api.serializers import mission_detail
from app.domain.models import Incident
from app.seed.northstar import IDS
from app.services.mission_spine import assess_mission
from app.services.next_step import next_step
from app.workflow.recovery_service import RecoveryService
from tests.helpers import appr_id, principal, req_id, to_quality_released, to_window2_stable


def _surfaces(session: Session, inc: Incident) -> tuple[dict, dict, str]:
    detail = mission_detail(session, inc)
    return detail, detail["worker_brief"], assess_mission(session, inc)["who_next"]


def _assert_agree(session: Session, inc: Incident) -> dict:
    step = next_step(session, inc)
    detail, brief, who_next = _surfaces(session, inc)
    assert detail["next_action"] == step["what"]
    assert brief["what_to_do_now"] == step["what"]
    assert step["what"] in who_next
    if step["who"]:
        assert who_next.startswith(step["who"])
        assert detail["owner"] == step["who"]
    return step


def test_reviewed_contract_without_measurement_points_at_technician(session: Session):
    svc = RecoveryService(session)
    inc = session.get(Incident, IDS["incident"])
    c1 = svc.draft_contract(inc)
    svc.review_contract(inc, principal(session, "s.vega"))
    svc.record_approval(inc, principal(session, "s.vega"), requirement_id=appr_id(session, c1.id, "contract_review"))

    step = _assert_agree(session, inc)
    assert step["who"] == "Technician"
    assert "post-alignment vibration measurement" in step["what"]  # the label, not the raw key
    assert "monitoring" not in step["what"].lower()  # never offer a step the workflow would refuse

    tech = principal(session, "a.lang")
    svc.submit_evidence(inc, tech, requirement_id=req_id(session, c1.id, "technician_completion"),
                        completed=True)
    svc.submit_evidence(inc, tech, requirement_id=req_id(session, c1.id, "post_alignment_measurement"),
                        value_num=3.6, unit="mm/s")
    step = _assert_agree(session, inc)
    assert step["what"] == "Start recovery monitoring."


def test_full_window_without_first_piece_points_at_quality(session: Session):
    _svc, inc, _c = to_window2_stable(session, cycles=30)
    step = _assert_agree(session, inc)
    assert step["who"] == "Quality engineer"


def test_released_window_says_nobody_needs_to_act(session: Session):
    _svc, inc, _c = to_quality_released(session, cycles=30)
    step = _assert_agree(session, inc)
    assert step["who"] == ""
    assert "next evaluated cycle closes" in step["what"]
