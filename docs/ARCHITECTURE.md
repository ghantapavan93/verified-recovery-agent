# Architecture

Three deliberately separated systems behind one adapter boundary. The Large Language Model is never
the authoritative state store; deterministic code owns all decisions.

> **How to read this doc (C4):** the diagram below is the **container** view; the "Three systems"
> sections are the **component** view. The **why** behind the structure is in
> [`adr/`](adr/README.md) (Architecture Decision Records), and the boundaries are **enforced** by
> executable fitness functions (`backend/tests/test_architecture.py`). The hexagonal seams are the
> **ports** (`app/ports/`) and the wiring is the **composition root** (`app/composition.py`) — change
> that one file to swap synthetic adapters for a real MES / OPC-UA / hosted-model deployment.

**System context (C4 L1):** a *plant operator/engineer/supervisor* uses the Verified Recovery Agent,
which sits **above** the host MES and its Unified Namespace — it reads evidence and proposes/
publishes decisions, and **never controls a machine**.

```
                          ┌─────────────────────────────────────────────┐
   Next.js (Forge UI) ───▶│  FastAPI HTTP API  (app/api)                 │
   reads real state       │  read views · gateway-mediated actions       │
                          └───────────────┬─────────────────────────────┘
                                          │
        ┌─────────────────────────────────┼──────────────────────────────────┐
        ▼                                 ▼                                    ▼
┌───────────────────┐      ┌──────────────────────────────┐      ┌────────────────────────┐
│ A. Manufacturing  │      │ B. Durable Operational        │      │ C. Bounded AI          │
│    Evidence       │◀────▶│    Workflow                   │◀────▶│    Reasoning           │
│ (SQLModel + DB)   │      │ state machine · evaluator ·   │      │ ReasoningProvider      │
│ machines, sensors,│      │ cycle engine · policy ·       │      │ (deterministic +       │
│ orders, lots,     │      │ reopening · audit · outbox ·  │      │ optional hosted) +     │
│ manuals, evidence │      │ idempotency · circuit breaker │      │ revision-aware RAG     │
└─────────┬─────────┘      └──────────────┬───────────────┘      └───────────┬────────────┘
          │                               │                                  │
          └────────────── MesPort (adapter boundary) ───────────────────┘
                          SyntheticMesPort (this prototype)
                                          │
                          Agent Action Gateway  (app/gateway)
              every operational side effect passes the full pipeline
```

## A. Manufacturing Evidence System (`app/domain`, `app/adapters`)
Owns the facts: `Plant, ProductionLine, Machine, Component, Sensor, ProductionOrder, Operator, Shift,
DowntimeEvent, ScrapEvent, QualityCheck, MaterialLot, InventoryPart, Technician, WorkOrder,
Intervention, Document/DocumentChunk, Incident (incl. historical), RecoveryObservation`. All access
to host-MES-like data crosses **`MesPort`**; `SyntheticMesPort` is the only implementation
here and contains the deterministic scenario physics (`ScenarioPhysics`) that produces the cycle-17
relapse. Swapping in a real `MesApiPort` requires no change to systems B or C.

## B. Durable Operational Workflow (`app/workflow`, `app/services`)
Owns process truth: the 16-state machine ([`STATE_MACHINE.md`](STATE_MACHINE.md)), the Recovery
Contract lifecycle, human approvals, evidence requests, verification windows, reopening, escalation,
the audit trail, idempotency, and the transactional outbox. The **recovery evaluator** and **cycle
engine** are pure deterministic services — they, not the model, decide pass / violated / verified.

## C. Bounded AI Reasoning (`app/reasoning`, `app/rag`)
Owns interpretation only: manual reading, recovery-requirement extraction, historical comparison,
missing-evidence identification, contract drafting/explanation, conflict explanation, summaries. The
`ReasoningProvider` interface has a `DeterministicReasoningProvider` and an optional
`HostedReasoningProvider` that only enriches narrative text and always falls back. With no model
configured, the diagnosis and the contract draft are a deterministic template. RAG
filters by applicability + approval status **before** similarity ([`RECOVERY_CONTRACT.md`](RECOVERY_CONTRACT.md)).

## Agent Action Gateway (`app/gateway`)
The single choke point. No model-proposed side effect reaches a tool except through:

```
schema → identity → plant scope → role → action-risk class → policy → human-approval →
idempotency → circuit-breaker → audit(proposed/classified) → execute → result validation → transition
```

Action classes: `READ_ONLY`, `REVERSIBLE_AUTOMATIC`, `APPROVAL_REQUIRED`, `PROHIBITED`. The
`PROHIBITED` set (machine start/stop/restart, PLC/set-point change, alarm/interlock bypass, LOTO
confirmation, safety certification, automatic quality release, model-controlled closure) maps to **no
registered tool**, and any proposal naming one is denied + audited. See
[`SECURITY_MODEL.md`](SECURITY_MODEL.md).

## Data flow — the hero loop
1. Incident + completed intervention exist (seed).
2. Reasoning drafts the Recovery Contract spec → `contract_builder` persists conditions/evidence/
   approvals → state `RECOVERY_CONTRACT_DRAFTED`.
3. Gateway-mediated `request_missing_evidence`; humans submit evidence (validated for freshness +
   role); supervisor approves → `start_monitoring` opens window 1.
4. `cycle_engine.advance_cycle` takes the next reading: telemetry posted by the integration principal
   since the window opened; else, in demo mode only, a cycle generated by `ScenarioPhysics` and stored
   as synthetic; else a gap that counts nothing. `evaluator.evaluate` runs each cycle.
5. **Cycle 17:** F27 recurs → verdict `violated` → gateway `reopen_incident` preserves V1, drafts V2
   (bearing), parks at `CONTINGENCY_AWAITING_APPROVAL`.
6. Supervisor approves contingency (reserves BR-6205, assigns technician) → technician evidence →
   `complete_contingency` opens window 2.
7. 30 stable cycles + quality-engineer release → verdict `verified` → `VERIFIED_RECOVERY`, publish
   decision (outbox), create `KnowledgeCandidate` (PENDING_REVIEW).

## The closure gate (`app/services/closure_gate.py`)
The stable-cycle count is necessary, not sufficient. Before `verified`, the evaluator re-checks every
input to the contract, using the newest result for each:
- each monitoring and closure evidence item exists, is `VALIDATED`, and was observed at or after the
  technician's confirmed completion sign-off (the repair anchor), which itself postdates the start of the
  work (for a contingency, its approval); closure-phase items must also be fresh;
- every approval except the quality release is `APPROVED` (a later rejection blocks);
- the quality release postdates the latest first-piece result;
- no rejected or contradicting result arrived during the window (if one did, only cycles after it count);
- outside demo mode, only non-synthetic cycles count;
- no recovery-debt waiver is still active, and no live sensor is untrusted over the completed window
  ([ADR 0005](adr/0005-hold-closure-under-a-waiver-or-untrusted-sensor.md)).
Any failure keeps the verdict at `monitoring` and names the reason. `docs/EVALUATION.md` maps each
input to its test.

Every step writes an `AuditEvent` with a monotonic per-correlation `seq` and policy/workflow/model/
prompt versions.

## Technology & runnability
FastAPI · SQLModel · Pydantic v2 · NumPy (cosine over hashed bag-of-words vectors: lexical, not
semantic). **SQLite by default — zero infra.** PostgreSQL is supported (Docker Compose provided);
pgvector and real embeddings are not implemented. Deterministic reasoning needs no API key. Next.js 16 + TypeScript + Tailwind (Forge System)
+ TanStack Query + Radix + Framer Motion for the UI; it consumes backend truth only and duplicates no
business rule.

## Reliability
Idempotency ledger (once-only writes), optimistic locking on incident transitions, transactional
outbox for reliable event publication (no Kafka), per-tool circuit
breaker, correlation IDs, health endpoints, deterministic seed/reset/replay, graceful model fallback.
