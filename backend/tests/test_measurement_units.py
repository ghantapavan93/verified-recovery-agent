"""A numeric measurement is recorded only in its requirement's own unit.

The post-alignment vibration requirement is in mm/s. A reading sent in in/s, in g or with no unit at all
used to be recorded as if it were mm/s, so 0.15 in/s (3.8 mm/s) and 3.8 in/s (96.5 mm/s) looked the same to
the closure check. There is no conversion table: the unit must match exactly, and anything else is refused
with a message that names the unit to use.
"""

from __future__ import annotations

import pytest

from tests.test_false_closure_cases import SUP, TECH, A, contract, ereq, ok, post


@pytest.fixture()
def nodemo(monkeypatch):
    monkeypatch.setenv("VRA_DEMO_MODE", "0")


def _signed_off(c):
    ok(post(c, f"/api/incidents/{A}/contract/draft"))
    ok(post(c, f"/api/incidents/{A}/contract/review"))
    ok(post(c, f"/api/evidence/{ereq(c, A, 'technician_completion')}/submit", TECH, json={"completed": True}))
    return ereq(c, A, "post_alignment_measurement")


def test_the_requirement_states_its_unit(real_client, nodemo):
    _signed_off(real_client)
    req = next(r for r in contract(real_client, A)["evidence_requirements"]
               if r["key"] == "post_alignment_measurement")
    assert req["unit"] == "mm/s"


@pytest.mark.parametrize("unit", ["in/s", "g", "MM/S", "", "   "])
def test_a_measurement_in_another_unit_or_without_one_is_refused(real_client, nodemo, unit):
    rid = _signed_off(real_client)
    r = post(real_client, f"/api/evidence/{rid}/submit", TECH, json={"value_num": 3.6, "unit": unit})
    assert r.status_code == 400, r.text[:300]
    assert "mm/s" in r.text


def test_the_agent_tool_refuses_a_measurement_in_another_unit(real_client, nodemo):
    rid = _signed_off(real_client)
    r = post(real_client, "/api/tools/submit_evidence", TECH,
             json={"args": {"requirement_id": rid, "value_num": 0.15, "unit": "in/s"}})
    assert r.status_code == 400, r.text[:300]
    assert "mm/s" in r.text


def test_a_measurement_in_the_requirements_unit_is_recorded(real_client, nodemo):
    rid = _signed_off(real_client)
    ok(post(real_client, f"/api/evidence/{rid}/submit", TECH, json={"value_num": 3.6, "unit": "mm/s"}))
    ok(post(real_client, f"/api/evidence/{rid}/submit", TECH, json={"value_num": 3.5, "unit": " mm/s "}))


def test_a_refused_unit_does_not_record_anything(real_client, nodemo):
    rid = _signed_off(real_client)
    assert post(real_client, f"/api/evidence/{rid}/submit", TECH,
                json={"value_num": 3.6, "unit": "in/s"}).status_code == 400
    # The supervisor cannot start monitoring on a refused measurement: nothing was recorded for it.
    ok(post(real_client, f"/api/approvals/{_approval(real_client)}/decide", SUP, json={"decision": "approve"}))
    assert post(real_client, f"/api/incidents/{A}/monitoring/start").status_code != 200


def _approval(c):
    return next(r["id"] for r in contract(c, A)["approval_requirements"] if r["key"] == "contract_review")
