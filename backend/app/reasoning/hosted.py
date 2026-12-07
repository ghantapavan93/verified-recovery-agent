"""Optional hosted reasoning provider (Anthropic-compatible Messages API).

For alert diagnosis the model may choose the fault classification, rank root causes and pick the
recommended intervention kind, but only from ``SAFE_INTERVENTION_KINDS``; anything outside that allowlist
is dropped field by field. Elsewhere it enriches narrative fields only. The contract spec, violated keys,
permissions and the closure decision always come from deterministic code. Any error (missing key,
network failure, bad response) falls back to deterministic output, so the demo never depends on a model
endpoint. The live path is covered by mocked tests only; no recorded run shows a model diagnosis.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import fields, replace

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


def _capped_str(value, cap: int, default: str) -> str:
    if isinstance(value, (str, int, float)) and str(value).strip():
        return str(value).strip()[:cap]
    return default


class HostedReasoningProvider(DeterministicReasoningProvider):
    id = "HostedReasoningProvider"
    prompt_version = "hosted-1"

    def __init__(self) -> None:
        self.base_url = (_settings.reasoning_base_url or "https://api.anthropic.com").rstrip("/")
        self.model = _settings.reasoning_model
        self.api_key = _settings.reasoning_api_key
        self.timeout_s = _settings.reasoning_timeout_s
        self.last_error: str | None = None

    def _complete(self, system: str, prompt: str, *, max_tokens: int = 300) -> str | None:
        """One Messages API call. Returns the text, or None on any failure.

        A failure is never fatal (callers fall back to deterministic output), but it is never silent
        either: the reason is logged and kept in ``last_error`` so the trace can say why the model's
        answer is missing."""
        self.last_error = None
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
            resp.raise_for_status()
            data = resp.json()
            text = "".join(
                b.get("text", "") for b in data.get("content", [])
                if isinstance(b, dict) and b.get("type") == "text"
            )
        except httpx.HTTPStatusError as exc:
            return self._fail(f"HTTP {exc.response.status_code} from model endpoint")
        except httpx.HTTPError as exc:
            return self._fail(f"{type(exc).__name__} calling model endpoint")
        except (ValueError, AttributeError) as exc:  # non-JSON body or unexpected shape
            return self._fail(f"unreadable model response ({type(exc).__name__})")
        if not text.strip():
            return self._fail("model returned no text")
        return text

    def _fail(self, reason: str) -> None:
        self.last_error = reason
        _log.warning("hosted reasoning fell back to deterministic: %s (model=%s)", reason, self.model)
        return None

    def _complete_json(self, system: str, prompt: str, *, max_tokens: int = 700) -> dict | None:
        """Ask for strict JSON; return the first JSON object in the reply, or None."""
        text = self._complete(system, prompt, max_tokens=max_tokens)
        if not text:
            return None
        parsed = extract_json_object(text)
        if parsed is None:
            self._fail("model reply contained no JSON object")
        return parsed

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
        excerpts = "\n".join(
            f"- {r.get('section', '')}: {r.get('excerpt', '')}" for r in (retrieved or [])[:4]
        ) or "none"
        hist_line = (history.get("similarity") if history else None) or "No comparable historical incident."
        system = (
            "You are a manufacturing reliability diagnostician for a packaging plant. You analyse a "
            "post-alert machine snapshot, approved manual excerpts, and historical precedent, then return "
            "STRICT JSON only (no prose). You NEVER instruct anyone to start, stop, restart, or reconfigure "
            "a machine; you only name a likely degradation, rank root causes, and recommend ONE maintenance "
            "intervention from the allowed list for a human to accept. A separate deterministic verifier "
            "decides whether recovery actually held — never you."
        )
        prompt = (
            f"Machine {getattr(snapshot, 'code', incident.machine_id)} "
            f"({getattr(snapshot, 'model', '')}), fault {getattr(snapshot, 'fault_code', None) or incident.fault_code}.\n"
            f"Live readings: vibration {getattr(snapshot, 'vibration', '?')} mm/s, "
            f"temp {getattr(snapshot, 'temperature', '?')}C, cycle {getattr(snapshot, 'cycle_time', '?')}s, "
            f"scrap {getattr(snapshot, 'scrap_pct', '?')}%.\n"
            f"Signals: {json.dumps(signals, default=str)}\n"
            f"Approved manual excerpts:\n{excerpts}\n"
            f"Historical precedent: {hist_line}\n"
            f"Allowed intervention kinds: {sorted(SAFE_INTERVENTION_KINDS)}\n\n"
            'Return JSON: {"degradation_kind": str, "classification_rationale": str, '
            '"root_causes": [{"cause": str, "likelihood": "primary|secondary|latent|watch", "basis": str}], '
            '"recommended_kind": one allowed kind, "recommended_title": str, "recommended_description": str, '
            '"recommended_hypothesis": str, "contingency": {"kind": one allowed kind, "note": str}, '
            '"summary": str, "diagnostic_confidence": number between 0 and 1}'
        )
        data = self._complete_json(system, prompt)
        return self._validate_diagnosis(data, det)

    def _validate_diagnosis(self, data: dict | None, det: Diagnosis) -> Diagnosis:
        """Coerce a model response into a safe ``Diagnosis``; fall back to ``det`` per-field. Crucially,
        the recommended/contingency kinds are forced into ``SAFE_INTERVENTION_KINDS`` — so even a
        compromised or hallucinating model can never surface a machine-control action."""
        if not isinstance(data, dict):
            reason = self.last_error or "no model output"
            return replace(det, source=f"deterministic (hosted fallback: {reason})")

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

        rec_kind = data.get("recommended_kind")
        rec_kind = rec_kind if rec_kind in SAFE_INTERVENTION_KINDS else det.recommended_kind
        cont = data.get("contingency") if isinstance(data.get("contingency"), dict) else {}
        cont_kind = cont.get("kind")
        cont_kind = cont_kind if cont_kind in SAFE_INTERVENTION_KINDS else det.contingency.get("kind", "inspection")

        try:
            confidence = float(data.get("diagnostic_confidence", det.diagnostic_confidence))
        except (TypeError, ValueError):
            confidence = det.diagnostic_confidence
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
        # Label the diagnosis hosted only if the model changed something. A reply whose every field
        # was missing or invalid is the deterministic diagnosis, and the UI must not call it live.
        if all(getattr(dx, f.name) == getattr(det, f.name) for f in fields(Diagnosis) if f.name != "source"):
            return replace(det, source="deterministic (hosted fallback: no usable field in the model reply)")
        return dx

    def explain_recovery_failure(self, *, contract: RecoveryContract, result: EvaluationResult) -> dict:
        base = super().explain_recovery_failure(contract=contract, result=result)
        text = self._complete(
            system=("You are a calm, precise manufacturing reliability assistant. One sentence, no "
                    "drama. You never instruct anyone to control a machine."),
            prompt=(f"Recovery contract violated. Violated conditions: {result.violated_keys}. "
                    "Write one calm sentence explaining that completed work did not prove recovery."),
        )
        if text:
            base["detail"] = text.strip()
        return base

    def generate_handoff_summary(self, *, session, incident: Incident) -> dict:
        base = super().generate_handoff_summary(session=session, incident=incident)
        text = self._complete(
            system="You write terse, factual shift-handoff notes for plant supervisors.",
            prompt=f"Summarise in one sentence: {base['summary']}",
        )
        if text:
            base["summary"] = text.strip()
        return base
