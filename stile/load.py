"""stile load: the machine's load over time (issue 34). `load sample` appends one reading to <state>/load/samples.jsonl
(a systemd timer runs it every minute): the 1/5/15-minute load. `load report` reads the samples back with the admit
answers of the same window."""
from __future__ import annotations

import argparse
import os
import time

from . import admit, cli, jsonlog, promfiles
from .errors import Usage
from .machine import Machine, Placement
from .paths import paths_for

SAMPLES_FILE = "samples.jsonl"


def samples_path(p: Placement) -> str:
    return os.path.join(paths_for(p, os.environ).state, "load", SAMPLES_FILE)


def take_sample(p: Placement, *, now: float | None = None, avgs: tuple[float, float, float] | None = None) -> dict | None:
    """One reading; None where the load average cannot be read (nothing to say)."""
    avgs = avgs or admit.load_averages()
    if avgs is None:
        return None
    t = time.time() if now is None else now
    return {"time": round(t, 3), "placement": p, "load1": avgs[0], "load5": avgs[1], "load15": avgs[2],
            "cores": os.cpu_count() or 1}


def cmd_sample(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    if p != "wsl":
        return {"placement": p, "sampled": False, "text": "no load average here; nothing sampled"}
    state = paths_for(p, os.environ).state
    s = take_sample(p)
    if s is None:
        return {"placement": p, "sampled": False, "text": "load average not readable; nothing sampled"}
    path = samples_path(p)
    promfiles.sweep_admit(state)  # a waiting ask whose asker is gone must not stay in the waiting gauge
    jsonlog.append(path, s)
    return {"placement": p, "sampled": True, "sample": s,
            "text": f"load {s['load1']:g} {s['load5']:g} {s['load15']:g}"}


_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_since(text: str) -> float:
    """Seconds in `24h`, `90m`, `2d` or `30s`."""
    t = text.strip().lower()
    if len(t) < 2 or t[-1] not in _UNITS or not t[:-1].isdigit() or int(t[:-1]) == 0:
        raise Usage(f"--since wants a number and a unit s, m, h or d (e.g. 24h); got {text!r}")
    return int(t[:-1]) * _UNITS[t[-1]]


def build_report(samples: list[dict], per_core: float, *, since_s: float, decisions: list[dict] | None = None) -> dict:
    """Per average (1, 5, 15 min): peak, and the share of samples whose value was over per_core x cores; the admit
    answers over the same window."""
    rows: dict[str, dict] = {}
    for key, label in (("load1", "1 min"), ("load5", "5 min"), ("load15", "15 min")):
        vals = [(x[key], per_core * x.get("cores", 1)) for x in samples if isinstance(x.get(key), (int, float))]
        over = sum(1 for v, lim in vals if v > lim)
        rows[label] = {"peak": max((v for v, _ in vals), default=None),
                       "limit": vals[-1][1] if vals else None,
                       "over_pct": round(100.0 * over / len(vals), 1) if vals else None}
    d = decisions or []
    return {"since_s": since_s, "samples": len(samples), "load": rows,
            "decisions": {"grants": sum(1 for x in d if x.get("start")),
                          "refusals": sum(x.get("count", 1) for x in d if not x.get("start"))}}


def report_text(r: dict) -> str:
    if not r["samples"]:
        return "no load samples in this window (is the stile-load timer running? stile install)"
    lines = [f"load over the last {r['since_s'] / 3600:g} h, {r['samples']} samples"]
    for label, row in r["load"].items():
        lines.append(f"  {label:>6}: peak {row['peak']:g}, over the limit {row['limit']:g} for {row['over_pct']:g}% of samples")
    lines.append(f"admit answers: {r['decisions']['grants']} granted, {r['decisions']['refusals']} refused")
    for what, first in r.get("truncated", {}).items():
        lines.append(f"warning: the {what} log was cut by rotation; it starts {time.strftime('%Y-%m-%d %H:%M', time.localtime(first))}, "
                     f"after the start of this window")
    return "\n".join(lines)


def _report_args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("--since", default="24h", help="the window, a number and s, m, h or d (default 24h)")


def cmd_report(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    since_s = parse_since(args.since)
    t0 = time.time() - since_s
    samples = [x for x in jsonlog.read(samples_path(p)) if x.get("time", 0) >= t0]
    d = admit._admit_dir(p)
    dpath = os.path.join(d, admit.DECISIONS_FILE)
    decisions = [x for x in [*jsonlog.read(dpath), *admit.pending_entries(d)] if x.get("last_time", x.get("time", 0)) >= t0]
    r = build_report(samples, m.placements[p].admit.load_per_core, since_s=since_s, decisions=decisions)
    r["truncated"] = {k: v for k, v in (("samples", jsonlog.truncated_before(samples_path(p), t0)),
                                       ("decisions", jsonlog.truncated_before(dpath, t0))) if v is not None}
    return dict(r, placement=p, text=report_text(r))


cli.register("load report", _report_args, cmd_report, read_only=True)
cli.register("load sample", lambda sub: None, cmd_sample)
