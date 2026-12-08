# Architecture Decision Records

Each ADR captures one significant architectural decision: its context, the decision, and the
consequences. They are the *why* behind the structure; the *what* is in
[`../ARCHITECTURE.md`](../ARCHITECTURE.md) and the *enforcement* is in
`backend/tests/test_architecture.py` (executable fitness functions).

| # | Decision | Status |
|---|---|---|
| [0001](0001-hexagonal-ports-and-composition-root.md) | Hexagonal architecture: explicit ports + a composition root | Accepted |
| [0002](0002-deterministic-verifier-not-the-llm.md) | A deterministic verifier decides recovery; the LLM only proposes | Accepted |
| [0003](0003-agent-action-gateway-and-no-machine-control.md) | One gateway choke point for side effects; machine control is prohibited | Accepted |
| [0004](0004-architecture-enforced-by-fitness-functions.md) | The architecture is enforced by tests, not just documented | Accepted |
| [0005](0005-hold-closure-under-a-waiver-or-untrusted-sensor.md) | Hold closure while a recovery-debt waiver is active or a sensor is untrusted | Accepted |
| [0006](0006-closure-is-one-invariant-over-the-ledger.md) | Closure is one pure invariant over the recorded ledger, checked at the moment of closure | Accepted |

## Further decisions (recorded in their own docs)
- **Durable DB-backed state machine**, Temporal-compatible interface — [`../STATE_MACHINE.md`](../STATE_MACHINE.md).
- **Transactional outbox + active relay** for at-least-once event publication (consumers dedupe) —
  [`../KNOWN_LIMITATIONS.md`](../KNOWN_LIMITATIONS.md), `app/workflow/audit.py`.
- **ISA-95 / Unified-Namespace addressing + a connector catalog** for integration — `app/integration/`.
- **Machine-agnostic Recovery Contract catalog** (declarative profiles) — `app/services/machine_profiles.py`.
- **Tamper-evident, hash-chained audit trail** — [`../SECURITY_MODEL.md`](../SECURITY_MODEL.md).
- **Bounded agent graph** (a deterministic template when no model is configured) — [`../AGENT_GRAPH.md`](../AGENT_GRAPH.md).
