# ADR 0005 — Hold closure while a waiver is active or a sensor is untrusted

**Status:** Accepted

## Context
A recovery can pass every contract condition and still not be verified:

- **Recovery-debt waiver.** A supervisor can let production run under a time-boxed concession while a
  waivable condition (for example the temperature trend) is not yet met. Until the waiver is settled,
  the recovery is conditional.
- **Untrusted sensor.** A stuck, impossible or missing sensor series cannot prove a hard condition, even
  when its readings sit inside the limits.

Before this decision only the release disposition knew about either. Closure (`RecoveryService.finalize`)
applied the comparable-conditions ceiling and nothing else, so an incident under an active waiver, or
read through a stuck sensor, moved to `VERIFIED_RECOVERY`. The certificate and the next-step headline
then said verified while the status label said CONDITIONAL or INSUFFICIENT_EVIDENCE and the Qualification
Record stayed pending. The eval reproduced it as two false closures.

Two options were considered:

- **(a) Hold closure.** The incident stays in monitoring until the waiver is settled or the sensor can
  be trusted. A request to publish "verified_recovery" is refused with a 409 that names the hold.
- **(b) Close into a separate state,** such as "closed: conditional", labelled consistently on the
  certificate, the Qualification Record and every screen.

## Decision
Option (a). The evaluator's closure gate adds two blocks next to the evidence and approval blocks it
already re-checks at closure. (Since ADR 0006 both live in `closure_invariant` in
`backend/app/services/closure_invariant.py`; they were first written as `hold_blocks` in `closure_gate.py`.)

1. an ACTIVE recovery-debt waiver on the incident, whatever its expiry;
2. any live sensor (vibration, temperature, cycle time) classified UNTRUSTED or UNKNOWN over the counted
   streak (see the addendum), judged once the window is complete so a healthy start with few samples is
   not flagged.

While either holds, the evaluator verdict is "monitoring", so nothing downstream can close, certify or
label the recovery verified. The disposition, next step, outcome panel and the publish refusal all list
the hold.

Option (a) fits the domain better. A waiver already has two defined ends: it is **settled** when the
waived condition verifies, and the next cycle closes the incident; or it **expires** and the incident
escalates. A "closed: conditional" state would be a third end that the waiver model does not have, and a
closed incident with live restrictions on the line is still an open concession. For an untrusted sensor
there is nothing to close into: the measurement proves nothing either way.

## Consequences
- "Verified" is reachable only through one gate, and every surface reads it from the incident state.
  `backend/tests/test_status_agreement.py` checks that the state, the status label, the next-step
  headline, the Qualification Record and the certificate agree in every terminal state and in both
  held states.
- A held incident needs a human: settle the waiver once its condition verifies, or fix the sensor. An
  expired waiver escalates through the existing sweep.
- `backend/tests/test_closure_holds.py` covers both holds, the settle path and the escalation path. The
  closure eval has three closure-hold variants (five after the addendum); the code before this change
  closes two of the first three falsely.
- The hold and the sensor-trust view share one judgement (`sensor_trust.judge_window`), so the status a
  supervisor sees is the one closure used. It judges only the sensors a machine reports: the injection
  press has no vibration or temperature column and is judged on cycle time alone; a machine with none of
  the three reads NOT_ASSESSED and is not held.
- Cycle time is machine-paced and read from the PLC, so the same value every cycle is normal. The
  stuck-sensor (flatline) check does not apply to it; its other checks do
  (`test_sensor_trust.py::test_a_constant_machine_paced_cycle_time_is_not_a_stuck_sensor`). Without this
  exemption the eval's recorded-telemetry recovery, at a constant 12.25 s, was held.
- A sensor that stays stuck keeps the incident in monitoring indefinitely. That is deliberate: an
  unproven recovery must not close. Escalating after a time limit is not built.

## Addendum: judge the counted streak, and catch a dithering sensor

An outside review found two ways past the stuck-sensor hold, both closing as verified outside demo mode:

- **One reset reading.** Sensor trust was judged over every observation in the window, while closure
  counts only the trailing stable streak. One 5.0 mm/s reading followed by 31 cycles at 3.10 gave the
  window enough variance to look live, and the 30 counted cycles were all stuck.
- **Dither.** A sensor was called flat only at exactly zero variance. A reading alternating 3.10 and
  3.11 mm/s passed.

Changes:

- `closure_gate.counted_streak` is the one definition of the cycles that count: the stable streak, cut
  back to the cycles after any in-window conflict and, outside demo mode, to recorded cycles. The
  evaluator's verdict, the closure hold and the sensor-trust view all judge that streak.
- `sensor_trust.judge_window(counted, window=...)` takes the metrics to judge from the whole window
  and classifies the counted streak.
- The flatline test is a run length with a tolerance. Vibration is stuck when the counted streak holds a
  run of 12 cycles (or the whole streak, if shorter) whose readings stay within 0.01 mm/s of each other
  (`longest_flat_run`). Other live metrics are stuck on an exact repeat of one value. Cycle time keeps
  the exemption above.
- `classify_sensor` no longer takes calibration-due, replaced or tag-remapped inputs. Nothing set them,
  so they could never hold closure. They come back when a sensor registry exists.

The closure eval adds both probes as variants ("one 5.0 mm/s reading, then stuck at 3.10" and
"vibration dithering 3.10 / 3.11 mm/s"); the code before this addendum closes both as verified (24 of
26). `test_closure_holds.py::test_a_stuck_sensor_holds_closure_even_when_the_window_varies` and the
`longest_flat_run` cases in `test_sensor_trust.py` pin them.

The run-length test is a heuristic. A sensor that drifts slowly, or dithers by more than the tolerance,
still passes; `KNOWN_LIMITATIONS.md` says so.

## Addendum 2: a band share, not only one contiguous run

The fourth review found the run-length test easy to defeat. A vibration sensor stuck at 3.10 mm/s except
for one 3.30 glitch every 12th cycle never holds a flat run of 12, and read TRUSTED. So did a sensor
dithering across two quantisation steps (3.10 / 3.12) or three (3.10 / 3.11 / 3.12), and one stuck within
0.011 mm/s at a finer resolution.

Change: vibration is also stuck when at least 80% of the counted streak sits inside one 0.03 mm/s band
(`sensor_trust.densest_band_share`, `FLATLINE_BAND`, `FLATLINE_SHARE`). The run-length test stays; either
one holds closure. The share is taken over the whole counted streak, so occasional glitches lower it only
by their own count.

Evidence: `test_submission_and_ingest_guards.py::test_a_mostly_stuck_vibration_sensor_is_untrusted` (five series) and
`::test_a_glitching_stuck_sensor_holds_closure`; eval variants "vibration stuck at 3.10, one glitch every
12th cycle" and "vibration dithering 3.10 / 3.12 mm/s", both of which close as verified on the code the
fourth review tested (git tree `b172c9d`). The
healthy series in the tests, the eval's genuine recoveries and the demo's synthetic windows stay trusted.

Limits, unchanged in kind: a slow drift passes; a dither wider than 0.03 mm/s passes; a healthy machine
whose vibration varies less than 0.03 mm/s over 30 cycles would be held. Temperature and scrap are not
judged by the band (a dithering temperature passes; scrap is not trust-judged).
