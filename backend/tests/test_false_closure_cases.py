"""False closures reachable with only legitimate roles, one regression test per case, plus smaller holes in the
same paths. Each test fails on the code before ADR 0006 (git tree de5f0a7).

Cases:

1. a technician occupied the idempotency key the quality engineer's fail would use, so the fail was refused;
2. an infrastructure hold was cleared by another role's refused submission, a replay of an earlier pass, or a
   back-dated pass refused for predating the repair;
3. the originating fault posted as ``f27``, `` F27`` or with a zero-width space only reset the streak;
4. a temperature that climbed to 195 °C and ended below its start counted as DECLINING;
5. two incidents on one machine shared one queue, so the second never saw the F27 the first had read;
6. a jump in the telemetry sequence was not a gap;
7. an upload replay counted duplicated rows, and an export for an unknown machine attached to the first one.

Smaller holes: a fail recorded after closure left the certificate "certified"; a batch at 2^53 - 1 locked a machine;
impossible scrap was accepted; ``temp_f`` was read as Celsius; a rate-limited submission was forgotten.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

SUP, TECH, QE, EDGE = "s.vega", "a.lang", "q.idris", "edge.gateway"
A, B = "INC-2841", "INC-7731"
MACHINE = "MCH-L4-CONV"


# ── helpers (HTTP only, so the same file runs against the code before the fix) ─
def post(c: TestClient, path: str, user: str = SUP, **kw):
    return c.post(path, headers={"X-VRA-User": user}, **kw)


def get(c: TestClient, path: str):
    return c.get(path, headers={"X-VRA-User": SUP}).json()


def contract(c, inc):
    return get(c, f"/api/incidents/{inc}/contract")


def ereq(c, inc, key):
    return next(r["id"] for r in contract(c, inc)["evidence_requirements"] if r["key"] == key)


def areq(c, inc, key):
    return next(r["id"] for r in contract(c, inc)["approval_requirements"] if r["key"] == key)


def state(c, inc):
    return get(c, f"/api/missions/{inc}")["state"]


def ok(r):
    assert r.status_code == 200, r.text[:300]
    return r.json()


def to_monitoring(c, inc=A):
    if inc == B:
        ok(post(c, "/api/alerts/ALERT-7731/triage"))
        ok(post(c, f"/api/incidents/{inc}/diagnosis/accept"))
    ok(post(c, f"/api/incidents/{inc}/contract/draft"))
    ok(post(c, f"/api/incidents/{inc}/contract/review"))
    ok(post(c, f"/api/evidence/{ereq(c, inc, 'technician_completion')}/submit", TECH,
            json={"completed": True}))
    ok(post(c, f"/api/evidence/{ereq(c, inc, 'post_alignment_measurement')}/submit", TECH,
            json={"value_num": 3.6, "unit": "mm/s"}))
    ok(post(c, f"/api/approvals/{areq(c, inc, 'contract_review')}/decide", json={"decision": "approve"}))
    ok(post(c, f"/api/incidents/{inc}/monitoring/start"))


def release_quality(c, inc=A):
    ok(post(c, f"/api/evidence/{ereq(c, inc, 'first_piece_quality')}/submit", QE, json={"value_text": "pass"}))
    ok(post(c, f"/api/approvals/{areq(c, inc, 'quality_release')}/decide", QE, json={"decision": "approve"}))


def clean(i, **over):
    r = {"vibration": round(3.0 + 0.1 * (i % 5), 3), "temperature": round(70 - 0.2 * i, 2),
         "cycle_time": round(12.2 + 0.05 * ((i % 3) - 1), 3), "scrap_pct": 1.5}
    r.update(over)
    return r


def ingest(c, readings, start):
    return post(c, f"/api/telemetry/{MACHINE}", EDGE, json={"sequence_start": start, "readings": readings})


def advance(c, inc, n):
    out = {"cycles": [], "outcome": "monitoring"}
    while n > 0:
        r = post(c, f"/api/incidents/{inc}/advance", json={"n": min(n, 100)})
        if r.status_code != 200:
            return {**out, "error": r.status_code}
        j = r.json()
        out = {**j, "cycles": out["cycles"] + j["cycles"]}
        if j["outcome"] != "monitoring":
            break
        n -= 100
    return out


@pytest.fixture()
def nodemo(monkeypatch):
    monkeypatch.setenv("VRA_DEMO_MODE", "0")


def _down(tool="submit_evidence"):
    """Make ``tool`` fail with an internal error; returns the function that restores it."""
    from app.tools import REGISTRY

    spec, orig = REGISTRY[tool], REGISTRY[tool].handler

    def boom(ctx):  # noqa: ANN001
        raise RuntimeError("evidence store unavailable")

    spec.handler = boom
    return lambda: setattr(spec, "handler", orig)


# ── 1. idempotency-key squat ──────────────────────────────────────────────────
def test_a_technician_cannot_occupy_the_key_of_the_quality_engineers_fail(real_client, nodemo):
    c = real_client
    to_monitoring(c)
    release_quality(c)
    ok(ingest(c, [clean(i) for i in range(1, 45)], 1))
    advance(c, A, 20)
    fp = ereq(c, A, "first_piece_quality")
    ev = get(c, f"/api/incidents/{A}/evidence")
    reqs = [r for g in ev["groups"].values() for r in g]
    pass_id = next(r for r in reqs if r["id"] == fp)["submitted"]["id"]
    # the key the UI route derives for the QE's fail (recovery_service._default_key)
    parts = [QE, None, "fail", "", "", None, pass_id]
    key = f"evi-{fp}-{hashlib.sha256(json.dumps(parts, default=str).encode()).hexdigest()[:16]}"
    squat = post(c, "/api/tools/submit_evidence", TECH, json={
        "args": {"requirement_id": ereq(c, A, "post_alignment_measurement"), "value_num": 3.5, "unit": "mm/s"},
        "idempotency_key": key})
    assert squat.status_code == 200, squat.text
    fail = post(c, f"/api/evidence/{fp}/submit", QE, json={"value_text": "fail"})
    assert fail.status_code == 200, f"the QE's fail was refused: {fail.text[:200]}"
    assert fail.json()["data"]["status"] == "REJECTED"
    advance(c, A, 11)
    assert state(c, A) != "VERIFIED_RECOVERY"


def test_the_same_key_from_two_people_is_two_requests(real_client, nodemo):
    c = real_client
    to_monitoring(c)
    tech = post(c, "/api/tools/submit_evidence", TECH, json={
        "args": {"requirement_id": ereq(c, A, "post_alignment_measurement"), "value_num": 3.5, "unit": "mm/s"},
        "idempotency_key": "shared-key"})
    qe = post(c, "/api/tools/submit_evidence", QE, json={
        "args": {"requirement_id": ereq(c, A, "first_piece_quality"), "value_text": "pass"},
        "idempotency_key": "shared-key"})
    assert tech.status_code == 200 and qe.status_code == 200, qe.text
    assert qe.json().get("source") != "idempotent-replay"


# ── 2. an infrastructure hold is cleared only by the assigned role's recorded attempt ─
def _lost_fail_then(c, clear):
    to_monitoring(c)
    fp = ereq(c, A, "first_piece_quality")
    ok(post(c, "/api/tools/submit_evidence", QE, json={"args": {"requirement_id": fp, "value_text": "pass"},
                                                        "idempotency_key": "qe-pass-1"}))
    ok(post(c, f"/api/approvals/{areq(c, A, 'quality_release')}/decide", QE, json={"decision": "approve"}))
    ok(ingest(c, [clean(i) for i in range(1, 41)], 1))
    advance(c, A, 20)
    restore = _down()
    try:
        lost = post(c, f"/api/evidence/{fp}/submit", QE, json={"value_text": "fail"})
    finally:
        restore()
    assert lost.status_code == 500
    clear(c, fp)
    advance(c, A, 13)
    return state(c, A)


@pytest.mark.parametrize("name, clear", [
    ("supervisor submits to the QE's requirement",
     lambda c, fp: post(c, f"/api/evidence/{fp}/submit", SUP, json={"value_text": "fail"})),
    ("technician submits to the QE's requirement",
     lambda c, fp: post(c, f"/api/evidence/{fp}/submit", TECH, json={"value_text": "pass"})),
    ("replay of the QE's earlier pass",
     lambda c, fp: post(c, "/api/tools/submit_evidence", QE, json={
         "args": {"requirement_id": fp, "value_text": "pass"}, "idempotency_key": "qe-pass-1"})),
    ("a back-dated pass refused before the repair",
     lambda c, fp: post(c, "/api/tools/submit_evidence", QE, json={
         "args": {"requirement_id": fp, "value_text": "pass", "evidence_timestamp": "2026-01-01T00:00:00"}})),
])
def test_a_lost_fail_is_not_cleared_by(real_client, nodemo, name, clear):
    assert _lost_fail_then(real_client, clear) != "VERIFIED_RECOVERY", name


def test_a_rate_limited_fail_holds_closure(real_client, nodemo, monkeypatch, file_engine):
    from app import security_http

    c = real_client
    to_monitoring(c)
    release_quality(c)
    ok(ingest(c, [clean(i) for i in range(1, 41)], 1))
    advance(c, A, 20)
    fp = ereq(c, A, "first_piece_quality")
    monkeypatch.setattr(security_http, "ATTEMPT_ENGINE", file_engine, raising=False)
    monkeypatch.setattr(security_http.LIMITER, "limit", 0)
    r = post(c, f"/api/evidence/{fp}/submit", QE, json={"value_text": "fail"})
    monkeypatch.setattr(security_http.LIMITER, "limit", 10_000)
    assert r.status_code == 429
    advance(c, A, 13)
    assert state(c, A) != "VERIFIED_RECOVERY"


# ── 3. the originating fault in any spelling ──────────────────────────────────
@pytest.mark.parametrize("code", ["f27", " F27", "F27​", "Ｆ２７"])
def test_the_originating_fault_reopens_in_any_spelling(real_client, nodemo, code):
    c = real_client
    to_monitoring(c)
    release_quality(c)
    rs = [clean(i) for i in range(1, 6)] + [clean(6, fault_code=code, vibration=3.3)] + \
         [clean(i) for i in range(7, 38)]
    ok(ingest(c, rs, 1))
    out = advance(c, A, 37)
    assert out["outcome"] == "reopened", out.get("outcome")
    assert state(c, A) != "VERIFIED_RECOVERY"


def test_a_look_alike_fault_code_is_refused_at_ingest(real_client, nodemo):
    r = ingest(real_client, [clean(1, fault_code="Ваd")], 1)  # Cyrillic letters
    assert r.status_code == 422, r.text


# ── 4. DECLINING is a per-cycle bound plus a trend ─────────────────────────────
def test_a_temperature_that_climbs_mid_window_does_not_count_as_declining(real_client, nodemo):
    c = real_client
    to_monitoring(c)
    release_quality(c)
    rs = [clean(1, temperature=70.0)] + [clean(i, temperature=75.0 + 4 * i) for i in range(2, 31)] + \
         [clean(31, temperature=69.0)]
    ok(ingest(c, rs, 1))
    advance(c, A, 31)
    assert state(c, A) != "VERIFIED_RECOVERY"


# ── 5. every window reads every reading ────────────────────────────────────────
def test_two_incidents_on_one_machine_both_see_the_fault(real_client, nodemo):
    c = real_client
    to_monitoring(c, A)
    release_quality(c, A)
    to_monitoring(c, B)
    release_quality(c, B)
    ok(ingest(c, [clean(1, fault_code="F27", vibration=6.8)], 1))
    assert advance(c, A, 1)["outcome"] == "reopened"
    ok(ingest(c, [clean(i) for i in range(2, 33)], 2))
    out = advance(c, B, 31)
    assert out["outcome"] == "reopened", out.get("outcome")
    assert state(c, B) != "VERIFIED_RECOVERY"


# ── 6. a sequence hole is a gap ───────────────────────────────────────────────
def test_a_sequence_hole_breaks_the_streak(real_client, nodemo):
    c = real_client
    to_monitoring(c)
    release_quality(c)
    ok(ingest(c, [clean(i) for i in range(1, 11)], 1))
    ok(ingest(c, [clean(i) for i in range(11, 32)], 500_000))
    advance(c, A, 31)
    assert state(c, A) != "VERIFIED_RECOVERY"


# ── 7. upload replay ──────────────────────────────────────────────────────────
def _upload_rows(machine="L4-CONV", *, twice=False, temp_col="temp_c", temp=lambda c: 70 - 0.3 * c, n=15):
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    rep = now - timedelta(minutes=40)
    rows = [f"machine_code,event_time,vibration_rms,{temp_col},cycle_time_s,scrap_pct,cycle_no,fault,action,operator",
            f"{machine},{(rep - timedelta(minutes=5)).isoformat()},7.4,84.0,14.8,4.8,,F27,,A.Ortiz",
            f"{machine},{rep.isoformat()},,,,,,,coupling_alignment,A.Ortiz"]
    for cyc in range(1, n + 1):
        t = (rep + timedelta(minutes=cyc)).isoformat()
        line = (f"{machine},{t},{3.0 + 0.1 * (cyc % 5):.2f},{temp(cyc):.1f},{12.2 + 0.05 * ((cyc % 3) - 1):.2f},"
                f"1.5,{cyc},,,A.Ortiz")
        rows += [line, line] if twice else [line]
    return "\n".join(rows) + "\n"


def test_an_upload_counts_a_duplicated_row_once(real_client):
    c = real_client
    r = ok(post(c, "/api/intake/create-mission", json={"filename": "dup.csv", "content": _upload_rows(twice=True)}))
    inc = r["incident_id"]
    ok(post(c, f"/api/intake/missions/{inc}/run-verification"))
    ok(post(c, f"/api/evidence/{ereq(c, inc, 'technician_completion')}/submit", TECH,
            json={"completed": True}))
    ok(post(c, f"/api/evidence/{ereq(c, inc, 'post_alignment_measurement')}/submit", TECH, json={"value_num": 3.5, "unit": "mm/s"}))
    release_quality(c, inc)
    run = ok(post(c, f"/api/intake/missions/{inc}/run-verification"))
    assert run.get("telemetry_rows") == 15, run
    assert state(c, inc) != "VERIFIED_RECOVERY"


def test_an_upload_for_an_unknown_machine_is_refused(real_client):
    r = ok(post(real_client, "/api/intake/create-mission",
                json={"filename": "press99.csv", "content": _upload_rows(machine="PRESS-99")}))
    assert r.get("created") is False, r


def test_a_fahrenheit_column_is_converted(session):
    from app.services.intake import build_telemetry_series, parse_content, propose_mapping

    content = _upload_rows(temp_col="temp_f", temp=lambda cyc: 158.0 - 0.5 * cyc, n=3)
    table = parse_content("f.csv", content)
    series = [e for e in build_telemetry_series(table, propose_mapping(table)) if e.get("cycle")]
    assert series[0]["temperature"] == pytest.approx((157.5 - 32) * 5 / 9, abs=0.01)


# ── nits ─────────────────────────────────────────────────────────────────────
def test_a_fail_after_closure_contests_the_certificate(real_client, nodemo):
    c = real_client
    to_monitoring(c)
    release_quality(c)
    ok(ingest(c, [clean(i) for i in range(1, 32)], 1))
    advance(c, A, 31)
    assert state(c, A) == "VERIFIED_RECOVERY"
    r = post(c, f"/api/evidence/{ereq(c, A, 'first_piece_quality')}/submit", QE, json={"value_text": "fail"})
    assert r.status_code == 200
    cert = get(c, f"/api/incidents/{A}/certificate")
    assert cert["status"] == "contested", cert.get("status")


def test_a_batch_near_the_sequence_limit_is_refused(real_client):
    r = ingest(real_client, [clean(1)] * 3, 2**53 - 1)
    assert r.status_code == 422, r.text
    assert ingest(real_client, [clean(1)], 1).status_code == 200


@pytest.mark.parametrize("over", [{"scrap_pct": -40.0}, {"scrap_pct": 150.0}, {"temperature": 900.0},
                                  {"vibration": -1.0}, {"cycle_time": 0.0}])
def test_an_impossible_reading_is_refused_at_ingest(real_client, over):
    assert ingest(real_client, [clean(1, **over)], 1).status_code == 422
