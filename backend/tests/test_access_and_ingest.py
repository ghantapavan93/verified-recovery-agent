"""Who may drive a recovery, and what a telemetry batch must carry (third external review).

* Each workflow route checks the caller's role: the integration principal may only post telemetry, a
  supervisor drives the contract and the window, the technician completes the work they did.
* The audit names the person who asked, not "system".
* Creating a mission from an upload needs an identified person outside demo mode.
* A telemetry reading with a field the API does not store is refused, not silently trimmed, and a batch that
  repeats or precedes the last sequence number received for the machine is refused, so a replayed batch
  never counts twice.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from tests.test_closure_inputs import (
    EDGE,
    INC,
    MACHINE,
    QE,
    SUP,
    TECH,
    _get,
    _post,
    _submit,
    _to_monitoring,
)

_WORKFLOW = [
    ("contract/draft", {}),
    ("contract/review", {}),
    ("monitoring/start", {}),
    ("advance", {"json": {"n": 1}}),
]


@pytest.mark.parametrize("route,kw", _WORKFLOW, ids=[r for r, _ in _WORKFLOW])
@pytest.mark.parametrize("user", [EDGE, TECH, QE])
def test_only_supervision_drives_the_contract_and_the_window(real_client: TestClient, route, kw, user):
    r = _post(real_client, f"/api/incidents/{INC}/{route}", user, **kw)
    assert r.status_code == 403, r.text
    assert "supervisor" in r.json()["detail"]


@pytest.mark.parametrize("user", [EDGE, SUP, QE])
def test_only_the_technician_completes_the_contingency_work(real_client: TestClient, user):
    r = _post(real_client, f"/api/incidents/{INC}/contingency/complete", user)
    assert r.status_code == 403 and "technician" in r.json()["detail"]


def test_the_audit_names_who_asked(real_client: TestClient):
    c = real_client
    _to_monitoring(c)
    events = _get(c, f"/api/incidents/{INC}/audit")["events"]
    started = [e for e in events if e["new_state"] in ("READY_FOR_MONITORING", "MONITORING_RECOVERY")]
    assert started and {e["actor"] for e in started} == {SUP}
    drafted = next(e for e in events if e["type"] == "CONTRACT_DRAFTED")
    assert drafted["detail"]["requested_by"] == SUP

    assert _post(c, f"/api/incidents/{INC}/advance", json={"n": 17}).json()["outcome"] == "reopened"
    assert _post(c, f"/api/incidents/{INC}/contingency/approve").status_code == 200
    assert _submit(c, "technician_completion_2", TECH, {"completed": True}).status_code == 200
    assert _submit(c, "bearing_post_measurement", TECH, {"value_num": 3.1, "unit": "mm/s"}).status_code == 200
    assert _post(c, f"/api/incidents/{INC}/contingency/complete", TECH).status_code == 200
    events = _get(c, f"/api/incidents/{INC}/audit")["events"]
    second = [e for e in events if e["new_state"] == "MONITORING_RECOVERY"][-1]
    assert second["actor"] == TECH


_CSV = "machine_code,event_time,vibration_rms,cycle_no,fault\nL4-CONV,2026-01-01T08:00:00,3.1,1,F27\n"


def test_creating_a_mission_needs_a_person_outside_demo_mode(real_client: TestClient, monkeypatch):
    monkeypatch.setenv("VRA_DEMO_MODE", "0")
    body = {"filename": "x.csv", "content": _CSV}
    assert real_client.post("/api/intake/create-mission", json=body).status_code == 401
    assert _post(real_client, "/api/intake/create-mission", EDGE, json=body).status_code == 403
    r = _post(real_client, "/api/intake/create-mission", SUP, json=body)
    assert r.status_code == 200 and r.json()["created"] is True
    events = _get(real_client, f"/api/incidents/{r.json()['incident_id']}/audit")["events"]
    assert events[0]["actor"] == SUP


def _reading(i: int) -> dict:
    return {"vibration": round(3.05 + (i % 5) * 0.03, 3), "temperature": 64.0, "cycle_time": 12.2}


def test_a_reading_with_a_field_the_api_does_not_store_is_refused(real_client: TestClient):
    stamped = {**_reading(0), "observed_at": "2020-01-01T00:00:00Z"}
    r = _post(real_client, f"/api/telemetry/{MACHINE}", EDGE, json={"sequence_start": 1, "readings": [stamped]})
    assert r.status_code == 422 and "observed_at" in r.text
    r = _post(real_client, f"/api/telemetry/{MACHINE}", EDGE,
              json={"readings": [_reading(0)], "sequence_start": 1, "batch_note": "x"})
    assert r.status_code == 422


def test_a_replayed_or_out_of_order_batch_is_refused(real_client: TestClient):
    """The reviewer's replay: one captured batch posted twice. The second post is refused and stores nothing."""
    c = real_client
    batch = {"sequence_start": 1, "readings": [_reading(i) for i in range(31)]}
    first = _post(c, f"/api/telemetry/{MACHINE}", EDGE, json=batch)
    assert first.status_code == 200 and first.json()["next_seq"] == 32
    replay = _post(c, f"/api/telemetry/{MACHINE}", EDGE, json=batch)
    assert replay.status_code == 409 and "Next sequence: 32" in replay.json()["detail"]
    overlap = _post(c, f"/api/telemetry/{MACHINE}", EDGE, json={"sequence_start": 20, "readings": [_reading(0)]})
    assert overlap.status_code == 409
    assert _post(c, f"/api/telemetry/{MACHINE}", EDGE,
                 json={"sequence_start": 32, "readings": [_reading(0)]}).status_code == 200


def test_a_sequence_number_is_required(real_client: TestClient):
    r = _post(real_client, f"/api/telemetry/{MACHINE}", EDGE, json={"readings": [_reading(0)]})
    assert r.status_code == 422 and "sequence_start" in r.text
