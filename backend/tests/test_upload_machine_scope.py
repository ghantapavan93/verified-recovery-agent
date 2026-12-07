"""An uploaded export verifies one machine: every row has to name it, and every replayed reading is recent.

Readings from another asset (or rows that name none) must never be replayed as this machine's cycles: in demo
mode uploaded cycles count toward closure. An export spread over weeks cannot stand in for how the machine
runs now, even when its newest reading is recent.
"""

from __future__ import annotations

from datetime import timedelta

from fastapi.testclient import TestClient
from sqlmodel import Session

from app.domain.base import utcnow

SUP = "s.vega"
HEAD = "machine_code,event_time,vibration_rms,temp_c,cycle_time_s,scrap_pct,cycle_no,fault,action,operator"


def post(c: TestClient, path: str, **kw):
    return c.post(path, headers={"X-VRA-User": SUP}, **kw)


def _export(machine_for_cycle=lambda c: "L4-CONV", n: int = 35, step=timedelta(minutes=1)) -> str:
    now = utcnow().replace(microsecond=0)
    rep = now - step * (n + 2)
    rows = [HEAD,
            f"L4-CONV,{(rep - timedelta(minutes=5)).isoformat()},7.4,84.0,14.8,4.8,,F27,,A.Ortiz",
            f"L4-CONV,{rep.isoformat()},,,,,,,coupling_alignment,A.Ortiz"]
    for cyc in range(1, n + 1):
        t = (rep + step * cyc).isoformat()
        rows.append(f"{machine_for_cycle(cyc)},{t},{3.0 + 0.02 * (cyc % 5):.2f},{64 - 0.3 * cyc:.1f},"
                    f"{12.2 + 0.1 * ((cyc % 3) - 1):.2f},1.2,{cyc},,,A.Ortiz")
    return "\n".join(rows) + "\n"


def test_an_upload_whose_rows_name_another_machine_is_refused(real_client):
    """The first rows name L4-CONV; the 35 post-repair readings came from a press."""
    r = post(real_client, "/api/intake/create-mission",
             json={"filename": "mixed.csv", "content": _export(lambda c: "PRESS-9")})
    out = r.json()
    assert r.status_code == 200 and out.get("created") is False, out
    assert "PRESS-9" in out["reason"] and "L4-CONV" in out["reason"]


def test_one_row_from_another_machine_is_enough_to_refuse(real_client):
    r = post(real_client, "/api/intake/create-mission",
             json={"filename": "one-stray.csv", "content": _export(lambda c: "PRESS-9" if c == 20 else "L4-CONV")})
    assert r.json().get("created") is False, r.json()


def test_rows_that_name_no_machine_are_refused(real_client):
    r = post(real_client, "/api/intake/create-mission",
             json={"filename": "unnamed.csv", "content": _export(lambda c: "" if c > 10 else "L4-CONV")})
    out = r.json()
    assert out.get("created") is False, out
    assert "do not say which machine" in out["reason"]


def test_a_single_machine_export_is_still_accepted(real_client):
    r = post(real_client, "/api/intake/create-mission", json={"filename": "clean.csv", "content": _export()})
    assert r.json().get("created") is True, r.json()


def test_an_export_spread_over_weeks_is_refused_even_with_a_recent_newest_reading(session: Session):
    """35 daily readings: the newest a day old, the oldest five weeks old."""
    from app.services.uploaded_verification import timeline_problem

    now = utcnow().replace(microsecond=0)
    repair = now - timedelta(days=36)
    after = [{"at": (repair + timedelta(days=d)).isoformat(), "cycle": d, "vibration": 3.0} for d in range(1, 36)]
    problem = timeline_problem(after, repair, now)
    assert problem is not None and "oldest" in problem, problem
