"""stile load: the machine's load over time (issue 34). `load sample` appends one reading to <state>/load/samples.jsonl
(a systemd timer runs it every minute): the 1/5/15-minute load, the jobs held by admit leases, and the busiest processes
that no admit lease covers, which is who loads the machine without asking. `load report` reads the samples back."""
from __future__ import annotations

import argparse
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from . import admit, cli, jsonlog, promfiles
from .errors import Usage
from .machine import Machine, Placement
from .paths import paths_for

SAMPLES_FILE = "samples.jsonl"
TOP_UNCOUNTED = 5
MIN_CPU_PCT = 5.0  # below this a process is housekeeping, not load
SAMPLE_SECONDS = 1.0


def samples_path(p: Placement) -> str:
    return os.path.join(paths_for(p, os.environ).state, "load", SAMPLES_FILE)


@dataclass(frozen=True, slots=True)
class Proc:
    name: str
    ppid: int
    ticks: int  # utime + stime
    cticks: int = 0  # cutime + cstime: children it already waited for


def snapshot() -> dict[int, Proc]:
    """Every readable process: name, parent and CPU ticks (Linux /proc)."""
    procs: dict[int, Proc] = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            text = admit._read(f"/proc/{entry}/stat")
            name, ticks = admit.parse_stat(text)
            f = text.rpartition(")")[2].split()
            ppid, cticks = int(f[1]), int(f[13]) + int(f[14])
        except (OSError, ValueError, IndexError):
            continue
        procs[int(entry)] = Proc(name, ppid, ticks, cticks)
    return procs


def _cwd_of(pid: int) -> str:
    try:
        return os.readlink(f"/proc/{pid}/cwd")
    except OSError:
        return ""


def uncounted_top(before: Mapping[int, Proc], after: Mapping[int, Proc], seconds: float, clk_tck: int,
                  holders: set[int], *, skip: set[int] = frozenset(), cwd_of: Callable[[int], str] = _cwd_of,
                  limit: int = TOP_UNCOUNTED) -> list[dict]:
    """The `limit` busiest processes (CPU over the window, % of one core) that are neither a lease holder nor under
    one, nor in `skip`. A process that left or appeared between the samples is not measured."""
    ppid_of = lambda pid: after[pid].ppid if pid in after else None  # noqa: E731
    rows = []
    for pid, proc in after.items():
        if pid not in before or pid in skip:
            continue
        pct = 100.0 * (proc.ticks - before[pid].ticks) / (seconds * clk_tck)
        if pct < MIN_CPU_PCT:
            continue
        if holders and admit._holder_of(pid, holders, ppid_of) is not None:
            continue
        rows.append((pct, pid, proc.name))
    rows.sort(key=lambda r: (-r[0], r[1]))
    return [{"name": n, "pid": pid, "cpu_pct": round(pct, 1), "cwd": cwd_of(pid)} for pct, pid, n in rows[:limit]]


def take_sample(p: Placement, *, now: float | None = None, state_dir: str | None = None,
                avgs: tuple[float, float, float] | None = None, snap: Callable[[], dict[int, Proc]] = snapshot,
                sleep: Callable[[float], None] = time.sleep, clk_tck: int | None = None,
                lease_prev: Mapping[str, list[float]] | None = None) -> dict | None:
    """One reading; None where the load average cannot be read (nothing to say)."""
    avgs = avgs or admit.load_averages()
    if avgs is None:
        return None
    leases, _ = admit.read_leases(state_dir or admit._admit_dir(p), prune=False)
    before = snap()
    sleep(SAMPLE_SECONDS)
    after = snap()
    top = uncounted_top(before, after, SAMPLE_SECONDS, clk_tck or os.sysconf("SC_CLK_TCK"),
                        {x.pid for x in leases}, skip={os.getpid()})
    tck = clk_tck or os.sysconf("SC_CLK_TCK")
    t = time.time() if now is None else now
    use, lease_state = promfiles.lease_use(leases, after, lease_prev or {}, t, tck)
    return {"time": round(t, 3), "placement": p, "load1": avgs[0], "load5": avgs[1],
            "load15": avgs[2], "cores": os.cpu_count() or 1, "lease_jobs": sum(x.jobs for x in leases),
            "uncounted": top, "lease_use": use, "lease_state": lease_state}


def cmd_sample(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    if p != "wsl":
        return {"placement": p, "sampled": False, "text": "no load average here; nothing sampled"}
    state = paths_for(p, os.environ).state
    prev = promfiles.read_lease_state(state)
    s = take_sample(p, lease_prev=prev)
    if s is None:
        return {"placement": p, "sampled": False, "text": "load average not readable; nothing sampled"}
    path = samples_path(p)
    promfiles.sweep_admit(state)  # a waiting ask whose asker is gone must not stay in the waiting gauge
    promfiles.write_leases(state, s.pop("lease_use", []))
    promfiles.save_lease_state(state, s.pop("lease_state", {}))
    jsonlog.append(path, s)
    return {"placement": p, "sampled": True, "sample": s,
            "text": f"load {s['load1']:g} {s['load5']:g} {s['load15']:g}, {s['lease_jobs']} leased jobs, "
                    f"{len(s['uncounted'])} uncounted busy"}


_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_since(text: str) -> float:
    """Seconds in `24h`, `90m`, `2d` or `30s`."""
    t = text.strip().lower()
    if len(t) < 2 or t[-1] not in _UNITS or not t[:-1].isdigit() or int(t[:-1]) == 0:
        raise Usage(f"--since wants a number and a unit s, m, h or d (e.g. 24h); got {text!r}")
    return int(t[:-1]) * _UNITS[t[-1]]


def build_report(samples: list[dict], per_core: float, *, since_s: float, decisions: list[dict] | None = None) -> dict:
    """Per average (1, 5, 15 min): peak, and the share of samples whose value was over per_core x cores; the processes
    most often busy outside every lease; the admit answers over the same window."""
    rows: dict[str, dict] = {}
    for key, label in (("load1", "1 min"), ("load5", "5 min"), ("load15", "15 min")):
        vals = [(x[key], per_core * x.get("cores", 1)) for x in samples if isinstance(x.get(key), (int, float))]
        over = sum(1 for v, lim in vals if v > lim)
        rows[label] = {"peak": max((v for v, _ in vals), default=None),
                       "limit": vals[-1][1] if vals else None,
                       "over_pct": round(100.0 * over / len(vals), 1) if vals else None}
    agg: dict[str, dict] = {}
    for x in samples:
        for u in x.get("uncounted", []):
            a = agg.setdefault(u["name"], {"name": u["name"], "samples": 0, "cpu_sum": 0.0, "cpu_max": 0.0, "cwd": ""})
            a["samples"] += 1
            a["cpu_sum"] += u["cpu_pct"]
            if u["cpu_pct"] >= a["cpu_max"]:
                a["cpu_max"], a["cwd"] = u["cpu_pct"], u.get("cwd", "")
    top = sorted(agg.values(), key=lambda a: (-a["cpu_sum"], a["name"]))[:TOP_UNCOUNTED]
    uncounted = [{"name": a["name"], "samples": a["samples"], "avg_cpu_pct": round(a["cpu_sum"] / a["samples"], 1),
                  "max_cpu_pct": a["cpu_max"], "cwd": a["cwd"]} for a in top]
    d = decisions or []
    return {"since_s": since_s, "samples": len(samples), "load": rows, "uncounted": uncounted,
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
    if r["uncounted"]:
        lines.append("busiest processes no admit lease covers (by CPU summed over samples):")
        lines += [f"  {u['name']}: in {u['samples']} samples, avg {u['avg_cpu_pct']:g}%, max {u['max_cpu_pct']:g}% of a core"
                  f"{', in ' + u['cwd'] if u['cwd'] else ''}" for u in r["uncounted"]]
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
