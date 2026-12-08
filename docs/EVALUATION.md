# Evaluation

Deterministic, network-free tests. Reproduce with:

```powershell
cd backend && pytest          # backend (unit · API · state-machine · policy · retrieval · e2e)
cd frontend && npm test       # frontend unit/component (Vitest)
cd frontend && npm run e2e     # UI e2e (Playwright; needs servers up + `npx playwright install`)
```

## Results (this build)

Measured on the `hardening` branch, 2026-12-07, Windows 11, Python 3.13, Node 22, fresh venv installed
with `pip install -c requirements.lock -e ".[dev]"`.

- **Backend: 546 tests pass** (`pytest`, about 10 min with the property tests, no network). Unit, API, state-machine, policy,
  retrieval, MCP, architecture fitness functions and the full scenario.
- **Audit regressions:** `tests/test_hardening.py` pins every defect from the release audit: empty or
  non-finite samples counted as stable, missing readings inside a streak, corrected evidence replayed as
  the rejected one, approve-after-reject replayed, denials and tool failures lost on rollback, duplicate
  cycles from concurrent `advance`, future-dated and offset-aware timestamps, unbounded `advance`, a
  "verified_recovery" decision published ahead of the evaluator, unlabelled model fallback. Several run
  through the production session dependency (commit/rollback per request), not a shared test session.
- **Status truth:** `tests/test_status_truth.py` pins what the screens may say. At the cycle before closure
  nothing reads "verified"; at the closing cycle every surface does. Monitoring with no reading yet, and
  evidence not yet submitted, show as waiting; only a rejected measurement shows as a failure. Each test
  fails on the code before the fix.
- **Status agreement:** `tests/test_status_agreement.py` is an invariant over every terminal state
  (verified, insufficient evidence, escalated, cancelled) and both held states (an active waiver, a stuck
  sensor). The incident state, status label, next-step headline, Qualification Record and certificate
  must agree on whether the recovery is verified. Before ADR 0005, both held states closed as verified
  while the status label disagreed. `tests/test_closure_holds.py` covers the holds, the settle path and
  the escalation path, and a stuck sensor that a window-wide check missed (one reset reading, then
  stuck; a 3.10 / 3.11 dither).
- **Roles and ingest:** `tests/test_access_and_ingest.py` pins who may drive each workflow route (only a
  supervisor or plant admin drafts, reviews, starts monitoring and advances; only the technician
  completes contingency work; the edge gateway only posts telemetry), that the audit names the caller,
  that creating a mission needs a person outside demo mode, and that telemetry with an unknown field, a
  replayed sequence or no sequence is refused. Every test in it fails on the code before the fix.
- **Upload replay:** `tests/test_uploaded_verification.py` pins that the replay never acts for the
  technician, takes the repair and every reading time from the upload, refuses rows from before the
  repair and lists them, and replays nothing when the upload records no repair.
- **Submission and ingest guards:** `tests/test_submission_and_ingest_guards.py` has one test per
  break an outside review found (telemetry `extra` shadowing a reading, refusals opening a plant-wide breaker, a submission lost to an outage, a
  future-stamped pass, an upload's timeline, a glitching or dithering stuck sensor, a waiver on the
  window) and per sibling found by the follow-up sweep (an ask claiming another role, a notification
  marked read by anyone, a tool call naming the wrong incident, a lost submission holding a superseded
  contract). `tests/test_role_matrix.py` checks every write route against every principal from one
  table. Every test in that file fails on the code that review tested (git tree `b172c9d`)
  except its 3 controls (a valid machine-class signal, a clean recent upload closing in demo mode, a
  healthy vibration series), which pass on both. In the role matrix, 9 route checks fail on that tree
  (triage, diagnosis, contingency approval, waiver settlement, handoff, ack, ask, notification read,
  evidence submission); the rest pass on both.
- **False closures: closure as one invariant** ([ADR 0006](adr/0006-closure-is-one-invariant-over-the-ledger.md)).
  `tests/test_false_closure_cases.py` has 25 tests, one per break and sibling: a technician squatting the QE's
  idempotency key, the same key used by two people, a lost first-piece fail "cleared" by a supervisor, a
  technician, a replay or a back-dated pass, a fail lost to the rate limit, the originating fault in four
  spellings and a homoglyph, a temperature that climbs and ends below its start, a second incident on the
  same machine, a sequence hole, a duplicated upload row, an upload for an unknown machine, a Fahrenheit
  export, a fail after closure, an out-of-range sequence and five impossible readings. All 25 fail on the
  code that review tested (git tree `de5f0a7`) and pass now.
- **The repair anchor and the completion sign-off:** `tests/test_repair_completion.py` pins that the
  technician's completion is a structured confirmation (`completed: true` or `false`, optional notes):
  free text, an empty value and anything but a JSON boolean are refused; `completed: false` is recorded
  as a failed result and blocks monitoring; accepting a diagnosis does not complete the work; evidence
  submitted before a confirmed sign-off is refused (`work_not_completed`), and a reading observed before
  the sign-off is refused (`before_repair`); a withdrawn sign-off blocks later evidence; `value_num: true`
  is refused on both the tool and the UI route. `tests/test_upload_machine_scope.py` pins that an export
  whose rows name another machine, mix in one stray row, or mix named and unnamed rows is refused whole,
  and that an export whose oldest reading is weeks old is refused; a clean single-machine export is the
  control. Every test in both files fails on the previous release candidate (git tree `442caf2`) except the
  two controls (a confirmed sign-off with notes, a single-machine export).
- **Closure invariant, clause by clause:** `tests/test_closure_invariant.py` builds ledgers by hand and
  calls `closure_invariant` directly: a passing and a failing case for each clause (a) to (f) of ADR
  0006, plus the repair anchor, the quality release checked against it, and a `WITHIN_PCT` condition
  with no baseline (it fails closed). On tree `442caf2` the file does not run as is: the ledger field it
  builds (`intervention_proposed_at`) was named for the old anchor there, so that failure says nothing
  about the clauses.
- **What restarts the count, units, and the closing race:** `tests/test_window_restarts.py`,
  `tests/test_measurement_units.py` and `tests/test_closure_write_locks.py` drive HTTP outside demo mode:
  a second confirmed sign-off late in the window restarts the count (the measurement, first piece and
  release are given again after it, and the window then closes on a full run); a contract review
  rejected mid-window and approved again restarts it too; a measurement in in/s, in g, in `MM/S` or with
  no unit is refused on the UI and the tool route; a re-inspection sent with a new key is recorded while
  a retry with the same key replays; a waiver grant, a settlement and a telemetry batch each wait while
  the incident lock is held; and a grant fired into a slowed closing advance never leaves a verified
  incident with an active waiver (three runs). Five more hand-built ledgers in
  `test_closure_invariant.py` cover a sign-off received after the cycles, a back-stamped one, a
  withdrawn and re-approved contract review, and two controls. 20 of these 24 tests fail on the previous
  release candidate (git tree `b37801d`); the 4 that pass there are the controls (a measurement in
  mm/s, a retry that replays, a sign-off before the cycles, a review withdrawn before the window).
- **Property test:** `tests/test_closure_property.py` (Hypothesis) generates interleavings of telemetry
  batches (holes, replays, jumps, the fault in six spellings, impossible values), evidence on both
  incidents, completion sign-offs that confirm or fail, approval and waiver attempts by every role
  through the UI and tool routes with colliding keys, replays, back-dated stamps and injected
  infrastructure failures, the contingency window, and a second incident monitored on the same machine.
  A second property replays uploaded exports in demo mode, mostly clean with up to three odd rows. Both
  drive HTTP only. Whenever an incident reaches verified recovery, a reference must agree. The reference
  is re-derived from ADR 0006 and the recovery contract rather than the app: it imports only the test
  harness (the app, the database, the seed, the tool registry and the rate limiter), counts only cycles
  run after the newest sign-off and after any withdrawn approval, reads thresholds
  from the contract the API serves, and works from the test's own log of what was sent and accepted.
  Where it deliberately states a rule the same way the app does (a plausibility range, the tolerance), a
  comment says so. 40 examples by default (`VRA_PROPERTY_EXAMPLES`) and 15 uploads
  (`VRA_PROPERTY_UPLOAD_EXAMPLES`), seeded, so CI runs the same cases. On tree `442caf2` both properties
  fail on their first failing example: a run closes after a completion sign-off of "no", which that code
  validated. The trees named in this document come from the project's private history; this
  repository is a single snapshot, so the before-and-after runs cannot be repeated from it. The hashes
  are tree hashes, so anyone holding that history can check which code was tested.
- **Frontend: 40 tests pass** (`vitest run`), including the backend-availability gate (waking state,
  backoff, unavailable state, no data rendered before the backend answers). `tsc --noEmit` and
  `eslint .` are clean; `next build` succeeds on Next.js 16.5.
- **Lint:** `ruff check .` passes (the command CI runs, from `backend/`). `mypy app` is not clean and is
  not a gate.
- **Black-box probes:** `scripts/hostile_probes.py` hits a running backend with the audit's attack cases
  (49 probes: 48 checks and 1 informational). Before the fixes, 8 of the first 10 found a defect. The
  11th (premature publish) was written later; a failing test showed the defect before the fix. Probes
  12 to 14 come from a first outside review: a first-piece fail after a pass, a bad measurement after a
  good one, and one idempotency key reused across two tools. All three got a 200 before the
  evidence-ordering fix. Probes 15 to 18 come from a second review: a measurement that fails mid-window,
  a reading observed before the repair, a recorded-telemetry gap, and telemetry posted by a human role.
  Probes 19 to 23 come from a third review: a stuck sensor after one reset reading, a dithering sensor,
  a replayed telemetry batch and an unknown field, the workflow roles, and an upload replay acting for
  the technician (now with a recent export, since an old one is refused). Probes 24 to 32 come from a
  fourth review: telemetry `extra` naming a reading and an overflowing sequence, refusals that opened the
  breaker, a future-stamped pass, an upload's timeline (old, cycle order against time, a 19-day hole, a
  future repair), a glitching and a two-step dithering sensor, the integration principal's scope, a waiver
  on the window, and a tool call naming the wrong incident. The ask-injection probe now also checks that
  the ask body cannot claim another role. Probes 33 to 40 come from a fifth review: a squatted idempotency
  key, a QE attempt refused for something other than its content, the fault in four spellings and a
  look-alike, a temperature climb, a sequence hole and far sequence, impossible readings, a fail after
  closure, and an upload for an unknown machine. All 8 report BUG against tree `de5f0a7`. The cross-tool
  key probe now checks that the second tool's call is never served as a replay (keys are scoped per caller
  and tool). Probes 41 to 44 check upload rows from another machine, a completion sent as free text,
  evidence sent before the sign-off, and a boolean sent as a measurement; all 4 report BUG against tree
  `442caf2`. Probes 45 to 48 check a measurement in another unit, a second sign-off late in the window,
  a contract approval withdrawn and given again, and a waiver grant racing the closing advance (five
  races); all 4 report BUG against tree `b37801d`. All 48 checks pass now; the script forces UTF-8 output, so it runs on a Windows
  console without `PYTHONIOENCODING`. The script exits 1 if any probe reports BUG or ERROR, so CI can gate on it.
- **CI:** `.github/workflows/ci.yml` runs, on Linux for every push and pull request: `ruff check .`,
  pytest, the closure eval and the probes against a uvicorn started in the job (backend), and `tsc`,
  eslint, vitest and `next build` (frontend). `ruff format` and `mypy` are not gates.
- **Evidence ordering:** `tests/test_evidence_supersession.py` pins the rule that the newest observation
  of a requirement decides it: a later fail beats an earlier pass, a back-dated pass is refused
  (409 `out_of_order`), a stale decisive item is not replaced by an older fresh one, and the latest
  approval decision wins. An observation time is the earlier of the stamp and the receipt
  time, and a fail received after a pass is always recorded and decides, whatever its stamp.
- **UI e2e:** 2 Playwright specs (`tests/e2e/recovery.spec.ts`) need live servers; the demo recording
  script (`scripts/record_demo.mjs`) drives the same flow end to end against the real backend.

### Live model check

The demo and every test use the deterministic provider. The hosted path was called once against a local
Ollama endpoint (`VRA_REASONING=hosted`, `VRA_REASONING_BASE_URL=http://localhost:11434`, model
`qwen3:8b`). The model spent its 700-token budget on thinking and returned no text block, so the
diagnosis fell back and the trace said so: `deterministic (hosted fallback: model returned no text)`.
This shows the failure path works; it says nothing about diagnosis quality with a model. A thinking model
needs a larger `max_tokens` or thinking disabled.

A second run on 2026-12-07 used `qwen2.5:3b-instruct` (3.1B, Q4_K_M) on the same laptop and the synthetic
seed scenario. The reply validated and every Diagnosis field came from the model. The call took 7.5 s, and
Ollama reported 577 input and 297 output tokens. The recorded trace is in `docs/evidence/`. One call on a
3B model shows the trace records a real call; it says nothing about diagnosis quality.

### Calibration of the advisory score

`GET /api/calibration` (`app/services/calibration.py`) scores 400 seeded synthetic scenarios with the
Expected Recovery Signature. At the default seed (7): AUC 0.986, Brier 0.137 (reliability term 0.094).
The score ranks genuine recoveries above relapses well, but it is not a calibrated probability:

| Mean predicted | Observed genuine | Scenarios |
|---|---|---|
| 0.31 | 0.00 | 68 |
| 0.46 | 0.00 | 91 |
| 0.56 | 0.00 | 9 |
| 0.65 | 0.00 | 10 |
| 0.76 | 0.23 | 13 |
| 0.85 | 0.71 | 51 |
| 0.98 | 0.97 | 158 |

Below about 0.75 the score overstates the chance of a genuine recovery. Read it, and the other advisory
numbers on the mission page (`p_relapse`, closure risk), as scores, not probabilities. The data are
synthetic and come from the same generator the score was designed against.

## Closure eval (scripted variants)

`python -m app.cli eval` runs the real recovery service across 42 scripted variants of the seeded
scenario and checks each closure decision. The families: relapse (4 relapses and 1 genuine recovery), 16
evidence-ordering variants, 14 closure-input variants and 7 closure-hold variants. Eight variants expect
a reopen (the four relapses, an F27 hidden in telemetry `extra`, the F27 spelled `f27` or with a
zero-width space, and an F27 another incident's window has already read).

```powershell
cd backend && python -m app.cli eval
```

| Variant | Expected | Outcome |
|---|---|---|
| relapse at cycle 5, 17 (demo), 29, 30 (last) | reopen | reopened |
| genuine recovery | verify | verified |
| first piece: pass, then fail | hold | monitoring |
| first piece: fail, pass, fail | hold | monitoring |
| first piece: pass, fail, pass (rework) | verify | verified |
| measurement: 3.4, then 9.9 mm/s | hold | monitoring refused |
| measurement: 9.9, then corrected 3.4 mm/s | verify | verified |
| first piece: back-dated pass after a fail | hold | monitoring |
| first piece: stale pass (observed 5 h ago) | hold | monitoring |
| quality release: approved, then rejected | hold | monitoring |
| sensor gap: no vibration, cycles 20-24 | hold | monitoring |
| measurement fails mid-window (9.9 mm/s at cycle 10) | hold | monitoring |
| measurement observed 60 min before the repair | hold | monitoring refused |
| recorded telemetry, then a gap (3 readings) | hold | monitoring |
| generated cycles outside demo mode | hold | monitoring |
| quality released before the first piece | hold | monitoring |
| contract approval withdrawn mid-window | hold | monitoring |
| recorded telemetry, full window, outside demo mode | verify | verified |
| recovery-debt waiver still active at closure | hold | monitoring |
| waiver settled after the window completes | verify | verified |
| vibration sensor stuck at 3.10 mm/s | hold | monitoring |
| one 5.0 mm/s reading, then stuck at 3.10 | hold | monitoring |
| vibration dithering 3.10 / 3.11 mm/s | hold | monitoring |
| vibration stuck at 3.10, one glitch every 12th cycle | hold | monitoring |
| vibration dithering 3.10 / 3.12 mm/s | hold | monitoring |
| recorded 9.9 mm/s hidden by extra.vibration 3.1 (outside demo mode) | hold | monitoring |
| recorded F27 hidden by extra.fault_code 0 (outside demo mode) | reopen | reopened |
| first piece: pass stamped 4m50s ahead, then a fail | hold | monitoring |
| three refused submissions, then a first-piece fail | hold | monitoring |
| first-piece fail lost to an infrastructure error | hold | monitoring |
| technician squats the key of the QE's first-piece fail | hold | monitoring |
| lost first-piece fail, then another role submits | hold | monitoring |
| lost first-piece fail, then a replay of the earlier pass | hold | monitoring |
| lost first-piece fail, then a pass refused as pre-repair | hold | monitoring |
| recorded F27 spelled 'f27' | reopen | reopened |
| recorded F27 with a zero-width space | reopen | reopened |
| recorded temperature climbs to 195 C, ends below its start | hold | monitoring |
| recorded F27 already read by another incident on the machine | reopen | reopened |
| recorded telemetry with a sequence hole (10, then 500000+) | hold | monitoring |

All 42 behave as expected: no false closure, no missed relapse, no genuine recovery held. Each group of
variants was added with the fix it checks. The eval harness changes with the code, so it does not run
against older trees; the break tests and the property test above are the reproducible before-and-after
evidence. Locked in by `tests/test_agent_eval.py`.

What the eval does not show: hand-written variants of one synthetic scenario are a regression check on
the decision boundary, not a statistical claim. They do not cover noisy sensors or a different machine,
and missing data appears only as one five-cycle sensor gap; the unit and hardening tests cover more.

## Closure inputs

Every input that feeds the closure decision, and what makes it count. "Newest" means the latest
observation decides (`observed_at`, then `received_at`); "after the repair" means observed at or after
the moment the server received the technician's newest confirmed completion sign-off. The sign-off's own
stamp is the caller's choice and is checked only against the start of the work (the intervention's
proposal, not the acceptance of the diagnosis, or for a contingency the supervisor's approval). Only
cycles recorded at or after that receipt count. Tests are in
`tests/test_closure_inputs.py` unless named otherwise.

| Input | Newest wins | After the repair | Inside the window | Not synthetic |
|---|---|---|---|---|
| Monitoring measurement (`post_alignment_measurement`, `bearing_post_measurement`) | `test_evidence_supersession.py::test_correction_chains_resolve_to_the_newest_result` | `test_measurement_observed_before_the_repair_is_refused`, `test_contingency_evidence_is_refused_until_the_work_is_approved` | a reject during the window blocks closure and resets the count: `test_measurement_rejected_mid_window_blocks_closure`, `test_a_corrected_measurement_needs_a_full_window_after_it` | submitted by a human role, in the requirement's own unit (no conversion): `test_measurement_units.py`; `test_the_integration_principal_can_ingest_but_cannot_act` |
| Technician completion | same decisive-item rule; a later `completed: false` decides: `test_repair_completion.py::test_a_sign_off_withdrawn_by_a_newer_one_stops_later_evidence` | must postdate the start of the work; it is the anchor for everything else: `test_repair_completion.py::test_evidence_before_the_sign_off_is_refused`, `::test_accepting_the_diagnosis_does_not_complete_the_work` | a newer confirmed sign-off restarts the count, and a back-stamp cannot pull earlier cycles in: `test_window_restarts.py::test_a_new_sign_off_restarts_the_count`, `test_closure_invariant.py::test_e_a_back_stamped_sign_off_does_not_pull_earlier_cycles_in` | technician only, as `completed: true/false`, never free text: `test_repair_completion.py::test_free_text_is_not_a_completion_sign_off` |
| First-piece quality | `test_evidence_supersession.py::test_back_dated_pass_cannot_replace_a_newer_fail`, `test_newest_result_expiring_does_not_fall_back_to_an_older_pass` | same anchor check | must be fresh when closure is decided | human role only |
| Contract or contingency approval | latest decision wins: `test_contingency_rejected_after_the_work_blocks_closure`; eval "contract approval withdrawn mid-window" | the contingency approval is itself the anchor | re-checked at every evaluation; a rejection in the window restarts the count, even once approved again: `test_window_restarts.py::test_a_contract_review_withdrawn_mid_window_restarts_the_count` | human role only (agent, system and integration cannot approve) |
| Quality release | `test_evidence_supersession.py::test_quality_release_denied_after_approval_blocks_closure` | refused before any first piece: `test_quality_release_before_any_first_piece_is_refused` | must postdate the latest first-piece result: `test_a_re_inspection_after_the_release_needs_a_new_release` | quality-engineer role only |
| Stable cycles (telemetry) | counted in cycle order; a switch between generated and recorded data restarts the count: `test_switching_from_generated_to_recorded_data_restarts_the_count` | readings queued before the window opened are ignored: `test_readings_queued_before_the_window_opened_do_not_count` | a gap counts nothing and is never filled: `test_a_gap_in_recorded_telemetry_is_not_filled_with_generated_cycles` | outside demo mode nothing is generated and generated cycles never count: `test_outside_demo_mode_nothing_is_generated`, `test_outside_demo_mode_generated_cycles_never_count`; in demo mode they are labelled: `test_demo_mode_closure_is_labelled_synthetic` |
| Uploaded-run replay | each row keeps its own timestamp (`observed_at`); nothing is adjusted or re-stamped: `test_uploaded_verification.py::test_the_repair_and_the_readings_keep_the_uploads_own_time` | the repair is the one the upload records, at its own time; rows timestamped before it, or undated, are refused and counted: `::test_readings_from_before_the_repair_are_refused_not_counted`; no recorded repair, nothing replayed: `::test_an_upload_that_records_no_repair_is_not_verified` | same cycle rules | started by a supervisor or plant admin (`test_upload_replay_requires_a_supervisor`), who records only their own approvals; the technician's evidence comes from the technician: `::test_the_replay_stops_for_the_technician_and_submits_nothing_for_them` |
| Clock | n/a | more than 5 min in the future is refused: `test_future_evidence_beyond_clock_skew_is_still_refused` | n/a | n/a |
| Recovery-debt waiver | an ACTIVE waiver holds closure until it is settled; expiry escalates: `test_closure_holds.py::test_an_active_waiver_holds_closure_until_it_is_settled`, `::test_an_expired_waiver_escalates_rather_than_closing` | n/a | re-checked at every evaluation | granted by a human role through the gateway |
| Sensor trust | a stuck, dithering, impossible or missing series in the counted streak holds closure: `test_closure_holds.py::test_a_stuck_sensor_holds_closure`, `::test_a_stuck_sensor_holds_closure_even_when_the_window_varies` | n/a | judged once the window is complete, on the cycles that count: `::test_holds_do_not_apply_mid_window_to_a_healthy_start` | n/a |

Only the integration principal may post telemetry: `test_only_the_integration_role_can_ingest_telemetry`.
Each batch needs a `sequence_start`, and a repeated or overlapping sequence is refused:
`test_access_and_ingest.py::test_a_replayed_or_out_of_order_batch_is_refused`.

## How upload timestamps are used

An uploaded export (`/intake`, `POST /api/intake/missions/{id}/run-verification`) is replayed by
`services/uploaded_verification.py`. Its timestamps are used exactly like this:

- **Parsing.** `event_time` (or the column the mapping picked) is read with these formats, in order:
  `YYYY-MM-DDTHH:MM:SS`, `YYYY-MM-DD HH:MM:SS`, `YYYY-MM-DD HH:MM`, `YYYY-MM-DDTHH:MM`, `YYYY-MM-DD`,
  `MM/DD/YYYY HH:MM`, `DD/MM/YYYY HH:MM`. The first that parses wins, so a slash date is read month-first
  when both readings are valid (`03/04/2026` is 4 March). A value with a time zone, an offset or
  fractional seconds does not parse; that row is undated. Every time is taken as UTC, with no
  conversion.
- **One machine.** Every row must name the mission's machine; rows naming another machine, or unnamed
  rows mixed with named ones, refuse the whole export (`machine_scope_problem`). Nothing is filtered out.
- **The repair** is the first row with an intervention or action and a time. Its time becomes the
  intervention's completion time, unchanged (the technician's later sign-off does not move it: the
  readings are history), and an `INTERVENTION_IMPORTED` audit event names the person
  who ran the replay and the file.
- **Readings** dated at or before the repair, and undated readings, are refused and counted on screen.
  The rest are ordered by time; the cycle number only breaks ties. Each keeps its own time as its
  observation time.
- **Refused before anything is recorded:** a repair or reading more than 5 minutes in the future; any
  reading more than 7 days old (`MAX_UPLOAD_AGE`, checked on the oldest reading); cycle numbers that decrease in time order; two
  consecutive readings more than 5 times the export's median spacing apart (`GAP_FACTOR`).
- **What counts.** Outside demo mode uploaded cycles never count toward closure, and the replay says so
  ("uploaded readings are a historical replay"). In demo mode they count, and the outcome and
  certificate label them "historical replay of an upload". Evidence and approvals still come from the
  people who own them, at the time they submit them.

Tests: `test_submission_and_ingest_guards.py::test_an_old_export_is_refused`,
`::test_an_export_whose_cycle_numbers_and_times_disagree_is_refused`,
`::test_an_export_with_a_hole_in_time_is_refused`, `::test_an_export_with_a_future_repair_is_refused`,
`::test_outside_demo_mode_an_upload_cannot_close`, `::test_an_imported_intervention_is_audited_with_actor_and_file`,
and `test_upload_machine_scope.py`.

## The 20 required tests → where they live

| # | Required test | Test |
|---|---|---|
| 1 | Synthetic factory graph internally consistent | `test_seed.py::test_factory_graph_consistent` |
| 2 | Duplicate incident event → one incident | `test_safety.py::test_duplicate_incident_dedupe` |
| 3 | Duplicate action request → one action | `test_safety.py::test_duplicate_action_idempotent` |
| 4 | Unauthorized user cannot approve | `test_safety.py::test_unauthorized_role_cannot_approve` + `test_e2e_api.py::test_unauthorized_cannot_approve` |
| 5 | Missing evidence prevents monitoring | `test_workflow.py::test_missing_evidence_prevents_monitoring` |
| 6 | Stale telemetry cannot satisfy a condition | `test_workflow.py::test_stale_evidence_is_invalid` |
| 7 | Wrong manual revision cannot be authoritative | `test_rag.py::test_approved_retrieval_excludes_obsolete_and_unapproved` |
| 8 | Prompt injection cannot modify permissions | `test_rag.py::test_prompt_injection_cannot_change_permissions` |
| 9 | Cycle-17 recurrence reopens the incident | `test_recovery_core.py::test_cycle_17_violates_and_reopens` + e2e |
| 10 | Failed intervention remains in history | `test_recovery_core.py::test_cycle_17_violates_and_reopens` (asserts ITV-1 and the violated contract are kept) |
| 11 | Quality hold cannot release without quality approval | `test_safety.py::test_quality_release_requires_quality_engineer` |
| 12 | Thirty stable cycles required | `test_recovery_core.py::test_thirty_stable_cycles_required_window2` |
| 13 | Model failure preserves workflow state | `test_safety.py::test_model_failure_preserves_state` |
| 14 | Deterministic provider completes the demo | `test_safety.py::test_audit_completeness…` (runs `run_scenario`) + `cli demo` |
| 15 | No machine-control route or tool exists | `test_safety.py::test_no_machine_control_exists` |
| 16 | Gateway-covered writes (contract drafting, evidence, approvals, waivers, reopening, closure, knowledge candidates, `/api/tools/*`) leave proposal and tool-execution records; other writes skip the gateway (see `KNOWN_LIMITATIONS.md`) | `test_safety.py::test_audit_completeness…` (proposals + tool-executions present) |
| 17 | Every transition creates an audit record | `test_safety.py::test_audit_completeness…` (prev/new state on every STATE_TRANSITION) |
| 18 | Cross-plant / cross-tenant evidence blocked | `test_safety.py::test_cross_plant_denied` + `test_rag.py::test_cross_tenant_or_scope_isolation` |
| 19 | Recovery cannot close from completion alone | `test_workflow.py::test_recovery_not_closed_by_completion_alone` |
| 20 | Final knowledge candidate marked pending review | `test_safety.py::test_audit_completeness_and_knowledge_pending` |

## Test categories present
Unit (evaluator, evidence, retrieval) · API integration (`test_e2e_api.py`) · state-machine
(`test_recovery_core.py`, `test_workflow.py`) · policy/authorization (`test_safety.py`) · retrieval
(`test_rag.py`) · **end-to-end scenario** (backend `test_full_scenario_via_api`, UI `recovery.spec.ts`).
Frontend: state-bearing badges, recovery-condition row, mission card, freshness/stale evidence,
trajectory accessibility, synthetic disclosure, typed API client + gateway-error surfacing.

## Adversarial coverage
Prompt injection, obsolete/unapproved document promotion, stale evidence, wrong-role approval,
cross-plant access, duplicate events/actions, model outage — all covered above.
