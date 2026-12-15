"""stile admit: may a build start on this placement (spec 4.4.12). `decide` is pure; `gather` reads through
injectable readers, so tests never touch /proc, the disks or the process list."""
from __future__ import annotations

import argparse
import contextlib
import dataclasses
import json
import math
import os
import shutil
import subprocess
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass

from . import cli, jsonlog, promfiles, spawn, ticket
from .errors import Usage
from .machine import AdmitFacts, DiskFact, Machine, Placement
from .paths import paths_for

_GIB = 1024 ** 3
_L_JOBS = frozenset(n.lower() for n in ("dotnet", "MSBuild", "cargo", "rustc", "cc1", "cc1plus", "ld", "node", "npm"))
_W_JOBS = frozenset(n.lower() for n in ("MSBuild.exe", "dotnet.exe", "cargo.exe", "rustc.exe", "cl.exe", "link.exe",
                                        "node.exe"))


@dataclass(frozen=True, slots=True)
class AdmitReading:
    mem_available_gb: float
    mem_total_gb: float
    load1: float | None
    cores: int
    disks_free_gb: Mapping[str, float | None]
    build_jobs: int
    readonly_root: bool
    holders: tuple[tuple[int, str], ...] = ()  # (pid, name) of the counted build jobs, busiest first
    leased_jobs: int = 0  # jobs held by live leases (other holders)
    busy_pids: tuple[int, ...] = ()  # every counted busy job (holders is only the top few), for attributing them to leases
    committed_jobs: int | None = None  # jobs counted against max_jobs once leases are known; None: no lease data, build_jobs
    since_grant_s: float | None = None  # seconds since the newest grant (lease or plain); None when there is none
    last_grant_jobs: int | None = None  # jobs of that grant, for scaling the grant interval
    recent_grant_jobs: int = 0  # jobs of other holders' leases granted within LOAD_LAG_S, which load1 may not show yet (logged, not gated on)
    load5: float | None = None  # the 5- and 15-minute load averages (Linux only), for the decision log
    load15: float | None = None
    cpu_some10: float | None = None  # CPU pressure (PSI "some" avg10 / avg60) and memory "full" avg10, in percent; the gate's
    cpu_some60: float | None = None  # signals (Linux). None where /proc/pressure is absent: then the load average gates.
    mem_full10: float | None = None

    def to_json(self) -> dict:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class AdmitVerdict:
    start: bool
    reason: str
    reading: AdmitReading


@dataclass(frozen=True, slots=True)
class AdmitReaders:
    meminfo: Callable[[], tuple[float, float]]  # (available GB, total GB)
    loadavg: Callable[[], float | None]
    disk_usage: Callable[[str], float | None]  # free GB of a path
    process_names: Callable[[], list[str]]
    mounts: Callable[[], bool]  # is the filesystem the build writes to (the working directory) read-only (L only)
    holders: Callable[[], list[tuple[int, str]]] | None = None  # (pid, name) of busy jobs, busiest first; wins over process_names
    loadavgs: Callable[[], tuple[float, float, float] | None] | None = None  # (1, 5, 15 min); None where there is no load average
    pressure: Callable[[], tuple[float, float, float] | None] | None = None  # (cpu some avg10, cpu some avg60, memory full avg10) in percent


def parse_meminfo(text: str) -> tuple[float, float]:
    values: dict[str, int] = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        parts = rest.split()
        if parts and parts[0].isdigit():
            values[key] = int(parts[0])
    return values["MemAvailable"] / 1024 ** 2, values["MemTotal"] / 1024 ** 2


def root_readonly(text: str) -> bool:
    readonly = False
    for line in text.splitlines():
        f = line.split()
        if len(f) >= 4 and f[1] == "/":
            readonly = "ro" in f[3].split(",")  # the last "/" entry wins
    return readonly


def cwd_readonly(path: str | None = None) -> bool:
    """True when the filesystem holding `path` (default: the working directory, where the build writes) is mounted
    read-only. A sandbox that mounts / read-only but binds the worktree writable is not refused; WSL's root disk gone
    read-only after an error still is, since the worktree is on it."""
    try:
        return bool(os.statvfs(path or os.getcwd()).f_flag & os.ST_RDONLY)
    except (OSError, AttributeError):
        return False


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as f:
        return f.read()


def _windows_meminfo() -> tuple[float, float]:
    import ctypes

    class MemoryStatus(ctypes.Structure):
        _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
    status = MemoryStatus()
    status.dwLength = ctypes.sizeof(MemoryStatus)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):  # type: ignore[attr-defined]
        raise OSError("GlobalMemoryStatusEx failed")
    return status.ullAvailPhys / _GIB, status.ullTotalPhys / _GIB


def _windows_tasklist() -> list[tuple[int, str]]:
    """Every process by (pid, image name), CPU unknown: the fallback when the CPU sample cannot be taken."""
    out = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True, timeout=30,
                         check=False, stdin=subprocess.DEVNULL, **spawn.kw()).stdout
    procs = []
    for line in out.splitlines():
        cells = line.strip().strip('"').split('","')
        if len(cells) >= 2 and cells[1].isdigit():
            procs.append((int(cells[1]), cells[0]))
    return procs


def _windows_processes() -> list[str]:
    return [name for _, name in _windows_tasklist()]


_W_PS_NAMES = ("msbuild", "dotnet", "cargo", "rustc", "cl", "link", "node")
_W_PS_SCRIPT = (
    "$n=" + ",".join(f"'{x}'" for x in _W_PS_NAMES) + ";"
    "function s{Get-Process -Name $n -ErrorAction SilentlyContinue|ForEach-Object{"
    "'{0},{1},{2}' -f $_.Id,$_.ProcessName,[int64]$_.TotalProcessorTime.TotalMilliseconds}};"
    "s;'--';Start-Sleep -Milliseconds 500;s")


def parse_ps_samples(text: str) -> tuple[dict[int, tuple[str, int]], dict[int, tuple[str, int]]] | None:
    """The two `id,name,cpu_ms` samples a PowerShell run printed, split by a `--` line, names with `.exe`;
    None when the separator is missing (the run did not complete)."""
    samples: list[dict[int, tuple[str, int]]] = [{}, {}]
    which = 0
    for line in text.splitlines():
        line = line.strip()
        if line == "--":
            which = 1
            continue
        cells = line.split(",")
        if len(cells) == 3 and cells[0].isdigit():
            try:
                samples[which][int(cells[0])] = (cells[1] + ".exe", int(cells[2]))
            except ValueError:
                continue
    return (samples[0], samples[1]) if which == 1 else None


def _windows_holders() -> list[tuple[int, str]]:
    """Build-tool processes that are busy (CPU grew over a 0.5 s sample), not merely resident: idle dotnet and
    MSBuild node-reuse workers and finished testhosts stay in the process list and must not count against max_jobs.
    If PowerShell cannot take the sample, every resident build tool counts (the old, over-counting behaviour)."""
    samples = None
    try:
        proc = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", _W_PS_SCRIPT],
                              capture_output=True, text=True, timeout=30, check=False, stdin=subprocess.DEVNULL,
                              **spawn.kw())
        samples = parse_ps_samples(proc.stdout) if proc.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        pass
    if samples is None:
        return [(pid, n) for pid, n in _windows_tasklist() if n.lower() in _W_JOBS]
    return busy_holders(samples[0], samples[1], _SAMPLE_SECONDS, 1000)  # ticks are milliseconds here


# A process counts as a running build job only while it burns CPU. Idle MSBuild node-reuse workers and finished test
# hosts stay resident at ~0% and used to push the count past the limit (65 vs 30). Sampled twice over a short window;
# 5% of one core separates real work (compilers and test runs use tens of percent or more) from housekeeping wakeups
# (idle .NET hosts use well under 1%). Idle processes still weigh on the memory check, which is unchanged.
_SAMPLE_SECONDS = 0.5
_TOP_HOLDERS = 5
_BUSY_CORE_FRACTION = 0.05


def parse_stat(text: str) -> tuple[str, int]:
    """(comm, utime+stime in clock ticks) from /proc/<pid>/stat; comm may hold spaces and parentheses."""
    head, _, rest = text.rpartition(")")
    fields = rest.split()
    return head.partition("(")[2], int(fields[11]) + int(fields[12])


def busy_holders(before: Mapping[int, tuple[str, int]], after: Mapping[int, tuple[str, int]], seconds: float,
                 clk_tck: int) -> list[tuple[int, str]]:
    """(pid, name) of processes seen in both samples whose CPU ticks grew by at least _BUSY_CORE_FRACTION of a core,
    the one that grew most first."""
    need = _BUSY_CORE_FRACTION * seconds * clk_tck
    grown = [(ticks - before[pid][1], pid, name) for pid, (name, ticks) in after.items()
             if pid in before and ticks - before[pid][1] >= need]
    return [(pid, name) for _, pid, name in sorted(grown, key=lambda g: (-g[0], g[1]))]


def busy_names(before: Mapping[int, tuple[str, int]], after: Mapping[int, tuple[str, int]], seconds: float,
               clk_tck: int) -> list[str]:
    """Names of processes seen in both samples whose CPU ticks grew by at least _BUSY_CORE_FRACTION of a core."""
    return [name for _, name in busy_holders(before, after, seconds, clk_tck)]


def _sample_job_stats() -> dict[int, tuple[str, int]]:
    stats: dict[int, tuple[str, int]] = {}
    for entry in os.listdir("/proc"):
        if entry.isdigit():
            try:
                name, ticks = parse_stat(_read(f"/proc/{entry}/stat"))
            except (OSError, ValueError, IndexError):
                continue
            if name.lower() in _L_JOBS:
                stats[int(entry)] = (name, ticks)
    return stats


def _linux_holders() -> list[tuple[int, str]]:
    """(pid, name) of build-tool processes that are busy, not merely resident."""
    before = _sample_job_stats()
    if not before:
        return []
    time.sleep(_SAMPLE_SECONDS)
    return busy_holders(before, _sample_job_stats(), _SAMPLE_SECONDS, os.sysconf("SC_CLK_TCK"))


def _linux_processes() -> list[str]:
    return [name for _, name in _linux_holders()]


def _disk_free(path: str) -> float | None:
    try:
        return shutil.disk_usage(path).free / _GIB
    except OSError:
        return None


def load_averages() -> tuple[float, float, float] | None:
    """(1, 5, 15-minute load) from /proc/loadavg, or None where it cannot be read."""
    try:
        a = _read("/proc/loadavg").split()
        return float(a[0]), float(a[1]), float(a[2])
    except (OSError, ValueError, IndexError):
        return None


def parse_pressure(text: str, kind: str) -> tuple[float, float] | None:
    """(avg10, avg60) of the `kind` ("some" or "full") line of a /proc/pressure file, in percent; None when absent."""
    for line in text.splitlines():
        parts = line.split()
        if parts and parts[0] == kind:
            try:
                kv = dict(x.split("=", 1) for x in parts[1:])
                return float(kv["avg10"]), float(kv["avg60"])
            except (ValueError, KeyError):
                return None
    return None


IDLE_APP_CHILDREN = ("app-stile-follow-main",  # follow-main seeds run at idle weight and wait by design, like background
                     "stile-metrics-", "stile-digest", "stile-adopt")  # stile's own observability and adopt units: their stalls are not user work starved


def idle_app_child(name: str) -> bool:
    """Is this app.slice child name (systemd escapes dashes as `\\x2d`) the idle-weight follow-main group or one of stile's own
    observability units (metrics exporters, digest, adopt)? Those are left out of the groups whose pressure gates admission."""
    return name.replace("\\x2d", "-").startswith(IDLE_APP_CHILDREN)


def app_slice_children(app: str) -> list[str]:
    """The direct children of app.slice (the systemd-run chains and gate runs, services) except idle-weight follow-main:
    systemd escapes its dashes in the directory name (`\\x2d`)."""
    try:
        names = sorted(os.listdir(app))
    except OSError:
        return []
    return [os.path.join(app, n) for n in names
            if not idle_app_child(n) and os.path.isdir(os.path.join(app, n))]


def cgroup_roots(uid: int | None = None, base: str | None = None) -> list[str]:
    """Where the user manager's stile slices live: the groups a new job competes with (agents, urgent, normal and what
    runs outside systemd). Background (idle weight) is left out on purpose: it soaks spare CPU and yields to anyone."""
    uid = os.getuid() if uid is None and hasattr(os, "getuid") else (uid or 0)
    base = base or f"/sys/fs/cgroup/user.slice/user-{uid}.slice/user@{uid}.service"
    # app.slice holds the systemd-run chains and gate runs (run-*.scope, *.service) that are normal work, beside services and
    # follow-main seeds; each child is read on its own so the idle-weight follow-main group is left out
    return [f"{base}/stile.slice/{n}" for n in ("stile-urgent.slice", "stile-normal.slice", "stile-agents.slice")] + [
        *app_slice_children(f"{base}/app.slice"), f"{base}/non-systemd", "/sys/fs/cgroup/non-systemd"]  # a group that does not exist is skipped


def read_cgroup_cpu_pressure(roots: list[str] | None = None) -> tuple[float, float] | None:
    """Max (some avg10, some avg60) over the readable cpu.pressure files of the competing groups; None when none is readable."""
    best: tuple[float, float] | None = None
    for root in cgroup_roots() if roots is None else roots:
        try:
            v = parse_pressure(_read(os.path.join(root, "cpu.pressure")), "some")
        except OSError:
            continue
        if v is not None:
            best = v if best is None else (max(best[0], v[0]), max(best[1], v[1]))
    return best


def read_cgroup_memory_pressure(roots: list[str] | None = None) -> tuple[float, float] | None:
    """Max (full avg10, full avg60) over the readable memory.pressure files of the competing groups; None when none is readable."""
    best: tuple[float, float] | None = None
    for root in cgroup_roots() if roots is None else roots:
        try:
            v = parse_pressure(_read(os.path.join(root, "memory.pressure")), "full")
        except OSError:
            continue
        if v is not None:
            best = v if best is None else (max(best[0], v[0]), max(best[1], v[1]))
    return best


def read_pressure() -> tuple[float, float, float] | None:
    """(cpu some avg10, cpu some avg60, memory full avg10) in percent, or None where /proc/pressure cannot be read. The CPU
    figure is the max over the stile slices a new job competes with (system-wide "some" also counts idle-weight background
    tasks waiting, which never hold anyone up); the system-wide figure when no slice file is readable."""
    try:
        cpu = read_cgroup_cpu_pressure() or parse_pressure(_read("/proc/pressure/cpu"), "some")
        mem = read_cgroup_memory_pressure() or parse_pressure(_read("/proc/pressure/memory"), "full")
    except OSError:
        return None
    return None if cpu is None else (cpu[0], cpu[1], mem[0] if mem else 0.0)


def _load1() -> float | None:
    a = load_averages()
    return a[0] if a else None


def default_readers(p: Placement) -> AdmitReaders:
    if p == "windows":
        return AdmitReaders(meminfo=_windows_meminfo, loadavg=lambda: None, disk_usage=_disk_free,
                            process_names=_windows_processes, mounts=lambda: False,
                            holders=_windows_holders)
    return AdmitReaders(meminfo=lambda: parse_meminfo(_read("/proc/meminfo")), loadavg=_load1,
                        disk_usage=_disk_free, process_names=_linux_processes,
                        mounts=cwd_readonly, holders=_linux_holders, loadavgs=load_averages,
                        pressure=read_pressure)


def scan_deferral(m: Machine, p: Placement, *, load1: float | None = None) -> str | None:
    """Why a deep scan (`worktree state --deep`, the heal worktree survey) should wait: the one-minute load is above the admit
    load ceiling (load_per_core x cores), so the scan would only add to it. None when it may run (or load is unknown)."""
    if load1 is None:
        load1 = default_readers(p).loadavg()
    facts = m.placements[p].admit
    ceiling = facts.load_per_core * (os.cpu_count() or 1)
    if load1 is not None and load1 > ceiling:
        return f"load {load1:g} is above the admit load limit {ceiling:g} ({facts.load_per_core:g} x {os.cpu_count() or 1} cores)"
    return None


def gather(m: Machine, p: Placement, *, readers: AdmitReaders | None = None) -> AdmitReading:
    readers = readers or default_readers(p)
    avail, total = readers.meminfo()
    names = _W_JOBS if p == "windows" else _L_JOBS
    procs = readers.holders() if readers.holders else [(0, n) for n in readers.process_names()]
    counted = [(pid, n) for pid, n in procs if n.lower() in names]
    jobs = len(counted)
    avgs = readers.loadavgs() if readers.loadavgs else None
    psi = readers.pressure() if readers.pressure else None
    return AdmitReading(
        mem_available_gb=avail, mem_total_gb=total, load1=readers.loadavg(), cores=os.cpu_count() or 1,
        load5=avgs[1] if avgs else None, load15=avgs[2] if avgs else None,
        cpu_some10=psi[0] if psi else None, cpu_some60=psi[1] if psi else None, mem_full10=psi[2] if psi else None,
        disks_free_gb={d.name: readers.disk_usage(d.path) for d in m.placements[p].disks},
        build_jobs=jobs, readonly_root=readers.mounts() if p == "wsl" else False,
        holders=tuple(counted[:_TOP_HOLDERS]), busy_pids=tuple(pid for pid, _ in counted if pid > 0))


LEASE_FRESH_S = 150.0  # a lease with no sampler reading yet counts its declared jobs this long (the sampler needs two 60 s runs plus slack)
LEASE_RAMP_S = 300.0  # a lease this young charges at least half its declared jobs, however idle it measures
LOAD_LAG_S = 120.0  # recent_grant_jobs (a log column, not gated on) counts grants this young
RELEASE_LOAD_FACTOR = 2.0  # without PSI (no /proc/pressure) the load ceiling is the gate; --release-blocker doubles it
# Issue 106: admission gates on pressure (PSI), a measured stall, not on the load average, which counts IO wait and lags
# (a 3 h sample: load1 222% of cores while cpu "some" averaged 37%). Percent of time some task waited for a core (cpu
# "some" avg10 and avg60) and all tasks stalled on memory (memory "full" avg10). 40 admits a normal ask while at most four
# tenths of the last 10 s had anyone waiting: the machine is busy but not queueing, so a new ask still gets a core within
# a scheduler slice; avg60 < 50 keeps one quiet 10 s window inside a long stall from letting a burst in. An urgent
# (release-blocker) ask waits only for a hard stall (80 / 90): it never queues behind background-grade load.
PSI_NORMAL = {"cpu10": 40.0, "cpu60": 50.0, "mem10": 10.0}
MEM_SHORT_SHARE = 0.25  # memory counts as short below the reserve plus this share of total RAM
PSI_URGENT = {"cpu10": 80.0, "cpu60": 90.0, "mem10": 25.0}
LEASE_SECONDS = 2 * 3600  # a release-blocker lease ends when its holder dies or after this long


PSI_CALM = (15.0, 20.0)  # cpu some avg10 / avg60 below both: far under the gate, so a new grant cannot push it over before avg10 shows it


def pressure_calm(r: AdmitReading) -> bool:
    """CPU pressure is under the calm level on both averages (PSI_CALM): the gate is far from refusing."""
    return (r.cpu_some10 is not None and r.cpu_some10 < PSI_CALM[0]
            and (r.cpu_some60 is None or r.cpu_some60 < PSI_CALM[1]))


def grant_wait(r: AdmitReading, f: AdmitFacts) -> float:
    """How long after a grant the next one waits for pressure to show it (issue 106). With PSI: none while the machine is
    calm (avg10 < 15 and avg60 < 20); otherwise one second per job of the last grant, at most the configured grant interval
    (a 1-job grant holds the next ask 1 s, a 14-job grant 14 s). Without PSI the full interval."""
    if r.cpu_some10 is None:
        return f.grant_interval_s
    if r.cpu_some10 < PSI_CALM[0] and (r.cpu_some60 is None or r.cpu_some60 < PSI_CALM[1]):
        return 0.0
    return min(f.grant_interval_s, float(max(r.last_grant_jobs or 1, 1)))


def decide(r: AdmitReading, f: AdmitFacts, disks: tuple[DiskFact, ...], jobs: int,
           urgent: bool = False, *, burst: bool = True, ignore_jobs_cap: bool = False) -> AdmitVerdict:
    def no(reason: str) -> AdmitVerdict:
        return AdmitVerdict(False, reason, r)
    if r.readonly_root:
        return no("the working directory is read-only here: a read-only sandbox (a worker started with "
                  "--sandbox read-only cannot build; use workspace-write) or a WSL disk remounted read-only")
    warnings = []
    for d in disks:
        free = r.disks_free_gb.get(d.name)
        if free is None:
            continue
        if free <= d.block_gb:
            return no(f"disk {d.name} has {free:g} GB free, at or below its {d.block_gb:g} GB limit")
        if free < d.warn_gb:
            warnings.append(f"disk {d.name} has {free:g} GB free (warn below {d.warn_gb:g} GB)")
    need = jobs * f.per_job_mem_mb / 1024
    if r.mem_available_gb - f.reserve_mem_gb < need:
        return no(f"memory {r.mem_available_gb:.1f} GB free < {f.reserve_mem_gb:g} GB reserve + "
                  f"{jobs}x{f.per_job_mem_mb:g} MB")
    counted = r.build_jobs if r.committed_jobs is None else r.committed_jobs
    if counted + jobs > f.max_jobs and not ignore_jobs_cap:  # a follow-main seed (admit_seed_priority) and a release blocker skip the cap
        held = ", ".join(f"{pid} {name}" if pid else name for pid, name in r.holders)
        what = f"{r.build_jobs} busy" if not r.leased_jobs else f"{r.build_jobs} busy, {r.leased_jobs} leased"
        return no(f"build jobs {counted + jobs}/{f.max_jobs} ({what} + {jobs} new"
                  + (f"; top holders: {held}" if held else "") + ")")
    if r.cpu_some10 is not None:  # the gate: pressure now (avg10) and lately (avg60); load is only logged
        lim = PSI_URGENT if urgent else PSI_NORMAL
        # a stall refuses only while memory is also short: short reclaim stalls (the file-cache trim, a capped service) with
        # plenty available are no reason to hold a build (a 10% stall with 22 of 31 GB free refused every normal ask)
        short_below = f.reserve_mem_gb + MEM_SHORT_SHARE * r.mem_total_gb
        if r.mem_full10 is not None and r.mem_full10 >= lim["mem10"] and r.mem_available_gb < short_below:
            return no(f"memory stall {r.mem_full10:g}% (full avg10) >= {lim['mem10']:g}% with {r.mem_available_gb:.1f} GB free "
                      f"(short below {short_below:.1f} GB)")
        if r.cpu_some10 >= lim["cpu10"] or (r.cpu_some60 is not None and r.cpu_some60 >= lim["cpu60"]):
            return no(f"cpu pressure some avg10 {r.cpu_some10:g}% (limit {lim['cpu10']:g}%), avg60 "
                      f"{'?' if r.cpu_some60 is None else format(r.cpu_some60, 'g')}% (limit {lim['cpu60']:g}%)")
    else:  # no PSI here: the load average against the ceiling, as before
        ceiling = f.load_per_core * (RELEASE_LOAD_FACTOR if urgent else 1.0) * r.cores
        if r.load1 is not None and r.load1 > ceiling:
            return no(f"load {r.load1:g} > {ceiling / r.cores:g} x {r.cores} cores = {ceiling:g}")
    wait_s = grant_wait(r, f)
    if burst and r.since_grant_s is not None and 0 <= r.since_grant_s < wait_s:
        return no(f"a run was admitted {r.since_grant_s:.0f} s ago; waiting {wait_s - r.since_grant_s:.0f} s "
                  f"for its load to show up (grant interval {wait_s:g} s)")
    return AdmitVerdict(True, "; ".join(warnings) or "ok", r)


BACKFILL_MARGIN = 15.0  # a small ask passes a waiting head only while avg10 and avg60 are this far under the gate (issue 125)
BACKFILL_JOBS = 2  # "small": at most this many jobs, or at most BACKFILL_SHARE of the head's
BACKFILL_SHARE = 0.25
HEAD_FRESH_S = 180.0  # a head not seen asking for this long is not waiting at this moment (its holder polls every ~2.5 min): it blocks nobody
BACKFILL_HEAD_MAX_S = 300.0  # once the head has waited this long nobody passes it until it is granted: it cannot starve


def may_backfill(r: AdmitReading, jobs: int, head: ticket.Ticket, now: float) -> bool:
    """Can this ask start ahead of the waiting `head`? Only when it is small, the machine is clearly under the gate (the
    ask cannot push pressure over it before avg10 shows it, as with PSI_CALM) and the head has not yet waited too long."""
    if r.cpu_some10 is None or now - head.time >= BACKFILL_HEAD_MAX_S:
        return False
    if not (jobs <= BACKFILL_JOBS or jobs <= BACKFILL_SHARE * head.jobs):
        return False
    return (r.cpu_some10 < PSI_NORMAL["cpu10"] - BACKFILL_MARGIN
            and (r.cpu_some60 is None or r.cpu_some60 < PSI_NORMAL["cpu60"] - BACKFILL_MARGIN))


WAITING_REASONS = ("cpu pressure", "load ", "build jobs", "a run was admitted")  # refusals that are a wait for room: the asker takes a ticket


QUEUE_LOCK_S = 5.0  # the queue lock is held for a few small file operations; waiting longer means something is stuck
QUEUE_ERRORS_FILE = "queue-errors.jsonl"


def ask_key(cwd: str, cmd: str, jobs: int, holder: int | None = None) -> str:
    """Who is asking, stable across a fresh shell per poll (the decision log's asker): directory, command line, jobs.
    Known limit: two identical commands in one directory share one ticket. An ask that names its holder (`--hold-pid`) is
    that process: one key per holder whatever the job count, so a process that tries 14, 7, 3 then 2 jobs in a row (the
    pg.ps1 ladder) holds one ticket and cannot queue behind its own smaller asks."""
    return _digest("holder", holder) if holder is not None else _digest(cwd, cmd, jobs)


def ticketed_decide(r: AdmitReading, f: AdmitFacts, disks: tuple[DiskFact, ...], jobs: int, *, d: str, key: str, pid: int,
                    now: float, kind: str = "plain") -> tuple[AdmitVerdict, float]:
    """The gate with the queue (issues 35, 106): the pressure gate (`decide`), and while an older asker waits for CPU
    pressure a newcomer is held behind it, so small asks cannot keep taking each dip. A small ask still passes while pressure is clearly
    under the gate (`may_backfill`), until the head has waited BACKFILL_HEAD_MAX_S. A refusal for pressure, the job cap or
    the grant interval writes this asker's ticket (its first refusal keeps its arrival time). Returns the verdict and how
    long this asker has waited. A grant is settled by `settle_grant`, once the caller knows it is final."""
    try:
        with _flock(d, "wait.lock", QUEUE_LOCK_S):
            tickets = ticket.read_tickets(d, now, _pid_alive)
            mine = next((t for t in tickets if t.key == key), None)
            if kind == "lease" and pid > 0:  # one holder, one ticket: tickets of the same holder under another key (an older stile's per-jobs keys) merge into this one
                dupes = [t for t in tickets if t.pid == pid and t.key != key]
                for t in dupes:
                    ticket.drop_ticket(d, t.key)
                tickets = [t for t in tickets if t not in dupes]
                if dupes:  # the merged ticket keeps the earliest arrival and the largest jobs, with or without a ticket of its own
                    base = mine or min(dupes, key=lambda t: t.time)
                    mine = dataclasses.replace(base, key=key, time=min(t.time for t in [*dupes, base]),
                                               jobs=max(t.jobs for t in [*dupes, base]))
            head = ticket.head_of([t for t in tickets if t.key != key], mine)
            waited = now - mine.time if mine else 0.0
            lg = _last_grant(d, key)
            if lg is not None and 0 <= now - lg[0] and (r.since_grant_s is None or now - lg[0] < r.since_grant_s):
                r = dataclasses.replace(r, since_grant_s=now - lg[0], last_grant_jobs=lg[1])
            v = decide(r, f, disks, jobs)
            # the queue orders asks only while pressure is not calm and the head is actually waiting (seen lately): under calm
            # pressure the machine would idle between the head's polls, so everyone is granted what the gate allows
            if (v.start and head is not None and head.why == ticket.WHY_CPU and kind not in ("seed", "release-blocker")
                    and now - head.seen <= HEAD_FRESH_S and not pressure_calm(r)
                    and not may_backfill(r, jobs, head, now)):
                v = AdmitVerdict(False, f"cpu pressure queue: an older ask ({head.jobs} jobs, waiting {now - head.time:.0f} s) "
                                        f"for CPU goes first", r)
            if not v.start and v.reason.startswith(WAITING_REASONS) and kind not in ("seed", "release-blocker"):
                why = ticket.WHY_CPU if v.reason.startswith("cpu pressure") else (mine.why if mine else "")
                ticket.write_ticket(d, ticket.Ticket(key=key, pid=pid, jobs=max(jobs, mine.jobs) if mine else jobs, time=mine.time if mine else now, seen=now,
                                                     kind=kind, why=why))
            elif mine is not None:
                ticket.drop_ticket(d, key)  # refused for memory or disk, or granted: not waiting for room any more
            return v, waited
    except Exception as e:  # noqa: BLE001 - a queue that cannot be read, written or locked never stops an admit: the gate alone, no ticket
        with contextlib.suppress(Exception):
            jsonlog.append(os.path.join(d, QUEUE_ERRORS_FILE), {"time": round(now, 3), "key": key, "error": f"{type(e).__name__}: {e}"[:300]})
        return decide(r, f, disks, jobs), 0.0


LAST_GRANT_FILE = "last-grant.json"


def _last_grant(d: str, key: str) -> tuple[float, int] | None:
    """(when, jobs) of the newest grant to anyone else (lease or plain), for the grant interval."""
    try:
        with open(os.path.join(d, LAST_GRANT_FILE), encoding="utf-8") as f:
            t, k, j = json.load(f)
        return None if k == key else (float(t), int(j))
    except (OSError, ValueError, TypeError):
        return None


def settle_grant(d: str, key: str, now: float, jobs: int = 1) -> None:
    """A grant is final: drop the asker's ticket and note the grant time, so the grant interval spaces plain grants (which
    hold no lease) as well as leases: avg10 needs a few seconds to show a started build."""
    with contextlib.suppress(Exception):
        with _flock(d, "wait.lock", QUEUE_LOCK_S):
            ticket.drop_ticket(d, key)
            tmp = os.path.join(d, f"{LAST_GRANT_FILE}.{os.getpid()}.tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump([now, key, jobs], f)
            os.replace(tmp, os.path.join(d, LAST_GRANT_FILE))


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"], capture_output=True,
                                 text=True, timeout=30, check=False, stdin=subprocess.DEVNULL, **spawn.kw()).stdout
        except (OSError, subprocess.SubprocessError):
            return True  # cannot tell: the time bound still ends the lease
        return f'"{pid}"' in out
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True  # exists, owned by someone else
    return True


def _admit_dir(p: Placement) -> str:
    return os.path.join(paths_for(p, os.environ).state, "admit")


def safe_cwd() -> str:
    """The working directory, or "?" when it is gone (a worktree being removed under the caller)."""
    try:
        return os.getcwd()
    except OSError:
        return "?"


def repo_of(cwd: str) -> str:
    """The repo a caller works in: the git toplevel of `cwd` (else `cwd` itself), by its directory name; a worktree
    under `<repo>.worktrees/` maps to `<repo>`."""
    top = cwd
    try:
        out = subprocess.run(["git", "-C", cwd, "rev-parse", "--show-toplevel"], capture_output=True, text=True,
                             timeout=30, check=False, stdin=subprocess.DEVNULL, **spawn.kw()).stdout.strip()
        top = out or cwd
    except (OSError, subprocess.SubprocessError):
        pass
    parts = [x for x in top.replace("\\", "/").split("/") if x]
    name = parts[-1] if parts else "unknown"
    if len(parts) >= 2 and parts[-2].endswith(".worktrees") and len(parts[-2]) > len(".worktrees"):
        name = parts[-2][:-len(".worktrees")]
    return "".join(c if c.isalnum() or c in "._-" else "_" for c in name) or "unknown"


# ---------------------------------------------------------------- leases (jobs reserved by a live caller)

LEASE_TTL_S = 2 * 3600  # a lease record's time to live; past it heal releases the lease only if the holder's tree is also idle
IDLE_RELEASE_S = 15 * 60  # idle = no CPU used by the holder or any descendant between heal runs this far apart
LEASE_WARN_HOURS = 8  # `stile doctor` warns on a live lease older than this


@dataclass(frozen=True, slots=True)
class Lease:
    pid: int  # the long-lived caller (a script or shell), never the short-lived `stile admit` process
    start: str | None  # that process's start identity, so a reused pid is not counted; None when unreadable
    jobs: int
    repo: str
    cwd: str
    time: float
    ttl: float = LEASE_TTL_S  # seconds after the grant before an idle holder's lease may be released
    asked: float = 0.0  # when the lease's jobs were last (re)asked for: `time` stays the first grant, this moves (issue 106)

    def to_json(self) -> dict:
        return asdict(self)


def process_start(pid: int) -> str | None:
    """An identity that changes when `pid` is reused: the process start time (Linux clock ticks since boot, Windows
    creation FILETIME); None when the process does not exist or cannot be read."""
    if pid <= 0:
        return None
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        k = ctypes.windll.kernel32  # type: ignore[attr-defined]
        k.OpenProcess.restype = wintypes.HANDLE
        h = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return None
        try:
            c, e, kt, ut = (wintypes.FILETIME() for _ in range(4))
            if not k.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(kt), ctypes.byref(ut)):
                return None
            return str((c.dwHighDateTime << 32) | c.dwLowDateTime)
        finally:
            k.CloseHandle(h)
    try:
        text = _read(f"/proc/{pid}/stat")
        return text.rpartition(")")[2].split()[19]  # field 22: starttime
    except (OSError, IndexError):
        return None


def lease_alive(lease: Lease, *, start_of: Callable[[int], str | None] | None = None) -> bool:
    """Live while its pid runs with the start time recorded at the grant. A lease written without a start time (the
    process could not be read then) falls back to the pid alone."""
    now = (start_of or process_start)(lease.pid)
    if lease.start is None:
        return now is not None or _pid_alive(lease.pid)
    return now == lease.start


STUCK_STATES = {"T": "stopped", "Z": "a zombie"}  # 't' (ptrace stop: a debugger is attached) is deliberate, never stuck
STOPPED_RELEASE_S = 15 * 60  # heal releases a stopped holder's lease only after it was first seen stopped this long ago


def stopped_key(lease: "Lease") -> str:
    """Identity of a holder for the first-seen-stopped record: pid plus start time, so a reused pid is a new holder."""
    return f"{lease.pid}:{lease.start}"


def process_state(pid: int) -> str | None:
    """The /proc state letter of `pid` (Linux), or None when unreadable or not Linux."""
    try:
        return _read(f"/proc/{pid}/stat").rpartition(")")[2].split()[0]
    except (OSError, IndexError):
        return None


def tree_activity(pid: int) -> tuple[int, int, int] | None:
    """(CPU clock ticks, I/O bytes read+written, live descendant count) of `pid` and its descendants (Linux /proc), children
    already waited for included in the ticks. The first two only grow while the tree works. None when any of it cannot be
    read, which callers treat as "not idle". Blind spot: work done wholly outside this tree by a process that is not a live
    child (a reparented daemon, a systemd unit, Windows work behind WSL interop) is not seen."""
    try:
        names = os.listdir("/proc")
    except OSError:
        return None
    stats: dict[int, tuple[int, int]] = {}  # pid -> (ppid, ticks)
    for n in names:
        if not n.isdigit():
            continue
        try:
            f = _read(f"/proc/{n}/stat").rpartition(")")[2].split()
            stats[int(n)] = (int(f[1]), int(f[11]) + int(f[12]) + int(f[13]) + int(f[14]))
        except (OSError, IndexError, ValueError):
            continue
    if pid not in stats:
        return None
    kids: dict[int, list[int]] = {}
    for c, (pp, _) in stats.items():
        kids.setdefault(pp, []).append(c)
    ticks, io, todo, seen = 0, 0, [pid], set()
    while todo:
        x = todo.pop()
        if x in seen:
            continue
        seen.add(x)
        ticks += stats[x][1]
        try:
            fields = dict(line.split(":", 1) for line in _read(f"/proc/{x}/io").splitlines() if ":" in line)
            io += int(fields["read_bytes"]) + int(fields["write_bytes"])
        except (OSError, KeyError, ValueError):
            return None  # unreadable I/O counters: cannot call it idle
        todo.extend(kids.get(x, ()))
    return ticks, io, len(seen) - 1


def stuck_reason(lease: Lease, *, state_of: Callable[[int], str | None] | None = None) -> str | None:
    """Why a lease whose holder still exists can never be released by it: "stopped" or "a zombie"; else None."""
    return STUCK_STATES.get((state_of or process_state)(lease.pid) or "")


def parse_lease(text: str) -> Lease | None:
    try:
        d = json.loads(text)
        start = d.get("start")
        return Lease(pid=int(d["pid"]), start=None if start is None else str(start), jobs=int(d["jobs"]),
                     repo=str(d.get("repo", "")), cwd=str(d.get("cwd", "")), time=float(d["time"]),
                     ttl=float(d.get("ttl", LEASE_TTL_S)), asked=float(d.get("asked", 0.0)))
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def _lease_path(d: str, pid: int) -> str:
    return os.path.join(d, f"lease.{pid}.json")


def read_leases(d: str, *, alive: Callable[[Lease], bool] | None = None, prune: bool = True,
                ) -> tuple[list[Lease], list[str]]:
    """(live leases, paths of dead or unreadable ones); with `prune` the dead files are removed."""
    live: list[Lease] = []
    dead: list[str] = []
    try:
        listing = os.listdir(d)
    except OSError:
        return live, dead
    for n in listing:  # a crash between write and rename leaves lease.<pid>.json.<pid>.tmp
        if n.startswith("lease.") and n.endswith(".tmp"):
            path = os.path.join(d, n)
            try:
                if time.time() - os.path.getmtime(path) > 60:
                    dead.append(path)
                    if prune:
                        os.remove(path)
            except OSError:
                pass
    names = sorted(n for n in listing if n.startswith("lease.") and n.endswith(".json"))
    for n in names:
        path = os.path.join(d, n)
        try:
            lease = parse_lease(_read(path))
        except OSError:
            continue  # raced with a release
        if lease is not None and (alive or lease_alive)(lease):
            live.append(lease)
            continue
        dead.append(path)
        if prune:
            with contextlib.suppress(OSError):
                os.remove(path)
    return live, dead


class LockBusy(Exception):
    """The lease lock stayed held too long (Windows locking gives up after about 10 s): the answer is wait."""


def _state_lock(d: str):
    """One writer at a time over the lease directory: admission is decided and recorded as one step."""
    return _flock(d, "admit.lock")


@contextlib.contextmanager
def _flock(d: str, name: str, timeout: float | None = None):
    """Hold the lock `name`; with `timeout` seconds, give up with LockBusy (Windows always gives up after about 10 s)."""
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, name), "a+b") as f:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)  # type: ignore[attr-defined]
            except OSError as e:
                raise LockBusy(str(e)) from e
            try:
                yield
            finally:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
        else:
            import fcntl
            if timeout is None:
                fcntl.flock(f, fcntl.LOCK_EX)
            else:
                deadline = time.monotonic() + timeout
                while True:
                    try:
                        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except OSError as e:
                        if time.monotonic() >= deadline:
                            raise LockBusy(str(e)) from e
                        time.sleep(0.05)
            try:
                yield
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)


def _ppid_linux(pid: int) -> int | None:
    try:
        return int(_read(f"/proc/{pid}/stat").rpartition(")")[2].split()[1])
    except (OSError, ValueError, IndexError):
        return None


def default_ppid() -> Callable[[int], int | None] | None:
    """Parent-pid reader where process trees can be read (Linux); None elsewhere (Windows), which counts with max()."""
    return _ppid_linux if os.name != "nt" else None


def _holder_of(pid: int, holders: set[int], ppid_of: Callable[[int], int | None]) -> int | None:
    seen = 0
    while pid and pid > 1 and seen < 64:
        if pid in holders:
            return pid
        nxt = ppid_of(pid)
        if nxt is None or nxt == pid:
            return None
        pid, seen = nxt, seen + 1
    return None


def _holder_alive(pid: int) -> bool:
    """False only where the holder is known gone (/proc has no such pid); where /proc is not readable it is taken as alive."""
    return not os.path.isdir("/proc/self") or os.path.isdir(f"/proc/{pid}")


def lease_used(d: str, now: float) -> dict[str, tuple[float, float]]:
    """Measured cores per lease holder (`promfiles.lease_key`) from the load sampler, beside the admit folder `d`."""
    with contextlib.suppress(Exception):
        return promfiles.read_lease_used(os.path.dirname(os.path.normpath(d)), now)
    return {}


def with_leases(r: AdmitReading, leases: list[Lease], now: float, *, exclude_pid: int | None = None,
                ppid_of: Callable[[int], int | None] | None = None,
                used: Mapping[str, tuple[float, float]] | None = None) -> AdmitReading:
    """`r` plus the live leases. `exclude_pid`'s own lease is left out (a holder asking again replaces it) and so are
    its busy jobs. Jobs counted: per other holder max(lease jobs, busy jobs under that holder's process tree), plus busy
    jobs under no live holder. When `used` has a holder's measured cores (the sampler's lease-cpu.json, issue 106) the lease
    counts round(cores) capped at its declared jobs instead of the declared jobs, so an idle lease (under half a core) holds
    no slot; before a first reading, or when the reading predates the lease's grant (a holder asking again keeps its key but
    is a fresh ask), the declared jobs count for LEASE_FRESH_S after the grant, then still do while the holder lives (0 once gone);
    for LEASE_RAMP_S after the grant a measured lease charges at least half its declared jobs;
    with no fresh reading from anyone the sampler is down and every lease counts as declared. Where trees cannot be read (`ppid_of` None, or no busy pids known) it is max(busy, leased)."""
    others = [x for x in leases if x.pid != exclude_pid]
    born = {promfiles.lease_key(x): max(x.time, x.asked) for x in others}
    sampling = bool(used)  # the sampler is writing readings; with none at all (stopped, stale) every lease counts as declared
    used = {k: u for k, u in (used or {}).items() if k in born and u[1] >= born[k]}  # a reading from before the (re)ask is not this lease's

    def charge(x: Lease) -> int:  # what a lease counts for: its measured cores once read, never more than declared
        k = promfiles.lease_key(x)
        u = used.get(k)
        if u is None:  # no reading yet: declared for the first sampler runs or with no sampler; later only a vanished holder counts 0
            return x.jobs if not sampling or now - born[k] < LEASE_FRESH_S or _holder_alive(x.pid) else 0
        m = max(0, min(x.jobs, math.floor(u[0] + 0.5)))  # an idle lease (under half a core) holds no slot
        return max(m, math.ceil(x.jobs / 2)) if now - born[k] < LEASE_RAMP_S else m  # a young lease may still ramp up
    leased = sum(charge(x) for x in others)
    newest = max(others, key=lambda x: x.time) if others else None
    since = (now - newest.time) if newest else None
    recent = sum(x.jobs for x in others if 0 <= now - x.time < LOAD_LAG_S)
    if not leases:
        return dataclasses.replace(r, leased_jobs=0, since_grant_s=None)
    ppid_of = ppid_of or default_ppid()
    if ppid_of is None or len(r.busy_pids) < r.build_jobs:
        committed = max(r.build_jobs, leased)
    else:
        mine = {x.pid for x in others}
        every = {x.pid for x in leases}
        under: dict[int, int] = {}
        free = 0
        for pid in r.busy_pids:
            h = _holder_of(pid, every, ppid_of)
            if h is None:
                free += 1
            elif h in mine:
                under[h] = under.get(h, 0) + 1
        committed = free + sum(max(charge(x), under.get(x.pid, 0)) if promfiles.lease_key(x) not in used else charge(x) for x in others)
    return dataclasses.replace(r, leased_jobs=leased, since_grant_s=since, committed_jobs=committed,
                               recent_grant_jobs=recent, last_grant_jobs=newest.jobs if newest else None)


def write_lease(d: str, lease: Lease) -> None:
    os.makedirs(d, exist_ok=True)
    path = _lease_path(d, lease.pid)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(lease.to_json(), f)
    os.replace(tmp, path)


def release_lease(p: Placement, pid: int, *, state_dir: str | None = None) -> bool:
    """Drop `pid`'s lease; False when it held none."""
    try:
        os.remove(_lease_path(state_dir or _admit_dir(p), pid))
        return True
    except OSError:
        return False


def shrink_lease(p: Placement, holder: int, jobs: int, *, state_dir: str | None = None,
                 start_of: Callable[[int], str | None] | None = None) -> tuple[Lease | None, str]:
    """Lower `holder`'s live lease to `jobs` in place (same start identity, grant time and ttl). No load check: it only
    gives capacity back. (lease, reason); the lease is None when refused (no live lease, or `jobs` is more than it holds)."""
    d = state_dir or _admit_dir(p)
    try:
        old = parse_lease(_read(_lease_path(d, holder)))
    except OSError:
        old = None
    if old is None or not lease_alive(old, start_of=start_of):
        return None, f"pid {holder} holds no live lease; nothing to shrink"
    if jobs > old.jobs:
        return None, f"cannot grow a lease with --shrink: pid {holder} holds {old.jobs} jobs, asked for {jobs}"
    if jobs == old.jobs:
        return old, f"lease unchanged: pid {holder} already holds {jobs} jobs"
    new = dataclasses.replace(old, jobs=jobs)
    write_lease(d, new)
    return new, f"lease shrunk: pid {holder} {old.jobs} -> {jobs} jobs"


def grant_lease(p: Placement, holder: int, jobs: int, now: float, cwd: str, *, state_dir: str | None = None,
                start_of: Callable[[int], str | None] | None = None) -> Lease:
    d = state_dir or _admit_dir(p)
    start = (start_of or process_start)(holder)
    try:
        old = parse_lease(_read(_lease_path(d, holder)))
    except OSError:
        old = None
    asked = now
    if old is not None and old.start == start:
        now = old.time  # the same holder asking again keeps its first grant time: re-asking must not restart the interval
    lease = Lease(pid=holder, start=start, jobs=jobs, repo=repo_of(cwd), cwd=cwd, time=now, ttl=LEASE_TTL_S, asked=asked)
    write_lease(d, lease)
    return lease


def admit_decision(m: Machine, p: Placement, jobs: int, *, holder: int | None = None,
                   now: float | None = None, reading: AdmitReading | None = None,
                   state_dir: str | None = None, key: str | None = None) -> AdmitVerdict:
    """gather + the live leases + the queued load gate; the caller keeps the state lock when it will record a lease.
    A start is settled here (ticket dropped, grant counted in the projection)."""
    facts = m.placements[p]
    now = time.time() if now is None else now
    d = state_dir or _admit_dir(p)
    leases, _ = read_leases(d)
    r = with_leases(reading or gather(m, p), leases, now, exclude_pid=holder, used=lease_used(d, now))
    key = key or f"pid{holder or os.getpid()}"
    v, _ = ticketed_decide(r, facts.admit, facts.disks, jobs, d=d, key=key, pid=holder or os.getpid(), now=now)
    if v.start:
        settle_grant(d, key, now, jobs)
    return v



SEED_LEASE_KIND = "seed-priority"  # follow-main seeds hold their own elevated slot, so they never take a real release blocker's


def claim_release_lease(p: Placement, repo: str, holder: int, reason: str, now: float, *,
                        alive: Callable[[int], bool] = _pid_alive, state_dir: str | None = None,
                        kind: str = "release-blocker") -> bool:
    """Take `repo`'s one release-blocker lease, `<state>/admit/release-blocker.<repo>.lease` (JSON: pid, reason, start).
    Other repos hold their own. Held while its pid (the process that ran `stile admit`) is alive and for at most LEASE_SECONDS; a dead or expired
    lease is taken over. Creation is O_EXCL, so two racing claims cannot both win."""
    d = state_dir or _admit_dir(p)
    path = os.path.join(d, f"{kind}.{repo}.lease")
    os.makedirs(d, exist_ok=True)
    body = json.dumps({"pid": holder, "reason": reason, "start": now, "pid_start": process_start(holder)})
    for _ in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                with open(path, encoding="utf-8") as f:
                    cur = json.load(f)
                held = now - float(cur["start"]) < LEASE_SECONDS and alive(int(cur["pid"]))
            except (OSError, ValueError, KeyError, TypeError):
                held = False  # unreadable: a torn or foreign file does not hold the lease forever
            if held:
                return False
            try:
                os.remove(path)
            except OSError:
                return False
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(body)
        return True
    return False


def read_release_lease(p: Placement, repo: str, *, state_dir: str | None = None, kind: str = "release-blocker") -> dict | None:
    """The record in `repo`'s release-blocker lease file (pid, reason, start), or None when absent or unreadable."""
    try:
        with open(os.path.join(state_dir or _admit_dir(p), f"{kind}.{repo}.lease"), encoding="utf-8") as f:
            cur = json.load(f)
        return cur if isinstance(cur, dict) else None
    except (OSError, ValueError):
        return None


def release_seed_lease(p: Placement, repo: str, holder: int, *, state_dir: str | None = None) -> bool:
    """Drop `repo`'s seed-priority slot when `holder` owns it."""
    path = os.path.join(state_dir or _admit_dir(p), f"{SEED_LEASE_KIND}.{repo}.lease")
    try:
        with open(path, encoding="utf-8") as f:
            if int(json.load(f)["pid"]) != holder:
                return False
        os.remove(path)
        return True
    except (OSError, ValueError, KeyError, TypeError):
        return False


def admit_seed_priority(m: Machine, p: Placement, repo: str, jobs: int, holder: int, reason: str, *,
                        now: float | None = None, state_dir: str | None = None,
                        grant: bool = True) -> tuple[bool, str, bool]:
    """Admission for a follow-main seed build with `seed_priority`: the normal rules first; when only the load ceiling
    says wait, the same checks without the build-jobs count (the reason says so) through the repo's own seed slot; the grant
    interval still applies. Memory, disk, the load ceiling (the normal one, not the release blocker's 2x) and the one seed slot per repo are unchanged. Returns (start, reason, elevated). Caller holds the state lock."""
    d = state_dir or _admit_dir(p)
    facts, now = m.placements[p], time.time() if now is None else now
    leases, _ = read_leases(d)
    reading = with_leases(gather(m, p), leases, now, exclude_pid=holder, used=lease_used(d, now))
    key = f"seed:{repo}"
    v, _ = ticketed_decide(reading, facts.admit, facts.disks, jobs, d=d, key=key, pid=holder, now=now, kind="seed")
    if v.start:
        settle_grant(d, key, now, jobs)
        return True, v.reason, False
    reading = v.reading
    # seeds keep the grant interval; the job-count cap is skipped (every other check stays), and the seed's own lease still
    # counts in other admits' totals
    relaxed = decide(reading, facts.admit, facts.disks, jobs, ignore_jobs_cap=True)  # a seed does not queue behind waiters
    if relaxed.start and claim_release_lease(p, repo, holder, reason, now, state_dir=d, kind=SEED_LEASE_KIND):
        settle_grant(d, key, now, jobs)
        counted = (reading.build_jobs if reading.committed_jobs is None else reading.committed_jobs) + jobs
        over = counted > facts.admit.max_jobs
        log_release_admission(p, {"time": now, "pid": holder, "repo": repo, "reason": reason, "load1": reading.load1,
                                  "jobs": jobs, "kind": "seed", "jobs_cap_exempt": over,
                                  "cpu_some10": reading.cpu_some10}, state_dir=d)
        if grant:
            grant_lease(p, holder, jobs, now, safe_cwd(), state_dir=d)
        if over:
            return True, f"elevated: seed (job cap exempt: {counted}/{facts.admit.max_jobs}; {reason})", True
        return True, f"elevated: seed ({reason})", True
    if not relaxed.start:
        return False, relaxed.reason, False  # the relaxed check's own blocker, not the strict check's job-cap reason
    return False, f"the seed slot for {repo} is held by another seed build; waiting for it to finish", False


def admit_floors(m: Machine, p: Placement, jobs: int = 1, *, reading: AdmitReading | None = None) -> AdmitVerdict:
    """Admission for the background class (idle CPU weight): only the read-only, disk and memory floors. No load ceiling, no
    jobs cap, no grant interval, no queue ticket and no lease, because an idle-weight job takes no CPU from anyone."""
    facts = m.placements[p]
    r = reading or gather(m, p)
    return decide(dataclasses.replace(r, load1=None, cpu_some10=None, cpu_some60=None, mem_full10=None, since_grant_s=None),
                  facts.admit, facts.disks, jobs, burst=False,
                  ignore_jobs_cap=True)


def log_release_admission(p: Placement, entry: dict, *, state_dir: str | None = None) -> None:
    d = state_dir or _admit_dir(p)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "release-blocker.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")


def _args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("--jobs", type=int, default=1, help="how many build jobs the caller wants to start")
    sub.add_argument("--release-blocker", dest="release_blocker", metavar="REASON", default=None,
                     help="work holding up a release: load ceiling 2x normal, one holder per "
                          "repo (2 h lease or until the caller exits); skips the jobs cap; memory and disk unchanged")
    sub.add_argument("--lease", action="store_true",
                     help="on start, reserve --jobs for the caller until the --hold-pid process exits or "
                          "`stile admit --release` runs; later admits count it. One lease per holder: asking again "
                          "replaces it")
    sub.add_argument("--hold-pid", dest="hold_pid", type=int, default=None, metavar="PID",
                     help="the long-lived process that holds the lease (the script or shell running the work); "
                          "default: the parent of this command")
    sub.add_argument("--shrink", action="store_true",
                     help="with --lease: lower the --hold-pid holder's own lease to --jobs, with no load check or ticket; "
                          "refused (exit 2) when --jobs is more than the lease holds or the holder has no live lease. "
                          "The lease keeps its start identity, grant time and expiry")
    sub.add_argument("--release", action="store_true",
                     help="drop the lease held by --hold-pid (default: the parent) and exit 0")


SEED_ENV = "STILE_SEED_PRODUCER"


def seed_env_on(environ=None) -> bool:
    """STILE_SEED_PRODUCER as ExampleApp reads it: unset, empty or `0` is off, exactly `1` is on, anything else is an error."""
    v = (os.environ if environ is None else environ).get(SEED_ENV, "")
    if v in ("", "0"):
        return False
    if v == "1":
        return True
    raise Usage(f"{SEED_ENV} must be unset, empty, 0 or 1; got {v!r}")


def seed_producer_repo(m: Machine, p: Placement, cwd: str) -> str | None:
    """The repo whose follow-main seed this process is producing, or None. Only a process that runs in that repo's
    follow_main worktree counts, and only when the repo's follow_main has producer_admits (the producer admits its own steps; for a
    seed_priority repo follow-main itself holds the seed slot under its own pid); the env var alone, set anywhere else, changes nothing."""
    from . import worktrees
    name = repo_of(cwd)
    repo = next((r for r in m.repos if r.name == name), None)
    cfg = repo.follow_main if repo else None
    if cfg is None or not cfg.producer_admits:
        return None
    root = worktrees._norm(os.path.join(worktrees._worktree_root(m, p, repo), cfg.worktree))
    return name if _within(root, worktrees._norm(cwd)) else None


def _within(root: str, here: str, pm=os.path) -> bool:
    """`here` is `root` or below it, by the platform's own separators (`pm` is os.path, or ntpath in tests)."""
    try:
        return pm.commonpath([root, here]) == root
    except ValueError:  # different drives, or one path relative
        return False


DECISIONS_FILE = "decisions.jsonl"


def caller_argv0(ppid: int | None = None) -> str:
    """Program name of the process that ran `stile admit` (its parent), or "" where it cannot be read."""
    try:
        raw = _read(f"/proc/{os.getppid() if ppid is None else ppid}/cmdline")
    except OSError:
        return ""
    first = raw.split("\0", 1)[0]
    return first.replace("\\", "/").rsplit("/", 1)[-1]


def decision_entry(p: Placement, args: argparse.Namespace, payload: dict, now: float, cwd: str,
                   argv0: str, cmd: str = "") -> dict:
    """One line of the decision log for an admit answer: when, who asked, what was asked, the verdict and the numbers behind it."""
    r = payload.get("reading") or {}
    counted = r.get("committed_jobs")
    if counted is None:
        counted = r.get("build_jobs")
    kind = ("lease-shrink" if args.shrink else "seed" if payload.get("seed_producer") else
            "release-blocker" if args.release_blocker is not None else "lease" if args.lease else "plain")
    return {"time": round(now, 3), "placement": p, "cwd": cwd, "argv0": argv0, "caller_cmd": cmd, "jobs": args.jobs, "kind": kind,
            "start": bool(payload.get("start")), "reason": payload.get("reason", ""),
            "load1": r.get("load1"), "load5": r.get("load5"), "load15": r.get("load15"), "counted_jobs": counted, "recent_grant_jobs": r.get("recent_grant_jobs"),
            "cpu_some10": r.get("cpu_some10"), "cpu_some60": r.get("cpu_some60"), "mem_full10": r.get("mem_full10"), "waited_s": payload.get("waited_s"),
            "mem_available_gb": r.get("mem_available_gb"), "disks_free_gb": r.get("disks_free_gb")}


PENDING_PREFIX = "refusals."  # <state>/admit/refusals.<key>.json: a refusal run being counted
PENDING_LOCK = "refusals.lock"
PENDING_IDLE_S = 600.0  # a refusal run with no new refusal for this long is a finished one


def caller_cmd(ppid: int | None = None) -> str:
    """The command line of the process that ran `stile admit` (its parent), arguments joined by spaces, cut at 300
    characters; "" where it cannot be read."""
    try:
        raw = _read(f"/proc/{os.getppid() if ppid is None else ppid}/cmdline")
    except OSError:
        return ""
    return " ".join(x for x in raw.split("\0") if x)[:300]


def _digest(*parts: object) -> str:
    import hashlib
    return hashlib.sha1("\0".join(str(x) for x in parts).encode("utf-8", "replace")).hexdigest()[:16]


def _asker(entry: dict) -> str:
    """Who is asking, stable across a fresh shell per poll: the directory, the caller's command line and the jobs asked."""
    return _digest(entry["cwd"], entry.get("caller_cmd", ""), entry["jobs"])


def _flush(d: str, pending: dict) -> None:
    jsonlog.append(os.path.join(d, DECISIONS_FILE), pending["entry"])


def _pending_files(d: str) -> list[str]:
    try:
        return sorted(n for n in os.listdir(d) if n.startswith(PENDING_PREFIX) and n.endswith(".json"))
    except OSError:
        return []


def pending_entries(d: str) -> list[dict]:
    """The refusal runs not yet written to the log, for readers of the log. A run whose asker never asks again stays here
    until some later admit sweeps it as idle: it is not lost, `load report` counts it."""
    out = []
    for n in _pending_files(d):
        try:
            out.append(json.loads(_read(os.path.join(d, n)))["entry"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return out


def record_decision(d: str, entry: dict) -> None:
    """Append `entry` to the decision log. A refusal repeating an earlier one with the same (cwd, caller command line, jobs
    asked, reason) is counted in one pending record (`count`, first time, `last_time`; `caller_pid` is the first caller's)
    instead of a new line, whatever shell each poll runs in. The run is written when that asker is granted or refused for
    another reason, or once it has been quiet for PENDING_IDLE_S (any later admit sweeps). Every read-modify-write and flush
    holds one lock, so parallel admits lose no count and flush a run once. Never raises: a log that cannot be written must
    not stop an admit."""
    try:
        with _flock(d, PENDING_LOCK):
            _record(d, entry)
    except Exception:  # noqa: BLE001 - see the docstring
        pass
    promfiles.record_admit(d, entry)  # the textfile counters (issue 101); never raises


def _record(d: str, entry: dict) -> None:
    now = entry["time"]
    asker = _asker(entry)
    mine = f"{PENDING_PREFIX}{asker}.{_digest(entry['reason'])}.json"
    for n in _pending_files(d):
        path = os.path.join(d, n)
        try:
            cur = json.loads(_read(path))
        except (OSError, ValueError, TypeError):
            continue
        # this asker's run ends when it is granted or refused for another reason; any run ends when it goes quiet
        ends = ((n.startswith(f"{PENDING_PREFIX}{asker}.") and (entry["start"] or n != mine))
                or now - cur["entry"]["last_time"] > PENDING_IDLE_S)
        if ends:
            _flush(d, cur)
            with contextlib.suppress(OSError):
                os.remove(path)
    if entry["start"]:
        jsonlog.append(os.path.join(d, DECISIONS_FILE), entry)
        return
    path = os.path.join(d, mine)
    try:
        cur = json.loads(_read(path))
        cur["entry"]["count"] += 1
        cur["entry"]["last_time"] = now
        new = cur
    except (OSError, ValueError, KeyError, TypeError):
        new = {"entry": dict(entry, caller_pid=os.getppid(), count=1, last_time=now)}
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(new, f)
    os.replace(tmp, path)


def _holder(args: argparse.Namespace) -> int:
    holder = args.hold_pid if args.hold_pid is not None else os.getppid()
    if holder <= 1:
        raise Usage("no long-lived caller to hold the lease (the parent is gone); pass --hold-pid <pid>")
    return holder


def cmd_admit(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    if args.jobs < 1:
        raise Usage("--jobs must be at least 1")
    blocker = args.release_blocker
    if blocker is not None and not blocker.strip():
        raise Usage("--release-blocker needs a non-empty reason, e.g. \"the login bug blocks the release\"")
    if args.release:
        holder = _holder(args)
        gone = release_lease(p, holder)
        payload = {"start": True, "reason": "released" if gone else "no lease held", "released": gone,
                   "hold_pid": holder, "_exit": 0}
        if not args.json:
            payload["text"] = f"{payload['reason']}: pid {holder}\n"
        return payload
    if args.shrink:
        if not args.lease:
            raise Usage("--shrink resizes a lease: pass it with --lease (and --hold-pid <pid>)")
        return _shrink(p, args)
    seed_repo = seed_producer_repo(m, p, safe_cwd()) if seed_env_on() else None
    holder = _holder(args) if (args.lease or seed_repo) else None
    d = _admit_dir(p)
    try:
        with _state_lock(d) if (args.lease or seed_repo) else contextlib.nullcontext():
            if seed_repo and blocker is None:
                payload = _decide_seed(m, p, args, seed_repo, holder, d)
            else:
                payload = _decide_and_record(m, p, args, blocker, holder, d)
    except LockBusy:
        payload = {"start": False, "reason": "another admit holds the lease lock; wait", "_exit": 10}
        if not args.json:
            payload["text"] = f"waiting: {payload['reason']}\n"
    with contextlib.suppress(Exception):  # the log is a record, never a reason to fail an admit
        record_decision(d, decision_entry(p, args, payload, time.time(), safe_cwd(), caller_argv0(), caller_cmd()))
    return payload


def _shrink(p: Placement, args: argparse.Namespace) -> dict:
    """`--lease --shrink`: the holder gives jobs back. Always allowed down to the jobs it holds; never a load check."""
    holder = _holder(args)
    d = _admit_dir(p)
    try:
        with _state_lock(d):
            lease, reason = shrink_lease(p, holder, args.jobs, state_dir=d)
    except LockBusy:
        return {"start": False, "reason": "another admit holds the lease lock; wait", "_exit": 10,
                **({} if args.json else {"text": "waiting: another admit holds the lease lock; wait\n"})}
    ok = lease is not None
    payload: dict = {"start": ok, "shrunk": ok, "reason": reason, "hold_pid": holder, "_exit": 0 if ok else 2}
    if lease is not None:
        payload["lease"] = lease.to_json()
    if not args.json:
        payload["text"] = f"{'ok' if ok else 'refused'}: {reason}\n"
    with contextlib.suppress(Exception):
        record_decision(d, decision_entry(p, args, payload, time.time(), safe_cwd(), caller_argv0(), caller_cmd()))
    return payload


def _decide_seed(m: Machine, p: Placement, args: argparse.Namespace, repo: str, holder: int, d: str) -> dict:
    """A producer-run admission (STILE_SEED_PRODUCER=1 in the repo's follow_main worktree): the follow-main seed rules of
    admit_seed_priority. Memory, disk and load floors still apply; the reason and the payload say it was a seed."""
    why = f"seed producer {repo} (follow_main)"
    ok, reason, elevated = admit_seed_priority(m, p, repo, args.jobs, holder, why, state_dir=d, grant=bool(args.lease))
    now = time.time()
    reading = with_leases(gather(m, p), read_leases(d)[0], now, exclude_pid=holder, used=lease_used(d, now))
    payload: dict = {"start": ok, "reason": reason, "reading": reading.to_json(), "_exit": 0 if ok else 10,
                     "seed_producer": repo, "seed_elevated": elevated}
    if ok and not elevated:
        payload["reason"] = f"seed producer {repo}: {reason}"
    if ok and args.lease:
        payload["lease"] = grant_lease(p, holder, args.jobs, time.time(), safe_cwd(), state_dir=d).to_json()
    if not args.json:
        payload["text"] = f"{'start' if ok else 'waiting'}: {payload['reason']}\n"
    return payload


def _decide_and_record(m: Machine, p: Placement, args: argparse.Namespace, blocker: str | None,
                       holder: int | None, d: str) -> dict:
    facts = m.placements[p]
    now, cwd = time.time(), safe_cwd()
    reading = gather(m, p)
    leases, _ = read_leases(d)
    reading = with_leases(reading, leases, now, exclude_pid=holder, used=lease_used(d, now))
    key = ask_key(cwd, caller_cmd(), args.jobs, holder)
    kind = "release-blocker" if blocker is not None else "lease" if holder is not None else "plain"
    v, waited = ticketed_decide(reading, facts.admit, facts.disks, args.jobs, d=d, key=key, pid=holder or os.getppid(), now=now, kind=kind)
    used = False
    refused: str | None = None  # why a requested release blocker was not used: "relaxed-check" or "lease-held"
    detail, rb_repo = "", ""
    if not v.start and blocker is not None:
        relaxed = decide(v.reading, facts.admit, facts.disks, args.jobs, True, burst=False,
                         ignore_jobs_cap=True)  # exempt from the grant interval and the jobs cap; does not queue behind waiters
        rb_holder = holder if holder is not None else os.getppid()  # `stile run --class urgent` holds it for its own lifetime
        repo = repo_of(cwd)
        if relaxed.start and claim_release_lease(p, repo, rb_holder, blocker.strip(), now):
            v, used = relaxed, True
            log_release_admission(p, {"time": now, "pid": rb_holder, "repo": repo, "cwd": cwd, "reason": blocker.strip(),
                                      "load1": reading.load1, "jobs": args.jobs})
        elif not relaxed.start:
            refused, detail = "relaxed-check", relaxed.reason
        else:
            cur = read_release_lease(p, repo, state_dir=d) or {}
            refused = "lease-held"
            detail = f"pid {cur.get('pid', 'unknown')} holds {repo}'s release-blocker lease ({cur.get('reason', 'no reason recorded')})"
        rb_repo = repo
    payload: dict = {"start": v.start, "reason": v.reason, "reading": v.reading.to_json(),
                     "_exit": 0 if v.start else 10, "waited_s": round(waited, 1)}
    if blocker is not None:
        payload["release_blocker"] = used
        payload["release_blocker_reason"] = blocker.strip()
    if refused:
        payload["release_blocker_refused"] = refused
        payload["release_blocker_reason_detail"] = detail
        payload["release_blocker_repo"] = rb_repo
        if v.reason.startswith("build jobs"):  # the plain verdict cites the jobs cap, which a release blocker skips
            payload["reason"] = detail
            v = AdmitVerdict(False, detail, v.reading)
    if used:
        payload["reason"] = f"release-blocker: urgent pressure limits, job cap skipped ({blocker.strip()})"
        v = AdmitVerdict(True, payload["reason"], v.reading)
    if v.start:
        settle_grant(d, key, now, args.jobs)
    if v.start and holder is not None:
        payload["lease"] = grant_lease(p, holder, args.jobs, now, cwd).to_json()
    if not args.json:
        payload["text"] = f"{'start' if v.start else 'waiting'}: {v.reason}\n"
        if refused:
            payload["text"] += f"release-blocker not granted: {refused}: {detail} (repo {rb_repo})\n"
    return payload


cli.register("admit", _args, cmd_admit, read_only=True)
