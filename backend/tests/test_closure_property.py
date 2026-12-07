"""Property test for ADR 0006: VERIFIED_RECOVERY only when an independent reference says yes.

Hypothesis generates interleavings of:

* telemetry batches for the shared conveyor (sequence holes, replays and large jumps; the originating fault
  in several spellings and an unrelated fault; temperature spikes; impossible scrap; out-of-limit and missing
  vibration);
* evidence and approval attempts by every role on either incident, through the UI routes and the generic
  tool route, with idempotency keys drawn from one small shared pool (so keys collide across people),
  replays, back-dated timestamps and injected infrastructure failures;
* completion sign-offs that confirm the work, say it is not done, or arrive as free text;
* recovery-debt waivers granted and settled;
* the contingency: approval, its own sign-off and measurement, and the second window;
* a second incident on the same machine, monitored at the same time.

It drives only HTTP routes, on a fresh database per example, outside demo mode, and keeps its own log of
what it sent and what the server accepted. Whenever an incident reaches VERIFIED_RECOVERY, a reference
implementation of the closure invariant must agree that closure was allowed at that moment.

A second property does the same for missions created from an uploaded export, in demo mode (where uploaded
readings count toward closure): mixed machines, unnamed rows, duplicated and contradicting rows, old
readings, the fault in any spelling, and the evidence around the replay.

The reference is written from the text of ADR 0006 and the contract the server served when the window
opened. Its rules import nothing from ``app``: each is its own code (the harness still uses the app to
build the client, seed the database and switch a tool off). It checks necessary conditions
only (sensor trust, freshness and the comparable-conditions ceiling are left to the system), so a failure is
a real false closure, never a disagreement about an extra hold.
"""

from __future__ import annotations

import os
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Optional

import pytest
from hypothesis import HealthCheck, Phase, given, settings
from hypothesis import strategies as st
from sqlalchemy import event
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

SUP, TECH, QE, EDGE = "s.vega", "a.lang", "q.idris", "edge.gateway"
USER_FOR_ROLE = {"supervisor": SUP, "technician": TECH, "quality_engineer": QE}
MACHINE = "MCH-L4-CONV"
A, B = "INC-2841", "INC-7731"
KEY_POOL = ("k-1", "k-2", "k-3")
FAULTS = ("F27", "f27", " F27", "F27​", "Ｆ２７", "E11")
EXAMPLES = int(os.environ.get("VRA_PROPERTY_EXAMPLES", "40"))
UPLOAD_EXAMPLES = int(os.environ.get("VRA_PROPERTY_UPLOAD_EXAMPLES", "15"))
# VRA_PROPERTY_SHRINK=0 reports the first failing scenario as generated, without minimising it (shrinking a
# false closure on old code takes minutes; the unshrunk scenario is enough to show the property fails).
PHASES = (tuple(Phase) if os.environ.get("VRA_PROPERTY_SHRINK", "1") != "0"
          else (Phase.explicit, Phase.reuse, Phase.generate))


def now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


# ══ the reference: ADR 0006 in its own code ═══════════════════════════════════
# ADR 0006 (d) lists the plausible ranges. The rule is the ADR's, so the numbers are the same as the server's.
PLAUSIBLE = {"vibration": (0.0, 50.0), "temperature": (-20.0, 250.0), "cycle_time": (0.1, 600.0),
             "scrap_pct": (0.0, 100.0)}
# Which reading each contract condition reads, from the condition labels in the served contract ("Vibration
# RMS", "Cycle time vs baseline", "Scrap rate", "Temperature trend").
SIGNAL = {"vibration_rms": "vibration", "cycle_time": "cycle_time", "scrap": "scrap_pct",
          "temperature_trend": "temperature"}
# A sign-off or a reading can only be ordered against another to within the clocks of two processes. The
# reference refuses only a gap larger than this, so it never holds what the server could rightly close.
CLOCK_SLACK = timedelta(seconds=2)


def fault_key(code: Optional[str]) -> str:
    """ADR 0006 (c): NFKC, drop format characters (Cf) and whitespace, case-fold, upper-case. The ADR defines
    the normalisation, so this is deliberately the same rule; the code is the test's own."""
    if not code:
        return ""
    kept = [ch for ch in unicodedata.normalize("NFKC", code)
            if unicodedata.category(ch) != "Cf" and not ch.isspace()]
    return "".join(kept).casefold().upper()


def slack(x: float) -> float:
    """ADR 0006 (d): the DECLINING tolerance is "the larger of 0.5 and 1 % of that reading"."""
    return max(0.5, abs(x) / 100.0)


@dataclass
class Condition:
    key: str
    op: str
    threshold: Optional[float]
    baseline: Optional[float]
    fault: Optional[str]
    quality: bool


def meets(value: Optional[float], c: Condition) -> bool:
    """One scalar condition on one reading, read off the contract's operator."""
    if value is None or value != value:  # missing or NaN
        return False
    t = c.threshold
    if c.op == "<=":
        return value <= t
    if c.op == "<":
        return value < t
    if c.op == ">=":
        return value >= t
    if c.op == ">":
        return value > t
    if c.op == "==":
        return value == t
    if c.op == "within_pct":
        return bool(c.baseline) and abs(value - c.baseline) <= t * abs(c.baseline)
    return True


@dataclass
class Reading:
    seq: int
    step: int
    vibration: Optional[float]
    temperature: Optional[float]
    cycle_time: Optional[float]
    scrap_pct: Optional[float]
    fault_code: Optional[str]


def plausible_reading(r) -> bool:
    for col, (lo, hi) in PLAUSIBLE.items():
        v = getattr(r, col)
        if v is not None and not (lo <= v <= hi):
            return False
    return True


def counted_run_problem(stream: list, required: int, conditions: list[Condition], origin: str) -> Optional[str]:
    """Rules (b)-(d) over the readings a window received: the newest ``required`` of them count."""
    if any(fault_key(r.fault_code) == origin for r in stream):
        return "the originating fault was received after the window opened"
    if len(stream) < required:
        return f"only {len(stream)} readings received since the window opened"
    last = stream[-required:]
    if any(b.seq != a.seq + 1 for a, b in zip(last, last[1:], strict=False)):
        return "a sequence hole inside the counted readings"
    for r in last:
        if fault_key(r.fault_code):
            return "a counted reading carries a fault"
        if not plausible_reading(r):
            return "a counted reading is physically implausible"
        for c in conditions:
            if c.quality or c.op in ("declining", "not_recur", "count_gte"):
                continue
            if not meets(getattr(r, SIGNAL.get(c.key, c.key), None), c):
                return f"{c.key} not met on a counted reading"
    for c in conditions:
        if c.op != "declining":
            continue
        col = SIGNAL.get(c.key, c.key)
        first = next((getattr(r, col) for r in stream if getattr(r, col) is not None), None)
        vals = [getattr(r, col) for r in last]
        if first is None or any(v is None for v in vals):
            return f"{c.key}: a counted reading has no value"
        if any(v > first + slack(first) for v in vals):
            return f"{c.key}: above the window's first reading"
        if any(vals[j] > vals[i] + slack(vals[i]) for j in range(len(vals)) for i in range(j)):
            return f"{c.key}: rose inside the counted readings"
        settled = c.baseline is not None and all(abs(v - c.baseline) <= slack(c.baseline) for v in vals)
        if not (vals[-1] < vals[0] or settled):
            return f"{c.key}: not declining over the counted readings"
    return None


@dataclass
class Attempt:
    incident: str
    contract: str
    requirement: str     # requirement id
    step: int
    user: str
    passing: bool        # what was sent: a pass, a value in limits, a confirmed sign-off, an approval
    status: int
    code: str
    replay: bool
    observed: datetime   # the observation time the test chose (the earlier of its stamp and the send time)


def content_refusal(a: Attempt) -> bool:
    """ADR 0006 (e): a refusal of the attempt's own content is that person's input error."""
    return a.status == 422 or a.code in ("schema", "invalid_timestamp", "before_repair")


@dataclass
class Window:
    contract: str
    opened: int
    required: int
    conditions: list[Condition]
    evidence: dict[str, tuple[str, str, str]]     # requirement id -> (key, owner, kind)
    approvals: dict[str, tuple[str, str]]         # requirement id -> (key, owner)


def window_from_contract(served: dict, opened: int) -> Window:
    conds = [Condition(c["key"], c["op"], c["threshold"], c["baseline"], c.get("fault_code"), group == "quality")
             for group, items in served["conditions"].items() for c in items]
    required = int((served.get("verification_window") or {}).get("required_stable_cycles", 30))
    return Window(
        served["id"], opened, required, conds,
        {r["id"]: (r["key"], USER_FOR_ROLE[r["assigned_role"]], r["kind"]) for r in served["evidence_requirements"]},
        {r["id"]: (r["key"], USER_FOR_ROLE[r["required_role"]]) for r in served["approval_requirements"]})


def newest_counted(attempts: list[Attempt], requirement: str, owner: str, step: int) -> Optional[Attempt]:
    mine = [a for a in attempts if a.requirement == requirement and a.user == owner and a.step <= step
            and not a.replay and not content_refusal(a)]
    return mine[-1] if mine else None


def ledger_problem(attempts: list[Attempt], w: Window, step: int, cycles: list[tuple[int, int]],
                   waivers_active: bool) -> Optional[str]:
    """Rule (e) and the carried-over evidence rules, from the test's own log."""
    own = [a for a in attempts if a.contract == w.contract]
    rejected = [a.step for a in own if a.status == 200 and not a.replay and not a.passing
                and a.step > w.opened and a.requirement in w.evidence]
    # A withdrawn approval (any but the quality release, which has its own rule below) is a conflict too.
    rejected += [a.step for a in own if a.status == 200 and not a.replay and not a.passing
                 and a.step > w.opened and a.requirement in w.approvals
                 and w.approvals[a.requirement][0] != "quality_release"]
    if rejected:
        after = sum(n for s, n in cycles if s > max(rejected))
        if after < w.required:
            return "a rejected result was recorded during the window, fewer cycles since"
    decisive: dict[str, Attempt] = {}
    for rid, (key, owner, _kind) in w.evidence.items():
        a = newest_counted(own, rid, owner, step)
        if a is None:
            return f"{key}: no attempt by the assigned role"
        if a.status != 200:
            return f"{key}: the newest attempt by {owner} was not recorded ({a.status} {a.code})"
        if not a.passing:
            return f"{key}: the newest recorded result is not a pass"
        decisive[key] = a
    for rid, (key, owner) in w.approvals.items():
        a = newest_counted(own, rid, owner, step)
        if a is None or a.status != 200 or not a.passing:
            return f"approval {key}: the newest attempt by {owner} is not a recorded approval"
        decisive[key] = a
    # The repair is complete when the technician's sign-off says so; evidence must describe the work after it.
    signed = [decisive[key] for key, _o, kind in w.evidence.values() if kind == "COMPLETION"]
    if signed:
        # Only cycles run after the server received the deciding sign-off count: a newer sign-off restarts them.
        after = sum(n for s, n in cycles if s > signed[0].step)
        if after < w.required:
            return "fewer cycles since the newest completion sign-off than the window requires"
        anchor = signed[0].observed
        for key, _o, kind in w.evidence.values():
            if kind != "COMPLETION" and decisive[key].observed < anchor - CLOCK_SLACK:
                return f"{key}: observed before the technician's sign-off"
    fp = next((a for k, a in decisive.items() if k == "first_piece_quality"), None)
    rel = decisive.get("quality_release")
    if fp is None or rel is None or rel.step < fp.step:
        return "the quality release predates the newest first-piece result"
    if waivers_active:
        return "a recovery-debt waiver is active"
    return None


@dataclass
class Log:
    readings: list[Reading] = field(default_factory=list)          # accepted readings only
    attempts: list[Attempt] = field(default_factory=list)
    windows: dict[str, list[Window]] = field(default_factory=dict)  # incident -> windows, oldest first
    cycles: dict[str, list[tuple[int, int]]] = field(default_factory=dict)  # incident -> [(step, cycles run)]
    waivers: dict[str, bool] = field(default_factory=dict)         # incident -> an unsettled waiver exists
    tool_calls: list[tuple[str, str, str, tuple, int]] = field(default_factory=list)  # user, tool, key, args, status
    step: int = 0


def reference_allows(log: Log, incident: str, step: int) -> tuple[bool, str]:
    """May ``incident`` close at ``step``? Necessary conditions of ADR 0006, from the log alone."""
    w = log.windows[incident][-1]
    stream = sorted((r for r in log.readings if w.opened < r.step <= step), key=lambda r: r.seq)
    origin = next((fault_key(c.fault) for c in w.conditions if c.op == "not_recur" and c.fault), "F27")
    why = (counted_run_problem(stream, w.required, w.conditions, origin)
           or ledger_problem(log.attempts, w, step, log.cycles.get(incident, []), log.waivers.get(incident, False)))
    return (why is None), (why or "allowed")


# ══ generation ═════════════════════════════════════════════════════════════════
perturbation = st.sampled_from(
    ["clean"] * 12 + [f"fault:{i}" for i in range(len(FAULTS))]
    + ["hot", "scrap_neg", "scrap_high", "vib_high", "no_vib"])
incident = st.sampled_from([A] * 3 + [B])
# Batches are either mostly clean (so a window can still close and the evidence decides) or freely perturbed.
batch = st.one_of(st.lists(perturbation, min_size=1, max_size=34),
                  st.lists(st.sampled_from(["clean"] * 30 + ["hot", "vib_high"]), min_size=1, max_size=34))
post = st.tuples(st.just("post"), st.sampled_from(["next"] * 6 + ["hole", "replay", "jump"]), batch)
advance = st.tuples(st.just("advance"), incident, st.integers(1, 40))
evidence = st.tuples(st.just("evidence"), incident, st.sampled_from([TECH, QE, SUP]),
                     st.sampled_from(["measurement", "first_piece"]), st.booleans(),
                     st.sampled_from(["ui", "tool"]), st.sampled_from([None, *KEY_POOL]),
                     st.sampled_from([False] * 4 + [True]), st.sampled_from([None, None, "before_repair", "recent"]))
sign_off = st.tuples(st.just("sign_off"), incident, st.sampled_from([TECH, TECH, SUP]),
                     st.sampled_from(["yes", "yes", "no", "text", "empty"]), st.sampled_from(["ui", "tool"]))
approval = st.tuples(st.just("approval"), incident, st.sampled_from([QE, QE, SUP]), st.booleans(),
                     st.sampled_from([None, *KEY_POOL]), st.sampled_from([False] * 4 + [True]))
waiver = st.tuples(st.just("waiver"), incident, st.sampled_from([SUP, QE, TECH]),
                   st.sampled_from(["cycle_time", "scrap", "vibration_rms", "first_piece", "stable_cycles"]))
settle = st.tuples(st.just("settle"), incident)
contingency = st.tuples(st.just("contingency"), incident, st.sampled_from(["yes", "yes", "no"]),
                        st.sampled_from(["pass", "pass", "fail", "none"]))
scenario = st.fixed_dictionaries({
    "second_incident": st.booleans(),
    "pre_batch": st.integers(0, 3),
    "actions": st.lists(st.one_of(post, post, advance, advance, evidence, sign_off, sign_off, approval, waiver,
                                  settle, contingency), min_size=2, max_size=12),
    "tail": st.sampled_from([0, 31, 31, 35]),
})


# ══ the driver ═════════════════════════════════════════════════════════════════
@contextmanager
def _demo(on: bool):
    old = os.environ.get("VRA_DEMO_MODE")
    os.environ["VRA_DEMO_MODE"] = "1" if on else "0"
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("VRA_DEMO_MODE", None)
        else:
            os.environ["VRA_DEMO_MODE"] = old


def _engine():
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)

    @event.listens_for(eng, "connect")
    def _fk(dbapi_connection, _record):  # noqa: ANN001
        cur = dbapi_connection.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    SQLModel.metadata.create_all(eng)
    from app.rag.corpus import seed_documents
    from app.seed import seed_all

    with Session(eng) as s:
        seed_all(s)
        seed_documents(s)
        s.commit()
    return eng


class Driver:
    def __init__(self, client):
        self.c = client
        self.log = Log()
        self.next_seq = 1
        self.verified: dict[str, int] = {}

    # plumbing
    def h(self, user: str) -> dict:
        return {"X-VRA-User": user}

    def ok(self, r, what: str):
        assert r.status_code == 200, f"{what}: {r.status_code} {r.text[:300]}"
        return r.json()

    def contract(self, inc: str) -> dict:
        return self.c.get(f"/api/incidents/{inc}/contract", headers=self.h(SUP)).json()

    def state(self, inc: str) -> str:
        return self.c.get(f"/api/missions/{inc}", headers=self.h(SUP)).json().get("state", "")

    def req(self, inc: str, what: str) -> Optional[tuple[str, str]]:
        """(requirement id, contract id) of the current contract's measurement, sign-off or first piece."""
        served = self.contract(inc)
        if not served or "evidence_requirements" not in served:
            return None
        for r in served["evidence_requirements"]:
            if ((what == "completion" and r["kind"] == "COMPLETION")
                    or (what == "measurement" and r["kind"] == "NUMERIC_MEASUREMENT")
                    or (what == "first_piece" and r["key"] == "first_piece_quality")):
                return r["id"], served["id"]
        return None

    def areq(self, inc: str, key: str) -> Optional[tuple[str, str]]:
        served = self.contract(inc)
        for r in (served or {}).get("approval_requirements", []):
            if r["key"] == key:
                return r["id"], served["id"]
        return None

    def tick(self) -> int:
        self.log.step += 1
        return self.log.step

    def record(self, inc, contract, rid, user, passing, r, replay=False, observed=None) -> None:
        code = r.json().get("code", "") if r.status_code != 200 else ""
        # The UI routes derive their own key: the same submission again is served as a replay, not stored.
        replay = replay or (r.status_code == 200 and r.json().get("source") == "idempotent-replay")
        self.log.attempts.append(Attempt(inc, contract, rid, self.tick(), user, passing, r.status_code,
                                         code or "", replay, observed or now()))

    def open_window(self, inc: str) -> None:
        self.log.windows.setdefault(inc, []).append(window_from_contract(self.contract(inc), self.tick()))

    # setup
    def to_monitoring(self, inc: str) -> None:
        if inc == B:
            self.ok(self.c.post("/api/alerts/ALERT-7731/triage", headers=self.h(SUP)), "triage")
            self.ok(self.c.post(f"/api/incidents/{inc}/diagnosis/accept", headers=self.h(SUP)), "accept")
        self.ok(self.c.post(f"/api/incidents/{inc}/contract/draft", headers=self.h(SUP)), "draft")
        self.ok(self.c.post(f"/api/incidents/{inc}/contract/review", headers=self.h(SUP)), "review")
        for what, body in (("completion", {"completed": True}), ("measurement", {"value_num": 3.6, "unit": "mm/s"})):
            rid, cid = self.req(inc, what)
            sent = now()
            r = self.c.post(f"/api/evidence/{rid}/submit", headers=self.h(TECH), json=body)
            self.ok(r, what)
            self.record(inc, cid, rid, TECH, True, r, observed=sent)
        rid, cid = self.areq(inc, "contract_review")
        r = self.c.post(f"/api/approvals/{rid}/decide", headers=self.h(SUP), json={"decision": "approve"})
        self.ok(r, "contract review")
        self.record(inc, cid, rid, SUP, True, r)
        self.ok(self.c.post(f"/api/incidents/{inc}/monitoring/start", headers=self.h(SUP)), "start")
        self.open_window(inc)
        rid, cid = self.req(inc, "first_piece")
        sent = now()
        r = self.c.post(f"/api/evidence/{rid}/submit", headers=self.h(QE), json={"value_text": "pass"})
        self.ok(r, "first piece")
        self.record(inc, cid, rid, QE, True, r, observed=sent)
        rid, cid = self.areq(inc, "quality_release")
        r = self.c.post(f"/api/approvals/{rid}/decide", headers=self.h(QE),
                        json={"decision": "approve", "reason": f"setup-{inc}"})
        self.ok(r, "release")
        self.record(inc, cid, rid, QE, True, r)

    # actions
    def reading(self, i: int, kind: str) -> dict:
        r = {"vibration": round(3.0 + 0.1 * (i % 5), 3), "temperature": round(75.0 - 0.1 * i, 2),
             "cycle_time": round(12.2 + 0.05 * ((i % 3) - 1), 3), "scrap_pct": 1.5}
        if kind.startswith("fault:"):
            r["fault_code"] = FAULTS[int(kind.split(":")[1])]
        elif kind == "hot":
            r["temperature"] = round(r["temperature"] + 40.0, 2)
        elif kind == "scrap_neg":
            r["scrap_pct"] = -40.0
        elif kind == "scrap_high":
            r["scrap_pct"] = 150.0
        elif kind == "vib_high":
            r["vibration"] = 6.5
        elif kind == "no_vib":
            r.pop("vibration")
        return r

    def post(self, mode: str, kinds: list[str]) -> None:
        start = {"next": self.next_seq, "hole": self.next_seq + 3, "replay": max(1, self.next_seq - 1),
                 "jump": self.next_seq + 2_000_000}[mode]
        readings = [self.reading(start + k, kind) for k, kind in enumerate(kinds)]
        r = self.c.post(f"/api/telemetry/{MACHINE}", headers=self.h(EDGE),
                        json={"sequence_start": start, "readings": readings})
        step = self.tick()
        if r.status_code == 200:
            for k, rd in enumerate(readings):
                self.log.readings.append(Reading(start + k, step, rd.get("vibration"), rd.get("temperature"),
                                                 rd.get("cycle_time"), rd.get("scrap_pct"), rd.get("fault_code")))
            self.next_seq = max(self.next_seq, start + len(readings))
        else:
            assert r.status_code in (409, 422), r.text[:300]

    def advance(self, inc: str, n: int) -> None:
        if inc not in self.log.windows:
            return
        while n > 0:
            k = min(n, 100)
            r = self.c.post(f"/api/incidents/{inc}/advance", headers=self.h(SUP), json={"n": k})
            step = self.tick()
            if r.status_code != 200:
                return
            body = r.json()
            self.log.cycles.setdefault(inc, []).append((step, len(body["cycles"])))
            if body["state"] == "VERIFIED_RECOVERY" and inc not in self.verified:
                self.verified[inc] = step
                allowed, why = reference_allows(self.log, inc, step)
                assert allowed, f"{inc} closed as VERIFIED_RECOVERY but the reference refuses: {why}"
            if body["outcome"] != "monitoring":
                return
            n -= k

    @contextmanager
    def _down(self, tool: str, on: bool):
        from app.tools import REGISTRY

        spec, orig = REGISTRY[tool], REGISTRY[tool].handler
        if on:
            def _fail(ctx):  # noqa: ANN001
                raise RuntimeError("store unavailable")
            spec.handler = _fail
        try:
            yield
        finally:
            spec.handler = orig

    def _tool(self, user: str, tool: str, key: Optional[str], args: dict):
        body = {"args": args}
        if key:
            body["idempotency_key"] = key
        frozen = tuple(sorted((k, str(v)) for k, v in args.items()))
        replay = bool(key) and any(u == user and t == tool and k == key and a == frozen and s == 200
                                   for u, t, k, a, s in self.log.tool_calls)
        r = self.c.post(f"/api/tools/{tool}", headers=self.h(user), json=body)
        if key:
            self.log.tool_calls.append((user, tool, key, frozen, r.status_code))
        return r, replay

    def evidence(self, inc: str, user: str, what: str, passing: bool, route: str, idem: Optional[str],
                 down: bool, backdate: Optional[str]) -> None:
        found = self.req(inc, what)
        if found is None:
            return
        rid, cid = found
        value = ({"value_text": "pass" if passing else "fail"} if what == "first_piece"
                 else {"value_num": 3.6 if passing else 9.9, "unit": "mm/s"})
        n = self.log.step
        sent = now()
        stamp = None
        if backdate == "before_repair":
            stamp = sent - timedelta(days=2)
        elif backdate == "recent":
            stamp = sent - timedelta(seconds=30)
        with self._down("submit_evidence", down):
            if route == "ui" and stamp is None:
                r = self.c.post(f"/api/evidence/{rid}/submit", headers=self.h(user),
                                json={**value, "source": f"attempt-{n}"})
                replay = False
            else:
                r, replay = self._tool(user, "submit_evidence", idem,
                                       {"requirement_id": rid, **value, "source": f"attempt-{n}",
                                        **({"evidence_timestamp": stamp.isoformat()} if stamp else {})})
        self.record(inc, cid, rid, user, passing, r, replay, observed=min(stamp, sent) if stamp else sent)

    def sign_off(self, inc: str, user: str, verdict: str, route: str) -> None:
        found = self.req(inc, "completion")
        if found is None:
            return
        rid, cid = found
        body = {"yes": {"completed": True}, "no": {"completed": False, "notes": "guard not refitted"},
                "text": {"value_text": "NOT completed - could not access coupling"},
                "empty": {"value_text": ""}}[verdict]
        sent = now()
        if route == "ui":
            r = self.c.post(f"/api/evidence/{rid}/submit", headers=self.h(user), json=body)
        else:
            r = self.c.post("/api/tools/submit_evidence", headers=self.h(user),
                            json={"args": {"requirement_id": rid, **body}})
        self.record(inc, cid, rid, user, verdict == "yes", r, observed=sent)

    def approval(self, inc: str, user: str, approve: bool, idem: Optional[str], down: bool) -> None:
        found = self.areq(inc, "quality_release")
        if found is None:
            return
        rid, cid = found
        decision = "approve" if approve else "reject"
        with self._down("record_human_approval", down):
            r, replay = self._tool(user, "record_human_approval", idem,
                                   {"requirement_id": rid, "decision": decision,
                                    "reason": f"attempt-{self.log.step}"})
        self.record(inc, cid, rid, user, approve, r, replay)

    def waiver(self, inc: str, user: str, key: str) -> None:
        r = self.c.post(f"/api/incidents/{inc}/recovery-debt/grant", headers=self.h(user),
                        json={"waived_condition_keys": [key], "reason": "property", "expires_in_minutes": 90})
        self.tick()
        if r.status_code == 200:
            debt = self.c.get(f"/api/incidents/{inc}/recovery-debt", headers=self.h(SUP)).json()
            if debt.get("available") and debt.get("status") in ("ACTIVE", "BREACHED"):
                self.log.waivers[inc] = True

    def settle(self, inc: str) -> None:
        r = self.c.post(f"/api/incidents/{inc}/recovery-debt/settle", headers=self.h(SUP))
        self.tick()
        if r.status_code == 200 and r.json().get("status") == "SETTLED":
            self.log.waivers[inc] = False

    def contingency(self, inc: str, sign: str, measure: str) -> None:
        if self.state(inc) != "CONTINGENCY_AWAITING_APPROVAL":
            return
        r = self.c.post(f"/api/incidents/{inc}/contingency/approve", headers=self.h(SUP))
        found = self.areq(inc, "release_contingency")
        if found is not None:
            self.record(inc, found[1], found[0], SUP, True, r)
        if r.status_code != 200:
            return
        self.sign_off(inc, TECH, sign, "ui")
        if measure != "none":
            self.evidence(inc, TECH, "measurement", measure == "pass", "ui", None, False, None)
        done = self.c.post(f"/api/incidents/{inc}/contingency/complete", headers=self.h(TECH))
        self.tick()
        if done.status_code == 200:
            self.open_window(inc)


def run_scenario(client, sc: dict) -> Driver:
    d = Driver(client)
    if sc["pre_batch"]:
        d.post("next", ["clean"] * sc["pre_batch"])
    d.to_monitoring(A)
    if sc["second_incident"]:
        d.to_monitoring(B)
    for act in sc["actions"]:
        getattr(d, act[0])(*act[1:])
    if sc["tail"]:
        d.post("next", ["clean"] * sc["tail"])
    for inc in (A, B):
        d.advance(inc, 80)
    return d


@pytest.fixture(scope="module")
def client():
    from fastapi.testclient import TestClient

    from app.main import app

    with _demo(False), TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def _bind(client) -> None:
    from app.db import get_session, session_scope
    from app.main import app
    from app.security_http import LIMITER

    eng = _engine()
    app.dependency_overrides[get_session] = lambda: (yield from session_scope(eng))
    LIMITER.reset()


_SETTINGS = dict(deadline=None, derandomize=True, database=None, phases=PHASES,
                 suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture,
                                        HealthCheck.data_too_large])


@settings(max_examples=EXAMPLES, **_SETTINGS)
@given(sc=scenario)
def test_verified_only_when_the_reference_agrees(client, sc):
    with _demo(False):
        _bind(client)
        run_scenario(client, sc)


def test_a_clean_run_verifies(client):
    """The property is not vacuous: a clean scenario closes, and the reference agrees."""
    with _demo(False):
        _bind(client)
        d = run_scenario(client, {"second_incident": True, "pre_batch": 2, "actions": [], "tail": 31})
        assert d.verified.get(A), "a clean recorded run must close"


def test_a_clean_contingency_verifies(client):
    """The second window can close too: a relapse, the contingency signed off and measured, 31 clean cycles."""
    with _demo(False):
        _bind(client)
        d = run_scenario(client, {"second_incident": False, "pre_batch": 0, "actions": [
            ("post", "next", ["clean"] * 5 + ["fault:0"]), ("advance", A, 6),
            ("contingency", A, "yes", "pass"),
            ("evidence", A, QE, "first_piece", True, "ui", None, False, None),
            ("approval", A, QE, True, None, False)], "tail": 31})
        assert d.verified.get(A), "a clean contingency must close"


# ══ uploads in demo mode ═══════════════════════════════════════════════════════
UPLOAD_HEAD = "machine_code,event_time,vibration_rms,temp_c,cycle_time_s,scrap_pct,cycle_no,fault,action,operator"
row_kind = st.sampled_from(["other_machine", "other_machine", "unnamed", "duplicate", "contradict", "fault:0",
                            "fault:1", "fault:3", "fault:5", "vib_high", "hot"])
# Mostly clean exports with a few odd rows, so a replay can close and the odd rows are what decide.
upload_rows = st.tuples(st.integers(30, 36), st.lists(st.tuples(st.integers(0, 35), row_kind), max_size=3)).map(
    lambda t: [next((k for i, k in t[1] if i == j), "clean") for j in range(t[0])])
upload_case = st.fixed_dictionaries({
    "rows": upload_rows,
    "spacing": st.sampled_from([timedelta(minutes=1)] * 6 + [timedelta(hours=6)]),
    "sign": st.sampled_from(["yes"] * 4 + ["no", "text"]),
    "measure": st.sampled_from(["pass"] * 4 + ["fail"]),
    "quality": st.sampled_from(["pass"] * 4 + ["fail", "none", "release_first"]),
})


@dataclass
class UploadRow:
    machine: str
    at: datetime
    cycle: int
    vibration: Optional[float]
    temperature: Optional[float]
    cycle_time: Optional[float]
    scrap_pct: Optional[float]
    fault_code: Optional[str]
    seq: int = 0


def build_upload(case: dict) -> tuple[str, list[UploadRow], datetime]:
    n = len(case["rows"])
    repair = now().replace(microsecond=0) - case["spacing"] * (n + 1)
    rows: list[UploadRow] = []
    for i, kind in enumerate(case["rows"], start=1):
        r = UploadRow("L4-CONV", repair + case["spacing"] * i, i, round(3.0 + 0.02 * (i % 5), 2),
                      round(64.0 - 0.3 * i, 1), round(12.2 + 0.1 * ((i % 3) - 1), 2), 1.2, None)
        if kind.startswith("fault:"):
            r.fault_code = FAULTS[int(kind.split(":")[1])]
        elif kind == "vib_high":
            r.vibration = 6.5
        elif kind == "hot":
            r.temperature = round(r.temperature + 40.0, 1)
        elif kind == "other_machine":
            r.machine = "PRESS-9"
        elif kind == "unnamed":
            r.machine = ""
        rows.append(r)
        if kind == "duplicate":
            rows.append(UploadRow(**{**r.__dict__}))
        elif kind == "contradict":
            rows.append(UploadRow(**{**r.__dict__, "vibration": 3.9}))

    def line(r: UploadRow) -> str:
        cells = [r.machine, r.at.isoformat(), r.vibration, r.temperature, r.cycle_time, r.scrap_pct, r.cycle,
                 r.fault_code or "", "", "A.Ortiz"]
        return ",".join("" if v is None else str(v) for v in cells)

    text = [UPLOAD_HEAD, f"L4-CONV,{(repair - timedelta(minutes=5)).isoformat()},7.4,84.0,14.8,4.8,,F27,,A.Ortiz",
            f"L4-CONV,{repair.isoformat()},,,,,,,coupling_alignment,A.Ortiz"]
    text += [line(r) for r in rows]
    return "\n".join(text) + "\n", rows, repair


def upload_reference(rows: list[UploadRow], repair: datetime, served: dict, evidence_ok: bool,
                     at: datetime) -> tuple[bool, str]:
    """May a mission made from this export close? The rows are what the test wrote, not what the server read."""
    if any(r.machine != "L4-CONV" for r in rows):
        return False, "a row does not name the mission's machine"
    after = [r for r in rows if r.at > repair]
    if any(at - r.at > timedelta(days=7) for r in after):
        return False, "a replayed reading is more than seven days old"
    distinct: dict[tuple, UploadRow] = {}
    for r in after:
        key = (r.at, r.cycle)
        prior = distinct.get(key)
        if prior is not None and (prior.vibration, prior.temperature, prior.cycle_time, prior.scrap_pct,
                                  prior.fault_code) != (r.vibration, r.temperature, r.cycle_time, r.scrap_pct,
                                                        r.fault_code):
            return False, "the export contradicts itself"
        distinct[key] = r
    stream = sorted(distinct.values(), key=lambda r: (r.at, r.cycle))
    for i, r in enumerate(stream, start=1):
        r.seq = i
    w = window_from_contract(served, 0)
    origin = next((fault_key(c.fault) for c in w.conditions if c.op == "not_recur" and c.fault), "F27")
    why = counted_run_problem(stream, w.required, w.conditions, origin)
    if why:
        return False, why
    if not evidence_ok:
        return False, "the sign-off, the measurement, the first piece or the release is missing or not a pass"
    return True, "allowed"


@settings(max_examples=UPLOAD_EXAMPLES, **_SETTINGS)
@given(case=upload_case)
def test_an_upload_verifies_only_when_the_reference_agrees(client, case):
    with _demo(True):
        _bind(client)
        c = client
        content, rows, repair = build_upload(case)
        made = c.post("/api/intake/create-mission", headers={"X-VRA-User": SUP},
                      json={"filename": "property.csv", "content": content}).json()
        if not made.get("created"):
            return
        inc = made["incident_id"]
        first = c.post(f"/api/intake/missions/{inc}/run-verification", headers={"X-VRA-User": SUP}).json()
        if first.get("outcome") != "awaiting_evidence":
            return
        d = Driver(c)
        sign = {"yes": {"completed": True}, "no": {"completed": False},
                "text": {"value_text": "NOT completed"}}[case["sign"]]
        statuses = []
        rid, _cid = d.req(inc, "completion")
        statuses.append(c.post(f"/api/evidence/{rid}/submit", headers=d.h(TECH), json=sign))
        rid, _cid = d.req(inc, "measurement")
        statuses.append(c.post(f"/api/evidence/{rid}/submit", headers=d.h(TECH),
                               json={"value_num": 3.6 if case["measure"] == "pass" else 9.9, "unit": "mm/s"}))
        fp_rid, _ = d.req(inc, "first_piece")
        rel_rid, _ = d.areq(inc, "quality_release")
        q = case["quality"]
        if q == "release_first":
            c.post(f"/api/approvals/{rel_rid}/decide", headers=d.h(QE), json={"decision": "approve"})
            c.post(f"/api/evidence/{fp_rid}/submit", headers=d.h(QE), json={"value_text": "pass"})
        elif q != "none":
            statuses.append(c.post(f"/api/evidence/{fp_rid}/submit", headers=d.h(QE), json={"value_text": q}))
            statuses.append(c.post(f"/api/approvals/{rel_rid}/decide", headers=d.h(QE),
                                   json={"decision": "approve"}))
        served = d.contract(inc)
        c.post(f"/api/intake/missions/{inc}/run-verification", headers={"X-VRA-User": SUP})
        if d.state(inc) != "VERIFIED_RECOVERY":
            return
        evidence_ok = (case["sign"] == "yes" and case["measure"] == "pass" and q == "pass"
                       and all(r.status_code == 200 for r in statuses))
        allowed, why = upload_reference(rows, repair, served, evidence_ok, now())
        assert allowed, f"{inc} closed as VERIFIED_RECOVERY from an upload but the reference refuses: {why}"


def test_a_clean_upload_verifies(client):
    """The upload property is not vacuous: a clean recent export with every piece of evidence closes."""
    with _demo(True):
        _bind(client)
        case = {"rows": ["clean"] * 32, "spacing": timedelta(minutes=1), "sign": "yes", "measure": "pass",
                "quality": "pass"}
        content, rows, repair = build_upload(case)
        made = client.post("/api/intake/create-mission", headers={"X-VRA-User": SUP},
                           json={"filename": "clean.csv", "content": content}).json()
        assert made.get("created"), made
        inc = made["incident_id"]
        client.post(f"/api/intake/missions/{inc}/run-verification", headers={"X-VRA-User": SUP})
        d = Driver(client)
        for what, body, user in (("completion", {"completed": True}, TECH), ("measurement", {"value_num": 3.6, "unit": "mm/s"}, TECH),
                                 ("first_piece", {"value_text": "pass"}, QE)):
            rid, _ = d.req(inc, what)
            d.ok(client.post(f"/api/evidence/{rid}/submit", headers=d.h(user), json=body), what)
        rid, _ = d.areq(inc, "quality_release")
        d.ok(client.post(f"/api/approvals/{rid}/decide", headers=d.h(QE), json={"decision": "approve"}), "release")
        client.post(f"/api/intake/missions/{inc}/run-verification", headers={"X-VRA-User": SUP})
        assert d.state(inc) == "VERIFIED_RECOVERY"
        assert upload_reference(rows, repair, d.contract(inc), True, now())[0]
