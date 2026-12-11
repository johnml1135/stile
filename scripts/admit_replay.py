#!/usr/bin/env python3
"""Replay the admit decision log and the load samples against candidate load gates (issue 35).

    python3 scripts/admit_replay.py <state>/admit/decisions.jsonl <state>/load/samples.jsonl [--limit 50] [--hold 600]

Model: the askers are the runs in the decision log (first refusal = arrival, then a poll every POLL_S until granted, or
CAP_S); every grant adds its jobs as load for --hold seconds, shown in load1 through a 60 s exponential average. The load
nobody asked for is what is left of the sampled load1 after the observed grants' modelled load is taken off, so the replay
of today's gate reproduces the log by construction and a different gate changes only what asks do. Rough: one load unit
per job, one hold time for every job."""
from __future__ import annotations

import argparse
import bisect
import collections
import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from stile import jsonlog, ticket  # noqa: E402

POLL_S = 16
CAP_S = 3600
GRANT_INTERVAL_S = 15
SIZES = ((1, 2), (3, 4), (5, 8), (9, 12), (13, 99))


def load_askers(decisions: list[dict]) -> list[dict]:
    runs: dict[tuple, dict] = {}
    askers = []
    for x in sorted(decisions, key=lambda x: x["time"]):
        key = (x["cwd"], x.get("caller_cmd", ""), x["jobs"])
        factor = 2.0 if x["kind"] in ("seed", "release-blocker") else 1.0
        if not x["start"]:
            runs.setdefault(key, {"t": x["time"], "jobs": x["jobs"], "factor": factor, "obs": None, "key": len(askers) + len(runs)})
        else:
            a = runs.pop(key, None) or {"t": x["time"], "jobs": x["jobs"], "factor": factor, "key": 0}
            a["obs"] = x["time"]
            askers.append(a)
    askers += [dict(a, obs=None) for a in runs.values()]
    askers.sort(key=lambda a: a["t"])
    for i, a in enumerate(askers):
        a["key"] = f"a{i}"
    return askers


def simulate(gate: str, askers: list[dict], samples: list[dict], t0: int, t1: int, limit: float, hold: float,
             relax: float, lag: float, fit: float, reserve: float, ramp: bool, unit: float = 1.0, tau: float = 60.0) -> dict:
    ts = [s["time"] for s in samples]
    obs_load = []
    for t in range(t0, t1):
        i = min(max(bisect.bisect_left(ts, t), 1), len(ts) - 1)
        a, b = samples[i - 1], samples[i]
        w = 0.0 if b["time"] == a["time"] else min(max((t - a["time"]) / (b["time"] - a["time"]), 0.0), 1.0)
        obs_load.append(a["load1"] + w * (b["load1"] - a["load1"]))
    n = t1 - t0

    def model(starts):  # EMA of the held jobs
        step = [0.0] * (n + 1)
        for t, j in starts:
            lo, hi = int(t) - t0, int(t + hold) - t0
            if 0 <= lo < n:
                step[lo] += j * unit
            if 0 <= hi < n:
                step[hi] -= j * unit
        out, s, e = [], 0.0, 0.0
        for k in range(n):
            s += step[k]
            e += (s - e) / tau
            out.append(e)
        return out
    obs_grants = [(a["obs"], a["jobs"]) for a in askers if a["obs"] is not None]
    bg = [max(o - m, 0.0) for o, m in zip(obs_load, model(obs_grants))]

    pending = sorted((a for a in askers if t0 <= a["t"] < t1), key=lambda a: a["t"])
    waiting: dict[str, dict] = {}
    tickets: dict[str, ticket.Ticket] = {}
    grants: list[tuple[float, int, str]] = []
    step, s, e, last_grant = [0.0] * (n + 1), 0.0, 0.0, -1e9
    next_poll: dict[str, float] = {}
    res = []
    over = 0
    loads = []
    idx = 0
    for k in range(n):
        t = t0 + k
        s += step[k]
        e += (s - e) / tau
        load1 = bg[k] + e
        loads.append(load1)
        over += load1 > limit
        while idx < len(pending) and pending[idx]["t"] < t + 1:
            a = pending[idx]
            idx += 1
            waiting[a["key"]] = a
            next_poll[a["key"]] = a["t"]
        for key in [q for q, at in next_poll.items() if at < t + 1]:
            a = waiting[key]
            ceiling = limit * a["factor"]
            first = a["t"]
            ok, need = True, 0.0
            if gate == "today":
                ok = load1 <= ceiling and t - last_grant >= GRANT_INTERVAL_S
            else:
                proj = load1 + ticket.unshown_jobs([(g[0], g[1]) for g in grants], t, lag)
                if gate == "proj":
                    ok = proj + a["jobs"] * fit <= ceiling
                else:
                    mine = tickets.get(key)
                    others = [q for q in tickets.values() if q.key != key]
                    head = ticket.head_of(others, mine) if mine else ticket.head_of(others, None)
                    me = mine or ticket.Ticket(key, 0, round(a["jobs"] * fit), t, t)
                    room = ticket.load_room(a["jobs"] * fit, mine, head, t, reserve_after=reserve, relax=relax, ramp=ramp)
                    ok = proj + room <= ceiling
                    if not ok and mine is None:
                        tickets[key] = ticket.Ticket(key, 0, int(round(a["jobs"] * fit)) or 1, t, t)
            if ok:
                tickets.pop(key, None)
                res.append({"jobs": a["jobs"], "wait": t - first, "granted": True, "polls": a.get("polls", 0) + 1})
                grants.append((t, a["jobs"], key))
                lo, hi = k + 1, min(k + 1 + int(hold), n)
                step[lo] += a["jobs"] * unit
                step[hi] -= a["jobs"] * unit
                last_grant = t
                del waiting[key], next_poll[key]
            else:
                a["polls"] = a.get("polls", 0) + 1
                if t - first >= CAP_S:
                    tickets.pop(key, None)
                    res.append({"jobs": a["jobs"], "wait": t - first, "granted": False, "polls": a["polls"]})
                    del waiting[key], next_poll[key]
                else:
                    next_poll[key] = t + POLL_S
        grants = [g for g in grants if t - g[0] < max(lag, 1)]
    for key, a in waiting.items():
        res.append({"jobs": a["jobs"], "wait": t1 - a["t"], "granted": False, "polls": a.get("polls", 0), "open": True})
    loads.sort()
    return {"floor": 100.0 * sum(1 for b in bg if b > limit) / n, "res": res, "over_pct": 100.0 * over / n, "mean": sum(loads) / n, "p95": loads[int(n * 0.95)], "excess": sum(max(x - limit, 0) for x in loads) / n,
            "peak": loads[-1]}


def pct(v: list[float], q: float) -> float:
    v = sorted(v)
    return v[min(int(len(v) * q), len(v) - 1)] if v else float("nan")


def report(name: str, r: dict, starve_s: float = 1800) -> list[str]:
    res = r["res"]
    refused = sum(x["polls"] - (1 if x["granted"] else 0) for x in res)
    polls = sum(x["polls"] for x in res)
    lines = [f"## {name}: refusal share {100 * refused / max(polls, 1):.0f}% of {polls} polls; "
             f"load1 over the limit {r['over_pct']:.1f}% of the time (outside load alone is over {r['floor']:.0f}% of the time; mean excess over the limit {r['excess']:.1f}, mean {r['mean']:.0f}, p95 {r['p95']:.0f}, peak {r['peak']:.0f})",
             "| jobs | asks | granted | wait median s | wait p90 s | wait max s | starved (not granted in 30 min) |",
             "|---|---|---|---|---|---|---|"]
    for lo, hi in SIZES:
        g = [x for x in res if lo <= x["jobs"] <= hi]
        if not g:
            continue
        w = [x["wait"] for x in g if x["granted"]]
        starved = sum(1 for x in g if (not x["granted"] and x["wait"] >= starve_s) or (x["granted"] and x["wait"] >= starve_s))
        lines.append(f"| {lo}-{hi if hi < 99 else '+'} | {len(g)} | {len(w)} | {pct(w, .5):.0f} | {pct(w, .9):.0f} | "
                     f"{max(w, default=float('nan')):.0f} | {starved} |")
    return lines


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("decisions")
    ap.add_argument("samples")
    ap.add_argument("--limit", type=float, default=50)
    ap.add_argument("--hold", type=float, default=600)
    ap.add_argument("--unit", type=float, default=1.0)
    ap.add_argument("--only", default="")
    a = ap.parse_args()
    dec = list(jsonlog.read(a.decisions))
    samples = sorted((x for x in jsonlog.read(a.samples) if "load1" in x), key=lambda x: x["time"])
    askers = load_askers(dec)
    t0 = int(max(samples[0]["time"], min(x["time"] for x in dec))) + 1
    t1 = int(min(samples[-1]["time"], max(x["time"] for x in dec)))
    print(f"window {(t1 - t0) / 3600:.1f} h, {len([x for x in askers if t0 <= x['t'] < t1])} asks, hold {a.hold:g} s, limit {a.limit:g}")
    variants = (
        ("today (load1 <= limit, 15 s interval)", "today", 0, 60, 1, 0, False),
        ("projected only (load1 + unshown grants + jobs <= limit)", "proj", 0, 60, 1, 0, False),
        ("FIFO ticket + projection, no relaxation", "ticket", 0, 60, 1, 0, False),
        ("FIFO ticket + projection + step relax 300 s (the issue)", "ticket", 300, 60, 1, 0, False),
        ("step relax 300 s, no reservation", "ticket", 300, 60, 1, 1e9, False),
        ("ramp 300 s (own jobs count 100% -> 0%), FIFO reservation", "ticket", 300, 60, 1, 0, True),
        ("ramp 300 s, reserve after head waited 120 s", "ticket", 300, 60, 1, 120, True),
        ("ramp 300 s, no reservation", "ticket", 300, 60, 1, 1e9, True),
        ("ramp 600 s, FIFO reservation", "ticket", 600, 60, 1, 0, True),
        ("ramp 180 s, FIFO reservation", "ticket", 180, 60, 1, 0, True),
        ("ramp 300 s, FIFO, projection lag 120 s", "ticket", 300, 120, 1, 0, True),
        ("ramp 300 s to a floor of 50% of the jobs, FIFO", "ticket", 300, 60, 1, 0, True, 0.5),
        ("ramp 300 s to a floor of 25% of the jobs, FIFO", "ticket", 300, 60, 1, 0, True, 0.25),
        ("ramp 600 s to a floor of 50% of the jobs, FIFO", "ticket", 600, 60, 1, 0, True, 0.5))
    for name, gate, relax, lag, fit, reserve, ramp, *fl in variants:
        ticket.FLOOR = fl[0] if fl else 0.0
        if a.only and a.only not in gate + name:
            continue
        r = simulate(gate, askers, samples, t0, t1, a.limit, a.hold, relax, lag, fit, reserve, ramp, a.unit)
        print("\n".join(report(name, r)) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
