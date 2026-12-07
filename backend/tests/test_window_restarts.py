"""What restarts the verification count, over HTTP and outside demo mode.

* A new confirmed completion sign-off: the repair anchor is when the server received the newest sign-off,
  and only cycles recorded at or after it count. Cycles run before the technician said "done again" do
  not verify the newer work.
* A withdrawn contract approval: cycles run before the contract review was rejected are not verification
  under that contract, even once it is approved again.

And what does not merge two submissions: a re-inspection that happens to give the same result is a new
submission when the person sends it again, while a network retry of the same submission is a replay.
"""

from __future__ import annotations

import pytest

from tests.test_false_closure_cases import (
    QE,
    SUP,
    TECH,
    A,
    advance,
    areq,
    clean,
    ereq,
    ingest,
    ok,
    post,
    release_quality,
    state,
    to_monitoring,
)


@pytest.fixture()
def nodemo(monkeypatch):
    monkeypatch.setenv("VRA_DEMO_MODE", "0")


def _monitoring_with_readings(c):
    to_monitoring(c)
    release_quality(c)
    ok(ingest(c, [clean(i) for i in range(1, 32)], 1))


def _more_readings(c):
    """Closure waits until every received reading is read, so the second batch arrives when it is needed."""
    ok(ingest(c, [clean(i) for i in range(32, 63)], 32))


def test_a_new_sign_off_restarts_the_count(real_client, nodemo):
    c = real_client
    _monitoring_with_readings(c)
    assert advance(c, A, 29)["outcome"] == "monitoring"
    # The technician signs off again, and the evidence about the work is taken again after it. Each is a new
    # submission from the dialog, so each carries its own key (the same content without one is a replay).
    ok(post(c, f"/api/evidence/{ereq(c, A, 'technician_completion')}/submit", TECH,
            json={"completed": True, "idempotency_key": "ui-sign-off-2"}))
    ok(post(c, f"/api/evidence/{ereq(c, A, 'post_alignment_measurement')}/submit", TECH,
            json={"value_num": 3.5, "unit": "mm/s", "idempotency_key": "ui-measure-2"}))
    ok(post(c, f"/api/evidence/{ereq(c, A, 'first_piece_quality')}/submit", QE,
            json={"value_text": "pass", "idempotency_key": "ui-first-piece-2"}))
    ok(post(c, f"/api/approvals/{areq(c, A, 'quality_release')}/decide", QE,
            json={"decision": "approve", "reason": "first piece after the second sign-off"}))
    advance(c, A, 2)
    assert state(c, A) != "VERIFIED_RECOVERY"
    _more_readings(c)
    advance(c, A, 31)
    assert state(c, A) == "VERIFIED_RECOVERY"


def test_a_contract_review_withdrawn_mid_window_restarts_the_count(real_client, nodemo):
    c = real_client
    _monitoring_with_readings(c)
    assert advance(c, A, 20)["outcome"] == "monitoring"
    review = areq(c, A, "contract_review")
    ok(post(c, f"/api/approvals/{review}/decide", SUP, json={"decision": "reject", "reason": "wrong torque spec"}))
    ok(post(c, f"/api/approvals/{review}/decide", SUP, json={"decision": "approve", "reason": "spec corrected"}))
    advance(c, A, 11)
    assert state(c, A) != "VERIFIED_RECOVERY"
    _more_readings(c)
    advance(c, A, 31)
    assert state(c, A) == "VERIFIED_RECOVERY"


def test_a_re_inspection_with_the_same_result_is_a_new_submission(real_client, nodemo):
    c = real_client
    to_monitoring(c)
    rid = ereq(c, A, "first_piece_quality")
    first = ok(post(c, f"/api/evidence/{rid}/submit", QE, json={"value_text": "pass", "idempotency_key": "ui-1"}))
    again = ok(post(c, f"/api/evidence/{rid}/submit", QE, json={"value_text": "pass", "idempotency_key": "ui-2"}))
    assert first.get("source") != "idempotent-replay"
    assert again.get("source") != "idempotent-replay"


def test_a_retry_of_the_same_submission_is_a_replay(real_client, nodemo):
    c = real_client
    to_monitoring(c)
    rid = ereq(c, A, "first_piece_quality")
    ok(post(c, f"/api/evidence/{rid}/submit", QE, json={"value_text": "pass", "idempotency_key": "ui-1"}))
    retry = ok(post(c, f"/api/evidence/{rid}/submit", QE, json={"value_text": "pass", "idempotency_key": "ui-1"}))
    assert retry.get("source") == "idempotent-replay"
