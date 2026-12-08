# Verified Recovery Agent

[![CI](https://github.com/ghantapavan93/verified-recovery-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/ghantapavan93/verified-recovery-agent/actions/workflows/ci.yml)

A maintenance work order marked complete does not prove a production line has recovered; this agent
decides, from evidence, whether it has.

[![Demo: one incident from upstream alert to verified recovery, about one minute](docs/media/demo-thumbnail.png)](https://pavankalyan-eta.vercel.app/demos/vra-demo.mp4)

[Watch the demo in the browser (74 s)](https://pavankalyan-eta.vercel.app/demos/vra-demo.mp4), or [download the MP4](https://github.com/ghantapavan93/verified-recovery-agent/releases/download/demo-v1/vra-demo.mp4) from the release.
It is recorded from the running app with synthetic data. What each scene shows, and the code behind it,
is in [`docs/DEMO.md`](docs/DEMO.md).

A hosted demo runs at [efficast-vra.vercel.app](https://efficast-vra.vercel.app). It is an earlier build
(June 2026, under the project's former name) without the later closure fixes, and its free-tier server
takes about a minute to wake. The video shows the current app, and the quickstart runs it locally in
about 3 minutes.

Independent project. Not affiliated with any MES vendor. All plant data is
synthetic, and nothing in the system can start, stop or reconfigure a machine.

## How it works

After an intervention, the agent writes a **Recovery Contract**: the machine, production and quality
conditions, the human evidence and approvals, and a verification window (30 stable cycles in the demo).
It then watches the post-repair cycles. In demo mode those cycles come from a plant model and are
labelled synthetic everywhere they appear. A deterministic evaluator, not the language model, decides
whether the contract holds. The incident closes only when it does; if the fault recurs, the incident
reopens and a contingency starts.

- **Bounded agent.** The agent triages alerts, ranks causes, drafts contracts and explains results.
  Contract drafting, evidence submission, approvals, waiver grants, reopening, the closure decision,
  knowledge candidates and every `/api/tools/*` call go through an action gateway: schema, identity,
  plant scope, role, risk class, policy, human approval, idempotency, circuit breaker, then a
  hash-chained audit record. The other writes do not: alert triage (it creates the incident and the
  proposed intervention), accepting a diagnosis, contract review, starting monitoring, recording cycles,
  contingency approval and completion, waiver settlement, knowledge review, telemetry ingest, shift
  handoffs, intake missions and the demo routes. Those are role-checked in their routes, and state
  changes among them are audited by the state machine, but they skip the gateway's policy, idempotency
  and circuit-breaker steps. Machine-control actions do not exist as tools; a test enforces that.
- **One check owns closure.** No one, human or agent, can publish "verified recovery" ahead of it. A
  single pure function over the recorded ledger decides it, and the state machine runs it again before
  any move to verified ([ADR 0006](docs/adr/0006-closure-is-one-invariant-over-the-ledger.md)). Every
  condition must hold on every counted cycle, each backed by a stored reading for this window; a result
  rejected in the window restarts the count; the decisive result for each input is the newest, observed
  after the technician's completion sign-off (a yes/no confirmation, not free text); and a submission the system failed to record holds closure until it is recorded.
  Outside demo mode, generated and uploaded cycles never count.
- **Human boundaries.** A supervisor accepts the diagnosis and approves contingencies; technicians submit
  measurements; a quality engineer releases quality. Each is checked server-side.
- **Runs without a model.** With no model configured, the agent is a deterministic template: the same
  inputs always give the same diagnosis and contract draft. An Anthropic-compatible endpoint can enrich
  the narrative; if it fails, the trace says so. That path has been exercised only against Ollama's
  Anthropic-compatible `/v1/messages` endpoint with local models ([docs/evidence/](docs/evidence/)), never
  against Anthropic's hosted API.

Stack: FastAPI, SQLModel (SQLite locally, Postgres when deployed), Next.js 16, TanStack Query.
Details: [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

## Run it locally

Needs Python 3.11+ and Node 20.9+. No Docker, no API key.

```bash
# backend: http://localhost:8000 (API docs at /docs); seeds the synthetic plant on first start
cd backend
python -m venv .venv
. .venv/bin/activate                  # Windows: .venv\Scripts\activate
pip install -c requirements.lock -e ".[dev]"
uvicorn app.main:app --port 8000

# frontend, in a second terminal: http://localhost:3000 (proxies /api to the backend)
cd frontend
npm ci
npm run dev
```

Or in one step: `./run.ps1 install` then `./run.ps1 dev` on Windows, `make install` then `make dev`
elsewhere. Ports can be changed with `VRA_BACKEND_PORT` / `VRA_FRONTEND_PORT` (run.ps1) or
`BACKEND_PORT` / `FRONTEND_PORT` (make).

Other commands, from `backend/`:

```bash
python -m app.cli demo     # replay the full scenario headless
python -m app.cli eval     # closure decisions across 42 scripted variants
python -m app.cli reset    # wipe and reseed the synthetic data
pytest                     # backend tests
```

## Verified results

Measured on 2026-12-07 from a fresh clone of this branch. Details and caveats in
[`docs/EVALUATION.md`](docs/EVALUATION.md).

| Check | Result |
|---|---|
| Backend tests (`pytest`) | 575 pass |
| Frontend tests (`vitest`), `tsc`, `eslint` | 47 pass, clean, clean |
| `ruff check .` (as CI runs it, from `backend/`) | clean (`mypy` is not clean and is not a gate) |
| Black-box probes against a running backend (`scripts/hostile_probes.py`) | 48 of 48 checks pass, plus 1 informational (8 of the first 10 failed before the hardening pass; 37 more came from outside reviews) |
| Scripted eval (`python -m app.cli eval`) | 42 of 42 variants: 4 relapses and 1 genuine recovery, 16 evidence ordering (including a future-stamped pass, a fail lost to an infrastructure error, and a lost fail that another role, a replay or a refused pass tries to clear), 14 closure inputs (a reading that fails mid-window, one taken before the repair, a telemetry gap or sequence hole, generated cycles outside demo mode, an early quality release, a withdrawn approval, a temperature that climbs and ends below its start, an F27 spelled differently or already read by another incident, a recorded-telemetry recovery that must close), 7 closure holds (waivers and stuck or dithering sensors) |
| Property test (`tests/test_closure_property.py`, Hypothesis) | Random interleavings of telemetry, every role's submissions, failing sign-offs, waivers, the contingency window and demo-mode uploads; verified only when a reference re-derived from the ADR and the contract agrees. Fails in its first failing example on the code tested two release candidates ago (git tree `442caf2`); passes now |
| Live model calls (local Ollama) | `qwen3:8b`: fell back to deterministic, labelled in the trace. `qwen2.5:3b-instruct` (2026-12-07): valid output, every Diagnosis field from the model, 7.5 s, 577 input / 297 output tokens as Ollama reported them; the per-call record is in [`docs/evidence/`](docs/evidence/). Two calls on small local models show the recording works, not diagnosis quality |
| Cold start on the Render free tier (measured on an earlier deploy) | About 50 s; the UI shows a waking state, then offers the video |

The eval is a regression check on one synthetic scenario, not a statistical guarantee. CI
([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) runs the first five rows on Linux for every push
and pull request, plus `next build`.

## Start here

Five files carry the design; most other services are advisory side views of one incident.

- `backend/app/services/evaluator.py`: the deterministic evaluator that decides whether a recovery contract holds.
- `backend/app/workflow/recovery_service.py` and `state_machine.py`: the workflow and its allowed transitions.
- `backend/app/gateway/gateway.py`: the action gateway for agent-proposed actions.
- `backend/app/agent/graph.py` and `backend/app/reasoning/hosted.py`: the bounded agent and its optional model call, with the per-call record.
- `backend/app/mcp_server.py`: a read-only MCP server (JSON-RPC over stdio) that lets an MCP host ask whether an incident is recovered; no MCP tool can write (`tests/test_mcp.py`).

## Documentation

- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md): components, boundaries, data flow
- [`docs/EVALUATION.md`](docs/EVALUATION.md): tests, probes, eval and their limits
- [`docs/KNOWN_LIMITATIONS.md`](docs/KNOWN_LIMITATIONS.md): what is demo-grade and why
- [`docs/DEMO.md`](docs/DEMO.md): the recorded demo, scene by scene, with code references
- [`docs/RECOVERY_CONTRACT.md`](docs/RECOVERY_CONTRACT.md), [`docs/STATE_MACHINE.md`](docs/STATE_MACHINE.md): the core model
- [`docs/SECURITY_MODEL.md`](docs/SECURITY_MODEL.md), [`docs/THREAT_MODEL.md`](docs/THREAT_MODEL.md): gateway and authorization
- [`docs/AGENT_GRAPH.md`](docs/AGENT_GRAPH.md): the agent's steps, and what it may not do
- [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md): deploying to free tiers (Render, Vercel, Neon)
- [`docs/adr/`](docs/adr/README.md): architecture decision records

## License

MIT, see [`LICENSE`](LICENSE). Third-party components: [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md).
