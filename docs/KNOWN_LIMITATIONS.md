# Known Limitations

Stated plainly. This is a prototype optimised for **depth of one workflow**, not breadth.

## Scope
- **One scenario, one plant.** Northstar PO-2841 is fully wired; the system is not a general MES/CMMS
  and does not do multi-line optimization, scheduling, or planning.
- **Synthetic data & physics.** `ScenarioPhysics` is a deterministic narrative model, not a real
  drivetrain simulation. The cycle-17 relapse is intentional and reproducible, not learned.
- **With no model configured, the agent is a deterministic template.** `DeterministicReasoningProvider`
  fills the diagnosis and the contract from fixed templates and reports a fixed 0.7 diagnostic
  confidence; the same inputs always give the same draft. The hosted provider only enriches narrative
  text or proposes schema-validated advice. It was exercised
  twice against a local Ollama endpoint (see `EVALUATION.md`); there is no evaluation of model quality.
  When a model call fails, the fallback is labelled in the trace (`deterministic (hosted fallback: ...)`).
- **Model-call records are per call, not aggregated.** Each hosted call stores a record in its trace step:
  model id (returned or configured, labelled), prompt hash, duration, token usage only as the endpoint
  reports it, validation outcome, model-sourced fields and fallback reason. There is no dashboard, no cost
  roll-up and no alerting on fallback rates. The trace's `model_version` still names the provider class; the
  model id is in `outputs.model_call`. The final action disposition lives in the gateway `AuditEvent` log under
  the same correlation id, not in the call record. The shift-handoff summary call is not attached to any trace.
- **Scenario-coupled workflow.** The generic workflow service still names the seeded technicians and the
  contingency part (`recovery_service.py`). A second scenario would need these resolved from the
  contract or a CMMS port.

## Telemetry and closure
- **Demo mode is on by default** (`VRA_DEMO_MODE=1`). In demo mode, when no telemetry has been posted for
  the window, the cycle engine generates cycles from `ScenarioPhysics`. Every generated cycle is stored
  with source `SyntheticMesPort`, the UI labels it "synthetic", and the certificate says the counted
  cycles were generated, not measured.
- **Outside demo mode, generated cycles never count.** With no posted telemetry the engine records a gap,
  which counts nothing and resets the stable count. Once a window has used posted telemetry, it never
  switches back to generated cycles, even in demo mode; a switch between the two resets the count.
- **Posted telemetry is trusted once it arrives.** `POST /api/telemetry/{machine}` accepts only the
  integration principal (`edge.gateway`). That principal is a header identity like every other, and the
  samples carry no device signature. Each batch carries a `sequence_start` and at most 1,000 readings; a
  batch that repeats or overlaps a sequence already stored for the machine is refused (409), and a field
  the API does not store (for example `observed_at`) is refused (422), not dropped. A machine's first batch
  may start at most at 2^31; a later batch may skip at most 1,000,000 numbers past the last one (422
  otherwise). A skipped range is a hole: the window records one gap cycle for it, which restarts the
  stable count. Each standard reading must be physically possible (vibration 0-50 mm/s, temperature
  -20 to 250 C, cycle time 0.1-600 s, scrap 0-100 %) and a fault code, after normalisation (Unicode NFKC,
  spaces and zero-width characters removed, upper case), must be 1-32 characters of `A-Z 0-9 _ . : / -`;
  anything else is refused (422). Fault codes are stored normalised, so `f27` and `F27` are one fault.
  The `extra` map carries machine-class signals only: at most 32, named in lower-case snake case, finite,
  and never a standard or server-reserved field (`vibration`, `fault_code`, `observed_at`, ...); a
  collision is refused (422), and the stored readings always override `extra` when the cycle is built.
  The sequence stops a replay, not a forged gateway.
- **The window has no minimum wall-clock duration.** In demo mode, and whenever cycles are advanced by
  the `advance` action, 30 stable cycles can be counted in seconds. The count proves cycles, not elapsed
  production time. A production build needs a timer, or a minimum duration per contract.
- **Evidence must postdate the technician's completion sign-off.** The repair is anchored to the
  technician's completion sign-off, a structured confirmation (`completed: true` or `false`, plus optional
  notes), never free text and never the supervisor's acceptance of the diagnosis. A sign-off must postdate
  the start of the work: the proposal of the intervention, or for a contingency contract the supervisor's
  approval of the contingency (before that approval, evidence is refused with `work_not_approved`). Until
  a confirmed sign-off is recorded, every other evidence item is refused (`work_not_completed`), and a
  reading observed before the sign-off is refused (`before_repair`). A `completed: false` sign-off is
  recorded as a failed result and blocks monitoring. The sign-off is the technician's own statement
  under a header identity: nothing checks the physical work. Its observation stamp is the caller's
  choice, checked only against that start of the work (the proposal, not the supervisor's acceptance),
  so the repair anchor is the moment the server received the newest confirmed sign-off, not its stamp.
  Only cycles recorded at or after that moment count: a second confirmed sign-off restarts the count,
  and the measurement, the first piece and the quality release must then be given again after it. A reading more than 5 minutes in the future
  is refused (`invalid_timestamp`). A reading up to 5 minutes ahead is accepted but its observation time
  is clamped to the time it was received, so a device clock running fast cannot place a result after one
  that arrives later.
- **A measurement must be in its requirement's own unit.** The requirement states its unit (mm/s for
  vibration, bar for pressure) and the value must arrive in exactly that unit. A reading in another unit,
  or with none, is refused (400) with a message naming the unit to use. There is no conversion table: the
  technician or the integration converts before submitting.
- **Without a key, identical content is a retry.** The UI sends a fresh `idempotency_key` each time the
  evidence dialog opens, so a re-inspection that gives the same result is recorded again. An API caller
  that sends no key gets a key derived from the content and the last different result: the same result
  sent twice in a row is served as a replay. A caller recording a genuine re-inspection sends its own key.
- **Evidence order: newest observation, except that a later fail always counts.** The newest
  observation decides a requirement. A submission observed before the current decisive one is refused
  (`out_of_order`), unless it is a failed result: a fail received after a pass is recorded and decides,
  whatever its stamp says. A fail that could not be recorded at all (an outage, the open breaker, the
  rate limit) is still heard: it holds closure (see "A result the system could not record" below).
- **Closure is one check over the recorded ledger** ([ADR 0006](adr/0006-closure-is-one-invariant-over-the-ledger.md)).
  `closure_invariant` in `backend/app/services/closure_invariant.py` decides it, and the state machine
  calls it again before any move to verified recovery. Every contract condition must hold on every
  counted cycle; a result rejected in the window restarts the count after it, and so does a withdrawn
  approval of the work or the contract (a contract review rejected and approved again: cycles run before
  the rejection do not count). A quality release recorded
  before the latest first-piece result must be given again. `docs/EVALUATION.md` lists each input and the
  test that covers it.
- **Uploaded-run replay is a historical replay, and outside demo mode it cannot close recovery.** A
  supervisor or plant admin starts it. The upload must record the repair (an intervention or action row
  with a timestamp); with none, nothing is replayed. The imported intervention is audited
  (`INTERVENTION_IMPORTED`, with the person who ran the replay and the file name). The replay records only
  the supervisor's own approvals, then stops until the technician signs the repair off and submits the
  post-repair measurement under their own identity. The uploaded cycles are history: they are gated by the
  export's own repair timestamp, not by that sign-off, which is recorded after the fact. Only rows
  timestamped after the recorded repair are replayed; earlier or undated rows are refused and counted on
  screen. Closure still needs a quality-engineer
  release. In demo mode an uploaded window can close, and the outcome and certificate say "historical
  replay of an upload". Outside demo mode uploaded cycles never count toward closure: only telemetry
  posted by the integration role does (see "How upload timestamps are used" in `docs/EVALUATION.md`).
- **The upload's timeline is checked before anything is replayed.** The replay is refused, and nothing
  is recorded, when the rows name more than one machine (or mix named and unnamed rows), when the repair
  or any reading is dated more than 5 minutes in the future, when any reading is more than 7 days old,
  when cycle numbers decrease in time order, or when two consecutive readings are more than 5 times the
  export's median spacing apart. A refused export is refused whole; no rows are filtered out. Timestamps
  carry no time zone and are read as UTC.
- **Sensor trust is a heuristic.** It judges the counted streak. A vibration series is held as stuck when
  12 consecutive readings stay within 0.01 mm/s, or when 80% of the streak sits inside one 0.03 mm/s band
  (stuck with occasional glitches, or dithering across a few quantisation steps). Any other live series
  that repeats one value is held too. A sensor that drifts slowly, one that dithers across more than
  0.03 mm/s, a stuck temperature that alternates two codes, and a constant scrap reading all pass: scrap
  is not trust-judged. A healthy vibration signal that genuinely varies less than 0.03 mm/s over the
  streak would be held; the seeded machine's healthy noise is wider. Calibration due dates, sensor
  replacement and tag remapping are not modelled; no input carries them.
- **A result the system could not record holds closure.** The circuit breaker counts only failures of a
  tool itself (an unexpected error), per tool and incident; a refusal on the merits never opens it. Every
  submission and approval attempt is written to a ledger, recorded or not. When the newest attempt by the
  role a requirement is assigned to was not recorded (an internal error, the open breaker, the rate limit,
  an idempotency conflict, an out-of-order refusal), closure holds until that role submits again and it is
  recorded. Another role's submission, a replay of an earlier result and a refusal of the attempt's own
  content (a malformed request, a bad timestamp, a reading from before the repair) never lift the hold.
  Tools called without an incident share one breaker per tool.
- **Idempotency keys are scoped to the caller and the tool.** A key one person used for one tool cannot be
  squatted by another person or replayed into another tool. Records written before this change were keyed
  by the key alone and are not found under the new scope; a retry that spans the upgrade runs again
  instead of replaying.

- **Limits of the closure check that are kept.** A DECLINING condition (temperature) is a per-cycle
  bound and a trend: no counted reading may rise more than the tolerance (0.5 or 1 %, whichever is
  larger) above the window's first reading or any earlier counted reading, and the last must be below the
  first. There is no absolute ceiling beyond
  the physical range, so a window that starts hot and cools passes. A hole of any length is one gap
  cycle: it restarts the count, which is the only thing a gap can do. Closure waits while posted readings
  have not been read yet; the window reads them on its next advance, so a backlog delays closure, never
  causes it. The `consumed` column on telemetry samples is no longer read or written; it stays because the
  hosted database has no migrations.
- **A fail after closure contests the certificate.** A quality engineer's fail, or a rejected approval,
  recorded after the incident closed does not reopen it. The certificate turns `contested`, lists what
  contradicts it, writes an audit record and notifies the supervisor, who decides what to do.

## Security / identity (demo-grade)
- Identity is an `X-VRA-User` header → seeded user. **No real IdP, tokens, password, or session.** Do
  not expose this beyond a local demo. Outside demo mode a missing header is a 401.
- In demo mode `POST /api/demo/reset` drops and reseeds every table with no authentication. Anyone who
  can reach the backend can reset it, the integration principal included. `POST /api/demo/run` is the
  same: in demo mode anyone who can reach the backend can play the whole seeded scenario through to
  closure, acting as the seeded users. Both exist for the demo controller. Outside demo mode the demo
  routes are not mounted at all, so every `/api/demo/*` path returns 404.
- Every write route's roles are one table in `backend/tests/test_role_matrix.py`. The integration
  principal may post telemetry and nothing else; `POST /api/intake/analyze` is open to every caller
  because it stores nothing.
- Per-identity rate limiting (`VRA_RATE_LIMIT=1`, 600 requests a minute) and a 1 MiB body limit are on by
  default. They are in-memory and per process. There is no transport encryption, secrets management or
  CSRF protection in the local profile.

## Infrastructure
- **Default stack is single-node:** SQLite + in-process NumPy cosine retrieval. There is no background worker: the
  outbox relay runs inline after each successful write, publishes before it commits and claims no rows, so
  delivery is at-least-once and consumers must dedupe on the event id.
  SQLite is not for production write load. Mutating incident endpoints take a per-incident lock
  (in-process), including the waiver grant and settle routes; a telemetry batch takes its machine's lock
  and the lock of every incident on that machine. So a waiver or a batch cannot land between the closing
  advance's check and its commit. The locks cover one process only. The cycle engine claims each window
  position with a conditional UPDATE, so concurrent `advance` calls in separate processes get a 409
  instead of duplicate cycles, but a waiver or batch in another process is not serialised with the
  close. Run one backend process, or move the locks to the database (row locks or advisory locks).
- **No migrations.** Tables are created with `SQLModel.metadata.create_all`; a schema change needs a reset.
- **Some reads write, without the incident lock.** About 15 GET endpoints (`/missions`, the contract,
  evidence, outcome, disposition, release-matrix, evidence-plan, mission-spine, recovery-debt and
  diagnosis reads among them) call `evaluate()`, which sets `RecoveryCondition.status`, `current_value`
  and `evaluated_at`, and then commit, without taking the incident lock. A read racing a write can
  therefore commit a status computed from the state before that write; the next evaluation corrects it.
  Closure is not affected: the closure invariant reads the recorded ledger, never the stored status
  ([ADR 0006](adr/0006-closure-is-one-invariant-over-the-ledger.md)). Two advisory reads do use the stored
  status: `quality_release_satisfied` (the disposition view and the false-closure risk) checks that every
  quality condition is stored as PASSED, so for a moment they can lag or lead. Making these GETs compute
  in memory without committing touches every evaluating read and was left for a later change.
- **Not every write goes through the action gateway.** The gateway covers contract drafting, evidence,
  approvals, waiver grants, reopening, the closure decision, knowledge candidates and `/api/tools/*`.
  Alert triage, diagnosis acceptance, contract review, starting monitoring, recording cycles, contingency
  approval and completion, waiver settlement, knowledge review, telemetry ingest, shift handoffs, intake
  missions and the demo routes write directly: they are role-checked in the route and their state
  changes are audited, but they skip the gateway's policy, idempotency and circuit-breaker steps.
- **Incident IDs from alerts.** A triaged alert's incident is `INC-{numeric suffix of the alert id}`
  when that ID is free. When it is taken (two sources sharing a suffix, or an existing incident), the ID
  gains a digest of the full alert id, so it is unique but no longer short.
- **The hosted demo is an earlier build.** efficast-vra.vercel.app runs a June 2026 build under the
  project's former name, without the later closure fixes. Its demo reset needs no login; since 2026-12-07
  the server refuses it while the shared incident is mid-scenario and changed in the last 3 minutes (409),
  and within 60 s of the previous reset (429). That stops one visitor from wiping another's walkthrough; it
  is not access control. On a free tier (`DEPLOYMENT.md`) the backend
  sleeps when idle and the first request can take about 50 s; the UI shows a waking state, retries, and
  never shows data it has not received.
- **Type checking is not a gate.** CI (`.github/workflows/ci.yml`) runs ruff, pytest, the closure
  eval and the probes for the backend, and tsc, eslint, vitest and `next build` for the frontend. `mypy app` still
  reports errors and is not run.
- The Docker image, CI and local development all use Python 3.13, but the image build is not run in CI.
- The **Docker Compose / Postgres** path is provided and standard, but the *verified* path
  in this build is the local SQLite one; the Compose images were authored but not exhaustively
  run-tested in the build environment.
- The transactional **outbox** is fully closed-loop: events are written in-transaction and relayed by
  `drain_outbox` (pending→published, with attempt counting and a `failed` dead-letter state after
  `MAX_OUTBOX_ATTEMPTS`). The relay runs **in-process** — triggered after each successful mutating
  request and observable at `/health` and on the System page. It is not yet a separate durable worker
  against a real broker; the publish sink is a structured log line (swap it for a Kafka/MQTT producer
  in production).

## RAG
- Embeddings are a **deterministic lexical hash**: a 256-dimension hashed bag of words ranked by
  cosine (`rag/embeddings.py`). It matches shared words, not meaning; there is no semantic model and no
  pgvector. It is good enough to demonstrate applicability/approval filtering and conflict detection,
  not production retrieval quality. Real embeddings would replace that one module.
- The contract draft's **policy checklist** (trace node `self_critique`) is a deterministic check run
  once. Nothing revises a draft that fails it; the failure is shown to the human reviewer.

## Frontend
- Screens cover the required surfaces; it is **not** a full MES UI (no planner, inventory editor,
  generic dashboards).
- Live updates use polling (`refetchInterval`), not websockets/SSE.
- Most theme colours are bare CSS variables, so Tailwind silently drops their opacity modifiers
  (`border-failure/40`, `bg-agent/10` and about 100 similar classes generate no CSS). Only `canvas` has
  been converted to a form that supports them; the rest render with their fallback styling until the
  other tokens get the same treatment.
- The upgrade to Next.js 16 brought eslint-plugin-react-hooks 7, whose React Compiler rules
  (`set-state-in-effect`, `refs`, `purity`) flag 16 deliberate patterns: mount flags, `localStorage`
  hydration, SVG path measurement on the landing page. The app does not use the React Compiler, so those
  three rules are off in `frontend/eslint.config.mjs` until the code is reworked.
- `npm audit --omit=dev` is clean. A full `npm audit` reports 6 advisories (2 critical: vitest and
  tinypool; 1 high: vite; 3 moderate: esbuild, vite-node, @vitest/mocker), all in the dev-only test
  toolchain (vitest 2 and its vite/esbuild/tinypool chain); the fix is a major vitest
  upgrade, not done yet. None of it ships in the build.
- Accessibility targets WCAG 2.2 AA (focus rings, labelled controls, reduced-motion support). No
  screen-reader or 400%-zoom manual sweep has been done.

## Advisory statistics
- **The advisory numbers are scores, not calibrated probabilities.** The calibration harness ranks well
  (AUC 0.986) but the middle bins are far from the diagonal (predicted 0.31 and 0.46, observed 0.0; see
  `EVALUATION.md`). `p_relapse` is a fixed weighted formula (`app/services/forecaster.py`).
- **The sequential test's alternative rate was chosen for the demo.** `SPRT_P1 = 0.20`
  (`app/services/reliability_stats.py`) is set so the accept threshold falls after the seeded cycle-17
  relapse. It is a design point, not an estimate. The success-run and SPRT maths assume independent
  cycles; a degrading part is not independent from cycle to cycle.
- **The bathtub read is a timing heuristic.** It compares the mean relapse cycle with the window length.
  That ratio cannot estimate a Weibull shape, and in the demo its only input is one documented prior
  (`F27: (17,)`), so it is a hint, never a pattern.

## Workflow
- Escalation and `CANCELLED` paths exist in the state machine but are lightly exercised by the demo.
- Verification windows advance by an explicit "advance cycles" action (demo controllability) rather
  than a wall-clock timer/scheduler.
- A recovery-debt waiver can be granted and settled by a supervisor, a quality engineer or a plant admin
  (`_WAIVER_ROLES` in `routes.py`). A quality engineer can therefore waive a production condition such as
  scrap and settle it again; relapse, quality and safety conditions and the stable-cycle count are never
  waivable, and an active waiver holds closure.
- Recovery-debt waivers expire, but nothing schedules the breach check: `sweep_recovery_debt` is tested
  at the service level and has no endpoint or timer. An expired waiver is only flagged when a scheduler
  is added. Until it is swept it stays active, so it keeps holding closure
  ([ADR 0005](adr/0005-hold-closure-under-a-waiver-or-untrusted-sensor.md)): the gap delays escalation,
  it never lets the incident close.

## What a production build would change
- A real `MesApiPort` behind the same `MesPort` interface, with telemetry from a signed edge gateway.
  `ScenarioPhysics` and demo mode go away.
- An OIDC or SAML identity provider with short-lived tokens instead of the header identity.
- PostgreSQL with migrations, and pgvector with real embeddings for retrieval.
- A separate worker for the outbox relay and a real timer for verification windows.
- A shared store for rate limits, and audit signing (`VRA_AUDIT_HMAC_KEY`) from a secrets manager.
