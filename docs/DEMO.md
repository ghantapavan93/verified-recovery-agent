# The recorded demo

**Video:** `vra-demo.mp4` (74 s, 1920x1080, H.264, 30 fps, no audio), hosted as a GitHub Release asset
under the tag `demo-v1`. Recorded on 2026-12-07. It starts inside the app on the alerts page and ends
on the verified outcome; there are no title or end cards.

The recording commit is in the private development history. Its code trees are identical to this
repository's, which you can check with `git rev-parse HEAD:<dir>`:

| Directory | Tree |
|---|---|
| `backend` | `5eee1f66b1e9` |
| `frontend` | `3d481dbfd386` |
| `scripts` | `dc9305d03999` |

The published `frontend/package-lock.json` differs from the recorded one by two entries, `@emnapi/core` and `@emnapi/runtime`, which npm 10 on the Node 22 CI requires and the npm 11 that wrote the lock had left out. No package version changed, so the published `frontend` tree hash differs from the one above only by that file.

**Story:** performing a corrective action does not prove an industrial process has recovered.

Everything on screen is the running app (production build of `frontend/`, real FastAPI backend,
SQLite, deterministic reasoning provider) driven by real clicks. Nothing is mocked or replayed. The
data is synthetic: the "Northstar" plant, alert ALERT-7731, the machine and its trajectory are seeded,
and the machine's post-repair behaviour (relapse at cycle 17 of the first window) is the deterministic
`ScenarioPhysics` model in `backend/app/adapters/synthetic.py:51`. The backend runs in demo mode, so
those generated cycles count; the UI labels every one of them synthetic and the outcome says so.
Outside demo mode nothing is generated and only telemetry posted by the integration role counts. An
uploaded export can be replayed in either mode, but its cycles count toward closure only in demo mode,
where the outcome labels them a historical replay.
No model is configured: the diagnosis and the contract draft come from deterministic templates.

What is shortened, and said so on screen: verification cycles advance when the operator clicks
"Advance" instead of every 12.2 s of real production. Captions are added by the recording script in a
band of their own below the app (the app is shortened by the band's height, so a caption never covers it). The caption's second line is the last write request the UI sent and the status the backend
returned, taken from the browser's network events.

The role switcher in the top bar sets the identity the UI sends. Each step runs as the role the backend
requires: the supervisor accepts, drafts, approves, starts monitoring and advances cycles; the technician
submits evidence and completes the contingency; the quality engineer passes the first piece and releases.
Any other role is refused. Switching role drops that role's cached views, so switching back never shows
the incident as it was before the other role acted (an earlier take briefly showed the released quality
gate as "Insufficient evidence" again after the switch to the supervisor).

The page is a 1280x720 window drawn at device scale 1.5, so the UI fills the 1920x1080 frame. The
browser runs with `prefers-reduced-motion: reduce`, which the app honours (decorative animation off,
no transitions). That keeps the recording smooth on a busy machine; set `VRA_DEMO_MOTION=full` to record
with motion.

## Scene by scene

Line numbers are on the trees above.

| # | What you see | Code | Endpoint | Tests | What the backend decides | Limitation |
|---|---|---|---|---|---|---|
| 1 | Upstream alert ALERT-7731: F27 on Line 4, vibration 3.1 to 7.4 mm/s | `frontend/app/(app)/alerts/page.tsx`; seed `backend/app/seed/northstar.py` | `GET /api/alerts` | `test_industry.py`, `test_agent_reasoning.py` | Nothing yet; the alert is data | Alert is seeded, not from a live MES |
| 2 | "Triage with agent": incident INC-7731, ranked root causes, proposed coupling alignment, cited manual sections | `RecoveryService.triage_from_alert` `backend/app/workflow/recovery_service.py:163`; agent graph `backend/app/agent/graph.py:236`; `DeterministicReasoningProvider.diagnose_alert` `backend/app/reasoning/deterministic.py:80` | `POST /api/alerts/{id}/triage` (`routes.py:657`) | `test_agent_reasoning.py`, `test_frontloop.py::test_triage_creates_proposed_intervention_with_reasoning`; `test_role_matrix.py` (only supervision triages) | Incident created in `INTERVENTION_PROPOSED`; the reasoning trace is stored; the intervention kind is forced into a safe catalog | With no model configured the diagnosis is a fixed template with a fixed 0.7 confidence; a hosted model is optional |
| 3 | Supervisor clicks "Accept & record intervention" | `RecoveryService.accept_diagnosis` `recovery_service.py:232` | `POST /api/incidents/{id}/diagnosis/accept` (`routes.py:679`) | `test_safety.py::test_unauthorized_role_cannot_approve`; probe "tech accepts diagnosis = 403" | Only supervisor or plant admin; the agent principal cannot accept its own proposal | Identity is a demo header (`X-VRA-User`), not an IdP |
| 4 | "Draft recovery contract", then the Recovery Contract tab: conditions, evidence, approvals, 30-cycle window. After the supervisor approves, the next action reads "Technician: Submit the required evidence", and the spine says the same | `RecoveryService.draft_contract` `recovery_service.py:254`; templates `backend/app/services/contract_templates.py` | `POST .../contract/draft` (`routes.py:891`), `POST .../contract/review` (`routes.py:902`), `POST /api/approvals/{id}/decide` (`routes.py:936`); next step `backend/app/services/next_step.py` | `test_recovery_core.py`, `test_workflow.py`, `test_next_step.py` | Contract RC v1 is drafted by the agent and approved by a supervisor | Template-driven for this fault class |
| 5 | Technician signs the repair off ("Work completed"), then submits the post-alignment measurement (3.6, in a field labelled with the requirement's unit, mm/s); the header badge then reads "Evidence in · awaiting monitoring start" | `RecoveryService.submit_evidence` `recovery_service.py:303`; `validate_item` `backend/app/services/evidence.py:26`; gateway tool `_h_submit_evidence` `backend/app/tools/registry.py:200`; `repair_anchor` `backend/app/services/closure_gate.py:91` | `POST /api/evidence/{id}/submit` (`routes.py:913`) | `test_workflow.py::test_missing_evidence_prevents_monitoring`, `::test_stale_evidence_is_invalid`; `test_hardening.py` (future timestamps, corrections); `test_evidence_supersession.py` (a later fail beats an earlier pass, back-dated items refused); `test_closure_inputs.py` (readings before the repair refused); `test_repair_completion.py` (the sign-off is a confirmation, and evidence waits for it); `test_measurement_units.py` (only the requirement's unit is accepted) | The sign-off is `completed: true` or `false`, never free text, and is the repair anchor: a measurement before a confirmed sign-off is refused (`work_not_completed`), and one observed before it is refused (`before_repair`). The anchor is when the server received the newest confirmed sign-off, and only cycles after it count. A value in another unit, or with none, is refused. Value checked against limits and freshness; the newest observation decides the requirement; the idempotency key is bound to tool and caller, and the UI sends a fresh one each time the dialog opens | Evidence is typed in, not read from an instrument |
| 6 | "Begin recovery monitoring", Verification Timeline, 16 cycles advanced; the cycle strip says "All cycles synthetic", and the advisory Recovery forecast reads "relapse predicted" while every threshold holds | `RecoveryService.start_monitoring` `:336`, `advance` `:368`; `cycle_engine.py`; `resolve_source` `backend/app/services/telemetry.py:235`; evaluator `backend/app/services/evaluator.py:226` | `POST .../monitoring/start` (`routes.py:955`), `POST .../advance` (`routes.py:966`) | `test_recovery_core.py::test_sixteen_cycles_look_like_recovery`; `test_hardening.py` (empty and NaN samples, concurrent advance); `test_closure_inputs.py` (gaps, demo mode, source switches); `test_status_truth.py::test_monitoring_with_no_reading_yet_is_waiting_not_blocked` | Each cycle is evaluated; a cycle counts as stable only with finite readings for every judged signal (`is_stable_observation` `evaluator.py:88`). Before the first reading a condition is pending, not blocked (`evaluator.py:171`), so the spine reads "Waiting for first reading" and shows no red stage (`assess_mission` `backend/app/services/mission_spine.py:50`) | Cycles advance on click and are generated (demo mode); the forecast panel is advisory and never changes state |
| 7 | Supervisor clicks "Close as recovered" at 16 of 30 cycles: "Closure refused by the action gateway" | Gateway policy `_policy_publish_decision` `backend/app/tools/registry.py:387`; gateway policy stage `backend/app/gateway/gateway.py:259`; denial audit `_deny` `gateway.py:133`; UI `frontend/components/mission/action-bar.tsx` | `POST /api/tools/publish_recovery_decision` (`routes.py:697`) returns 409 | `test_hardening.py::test_premature_verified_recovery_claim_is_denied_and_audited`, `::test_closure_refusal_explains_the_evaluator_position` | A "verified_recovery" decision is published only in state `VERIFIED_RECOVERY`; the denial is written to the hash-chained audit even though the request rolls back (`session_scope` `backend/app/db.py:96`) | The demo button exists to show the boundary; in production the same refusal applies to any caller |
| 8 | Cycle 17: F27 recurs, "Recovery Contract violated at cycle 17", incident reopened, contingency proposed; the status strip's progress drops and reads "progress · reset on reopen" | Evaluator `NOT_RECUR` condition; `reopen_with_contingency` `backend/app/workflow/reopening.py:32`; timeline `frontend/components/timeline/verification-timeline.tsx` | `POST .../advance` | `test_recovery_core.py::test_cycle_17_violates_and_reopens` (also asserts the first intervention and the violated contract are kept) | Contract violated, incident `INCIDENT_REOPENED` then `CONTINGENCY_AWAITING_APPROVAL`; contract v2 drafted | The relapse is scripted by the synthetic physics |
| 9 | Supervisor approves the bearing contingency; dialog lists what is and is not authorised | `RecoveryService.approve_contingency` `recovery_service.py:419`; dialog in `action-bar.tsx` | `POST .../contingency/approve` (`routes.py:979`) | `test_safety.py::test_no_machine_control_exists`, `::test_every_registered_tool_is_in_a_safe_action_class` | Approval-required action; no machine-control tool exists to approve; the approval starts the work; the technician's sign-off after it is the anchor for the second window's evidence | Spare-part reservation is a synthetic CMMS port |
| 10 | The role switcher moves to Technician. The next action names the missing evidence by its label; once the bearing replacement is signed off and the post-replacement measurement recorded, "Complete bearing replacement" appears and the technician completes the job | `submit_evidence`; `complete_contingency` `recovery_service.py:446` | `POST /api/evidence/{id}/submit`, `POST .../contingency/complete` (`routes.py:990`) | `test_recovery_core.py::test_thirty_stable_cycles_required_window2`; `test_access_and_ingest.py::test_only_the_technician_completes_the_contingency_work` | Only the technician may complete the work, and the audit names them; a second verification window opens | |
| 11 | Back to Supervisor, who advances the second window: 30 cycles, no recurrence. Before the quality engineer acts, the Release Decision stage reads "Awaiting quality release", not a terminal label | Evaluator coverage rule `_coverage_gap` `evaluator.py:196`; closure invariant `closure_invariant` `backend/app/services/closure_invariant.py:503`; technical pass `evaluator.py:274` | `POST .../advance` | `test_recovery_core.py::test_thirty_stable_cycles_required_window2`; `test_hardening.py::test_a_signal_missing_from_part_of_the_streak_blocks_closure`; `test_closure_holds.py` | Machine and production conditions pass, but technical pass also needs first-piece quality, every contract input re-checked, no active recovery-debt waiver and no untrusted sensor ([ADR 0005](adr/0005-hold-closure-under-a-waiver-or-untrusted-sensor.md)) | |
| 12 | Quality engineer passes the first piece and releases quality. The Release Decision stage reads "All gates pass · closes on the next clean cycle" and nothing says verified. Back as the supervisor, the caption announces the closing cycle, the Advance click and its request line stay on screen, and the next cycle reads "Recovery verified" | `quality_release_satisfied` `backend/app/services/quality.py:30`; `RecoveryService.finalize` `recovery_service.py:475` | `POST /api/evidence/{id}/submit`, `POST /api/approvals/{id}/decide`, `POST .../advance` | `test_safety.py::test_quality_release_requires_quality_engineer`; `test_workflow.py::test_recovery_not_closed_by_completion_alone`; `test_status_truth.py::test_verified_appears_at_the_closing_cycle_and_not_one_before`; `test_status_agreement.py` (every terminal state) | Every surface reads "verified" from the incident state: the disposition is VERIFIED only in `VERIFIED_RECOVERY`, and the cycle before it reports `gates_pass` (`assess_disposition` `backend/app/services/disposition.py:98`). State `VERIFIED_RECOVERY`; decision published through the gateway; knowledge candidate created as `PENDING_REVIEW` | Verification happens on the cycle after release, so the outcome reads "30 required · 31 counted", and "F27 absent for 31 counted cycles" |
| 13 | Outcome tab: before/after (after = mean of the counted cycles), reopened count, verified, "synthetic telemetry · demo mode" | `frontend/components/outcome/*`; `outcome_view` `backend/app/api/serializers.py:283`; `GET .../outcome` (`routes.py:146`) | `GET /api/incidents/{id}/outcome` | `test_safety.py::test_audit_completeness_and_knowledge_pending` | Read-only | |

The extended cut (`VRA_DEMO_CUT=extended`) adds one more refusal at 30 of 30 cycles, while first-piece
quality evidence is still missing ("quality evidence pending: first_piece").

## Re-recording

Prerequisites: backend (demo mode, the default) and a production frontend build running, and
Playwright's Chromium (or any Chromium via `CHROME_PATH`). The script checks that the page is
1280x720 at scale 1.5; if your browser frame differs, set `VRA_DEMO_WINDOW`.

```bash
# terminal 1: backend on a fresh database
cd backend && rm -f var/vra.db && uvicorn app.main:app --port 8000

# terminal 2: production frontend (a dev server compiles pages mid-recording)
cd frontend && npm run build && npm start            # serves :3000, proxies to :8000

# terminal 3: record (writes demo-out/vra-demo-raw.webm and demo-out/steps.log)
cd frontend && node ../scripts/record_demo.mjs
```

The recording above was made with:

```bash
CHROME_PATH=".../ms-playwright/chromium-1255/chrome-win64/chrome.exe" \
VRA_DEMO_CHROME_ARGS="--use-angle=d3d11 --enable-gpu-rasterization --ignore-gpu-blocklist --enable-gpu" \
VRA_FRONTEND_URL=http://localhost:3301 VRA_BACKEND_URL=http://127.0.0.1:8301 \
node ../scripts/record_demo.mjs
```

The GPU flags matter on Windows: headless Chromium otherwise rasterises in software, which on a busy
machine dropped the page to about 2 frames per second and stretched the run.

Convert and trim (the start trim removes the page load before the first caption):

```bash
ffmpeg -ss 0.9 -i demo-out/vra-demo-raw.webm -c:v libx264 -pix_fmt yuv420p -crf 20 -preset slow \
  -movflags +faststart -r 30 vra-demo.mp4
ffmpeg -ss 00:00:34.5 -i vra-demo.mp4 -frames:v 1 -vf scale=1280:720:flags=lanczos docs/media/demo-thumbnail.png
```
