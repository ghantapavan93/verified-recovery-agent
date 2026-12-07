"""Writes that closure depends on wait for the incident lock, so none lands between the closing advance's
check and its commit.

The closing advance reads the ledger, finds no active waiver, and commits VERIFIED_RECOVERY under the
incident lock. A waiver grant (or settlement) or a telemetry batch that skipped the lock could commit in
between, leaving a verified incident with an active waiver, or a verdict that never saw the batch. The
lock-wait tests hold the lock from the test and check that the request waits for it; the race test slows
the closing check down and fires a grant into the gap.
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.workflow.locks import incident_lock
from tests.test_false_closure_cases import (
    SUP,
    A,
    advance,
    clean,
    get,
    ingest,
    ok,
    post,
    release_quality,
    state,
    to_monitoring,
)

GRANT = {"waived_condition_keys": ["scrap"], "reason": "lot on hold pending lab result", "expires_in_minutes": 90}


@pytest.fixture()
def nodemo(monkeypatch):
    monkeypatch.setenv("VRA_DEMO_MODE", "0")


def _waits_for_the_lock(call) -> None:
    with ThreadPoolExecutor(1) as pool:
        with incident_lock(A):
            pending = pool.submit(call)
            time.sleep(0.4)
            assert not pending.done(), "the request ran while another request held the incident lock"
        assert pending.result(timeout=20).status_code < 500


def test_a_waiver_grant_waits_for_the_incident_lock(real_client, nodemo):
    to_monitoring(real_client)
    _waits_for_the_lock(lambda: post(real_client, f"/api/incidents/{A}/recovery-debt/grant", SUP, json=GRANT))


def test_a_waiver_settlement_waits_for_the_incident_lock(real_client, nodemo):
    to_monitoring(real_client)
    ok(post(real_client, f"/api/incidents/{A}/recovery-debt/grant", SUP, json=GRANT))
    _waits_for_the_lock(lambda: post(real_client, f"/api/incidents/{A}/recovery-debt/settle", SUP))


def test_a_telemetry_batch_waits_for_the_incident_lock(real_client, nodemo):
    to_monitoring(real_client)
    _waits_for_the_lock(lambda: ingest(real_client, [clean(1)], 1))


def _grant_route(c, route):  # noqa: ANN001
    if route == "dedicated":
        return post(c, f"/api/incidents/{A}/recovery-debt/grant", SUP, json=GRANT)
    # The generic gateway route the console uses for agent tools.
    return post(c, "/api/tools/grant_recovery_debt", SUP, json={"args": {"incident_id": A, **GRANT}})


@pytest.mark.parametrize("route", ["dedicated", "gateway"])
@pytest.mark.parametrize("run", range(3))
def test_a_grant_racing_the_closing_advance_never_leaves_a_verified_incident_with_a_waiver(
        real_client, nodemo, monkeypatch, run, route):
    import app.services.evaluator as evaluator

    c = real_client
    to_monitoring(c)
    release_quality(c)
    ok(ingest(c, [clean(i) for i in range(1, 32)], 1))
    assert advance(c, A, 29)["outcome"] == "monitoring"

    closing = threading.Event()
    real = evaluator.closure_invariant

    def slow_when_closing(ledger):  # noqa: ANN001
        verdict = real(ledger)
        if verdict.ok:
            closing.set()
            time.sleep(0.4)  # the gap between the closing check and its commit
        return verdict

    monkeypatch.setattr(evaluator, "closure_invariant", slow_when_closing)
    with ThreadPoolExecutor(1) as pool:
        closer = pool.submit(advance, c, A, 2)
        assert closing.wait(20), "the advance never reached a closing verdict"
        grant = _grant_route(c, route)
        closer.result(timeout=30)
    debt = get(c, f"/api/incidents/{A}/recovery-debt")
    verified = state(c, A) == "VERIFIED_RECOVERY"
    assert not (verified and debt.get("active")), (grant.status_code, grant.text[:200], debt)
    if verified:
        assert grant.status_code != 200 or not grant.json().get("ok", True), grant.text[:300]
