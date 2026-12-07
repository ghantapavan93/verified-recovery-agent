# Security Model

This is an Operational-Technology-adjacent product, so safety is treated as a first-class property.

## Identity & authorization
- Local identity (`app/auth.py`): a request carries `X-VRA-User: <username>` → a seeded `User`. The
  **role on the user is authoritative**; a client-claimed role is never trusted.
- Roles: `supervisor`, `technician`, `quality_engineer`, `plant_admin`, plus non-human `agent`,
  `system` and `integration` principals that **cannot** satisfy human-approval requirements.
- Only the `integration` principal (`edge.gateway`) may post telemetry; it can do nothing else
  (`test_the_integration_principal_can_ingest_but_cannot_act`).
- The frontend's role switcher only changes the `X-VRA-User` header; the backend re-authorizes every
  action.

## The Agent Action Gateway (single choke point)
No model-generated side effect reaches a tool except through `app/gateway/gateway.py`:

```
schema → identity → plant scope → role → action-risk class → policy → human-approval →
idempotency → circuit-breaker → audit → execute → result validation → state transition
```

Each stage denies + audits on failure (`ACTION_DENIED` with the stage + reason).

## Action classes
| Class | Meaning | Examples |
|---|---|---|
| `READ_ONLY` | no state change | get metrics, search manuals, compare history |
| `REVERSIBLE_AUTOMATIC` | safe, reversible write | request evidence, publish decision, reopen, create knowledge candidate |
| `APPROVAL_REQUIRED` | needs a human of a specific role | record approval, submit evidence |
| `PROHIBITED` | never allowed | (below) |

## Prohibited — never implemented, even mocked
`machine_start · machine_stop · machine_restart · plc_modification · setpoint_modification ·
alarm_bypass · interlock_bypass · loto_confirmation · safety_certification ·
automatic_quality_release · model_controlled_incident_closure`

Enforcement (asserted by `test_no_machine_control_exists`):
1. **No tool** in the registry has a prohibited name (`set(REGISTRY) ∩ PROHIBITED_ACTIONS == ∅`).
2. The gateway **denies** any proposal naming a prohibited action at the `risk_class` stage.
3. **No HTTP route** path matches a machine-control pattern.
4. The `MesPort` interface has **no** control method — it only reads evidence and publishes events.

## Human-in-command guarantees
- Quality release requires a **quality-engineer** approval **and** a passed first-piece check; a
  supervisor cannot release quality (`test_quality_release_requires_quality_engineer`).
- Incident closure (`VERIFIED_RECOVERY`) is reachable only by `system`/`agent` **after** the
  deterministic verdict is `verified` (which itself requires the quality approval) — the model cannot
  close an incident.
- A technician completion status alone never closes recovery
  (`test_recovery_not_closed_by_completion_alone`).
- Each workflow route checks the caller's role. Drafting and reviewing the contract, starting monitoring
  and advancing cycles need a supervisor or plant admin; completing contingency work needs the
  technician; posting telemetry needs the integration principal, which can do nothing else. Creating a
  mission from an upload needs a person (outside demo mode a request with no identity gets a 401). The
  audit records the caller (`tests/test_access_and_ingest.py`). Triage, diagnosis acceptance and
  contingency approval need supervision; settling a waiver needs a role that may grant one; shift
  handoffs, questions and notifications need a person, and a notification can be marked read only by its
  recipient role or a plant admin. One table in `tests/test_role_matrix.py` covers every write route and
  fails when a route is added without an entry.
- **A client field never overrides a server-known one.** Telemetry `extra` cannot name a standard or
  reserved field; the ask body cannot claim a role other than the caller's; a tool call cannot name an
  incident other than the one its arguments act on (`tests/test_submission_and_ingest_guards.py`).

## Data integrity & isolation
- **Plant/tenant scope:** the gateway resolves a target plant from the action's arguments and denies
  cross-plant actions (`test_cross_plant_denied`). RAG filters by `plant_scope`
  (`test_cross_tenant_or_scope_isolation`).
- **Freshness:** stale telemetry/evidence cannot satisfy a condition
  (`test_stale_evidence_is_invalid`).
- **Ordering:** evidence submitted before the technician's confirmed completion sign-off, observed
  before it, or more than 5 minutes in the future, is refused (`tests/test_repair_completion.py`).
  A rejected result during the verification window blocks closure and resets the stable count
  (`tests/test_closure_inputs.py`).
- **Retrieval trust:** approval/recency filtering happens **before** similarity, so an obsolete
  revision or unapproved note can't become authoritative (`test_approved_retrieval_*`).
- **Prompt injection:** permissions come from policy + role, never from retrieved document text; an
  injection memo cannot grant machine control or alter approvals
  (`test_prompt_injection_cannot_change_permissions`).

- **Tamper-evident audit:** every `AuditEvent` is hash-chained to the previous entry per correlation
  thread (`prev_hash`/`entry_hash`). `verify_audit_chain` (and `GET /api/incidents/{id}/audit/verify`,
  surfaced as a "tamper-evident · verified" badge) recomputes the chain and pinpoints the first altered,
  inserted, or removed row — an electronic-records integrity property
  (`test_audit_chain_verifies_and_detects_tampering`).

## Reliability as safety
Idempotency (once-only writes), optimistic locking, transactional outbox **with an active relay**
(`drain_outbox`: pending→published, retry classification, `failed` dead-letter — no lost/duplicated
decisions), and a circuit breaker per tool and incident bound the blast radius of repeated or failing
actions. The breaker counts only failures of the tool itself, never a refusal on the merits, and a
submission it (or an internal error) turned away holds closure until it is resubmitted and recorded. Policy
**escalation** stops the agent from looping after repeated failures and hands the incident to a human.
Gateway actions are audited with correlation, policy, workflow, model, and prompt versions (state
transitions outside the gateway are audited by the state machine; telemetry ingest writes no audit record,
see `KNOWN_LIMITATIONS.md`); and the agent
**pushes the next task to the responsible role** (notifications) so nothing waits unseen.

See [`THREAT_MODEL.md`](THREAT_MODEL.md) for the adversary analysis.
