# ADR 0006 — Closure is one invariant over the recorded ledger

**Status:** Accepted

## Context
Three external reviews in a row found a false `VERIFIED_RECOVERY` that used only legitimate roles. Each
fix closed the seam that was attacked and left its siblings open, because "may this close?" was answered
in several places that each saw part of the record:

- the cycle engine kept an incremental `stable_streak` and decided, cycle by cycle, what counted;
- the telemetry source served one FIFO queue per machine and marked each reading consumed, so a second
  incident on the same machine never saw a reading the first one had read (review 5, break 5);
- ingest accepted forward sequence jumps, so a hole in the data read as stable running (break 6);
- the evaluator compared fault codes as exact strings (break 3) and judged the temperature trend on
  its two endpoints (break 4);
- the closure gate re-checked evidence, approvals and holds, and treated any processed submission as
  clearing an infrastructure hold, whoever made it (break 2);
- idempotency keys were global, so one person could occupy the key another person's result would use
  (break 1);
- the upload replay counted duplicated rows and attached an export for an unknown machine to the first
  machine in the plant (break 7).

## Decision
Closure is decided by **one pure function over a snapshot of the recorded ledger**:
`closure_invariant(ledger) -> ClosureVerdict` in `backend/app/services/closure_invariant.py`.
`load_ledger(session, contract, as_of)` reads every input once into frozen dataclasses; the function
reads nothing else and writes nothing. The evaluator's `verified` verdict is exactly `verdict.ok`, and
`state_machine.transition` re-loads the ledger and re-runs the invariant before any move into
`VERIFIED_RECOVERY`, whoever asks. Nothing else decides closure: the stored `stable_streak` is a
display copy of `verdict.counted`.

`VERIFIED_RECOVERY` may be written only if, for this incident's own window:

**(a) Every counted cycle is backed by a reading attributed to this window.** Outside demo mode a counted
cycle must link, through `ObservationReading`, to a stored telemetry sample of this machine, in this
window's stream, received after the window opened, whose values are the cycle's values. Readings are
fanned out per window: each window keeps its own cursor (the highest sequence it has read), so two
incidents on one machine both read every reading. `TelemetrySample.consumed` no longer hides a reading
from anyone. A sample is read at most once per window (unique `(window_id, sample_id)`).

A window's stream is the machine's live stream (everything the integration role posts), or, for a
mission created from an upload, that upload's own rows. The two never mix: a live incident never reads
an upload, and an upload replay never reads live telemetry. Upload rows are numbered in their own
sequence space, so a replay cannot push the live sequence forward.

**(b) The sequence is contiguous.** When the next reading in the stream is not `cursor + 1`, the cycle
engine records the hole as a gap cycle, which is never stable. Independently, the invariant requires the
counted readings to have consecutive sequence numbers, and no reading the stream has received since the
window opened may be unread at closure (no backlog). The cursor starts at the highest sequence received
before the window opened, so a hole that straddles the opening is a gap too.

**(c) No counted reading carries the originating fault, in any spelling.** Fault codes are normalised at
ingest and the normalised value is stored: NFKC, remove format characters (category Cf, such as U+200B)
and whitespace, case-fold, then upper-case. Ingest refuses a code that is not ASCII letters, digits and
`_ . : / -` after normalisation, so a look-alike letter from another script cannot pass for a different
code. The invariant normalises both sides again when it compares. Any fault code at all makes a cycle
unstable; the originating fault anywhere in the window, or in any reading the stream received since it
opened, read or not, refuses closure.

**(d) Every condition holds on every counted cycle.** A counted cycle carries a finite, physically
plausible value for every scalar condition, and the value passes. `DECLINING` becomes two checks:

- *per cycle:* no counted reading is above the window's first reading, or above any earlier counted
  reading, by more than the tolerance (the larger of 0.5 and 1 % of that reading);
- *over the streak:* the last counted reading is below the first, or every counted reading is within
  the tolerance of the condition's baseline (the line has already settled).

A run that climbs to 195 °C and ends one degree below where it started fails the per-cycle check and
never counts.

Plausibility ranges (`sensor_trust.PLAUSIBLE`, one table) are enforced at ingest (422), on upload, and
again in the invariant: scrap 0 to 100 %, temperature −20 to 250 °C, vibration 0 to 50 mm/s, cycle time
0.1 to 600 s.

**(e) For each requirement, the newest attempt by the assigned role is a recorded pass.** Every call to
`submit_evidence` or `record_human_approval` that names a requirement writes a `SubmissionAttempt`
row on every path: recorded, refused (with the stage and code), replayed, or rate-limited at the edge.
Refusals and failures are written again after the request rolls back, as the audit rows are. For each
evidence requirement and each approval:

- only attempts by the assigned role, from the incident's plant, count;
- a refusal of the attempt's own content (`schema`, `invalid_timestamp`, `before_repair`) is that
  person's input error and is ignored;
- an idempotent replay is neutral: it neither sets nor clears a hold;
- every other refusal (idempotency, circuit breaker, internal error, rate limit, out of order, work not
  approved, work not completed, evidence required) leaves the newest attempt unrecorded, and closure holds until a later
  recorded attempt by the same role for the same requirement;
- the newest counted attempt must be recorded, and the decisive item must be a validated pass from the
  assigned role (for an approval: the latest decision must approve).

Another role's attempt, a replay or a refusal never clears a hold.

**(f) Idempotency keys are scoped per principal and per tool.** The stored key is the JSON array
`[principal, tool, key]`, so the same caller-supplied key from two principals is two records, and one
principal cannot occupy another's key. A collision across principals is impossible by construction, not
by hashing.

**The repair anchor is the technician's completion sign-off.** A contract's completion requirement takes
a structured confirmation (`completed: true` or `false`, optional notes), and only a recorded, validated
`completed: true` confirms the work. The repair anchor is the moment the server **received** the
deciding confirmed sign-off. The sign-off's own observation stamp is the caller's choice; it is checked
only against the work floor: it must postdate the start of the work, which is the intervention's
proposal (`proposed_at`, not the supervisor's acceptance of the diagnosis), or for a contingency
contract the latest contingency approval. A stamp cannot move the anchor back. Every other evidence
item, the quality release's first-piece result included, must be observed at or after the anchor; with
no confirmed sign-off there is no anchor and nothing else can be submitted (`work_not_completed`).
Accepting a diagnosis only starts the work; it never stamps it complete.

**Only cycles recorded at or after the anchor count.** A second confirmed sign-off received during the
window moves the anchor, so the count restarts from it, and the measurement, the first piece and the
quality release must be observed again after it. With no confirmed sign-off, no cycle counts.

**A withdrawn approval restarts the count.** A rejection, decided after the window opened, of any
approval except the quality release (the contract review, a contingency release) is a conflict like a
rejected result: only cycles after it count, even once the approval is given again. The quality release
has its own rule (approved after the decisive first-piece result).

**A measurement is in its requirement's unit.** A numeric requirement states its unit in its validity
rule. A value in another unit, or with none, is refused as a content error (`schema`, 400); there is no
conversion table.

A
`WITHIN_PCT` condition with no baseline cannot be met: it fails every counted cycle and is listed as a
block.

The rest of the earlier closure gate moves into the same function unchanged: evidence observed before
the repair, closure evidence stale at `as_of`, a rejected result recorded during the window (only cycles
after it count), approvals that are not approved, the quality release (approved by the quality engineer
after the decisive first-piece result), an active recovery-debt waiver, an untrusted or unknown sensor
over the counted streak, generated cycles outside demo mode, and uploaded rows outside demo mode.

**Bounds.** A machine's first telemetry batch must start at or below 2^31; a later batch may skip at most
1,000,000 sequence numbers past the last one received, and a skip is a hole (b). A batch carries at most
1000 readings. A gateway cannot lock a machine near 2^53 any more.

**After closure.** A failing result or a rejected decision recorded after `VERIFIED_RECOVERY` is
stored, never refused: a contradicting fact is not turned away. The certificate reads `contested`, the
audit trail records it, and the supervisor is notified. The incident is not silently left "certified".

## How it is tested
- `backend/tests/test_closure_property.py` is a Hypothesis property test. It drives only HTTP routes
  on a fresh database per example and generates interleavings of telemetry batches (holes, replays,
  fault-code spellings, temperature spikes, impossible values), evidence on both incidents, completion
  sign-offs that fail, approval and waiver attempts by every role (refusals, replays, squatted keys,
  injected infrastructure failures, back-dated timestamps), the contingency window, and, in demo mode,
  uploaded exports with odd rows. It asserts that the system never reaches `VERIFIED_RECOVERY` unless a
  reference also says yes. The reference is re-derived from this ADR and the recovery contract, not from
  the app: it imports only the test harness, reads thresholds from the contract the API serves, and
  works from the test's own log of what it sent and what was accepted. Where a rule is deliberately the
  same as the app's (a plausibility range, the tolerance), a comment says so. Run against the code before
  this ADR it fails.
- `backend/tests/test_closure_invariant.py` tests the pure function on hand-built ledgers: a passing and
  a failing case for each clause (a) to (f).
- `backend/tests/test_false_closure_cases.py` and the closure eval carry each false closure this ADR
  was written against; each fails on the code before it.

## Consequences
- One place to read, one place to change. A new closure input is a new field on the ledger and a new
  rule in one function; the property test's reference must learn it too.
- New tables only (`ObservationReading`, `SubmissionAttempt`); no column changes, so the hosted database
  needs no migration. Old idempotency records keep their raw-key ids and are simply not found by the new
  lookup: a retry of a request made before the upgrade executes again, and the handlers' own ordering
  checks apply to it.
- The no-backlog rule means a window closes only after it has read every reading received since it
  opened. A gateway that posts ahead of the advance loop delays closure until the loop catches up.
- `DECLINING` is a trend. A contract that needs an absolute temperature ceiling must declare an `LTE`
  condition; a window that starts hot and cools steadily satisfies a trend without one.
- Holes are recorded as one gap cycle per hole, not one per missing reading: a hole of 500,000 readings
  breaks the streak once, it does not stall the window for 500,000 cycles.
