"""Model observability: every hosted model call leaves a record in the reasoning trace.

All tests here use a MOCKED provider endpoint: ``httpx.post`` is replaced by a fake that returns a canned
Messages API response (or raises). No network call is made and no real model runs. Token counts asserted
below are the mock's own declared numbers (``MOCKED_USAGE``), never estimates.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest

from app.agent.trace import list_traces
from app.reasoning import hosted
from app.reasoning.deterministic import DeterministicReasoningProvider
from app.workflow.recovery_service import RecoveryService

MOCKED_MODEL_RETURNED = "mocked-model-2026-12-07"
MOCKED_USAGE = {"input_tokens": 111, "output_tokens": 22}

VALID_REPLY = {
    "degradation_kind": "lubrication_starvation",
    "classification_rationale": "Temperature rise with stable vibration suggests inadequate lubrication.",
    "root_causes": [{"cause": "Grease path blocked", "likelihood": "primary", "basis": "temp trend"}],
    "recommended_kind": "lubrication",
    "recommended_title": "Re-lubricate drive bearing",
    "recommended_description": "Purge and re-grease the drive-end bearing.",
    "recommended_hypothesis": "Lubrication starvation raised bearing temperature.",
    "contingency": {"kind": "seal_replacement", "note": "Replace the seal if temperature persists."},
    "summary": "Likely lubrication starvation; re-grease and verify.",
    "diagnostic_confidence": 0.66,
}


def _snap():
    return SimpleNamespace(code="CDX-220-07", model="CDX-220", vibration=7.2, temperature=78.0,
                           cycle_time=2.6, scrap_pct=4.1, fault_code="F27")


def _incident():
    return SimpleNamespace(machine_id="MCH-CONV-04", fault_code="F27")


_HIST = {"match": True, "historical_incident_id": "INC-1990",
         "similarity": "Same fault on a sibling drive.", "citations": []}


def _mocked_response(text: str, *, usage: dict | None = MOCKED_USAGE, model: str | None = MOCKED_MODEL_RETURNED,
                     status: int = 200) -> httpx.Response:
    body: dict = {"type": "message", "role": "assistant", "stop_reason": "end_turn",
                  "content": [{"type": "text", "text": text}]}
    if model is not None:
        body["model"] = model
    if usage is not None:
        body["usage"] = usage
    return httpx.Response(status, json=body, request=httpx.Request("POST", "http://mocked/v1/messages"))


@pytest.fixture()
def mocked_provider(monkeypatch):
    """A HostedReasoningProvider whose endpoint is mocked. Call ``set(response_or_exception)`` first."""
    state: dict = {}

    def fake_post(url, **kwargs):
        state["request"] = kwargs.get("json")
        reply = state["reply"]
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(hosted.httpx, "post", fake_post)
    provider = hosted.HostedReasoningProvider()
    provider.model = "configured-model"
    provider.set = lambda reply: state.__setitem__("reply", reply)  # type: ignore[attr-defined]
    provider.sent = state  # type: ignore[attr-defined]
    return provider


def _diagnose(provider):
    dx = provider.diagnose_alert(incident=_incident(), snapshot=_snap(), signals={"motor_replaced_days_ago": 9},
                                 retrieved=[], history=_HIST)
    return dx, provider.take_model_call()


def test_mocked_provider_valid_response_records_full_call(mocked_provider):
    mocked_provider.set(_mocked_response(json.dumps(VALID_REPLY)))
    dx, call = _diagnose(mocked_provider)

    assert dx.source == "hosted:configured-model"
    assert call["validation"] == "valid"
    assert call["fallback"] is None
    assert call["model_configured"] == "configured-model"
    assert call["model_returned"] == MOCKED_MODEL_RETURNED
    assert call["model_id"] == MOCKED_MODEL_RETURNED and call["model_id_source"] == "response"
    assert call["usage"] == MOCKED_USAGE
    assert call["http_status"] == 200 and call["stop_reason"] == "end_turn"
    assert isinstance(call["duration_ms"], float) and call["duration_ms"] >= 0
    assert call["prompt_id"] == "diagnose_alert"
    assert call["prompt_hash"] == hosted.DIAGNOSE_PROMPT.hash and len(call["prompt_hash"]) == 16
    assert call["prompt_version"] == mocked_provider.prompt_version
    assert set(call["fields_from_model"]) == {
        "degradation_kind", "classification_rationale", "root_causes", "recommended_kind",
        "recommended_title", "recommended_description", "recommended_hypothesis",
        "contingency.kind", "contingency.note", "summary", "diagnostic_confidence"}
    assert call["action_disposition"] is None and "AuditEvent" in call["action_disposition_note"]
    # The record is handed out once, so it attaches to exactly one trace step.
    assert mocked_provider.take_model_call() is None


def test_mocked_provider_without_usage_or_model_records_null_not_estimate(mocked_provider):
    mocked_provider.set(_mocked_response(json.dumps(VALID_REPLY), usage=None, model=None))
    _dx, call = _diagnose(mocked_provider)
    assert call["usage"] is None
    assert call["model_returned"] is None
    assert call["model_id"] == "configured-model" and call["model_id_source"] == "configured"


def test_mocked_provider_malformed_json_falls_back_completely(mocked_provider):
    mocked_provider.set(_mocked_response("sorry, I cannot produce JSON"))
    dx, call = _diagnose(mocked_provider)

    assert dx.source == "deterministic (hosted fallback: model reply contained no JSON object)"
    assert call["validation"] == "invalid_json"
    assert call["fields_from_model"] == []
    assert call["fallback"] == {"kind": "complete", "reason": "model reply contained no JSON object"}
    assert call["usage"] == MOCKED_USAGE  # the endpoint answered, so its usage is still recorded


def test_mocked_provider_timeout_records_timeout(mocked_provider):
    mocked_provider.set(httpx.ReadTimeout("mocked timeout"))
    dx, call = _diagnose(mocked_provider)

    assert dx.source.startswith("deterministic (hosted fallback: ReadTimeout")
    assert call["validation"] == "timeout"
    assert call["fallback"]["kind"] == "complete"
    assert call["http_status"] is None and call["usage"] is None and call["model_returned"] is None
    assert isinstance(call["duration_ms"], float)


def test_mocked_provider_http_error_records_status(mocked_provider):
    mocked_provider.set(_mocked_response("", status=529))
    dx, call = _diagnose(mocked_provider)

    assert call["validation"] == "http_error"
    assert call["http_status"] == 529
    assert call["error"] == "HTTP 529 from model endpoint"
    assert dx.source == "deterministic (hosted fallback: HTTP 529 from model endpoint)"


def test_mocked_provider_partial_fallback_names_the_fields(mocked_provider):
    reply = dict(VALID_REPLY)
    reply["recommended_kind"] = "restart_machine"  # outside the safe catalog: rejected
    del reply["summary"]                             # missing
    reply["contingency"] = {"kind": "seal_replacement"}  # note missing
    mocked_provider.set(_mocked_response(json.dumps(reply)))
    dx, call = _diagnose(mocked_provider)

    assert dx.source == "hosted:configured-model"
    assert call["validation"] == "schema_error"
    assert call["fallback"]["kind"] == "partial"
    assert set(call["fallback"]["fields"]) == {"recommended_kind", "summary", "contingency.note"}
    assert "degradation_kind" in call["fields_from_model"]
    assert not set(call["fallback"]["fields"]) & set(call["fields_from_model"])
    det = DeterministicReasoningProvider().diagnose_alert(
        incident=_incident(), snapshot=_snap(), signals={"motor_replaced_days_ago": 9}, retrieved=[], history=_HIST)
    assert dx.recommended_kind == det.recommended_kind and dx.summary == det.summary


def test_mocked_provider_complete_fallback_when_no_field_usable(mocked_provider):
    mocked_provider.set(_mocked_response(json.dumps({"recommended_kind": "restart_machine", "root_causes": "x"})))
    dx, call = _diagnose(mocked_provider)

    assert dx.source == "deterministic (hosted fallback: no usable field in the model reply)"
    assert call["validation"] == "no_usable_field"
    assert call["fields_from_model"] == []
    assert call["fallback"] == {"kind": "complete", "reason": "no usable field in the model reply"}


def test_mocked_provider_echo_of_deterministic_values_is_not_credited_to_the_model(mocked_provider):
    det = DeterministicReasoningProvider().diagnose_alert(
        incident=_incident(), snapshot=_snap(), signals={"motor_replaced_days_ago": 9}, retrieved=[], history=_HIST)
    reply = dict(VALID_REPLY, degradation_kind=det.degradation_kind)
    mocked_provider.set(_mocked_response(json.dumps(reply)))
    _dx, call = _diagnose(mocked_provider)
    assert "degradation_kind" not in call["fields_from_model"]
    assert "degradation_kind" in call["fields_same_as_deterministic"]


def test_mocked_provider_triage_persists_model_call_in_trace_and_api(session, monkeypatch):
    """End to end through the agent graph: the call record lands in the classify trace step, carries the
    incident's correlation id, and is returned by the reasoning and diagnosis views."""
    from app.api.serializers import diagnosis_view, reasoning_view

    monkeypatch.setattr(hosted.httpx, "post",
                        lambda url, **kw: _mocked_response(json.dumps(VALID_REPLY)))
    svc = RecoveryService(session, reasoning=hosted.HostedReasoningProvider())
    inc = svc.triage_from_alert(svc.port.get_open_alerts()[0])

    classify = [t for t in list_traces(session, inc.id) if t.node == "classify"][-1]
    call = classify.outputs["model_call"]
    assert call["correlation_id"] == inc.correlation_id == classify.correlation_id
    assert call["validation"] == "valid" and call["usage"] == MOCKED_USAGE
    assert call["model_id"] == MOCKED_MODEL_RETURNED

    view = reasoning_view(session, inc)
    assert [c["node"] for c in view["model_calls"]] == ["classify"]
    assert view["model_calls"][0]["prompt_hash"] == hosted.DIAGNOSE_PROMPT.hash
    assert diagnosis_view(session, inc)["model_call"]["fields_from_model"] == call["fields_from_model"]


def test_deterministic_triage_records_no_model_call(session):
    from app.api.serializers import reasoning_view

    svc = RecoveryService(session, reasoning=DeterministicReasoningProvider())
    inc = svc.triage_from_alert(svc.port.get_open_alerts()[0])
    assert all("model_call" not in (t.outputs or {}) for t in list_traces(session, inc.id))
    assert reasoning_view(session, inc)["model_calls"] == []


def test_mocked_provider_free_text_call_is_recorded(mocked_provider):
    mocked_provider.set(_mocked_response("Completed work did not prove recovery."))
    contract = SimpleNamespace(id="CON-1", contract_no="RC-1", version=1)
    result = SimpleNamespace(violated_keys=["vibration"], verdict="violated")
    base = mocked_provider.explain_recovery_failure(contract=contract, result=result)
    call = mocked_provider.take_model_call()
    assert base["detail"] == "Completed work did not prove recovery."
    assert call["prompt_id"] == "explain_recovery_failure"
    assert call["validation"] == "valid" and call["fields_from_model"] == ["detail"]
    assert call["usage"] == MOCKED_USAGE
