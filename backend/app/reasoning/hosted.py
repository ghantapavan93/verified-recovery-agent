"""Optional hosted reasoning provider (Anthropic-compatible Messages API).

For alert diagnosis the model may choose the fault classification, rank root causes and pick the
recommended intervention kind, but only from ``SAFE_INTERVENTION_KINDS``; anything outside that allowlist
is dropped field by field. Elsewhere it enriches narrative fields only. The contract spec, violated keys,
permissions and the closure decision always come from deterministic code. Any error (missing key,
network failure, bad response) falls back to deterministic output, so the demo never depends on a model
endpoint. The live path is covered by mocked tests, plus one recorded laptop run against a local 3B
model on synthetic input (docs/evidence/); no run against a hosted model is recorded.

Every model call leaves a call record (``take_model_call``) that the agent graph stores in the reasoning
trace: the model id the endpoint reported (or the configured one, labelled as such), a hash of the prompt
template, request duration, token usage exactly as the endpoint returned it (never estimated), the
structured-output validation outcome, which Diagnosis fields really came from the model, and why any
field fell back to deterministic output.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass, fields, replace
from datetime import UTC, datetime
from typing import Any

import httpx

from app.config import get_settings
from app.domain.models import Incident, RecoveryContract
from app.reasoning.base import SAFE_INTERVENTION_KINDS, Diagnosis
from app.reasoning.deterministic import DeterministicReasoningProvider
from app.services.evaluator import EvaluationResult

_settings = get_settings()
_log = logging.getLogger("vra.reasoning")

_LIKELIHOODS = {"primary", "secondary", "latent", "watch"}


_THINK = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)


def extract_json_object(text: str) -> dict | None:
    """Return the first complete JSON object in ``text``.

    Models wrap JSON in prose, code fences or reasoning tags. Slicing from the first "{" to the last "}"
    breaks when the prose itself contains braces or the reply holds two objects; decoding from each "{"
    in turn finds the first span that is a real object."""
    text = _THINK.sub("", text)
    decoder = json.JSONDecoder()
    start = text.find("{")
    while start != -1:
        try:
            obj, _end = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            start = text.find("{", start + 1)
            continue
        if isinstance(obj, dict):
            return obj
        start = text.find("{", start + 1)
    return None


def _usable_str(value) -> bool:
    return isinstance(value, (str, int, float)) and bool(str(value).strip())


def _capped_str(value, cap: int, default: str) -> str:
    if _usable_str(value):
        return str(value).strip()[:cap]
    return default


@dataclass(frozen=True)
class PromptSpec:
    """A prompt template with a stable identity. ``hash`` changes whenever the system text or the
    template changes, so a trace records exactly which wording produced a model reply."""

    id: str
    system: str
    template: str

    @property
    def hash(self) -> str:
        return hashlib.sha256(f"{self.system}\x00{self.template}".encode()).hexdigest()[:16]


DIAGNOSE_PROMPT = PromptSpec(
    id="diagnose_alert",
    system=(
        "You are a manufacturing reliability diagnostician for a packaging plant. You analyse a "
        "post-alert machine snapshot, approved manual excerpts, and historical precedent, then return "
        "STRICT JSON only (no prose). You NEVER instruct anyone to start, stop, restart, or reconfigure "
        "a machine; you only name a likely degradation, rank root causes, and recommend ONE maintenance "
        "intervention from the allowed list for a human to accept. A separate deterministic verifier "
        "decides whether recovery actually held — never you."
    ),
    template=(
        "Machine {machine} ({model}), fault {fault}.\n"
        "Live readings: vibration {vibration} mm/s, "
        "temp {temperature}C, cycle {cycle_time}s, "
        "scrap {scrap_pct}%.\n"
        "Signals: {signals}\n"
        "Approved manual excerpts:\n{excerpts}\n"
        "Historical precedent: {history}\n"
        "Allowed intervention kinds: {allowed}\n\n"
        'Return JSON: {{"degradation_kind": str, "classification_rationale": str, '
        '"root_causes": [{{"cause": str, "likelihood": "primary|secondary|latent|watch", "basis": str}}], '
        '"recommended_kind": one allowed kind, "recommended_title": str, "recommended_description": str, '
        '"recommended_hypothesis": str, "contingency": {{"kind": one allowed kind, "note": str}}, '
        '"summary": str, "diagnostic_confidence": number between 0 and 1}}'
    ),
)

EXPLAIN_FAILURE_PROMPT = PromptSpec(
    id="explain_recovery_failure",
    system=("You are a calm, precise manufacturing reliability assistant. One sentence, no "
            "drama. You never instruct anyone to control a machine."),
    template=("Recovery contract violated. Violated conditions: {violated}. "
              "Write one calm sentence explaining that completed work did not prove recovery."),
)

HANDOFF_PROMPT = PromptSpec(
    id="handoff_summary",
    system="You write terse, factual shift-handoff notes for plant supervisors.",
    template="Summarise in one sentence: {summary}",
)

# Where the final action disposition lives. The reasoning layer only proposes; whether a human accepted
# the proposal, and what the gateway then allowed or denied, is written to the hash-chained AuditEvent log
# under the same correlation id. The call record does not duplicate it.
_DISPOSITION_NOTE = "not decided at the reasoning layer; see the gateway AuditEvent log for this correlation_id"


class HostedReasoningProvider(DeterministicReasoningProvider):
    id = "HostedReasoningProvider"
    prompt_version = "hosted-1"

    def __init__(self) -> None:
        self.base_url = (_settings.reasoning_base_url or "https://api.anthropic.com").rstrip("/")
        self.model = _settings.reasoning_model
        self.api_key = _settings.reasoning_api_key
        self.timeout_s = _settings.reasoning_timeout_s
        self.last_error: str | None = None
        self._call: dict[str, Any] | None = None

    # ── call records (model observability) ───────────────────────────────────────
    def take_model_call(self) -> dict[str, Any] | None:
        """Return the record of the most recent model call and clear it, so a record is attached to
        exactly one trace step."""
        call, self._call = self._call, None
        return call

    def _start_call(self, spec: PromptSpec | None) -> dict[str, Any]:
        self._call = {
            "purpose": spec.id if spec else "unspecified",
            "provider": self.id,
            "api": "anthropic-messages",
            # model_id is what the endpoint said it ran when the response names a model, otherwise the
            # configured model; model_id_source says which.
            "model_id": self.model,
            "model_id_source": "configured",
            "model_configured": self.model,
            "model_returned": None,
            "prompt_id": spec.id if spec else None,
            "prompt_version": self.prompt_version,
            "prompt_hash": spec.hash if spec else None,
            "started_at": datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "duration_ms": None,
            "http_status": None,
            "stop_reason": None,
            # Token usage exactly as the endpoint returned it; None when it returned none. Never estimated.
            "usage": None,
            "validation": None,  # valid | invalid_json | schema_error | timeout | http_error | no_usable_field
            "error": None,
            "fields_from_model": [],
            "fields_same_as_deterministic": [],
            "fallback": None,  # None | {"kind": "complete", "reason"} | {"kind": "partial", "fields", "reason"}
            "correlation_id": None,  # stamped by the agent graph, which knows the incident
            "action_disposition": None,
            "action_disposition_note": _DISPOSITION_NOTE,
        }
        return self._call

    def _annotate(self, **values: Any) -> None:
        if self._call is not None:
            self._call.update(values)

    def _complete(
        self, system: str, prompt: str, *, max_tokens: int = 300, spec: PromptSpec | None = None
    ) -> str | None:
        """One Messages API call. Returns the text, or None on any failure.

        A failure is never fatal (callers fall back to deterministic output), but it is never silent
        either: the reason is logged and kept in ``last_error`` so the trace can say why the model's
        answer is missing. The call record is started here and filled in as the call proceeds."""
        self.last_error = None
        self._start_call(spec)
        started = time.perf_counter()
        resp = None
        try:
            resp = httpx.post(
                f"{self.base_url}/v1/messages",
                headers={
                    "x-api-key": self.api_key,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                json={
                    "model": self.model,
                    "max_tokens": max_tokens,
                    "system": system,
                    "messages": [{"role": "user", "content": prompt}],
                },
                timeout=self.timeout_s,
            )
            self._annotate(duration_ms=round((time.perf_counter() - started) * 1000, 1),
                           http_status=resp.status_code)
            resp.raise_for_status()
            data = resp.json()
            self._record_response_metadata(data)
            text = "".join(
                b.get("text", "") for b in data.get("content", [])
                if isinstance(b, dict) and b.get("type") == "text"
            )
        except httpx.HTTPStatusError as exc:
            return self._fail(f"HTTP {exc.response.status_code} from model endpoint", "http_error")
        except httpx.TimeoutException as exc:
            self._annotate(duration_ms=round((time.perf_counter() - started) * 1000, 1))
            return self._fail(f"{type(exc).__name__} calling model endpoint", "timeout")
        except httpx.HTTPError as exc:
            self._annotate(duration_ms=round((time.perf_counter() - started) * 1000, 1))
            return self._fail(f"{type(exc).__name__} calling model endpoint", "http_error")
        except (ValueError, AttributeError) as exc:  # non-JSON body or unexpected shape
            return self._fail(f"unreadable model response ({type(exc).__name__})", "http_error")
        if not text.strip():
            return self._fail("model returned no text", "invalid_json")
        return text

    def _record_response_metadata(self, data: Any) -> None:
        """Copy what the endpoint itself reported: the model it ran, why it stopped, and token usage.
        Anything the response does not carry stays None."""
        if not isinstance(data, dict):
            return
        returned = data.get("model")
        if isinstance(returned, str) and returned.strip():
            self._annotate(model_returned=returned, model_id=returned, model_id_source="response")
        stop = data.get("stop_reason")
        if isinstance(stop, str):
            self._annotate(stop_reason=stop)
        usage = data.get("usage")
        if isinstance(usage, dict):
            counts = {k: v for k, v in usage.items() if isinstance(v, int) and not isinstance(v, bool)}
            self._annotate(usage=counts or None)

    def _fail(self, reason: str, outcome: str = "invalid_json") -> None:
        self.last_error = reason
        self._annotate(validation=outcome, error=reason, fallback={"kind": "complete", "reason": reason})
        _log.warning("hosted reasoning fell back to deterministic: %s (model=%s)", reason, self.model)
        return None

    def _complete_json(
        self, system: str, prompt: str, *, max_tokens: int = 700, spec: PromptSpec | None = None
    ) -> dict | None:
        """Ask for strict JSON; return the first JSON object in the reply, or None."""
        text = self._complete(system, prompt, max_tokens=max_tokens, spec=spec)
        if not text:
            return None
        parsed = extract_json_object(text)
        if parsed is None:
            self._fail("model reply contained no JSON object", "invalid_json")
        return parsed

    def _complete_text(self, spec: PromptSpec, field: str, **values: Any) -> str | None:
        """A free-text call (no schema): the reply is usable whenever it is non-empty."""
        text = self._complete(spec.system, spec.template.format(**values), spec=spec)
        if text:
            self._annotate(validation="valid", fields_from_model=[field])
        return text

    # ── Real model-driven diagnosis (advisory) ───────────────────────────────────
    def diagnose_alert(
        self, *, incident: Incident, snapshot, signals: dict, retrieved: list[dict], history: dict
    ) -> Diagnosis:
        """Diagnose the alert with the hosted model, grounded in the live snapshot + approved manual
        excerpts + historical precedent. The output is validated against a strict shape and the safe
        intervention catalog; any missing/invalid field (or any model/parse failure) falls back to the
        deterministic diagnosis. The model never decides recovery and can never name a machine-control action."""
        det = super().diagnose_alert(
            incident=incident, snapshot=snapshot, signals=signals, retrieved=retrieved, history=history)
        self._call = None
        excerpts = "\n".join(
            f"- {r.get('section', '')}: {r.get('excerpt', '')}" for r in (retrieved or [])[:4]
        ) or "none"
        hist_line = (history.get("similarity") if history else None) or "No comparable historical incident."
        prompt = DIAGNOSE_PROMPT.template.format(
            machine=getattr(snapshot, "code", incident.machine_id),
            model=getattr(snapshot, "model", ""),
            fault=getattr(snapshot, "fault_code", None) or incident.fault_code,
            vibration=getattr(snapshot, "vibration", "?"),
            temperature=getattr(snapshot, "temperature", "?"),
            cycle_time=getattr(snapshot, "cycle_time", "?"),
            scrap_pct=getattr(snapshot, "scrap_pct", "?"),
            signals=json.dumps(signals, default=str),
            excerpts=excerpts,
            history=hist_line,
            allowed=sorted(SAFE_INTERVENTION_KINDS),
        )
        data = self._complete_json(DIAGNOSE_PROMPT.system, prompt, spec=DIAGNOSE_PROMPT)
        return self._validate_diagnosis(data, det)

    def _validate_diagnosis(self, data: dict | None, det: Diagnosis) -> Diagnosis:
        """Coerce a model response into a safe ``Diagnosis``; fall back to ``det`` per-field. Crucially,
        the recommended/contingency kinds are forced into ``SAFE_INTERVENTION_KINDS`` — so even a
        compromised or hallucinating model can never surface a machine-control action."""
        if not isinstance(data, dict):
            reason = self.last_error or "no model output"
            return replace(det, source=f"deterministic (hosted fallback: {reason})")

        # Fields the reply left out or got wrong; each of these is filled from the deterministic diagnosis.
        rejected: list[str] = []
        for name in ("degradation_kind", "classification_rationale", "recommended_title",
                     "recommended_description", "recommended_hypothesis", "summary"):
            if not _usable_str(data.get(name)):
                rejected.append(name)

        root_causes: list[dict] = []
        for item in (data.get("root_causes") or [])[:3]:
            if not isinstance(item, dict):
                continue
            cause = _capped_str(item.get("cause"), 200, "")
            if not cause:
                continue
            likelihood = item.get("likelihood")
            root_causes.append({
                "cause": cause,
                "likelihood": likelihood if likelihood in _LIKELIHOODS else "secondary",
                "basis": _capped_str(item.get("basis"), 200, ""),
            })
        if not root_causes:
            root_causes = det.root_causes
            rejected.append("root_causes")

        rec_kind = data.get("recommended_kind")
        if rec_kind not in SAFE_INTERVENTION_KINDS:
            rec_kind = det.recommended_kind
            rejected.append("recommended_kind")
        cont = data.get("contingency") if isinstance(data.get("contingency"), dict) else {}
        cont_kind = cont.get("kind")
        if cont_kind not in SAFE_INTERVENTION_KINDS:
            cont_kind = det.contingency.get("kind", "inspection")
            rejected.append("contingency.kind")
        if not _usable_str(cont.get("note")):
            rejected.append("contingency.note")

        try:
            confidence = float(data["diagnostic_confidence"])
        except (KeyError, TypeError, ValueError):
            confidence = det.diagnostic_confidence
            rejected.append("diagnostic_confidence")
        confidence = max(0.0, min(1.0, confidence))

        dx = Diagnosis(
            degradation_kind=_capped_str(data.get("degradation_kind"), 60, det.degradation_kind),
            classification_rationale=_capped_str(
                data.get("classification_rationale"), 280, det.classification_rationale),
            root_causes=root_causes,
            recommended_kind=rec_kind,
            recommended_title=_capped_str(data.get("recommended_title"), 90, det.recommended_title),
            recommended_description=_capped_str(
                data.get("recommended_description"), 280, det.recommended_description),
            recommended_hypothesis=_capped_str(
                data.get("recommended_hypothesis"), 220, det.recommended_hypothesis),
            contingency={"kind": cont_kind, "note": _capped_str(cont.get("note"), 200, det.contingency.get("note", ""))},
            summary=_capped_str(data.get("summary"), 280, det.summary),
            diagnostic_confidence=confidence,
            source=f"hosted:{self.model}",
        )
        # Which fields really came from the model: accepted AND different from the deterministic value.
        # A field the model echoed back unchanged is not evidence of model reasoning.
        from_model: list[str] = []
        same: list[str] = []
        for name in _diagnosis_field_names():
            if name in rejected:
                continue
            (from_model if _field_value(dx, name) != _field_value(det, name) else same).append(name)

        # Label the diagnosis hosted only if the model changed something. A reply whose every field
        # was missing or invalid is the deterministic diagnosis, and the UI must not call it live.
        if not from_model:
            reason = "no usable field in the model reply"
            self._annotate(validation="no_usable_field", fields_from_model=[],
                           fields_same_as_deterministic=same,
                           fallback={"kind": "complete", "reason": reason})
            return replace(det, source=f"deterministic (hosted fallback: {reason})")
        self._annotate(
            validation="schema_error" if rejected else "valid",
            fields_from_model=from_model,
            fields_same_as_deterministic=same,
            fallback=({"kind": "partial", "fields": rejected,
                       "reason": "missing or invalid in the model reply; deterministic value used"}
                      if rejected else None),
        )
        return dx

    def explain_recovery_failure(self, *, contract: RecoveryContract, result: EvaluationResult) -> dict:
        base = super().explain_recovery_failure(contract=contract, result=result)
        self._call = None
        text = self._complete_text(EXPLAIN_FAILURE_PROMPT, "detail", violated=result.violated_keys)
        if text:
            base["detail"] = text.strip()
        return base

    def generate_handoff_summary(self, *, session, incident: Incident) -> dict:
        base = super().generate_handoff_summary(session=session, incident=incident)
        self._call = None
        text = self._complete_text(HANDOFF_PROMPT, "summary", summary=base["summary"])
        if text:
            base["summary"] = text.strip()
        return base


def _diagnosis_field_names() -> list[str]:
    """Diagnosis fields a model can supply, with the contingency split into its two parts."""
    names: list[str] = []
    for f in fields(Diagnosis):
        if f.name == "source":
            continue
        names.extend(["contingency.kind", "contingency.note"] if f.name == "contingency" else [f.name])
    return names


def _field_value(dx: Diagnosis, name: str) -> Any:
    if name.startswith("contingency."):
        return (dx.contingency or {}).get(name.split(".", 1)[1])
    return getattr(dx, name)
