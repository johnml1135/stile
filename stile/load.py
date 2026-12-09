"""stile load: the machine's load over time (issue 34). `load sample` appends one reading to <state>/load/samples.jsonl
(a systemd timer runs it every minute): the 1/5/15-minute load, the jobs held by admit leases, and the busiest processes
that no admit lease covers, which is who loads the machine without asking. `load report` reads the samples back."""
from __future__ import annotations

import argparse
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from . import admit, cli, jsonlog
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


def snapshot() -> dict[int, Proc]:
    """Every readable process: name, parent and CPU ticks (Linux /proc)."""
    procs: dict[int, Proc] = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            text = admit._read(f"/proc/{entry}/stat")
            name, ticks = admit.parse_stat(text)
            ppid = int(text.rpartition(")")[2].split()[1])
        except (OSError, ValueError, IndexError):
            continue
        procs[int(entry)] = Proc(name, ppid, ticks)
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
                sleep: Callable[[float], None] = time.sleep, clk_tck: int | None = None) -> dict | None:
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
    return {"time": round(time.time() if now is None else now, 3), "placement": p, "load1": avgs[0], "load5": avgs[1],
            "load15": avgs[2], "cores": os.cpu_count() or 1, "lease_jobs": sum(x.jobs for x in leases),
            "uncounted": top}


def cmd_sample(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    if p != "wsl":
        return {"placement": p, "sampled": False, "text": "no load average here; nothing sampled"}
    s = take_sample(p)
    if s is None:
        return {"placement": p, "sampled": False, "text": "load average not readable; nothing sampled"}
    path = samples_path(p)
    jsonlog.append(path, s)
    return {"placement": p, "sampled": True, "sample": s,
            "text": f"load {s['load1']:g} {s['load5']:g} {s['load15']:g}, {s['lease_jobs']} leased jobs, "
                    f"{len(s['uncounted'])} uncounted busy"}


cli.register("load sample", lambda sub: None, cmd_sample)
