# Model-call evidence

## model-call-trace-qwen2.5-3b-2026-12-07.json

One real model call, recorded on 2026-12-07 (13:28 UTC).

- **Model:** `qwen2.5:3b-instruct` (3.1B parameters, Q4_K_M), served by Ollama 0.40.21 through its
  Anthropic-compatible `/v1/messages` endpoint. `VRA_REASONING=hosted`,
  `VRA_REASONING_BASE_URL=http://localhost:11434`.
- **Hardware:** a developer laptop. This is not a hosted or production deployment, and the duration
  reflects that laptop.
- **Input:** synthetic. The seeded Northstar demo scenario (synthetic machine, alert and manuals) in a
  throwaway in-memory database. No plant data was used.
- **Path:** one `RecoveryService.triage_from_alert` call through the real agent graph with
  `HostedReasoningProvider`. The file holds the persisted `classify` trace step and the `model_calls`
  list that `reasoning_view` returns for the incident.
- **What it shows:** the call record the trace now carries: the model id the endpoint returned, the
  prompt hash, request duration, token usage as Ollama reported it, the validation outcome, the
  Diagnosis fields that came from the model, and the fallback (none in this run).
- **What it does not show:** diagnosis quality. One call on a 3B model is evidence that the plumbing
  records a real call, not that the model's diagnosis is right. The deterministic evaluator still
  decides recovery.
