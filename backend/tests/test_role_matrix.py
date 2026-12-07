"""Who may call every write route: one table, checked for every route and every principal.

Review 4 found the integration principal (``edge.gateway``) could triage an alert, settle a waiver and write a
shift handoff, and that asking a question as it returned 500. The fix was route by route; this table keeps it
that way. A route added without an entry fails ``test_every_write_route_is_in_the_matrix``.

"Refused" means refused *for the caller's role*: 403, or 400/409 whose code says the role is wrong. Anything else
(200, a 404 for a placeholder id, a 409 because the incident is in the wrong state) means the role passed.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.domain.enums import Role
from app.domain.models import KnowledgeCandidate, Notification
from app.main import app
from tests.test_closure_inputs import (
    ADMIN,
    EDGE,
    INC,
    MACHINE,
    QE,
    SUP,
    TECH,
    _approvals,
    _evidence,
    _post,
    _to_monitoring,
)

ROLE_OF = {EDGE: Role.INTEGRATION, TECH: Role.TECHNICIAN, QE: Role.QUALITY_ENGINEER, SUP: Role.SUPERVISOR,
           ADMIN: Role.PLANT_ADMIN}
EVERYONE = frozenset(ROLE_OF)
HUMANS = frozenset({TECH, QE, SUP, ADMIN})
SUPERVISION = frozenset({SUP, ADMIN})
WAIVERS = frozenset({SUP, QE, ADMIN})

# route -> who may call it. A callable is resolved against the live fixture data (a requirement's role).
MATRIX: dict[str, object] = {
    "/api/notifications/{notification_id}/read": frozenset({TECH, ADMIN}),   # addressed to the technician
    "/api/incidents/{incident_id}/ask": HUMANS,
    "/api/shift-handoff": HUMANS,
    "/api/shift-handoffs/{handoff_id}/ack": HUMANS,
    "/api/incidents/{incident_id}/recovery-debt/grant": WAIVERS,
    "/api/incidents/{incident_id}/recovery-debt/settle": WAIVERS,
    "/api/knowledge/{candidate_id}/review": "reviewer",                  # the candidate's reviewer role, or admin
    "/api/alerts/{alert_id}/triage": SUPERVISION,
    "/api/incidents/{incident_id}/diagnosis/accept": SUPERVISION,
    "/api/tools/{tool_name}": "per-tool",                                # test_tool_route_roles below
    "/api/telemetry/{machine_id}": frozenset({EDGE}),
    "/api/incidents/{incident_id}/contract/draft": SUPERVISION,
    "/api/incidents/{incident_id}/contract/review": SUPERVISION,
    "/api/evidence/{requirement_id}/submit": frozenset({QE}),             # first_piece_quality is the QE's
    "/api/approvals/{requirement_id}/decide": frozenset({QE}),            # quality_release is the QE's
    "/api/incidents/{incident_id}/monitoring/start": SUPERVISION,
    "/api/incidents/{incident_id}/advance": SUPERVISION,
    "/api/incidents/{incident_id}/contingency/approve": SUPERVISION,
    "/api/incidents/{incident_id}/contingency/complete": frozenset({TECH}),
    # Read-only: computes a mapping and a readiness report from the request body and stores nothing.
    "/api/intake/analyze": EVERYONE,
    "/api/intake/create-mission": HUMANS,
    "/api/intake/missions/{incident_id}/run-verification": SUPERVISION,
    # Demo controls: unauthenticated in demo mode by design (the public demo resets itself), refused outside
    # it. They act on the process's own database, so they are checked outside demo mode only.
    "/api/demo/reset": "demo-only",
    "/api/demo/run": "demo-only",
}


def _write_routes() -> set[str]:
    return {path for path, ops in app.openapi()["paths"].items() if set(ops) - {"get", "head", "options"}}


def test_every_write_route_is_in_the_matrix():
    assert _write_routes() == set(MATRIX), "add the new route to MATRIX with the roles that may call it"


def _refused_for_role(r) -> bool:
    if r.status_code == 403:
        return True
    if r.status_code in (400, 409):
        body = r.json()
        return body.get("code") in ("role_mismatch", "role_denied") or body.get("stage") in ("role", "human_approval")
    return False


def _setup(c: TestClient, file_engine) -> dict:
    """An incident in monitoring, a notification for the technician and a knowledge candidate."""
    _to_monitoring(c)
    with Session(file_engine) as s:
        note = Notification(tenant_id="northstar", plant_id="PLANT-NS", incident_id=INC, to_role=Role.TECHNICIAN,
                            kind="evidence_required", title="matrix")
        s.add(note)
        s.commit()
        note_id = note.id
    r = _post(c, "/api/tools/create_knowledge_candidate", SUP, json={"incident_id": INC, "args": {"incident_id": INC}})
    assert r.status_code == 200, r.text
    with Session(file_engine) as s:
        kc = s.exec(select(KnowledgeCandidate).where(KnowledgeCandidate.incident_id == INC)).first()
    reviewer = next(u for u, role in ROLE_OF.items() if role == kc.reviewer_role)
    return {
        "notification_id": note_id, "incident_id": INC, "handoff_id": "SHO-none", "candidate_id": kc.id,
        "alert_id": "ALERT-7731", "machine_id": MACHINE, "reviewer": frozenset({reviewer, ADMIN}),
        "requirement_id@/api/evidence/{requirement_id}/submit": _evidence(c)["first_piece_quality"]["id"],
        "requirement_id@/api/approvals/{requirement_id}/decide": _approvals(c)["quality_release"]["id"],
    }


_BODIES = {
    "/api/incidents/{incident_id}/ask": {"question": "what is next?"},
    "/api/incidents/{incident_id}/recovery-debt/grant": {"waived_condition_keys": ["scrap"], "reason": "matrix",
                                                         "expires_in_minutes": 60},
    "/api/knowledge/{candidate_id}/review": {"decision": "approve", "reason": "matrix"},
    "/api/telemetry/{machine_id}": {"sequence_start": 1, "readings": [
        {"vibration": 3.1, "temperature": 60.0, "cycle_time": 12.2, "scrap_pct": 1.0}]},
    "/api/evidence/{requirement_id}/submit": {"value_text": "pass"},
    "/api/approvals/{requirement_id}/decide": {"decision": "approve"},
    "/api/incidents/{incident_id}/advance": {"n": 1},
    "/api/intake/analyze": {"filename": "a.csv", "content": "machine_code,event_time,vibration_rms\nL4-CONV,2026-01-01T00:00:00,3.1\n"},
    "/api/intake/create-mission": {"filename": "a.csv",
                                   "content": "machine_code,event_time,vibration_rms\nL4-CONV,2026-01-01T00:00:00,3.1\n"},
}

_ROUTES = sorted(p for p, who in MATRIX.items() if who not in ("per-tool", "demo-only"))


@pytest.mark.parametrize("route", _ROUTES)
def test_route_roles(real_client: TestClient, file_engine, route):
    c = real_client
    ids = _setup(c, file_engine)
    allowed = MATRIX[route]
    if allowed == "reviewer":
        allowed = ids["reviewer"]
    path = route
    for name in ("notification_id", "incident_id", "handoff_id", "candidate_id", "alert_id", "machine_id"):
        path = path.replace("{" + name + "}", ids[name])
    path = path.replace("{requirement_id}", ids.get(f"requirement_id@{route}", ""))
    # Refused callers first: a refusal changes nothing, so the allowed callers then see the same state.
    order = sorted(ROLE_OF, key=lambda u: u in allowed)
    got = {}
    for user in order:
        r = _post(c, path, user, json=_BODIES.get(route, {}))
        assert r.status_code < 500, f"{route} as {user}: {r.status_code} {r.text[:200]}"
        got[user] = not _refused_for_role(r)
    assert got == {u: u in allowed for u in ROLE_OF}, got


def test_tool_route_roles(real_client: TestClient, file_engine):
    """The generic tool route: the integration principal may call no tool; a person only the tools whose
    registry entry names their role (checked at the gateway's role stage)."""
    from app.tools import REGISTRY

    c = real_client
    _to_monitoring(c)
    rid = _evidence(c)["first_piece_quality"]["id"]
    aid = _approvals(c)["quality_release"]["id"]
    args = {
        "intervention_id": "ITV-x", "machine_id": MACHINE, "order_id": "ORD-x", "incident_id": INC,
        "query": "bearing", "contract_id": "RC-x", "requirement_id": rid, "decision_type": "conditional",
        "waived_condition_keys": ["scrap"], "reason": "matrix",
    }
    for tool, spec in REGISTRY.items():
        fields = spec.input_model.model_fields
        body = {k: v for k, v in args.items() if k in fields}
        if tool == "record_human_approval":
            body["requirement_id"] = aid
        for user, role in ROLE_OF.items():
            r = _post(c, f"/api/tools/{tool}", user, json={"incident_id": INC, "args": body})
            refused_at_role = r.status_code == 403 and r.json().get("stage") == "role"
            assert refused_at_role == (role not in spec.allowed_roles), (tool, user, r.status_code, r.text[:200])


@pytest.mark.parametrize("route", ["/api/demo/reset", "/api/demo/run"])
def test_demo_controls_are_refused_outside_demo_mode(real_client: TestClient, monkeypatch, route):
    monkeypatch.setenv("VRA_DEMO_MODE", "0")
    for user in ROLE_OF:
        assert _post(real_client, route, user).status_code == 403


def test_outside_demo_mode_an_anonymous_caller_is_refused_everywhere(real_client: TestClient, monkeypatch):
    """Without the demo's default supervisor, no write route acts for an unidentified caller, except the
    read-only analysis."""
    monkeypatch.setenv("VRA_DEMO_MODE", "0")
    for route in sorted(MATRIX):
        if route == "/api/intake/analyze":
            continue
        path = (route.replace("{incident_id}", INC).replace("{machine_id}", MACHINE).replace("{tool_name}", "submit_evidence")
                .replace("{alert_id}", "ALERT-7731"))
        path = path.replace("{notification_id}", "x").replace("{handoff_id}", "x").replace("{candidate_id}", "x")
        path = path.replace("{requirement_id}", "x")
        r = real_client.post(path, json=_BODIES.get(route, {"incident_id": INC, "args": {"requirement_id": "x"}}))
        assert r.status_code in (401, 403), f"{route}: {r.status_code} {r.text[:200]}"
