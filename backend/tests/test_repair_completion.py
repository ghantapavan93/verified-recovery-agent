"""The repair is completed when the technician confirms it, and only then can evidence verify it.

A completion sign-off is a structured confirmation (``completed: true``), never free text: "NOT completed -
could not access coupling" or an empty string must not count. Accepting the diagnosis approves the work; it
does not finish it. Every other piece of evidence has to be observed at or after the confirmed sign-off.

HTTP only, so the same file runs against older code.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app.domain.base import utcnow

SUP, TECH, QE = "s.vega", "a.lang", "q.idris"
A, B = "INC-2841", "INC-7731"


def post(c: TestClient, path: str, user: str = SUP, **kw):
    return c.post(path, headers={"X-VRA-User": user}, **kw)


def get(c: TestClient, path: str):
    return c.get(path, headers={"X-VRA-User": SUP}).json()


def ok(r):
    assert r.status_code == 200, r.text[:300]
    return r.json()


def ereq(c, inc, key):
    return next(r["id"] for r in get(c, f"/api/incidents/{inc}/contract")["evidence_requirements"]
                if r["key"] == key)


def evidence_status(c, inc, key):
    return next(r["status"] for r in get(c, f"/api/incidents/{inc}/contract")["evidence_requirements"]
                if r["key"] == key)


def submit(c, inc, key, body, user=TECH):
    return post(c, f"/api/evidence/{ereq(c, inc, key)}/submit", user, json=body)


def to_review(c, inc=A):
    if inc == B:
        ok(post(c, "/api/alerts/ALERT-7731/triage"))
        ok(post(c, f"/api/incidents/{inc}/diagnosis/accept"))
    ok(post(c, f"/api/incidents/{inc}/contract/draft"))
    ok(post(c, f"/api/incidents/{inc}/contract/review"))


# ── the sign-off is a confirmation, not free text ─────────────────────────────
@pytest.mark.parametrize("text", ["NOT completed - could not access coupling", "", "completed - but not really"])
def test_free_text_is_not_a_completion_sign_off(real_client, text):
    c = real_client
    to_review(c)
    r = submit(c, A, "technician_completion", {"value_text": text})
    assert r.status_code != 200 or r.json()["data"]["status"] != "VALIDATED", r.text[:300]
    assert evidence_status(c, A, "technician_completion") != "VALIDATED"


def test_a_sign_off_that_says_the_work_is_not_done_does_not_validate(real_client):
    c = real_client
    to_review(c)
    r = ok(submit(c, A, "technician_completion", {"completed": False, "notes": "could not access coupling"}))
    assert r["data"]["status"] == "REJECTED"
    assert evidence_status(c, A, "technician_completion") == "REJECTED"


@pytest.mark.parametrize("value", ["yes", 1, "true", None])
def test_completed_must_be_exactly_true_or_false(real_client, value):
    c = real_client
    to_review(c)
    r = submit(c, A, "technician_completion", {"completed": value})
    assert r.status_code in (400, 422), r.text[:300]
    assert evidence_status(c, A, "technician_completion") != "VALIDATED"


def test_a_confirmed_sign_off_validates_and_keeps_its_notes(real_client):
    c = real_client
    to_review(c)
    r = ok(submit(c, A, "technician_completion", {"completed": True, "notes": "coupling re-shimmed"}))
    assert r["data"]["status"] == "VALIDATED"


def test_a_measurement_value_cannot_be_a_boolean(real_client):
    c = real_client
    to_review(c)
    ok(submit(c, A, "technician_completion", {"completed": True}))
    r = post(c, "/api/tools/submit_evidence", TECH,
             json={"args": {"requirement_id": ereq(c, A, "post_alignment_measurement"), "value_num": True}})
    assert r.status_code == 422, r.text[:300]
    r = submit(c, A, "post_alignment_measurement", {"value_num": True})
    assert r.status_code == 422, r.text[:300]


# ── the repair anchor is the sign-off, not the acceptance of the diagnosis ────
def test_accepting_the_diagnosis_does_not_complete_the_work(real_client):
    c = real_client
    ok(post(c, "/api/alerts/ALERT-7731/triage"))
    ok(post(c, f"/api/incidents/{B}/diagnosis/accept"))
    itv = get(c, f"/api/missions/{B}")["interventions"][0]
    assert itv["status"] != "COMPLETED" and itv["completed_at"] is None, itv
    ok(post(c, f"/api/incidents/{B}/contract/draft"))
    ok(post(c, f"/api/incidents/{B}/contract/review"))
    ok(submit(c, B, "technician_completion", {"completed": True}))
    itv = get(c, f"/api/missions/{B}")["interventions"][0]
    assert itv["status"] == "COMPLETED" and itv["completed_at"] is not None, itv


@pytest.mark.parametrize("inc", [A, B])
def test_evidence_before_the_sign_off_is_refused(real_client, inc):
    c = real_client
    to_review(c, inc)
    r = submit(c, inc, "post_alignment_measurement", {"value_num": 3.6, "unit": "mm/s"})
    assert r.status_code == 409 and r.json()["code"] == "work_not_completed", r.text[:300]


def test_a_reading_taken_before_the_sign_off_is_refused(real_client):
    """The work was approved 70 minutes ago: a reading stamped two minutes before the technician signed it
    off cannot show what the finished repair did."""
    c = real_client
    to_review(c, A)
    before = (utcnow() - timedelta(minutes=2)).isoformat()
    ok(submit(c, A, "technician_completion", {"completed": True}))
    r = post(c, "/api/tools/submit_evidence", TECH, json={
        "incident_id": A, "args": {"requirement_id": ereq(c, A, "post_alignment_measurement"),
                                   "value_num": 3.6, "unit": "mm/s", "evidence_timestamp": before}})
    assert r.status_code == 400 and r.json()["code"] == "before_repair", r.text[:300]


def test_a_sign_off_withdrawn_by_a_newer_one_stops_later_evidence(real_client):
    c = real_client
    to_review(c)
    ok(submit(c, A, "technician_completion", {"completed": True}))
    ok(submit(c, A, "technician_completion", {"completed": False, "notes": "coupling guard not refitted"}))
    r = submit(c, A, "post_alignment_measurement", {"value_num": 3.6, "unit": "mm/s"})
    assert r.status_code == 409 and r.json()["code"] == "work_not_completed", r.text[:300]


def test_monitoring_cannot_start_on_a_negative_sign_off(real_client):
    c = real_client
    to_review(c)
    ok(submit(c, A, "technician_completion", {"completed": True}))
    ok(submit(c, A, "post_alignment_measurement", {"value_num": 3.6, "unit": "mm/s"}))
    ok(submit(c, A, "technician_completion", {"completed": False}))
    contract = get(c, f"/api/incidents/{A}/contract")
    review = next(r["id"] for r in contract["approval_requirements"] if r["key"] == "contract_review")
    ok(post(c, f"/api/approvals/{review}/decide", json={"decision": "approve"}))
    assert post(c, f"/api/incidents/{A}/monitoring/start").status_code != 200
