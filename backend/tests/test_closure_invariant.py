"""``closure_invariant`` on hand-built ledgers (ADR 0006): one passing and one failing ledger per clause.

No database. ``ledger()`` builds a ledger that closes: ten recorded readings in the window's own stream,
consecutive and in limits, a falling temperature, the technician's confirmed sign-off followed by the
measurement, a passing first piece and the quality engineer's release after it. Each test changes one fact.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from app.domain.enums import CompareOp, ConditionKind, EvidenceStatus, Role
from app.services.closure_invariant import (
    ApprovalFacts,
    AttemptFacts,
    ConditionFacts,
    CycleFacts,
    DebtFacts,
    DecisionFacts,
    EvidenceFacts,
    ItemFacts,
    Ledger,
    SampleFacts,
    closure_invariant,
)

T0 = datetime(2026, 12, 7, 8, 0, 0)          # the intervention is proposed
SIGNED = T0 + timedelta(minutes=20)           # the technician confirms the work is completed
OPENED = T0 + timedelta(minutes=30)           # the verification window opens
N = 10
VIB = (3.0, 3.1, 3.2, 3.3)


def at(i: int) -> datetime:
    return OPENED + timedelta(minutes=i)


def readings(n: int = N, *, faults: dict[int, str] | None = None, vib: dict[int, float] | None = None,
             temps: dict[int, float] | None = None, seqs: list[int] | None = None):
    faults, vib, temps = faults or {}, vib or {}, temps or {}
    seqs = seqs or list(range(1, n + 1))
    samples, cycles = [], []
    for i in range(1, n + 1):
        v = vib.get(i, VIB[i % 4])
        t = temps.get(i, 64.0 - 0.3 * i)
        f = faults.get(i)
        s = SampleFacts(f"S{i}", seqs[i - 1], at(i), v, t, 12.2, 1.0, f)
        samples.append(s)
        cycles.append(CycleFacts(i, at(i), "ingested", v, t, 12.2, 1.0, f, {}, "reading", s.id, s.seq))
    return tuple(samples), tuple(cycles)


def item(iid: str, role: Role, when: datetime, *, status=EvidenceStatus.VALIDATED, text: str = "") -> ItemFacts:
    return ItemFacts(iid, role, status, status == EvidenceStatus.VALIDATED, when, when, "", text)


def attempt(order: int, role: Role, when: datetime, outcome: str = "recorded", code: str = "") -> AttemptFacts:
    return AttemptFacts(order, when, role.value, role.value, "PLANT-1", outcome, "execute", code)


def evidence(*, completion_text: str = "completed", signed: datetime = SIGNED,
             measured: datetime = SIGNED + timedelta(minutes=2),
             first_piece: datetime = at(N) + timedelta(minutes=1), extra_attempts=()):
    tech, qe = Role.TECHNICIAN, Role.QUALITY_ENGINEER
    ok = completion_text.split("\n", 1)[0] == "completed"
    return (
        EvidenceFacts("E1", "technician_completion", tech, "monitoring", 7200, None, (),
                      (item("I1", tech, signed, status=EvidenceStatus.VALIDATED if ok else EvidenceStatus.REJECTED,
                            text=completion_text),),
                      (attempt(1, tech, signed),), completion=True),
        EvidenceFacts("E2", "post_alignment_measurement", tech, "monitoring", 7200, None, (),
                      (item("I2", tech, measured),), (attempt(2, tech, measured), *extra_attempts)),
        EvidenceFacts("E3", "first_piece_quality", qe, "quality_release", 14400, "C-QUAL", ("first_piece",),
                      (item("I3", qe, first_piece, text="pass"),), (attempt(3, qe, first_piece),)),
    )


def approvals(*, released: datetime = at(N) + timedelta(minutes=2), review: str = "approve"):
    sup, qe = Role.SUPERVISOR, Role.QUALITY_ENGINEER
    return (
        ApprovalFacts("A1", "contract_review", sup, "monitoring",
                      (DecisionFacts(sup, review, SIGNED + timedelta(minutes=5)),),
                      (attempt(4, sup, SIGNED + timedelta(minutes=5)),)),
        ApprovalFacts("A2", "quality_release", qe, "quality_release",
                      (DecisionFacts(qe, "approve", released),), (attempt(5, qe, released),)),
    )


CONDITIONS = (
    ConditionFacts("C-VIB", "vibration_rms", ConditionKind.MACHINE, CompareOp.LTE, 4.5, None, None),
    ConditionFacts("C-F27", "f27_not_recur", ConditionKind.MACHINE, CompareOp.NOT_RECUR, None, None, "F27"),
    ConditionFacts("C-TMP", "temperature_trend", ConditionKind.MACHINE, CompareOp.DECLINING, None, 60.0, None),
    ConditionFacts("C-QUAL", "first_piece", ConditionKind.QUALITY, CompareOp.EQ, 1.0, None, None),
)


def ledger(**changes) -> Ledger:
    samples, cycles = readings()
    base = Ledger(
        as_of=at(N) + timedelta(minutes=3), demo_mode=False, incident_id="INC-1", plant_id="PLANT-1",
        originating_faults=frozenset({"F27"}), contract_created_at=T0 + timedelta(minutes=5),
        intervention_proposed_at=T0, required=N, window_opened_at=OPENED, cycles=cycles,
        stream_samples=samples, conditions=CONDITIONS, evidence=evidence(), approvals=approvals(), debts=(),
    )
    return replace(base, **changes)


def test_the_baseline_ledger_closes():
    v = closure_invariant(ledger())
    assert v.ok, (v.blocks, v.pending, v.quality_reason)
    assert v.counted == N


# ── (a) every counted cycle is backed by its own stored reading ───────────────
def test_a_cycles_backed_by_matching_readings_count():
    assert closure_invariant(ledger()).counted == N


@pytest.mark.parametrize("break_it", ["no reading", "different value", "generated", "uploaded"])
def test_a_a_cycle_not_backed_by_its_reading_does_not_count(break_it):
    samples, cycles = readings()
    last = cycles[-1]
    if break_it == "no reading":
        last = replace(last, link_kind=None, sample_id=None)
    elif break_it == "different value":
        last = replace(last, vibration=1.0)
    elif break_it == "generated":
        last = replace(last, source="SyntheticMesPort", link_kind=None, sample_id=None)
    else:
        last = replace(last, source="upload:x.csv")
    v = closure_invariant(ledger(cycles=(*cycles[:-1], last), stream_samples=samples))
    assert not v.ok and v.counted == 0


# ── (b) consecutive sequence numbers; every received reading read ─────────────
def test_b_consecutive_sequence_numbers_count():
    samples, cycles = readings(seqs=list(range(101, 111)))
    assert closure_invariant(ledger(cycles=cycles, stream_samples=samples)).ok


def test_b_a_sequence_hole_breaks_the_streak():
    samples, cycles = readings(seqs=[1, 2, 3, 4, 5, 7, 8, 9, 10, 11])
    v = closure_invariant(ledger(cycles=cycles, stream_samples=samples))
    assert not v.ok and v.counted == 5


def test_b_an_unread_reading_holds_closure():
    samples, cycles = readings()
    extra = SampleFacts("S11", 11, at(11), 3.0, 60.0, 12.2, 1.0, None)
    v = closure_invariant(ledger(cycles=cycles, stream_samples=(*samples, extra)))
    assert not v.ok and any("not been read" in b for b in v.blocks)


# ── (c) no fault on a counted cycle; the originating fault nowhere ────────────
def test_c_no_fault_passes():
    assert closure_invariant(ledger()).ok


@pytest.mark.parametrize("code", ["F27", "f27", " F27", "F​27"])
def test_c_the_originating_fault_in_any_spelling_holds_closure(code):
    samples, cycles = readings(faults={3: code})
    v = closure_invariant(ledger(cycles=cycles, stream_samples=samples))
    assert not v.ok
    assert any("originating fault" in b for b in v.blocks)


def test_c_a_fault_only_in_an_unread_reading_still_holds_closure():
    samples, cycles = readings()
    extra = SampleFacts("S11", 11, at(11), 3.0, 60.0, 12.2, 1.0, "F27")
    v = closure_invariant(ledger(cycles=cycles, stream_samples=(*samples, extra)))
    assert not v.ok and any("originating fault" in b for b in v.blocks)


# ── (d) every condition on every counted cycle ────────────────────────────────
def test_d_conditions_met_on_every_cycle_pass():
    assert closure_invariant(ledger()).ok


@pytest.mark.parametrize("vib", [4.6, float("nan"), 60.0])
def test_d_a_failing_or_implausible_value_breaks_the_streak(vib):
    samples, cycles = readings(vib={N: vib})
    v = closure_invariant(ledger(cycles=cycles, stream_samples=samples))
    assert not v.ok and v.counted == 0


def test_d_a_temperature_that_climbs_mid_window_is_not_declining():
    samples, cycles = readings(temps={5: 120.0})
    v = closure_invariant(ledger(cycles=cycles, stream_samples=samples))
    assert not v.ok and v.counted < N


def test_d_within_pct_without_a_baseline_fails_closed():
    cond = ConditionFacts("C-CT", "cycle_time", ConditionKind.PRODUCTION, CompareOp.WITHIN_PCT, 0.1, None, None)
    v = closure_invariant(ledger(conditions=(*CONDITIONS, cond)))
    assert not v.ok and v.counted == 0
    assert any("no baseline" in b for b in v.blocks)


def test_d_within_pct_with_a_baseline_is_checked():
    cond = ConditionFacts("C-CT", "cycle_time", ConditionKind.PRODUCTION, CompareOp.WITHIN_PCT, 0.1, 12.0, None)
    assert closure_invariant(ledger(conditions=(*CONDITIONS, cond))).ok


# ── (e) the newest attempt by the assigned role is recorded, and it passes ────
def test_e_recorded_attempts_pass():
    assert closure_invariant(ledger()).ok


def test_e_a_newer_lost_attempt_holds_closure():
    lost = attempt(9, Role.TECHNICIAN, at(N), outcome="refused", code="rate_limited")
    v = closure_invariant(ledger(evidence=evidence(extra_attempts=(lost,))))
    assert not v.ok and any("was not recorded" in b for b in v.blocks)


@pytest.mark.parametrize("outcome,code", [("refused", "schema"), ("refused", "before_repair"), ("replay", "")])
def test_e_a_content_refusal_or_a_replay_does_not_hold_closure(outcome, code):
    extra = attempt(9, Role.TECHNICIAN, at(N), outcome=outcome, code=code)
    assert closure_invariant(ledger(evidence=evidence(extra_attempts=(extra,)))).ok


def test_e_another_roles_lost_attempt_does_not_hold_closure():
    other = attempt(9, Role.SUPERVISOR, at(N), outcome="refused", code="role_mismatch")
    assert closure_invariant(ledger(evidence=evidence(extra_attempts=(other,)))).ok


@pytest.mark.parametrize("text", ["not completed", "NOT completed - could not access coupling", ""])
def test_e_a_sign_off_that_does_not_confirm_completion_holds_closure(text):
    v = closure_invariant(ledger(evidence=evidence(completion_text=text)))
    assert not v.ok


def test_e_a_sign_off_marked_valid_but_not_confirming_still_holds_closure():
    """Defence in depth: the invariant re-reads the confirmation, whatever wrote the status."""
    ev = evidence()
    bad = replace(ev[0], items=(item("I1", Role.TECHNICIAN, SIGNED, text="NOT completed"),))
    v = closure_invariant(ledger(evidence=(bad, *ev[1:])))
    assert not v.ok


def test_e_a_measurement_before_the_sign_off_holds_closure():
    v = closure_invariant(ledger(evidence=evidence(measured=SIGNED - timedelta(minutes=1))))
    assert not v.ok and any("before the repair" in b for b in v.blocks)


def test_e_a_first_piece_before_the_sign_off_holds_closure():
    v = closure_invariant(ledger(evidence=evidence(first_piece=SIGNED - timedelta(minutes=1)),
                                 approvals=approvals(released=at(N) + timedelta(minutes=2))))
    assert not v.ok and any("first_piece_quality" in b and "before the repair" in b for b in v.blocks)


def test_e_a_sign_off_before_the_work_was_proposed_holds_closure():
    early = T0 - timedelta(minutes=1)
    v = closure_invariant(ledger(evidence=evidence(signed=early, measured=early + timedelta(seconds=30))))
    assert not v.ok and any("before that work was approved" in b for b in v.blocks)


def test_e_cycles_before_a_newer_sign_off_do_not_count():
    """A second confirmed sign-off moves the repair anchor, and the count starts again from it."""
    ev = evidence()
    again = item("I1b", Role.TECHNICIAN, at(N) + timedelta(seconds=30), text="completed")
    resigned = replace(ev[0], items=(*ev[0].items, again))
    v = closure_invariant(ledger(evidence=(resigned, *ev[1:])))
    assert not v.ok and v.counted == 0
    assert any("after the newest completion sign-off" in p for p in v.pending)


def test_e_a_back_stamped_sign_off_does_not_pull_earlier_cycles_in():
    """The anchor is when the sign-off arrived; a stamp from before the window does not move it back."""
    ev = evidence()
    late = ItemFacts("I1b", Role.TECHNICIAN, EvidenceStatus.VALIDATED, True, SIGNED, at(N) + timedelta(seconds=30),
                     "", "completed")
    resigned = replace(ev[0], items=(*ev[0].items, late))
    v = closure_invariant(ledger(evidence=(resigned, *ev[1:])))
    assert not v.ok and v.counted == 0


def test_e_cycles_after_a_newer_sign_off_count():
    ev = evidence()
    again = item("I1b", Role.TECHNICIAN, SIGNED + timedelta(minutes=1), text="completed")
    resigned = replace(ev[0], items=(*ev[0].items, again))
    v = closure_invariant(ledger(evidence=(resigned, *ev[1:])))
    assert v.ok and v.counted == N


def test_e_a_contract_review_withdrawn_and_re_approved_restarts_the_count():
    sup = Role.SUPERVISOR
    review = ApprovalFacts("A1", "contract_review", sup, "monitoring",
                           (DecisionFacts(sup, "approve", SIGNED + timedelta(minutes=5)),
                            DecisionFacts(sup, "reject", at(5)),
                            DecisionFacts(sup, "approve", at(5) + timedelta(seconds=30))),
                           (attempt(4, sup, SIGNED + timedelta(minutes=5)), attempt(6, sup, at(5)),
                            attempt(7, sup, at(5) + timedelta(seconds=30))))
    v = closure_invariant(ledger(approvals=(review, approvals()[1])))
    assert not v.ok and v.counted == N - 5


def test_e_a_contract_review_withdrawn_before_the_window_does_not_restart_it():
    sup = Role.SUPERVISOR
    review = ApprovalFacts("A1", "contract_review", sup, "monitoring",
                           (DecisionFacts(sup, "reject", SIGNED + timedelta(minutes=4)),
                            DecisionFacts(sup, "approve", SIGNED + timedelta(minutes=5))),
                           (attempt(4, sup, SIGNED + timedelta(minutes=4)),
                            attempt(6, sup, SIGNED + timedelta(minutes=5))))
    v = closure_invariant(ledger(approvals=(review, approvals()[1])))
    assert v.ok and v.counted == N


def test_e_a_rejected_contract_review_holds_closure():
    v = closure_invariant(ledger(approvals=approvals(review="reject")))
    assert not v.ok


def test_e_a_release_before_the_first_piece_holds_closure():
    v = closure_invariant(ledger(approvals=approvals(released=at(N))))
    assert not v.ok and not v.quality_released


def test_e_an_active_waiver_holds_closure():
    debt = DebtFacts("D1", at(N) + timedelta(hours=8), ("first_piece",))
    v = closure_invariant(ledger(debts=(debt,)))
    assert not v.ok and any("waiver" in b for b in v.blocks)


# ── (f) idempotency keys are scoped per principal and tool ────────────────────
def test_f_the_same_key_from_the_same_person_and_tool_is_one_request():
    from app.gateway.idempotency import record_id

    assert record_id(principal="a.lang", tool_name="submit_evidence", key="K") == \
        record_id(principal="a.lang", tool_name="submit_evidence", key="K")


@pytest.mark.parametrize("other", [{"principal": "q.idris"}, {"tool_name": "record_human_approval"}])
def test_f_the_same_key_from_another_person_or_tool_is_another_request(other):
    from app.gateway.idempotency import record_id

    mine = {"principal": "a.lang", "tool_name": "submit_evidence", "key": "K"}
    assert record_id(**mine) != record_id(**{**mine, **other})


# ── outside demo mode generated cycles never count ────────────────────────────
def test_generated_cycles_count_only_in_demo_mode():
    samples, cycles = readings()
    synthetic = tuple(replace(c, source="SyntheticMesPort", link_kind=None, sample_id=None) for c in cycles)
    assert not closure_invariant(ledger(cycles=synthetic, stream_samples=())).ok
    assert closure_invariant(ledger(cycles=synthetic, stream_samples=(), demo_mode=True)).counted == N
