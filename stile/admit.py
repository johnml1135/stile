"""Admission: may a build start on this placement (spec 4.4.12). `decide` is pure; `gather` reads through
injectable readers, so tests never touch /proc, the disks or the process list. Only `stile run --class` asks (`request`)."""
from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import shutil
import subprocess
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass

from . import jsonlog, promfiles, spawn, ticket
from .errors import Usage
from .machine import AdmitFacts, DiskFact, Machine, Placement
from .paths import paths_for

_GIB = 1024 ** 3


@dataclass(frozen=True, slots=True)
class AdmitReading:
    mem_available_gb: float
    mem_total_gb: float
    load1: float | None
    cores: int
    disks_free_gb: Mapping[str, float | None]
    readonly_root: bool
    since_grant_s: float | None = None  # seconds since the newest grant to anyone else; None when there is none
    load5: float | None = None  # the 5- and 15-minute load averages (Linux only), for the decision log
    load15: float | None = None
    cpu_some10: float | None = None  # CPU pressure (PSI "some" avg10 / avg60) and memory "full" avg10, in percent; the gate's
    cpu_some60: float | None = None  # signals (Linux). None where /proc/pressure is absent (Windows): then only memory, disk and the grant interval gate.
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
    mounts: Callable[[], bool]  # is the filesystem the build writes to (the working directory) read-only (L only)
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
                            mounts=lambda: False)
    return AdmitReaders(meminfo=lambda: parse_meminfo(_read("/proc/meminfo")), loadavg=_load1,
                        disk_usage=_disk_free,
                        mounts=cwd_readonly, loadavgs=load_averages,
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
    avgs = readers.loadavgs() if readers.loadavgs else None
    psi = readers.pressure() if readers.pressure else None
    return AdmitReading(
        mem_available_gb=avail, mem_total_gb=total, load1=readers.loadavg(), cores=os.cpu_count() or 1,
        load5=avgs[1] if avgs else None, load15=avgs[2] if avgs else None,
        cpu_some10=psi[0] if psi else None, cpu_some60=psi[1] if psi else None, mem_full10=psi[2] if psi else None,
        disks_free_gb={d.name: readers.disk_usage(d.path) for d in m.placements[p].disks},
        readonly_root=readers.mounts() if p == "wsl" else False)


# Issue 106: admission gates on pressure (PSI), a measured stall, not on the load average, which counts IO wait and lags
# (a 3 h sample: load1 222% of cores while cpu "some" averaged 37%). Percent of time some task waited for a core (cpu
# "some" avg10 and avg60) and all tasks stalled on memory (memory "full" avg10). 40 admits a normal ask while at most four
# tenths of the last 10 s had anyone waiting: the machine is busy but not queueing, so a new ask still gets a core within
# a scheduler slice; avg60 < 50 keeps one quiet 10 s window inside a long stall from letting a burst in. An urgent
# (urgent class) ask waits only for a hard stall (80 / 90): it never queues behind background-grade load.
PSI_NORMAL = {"cpu10": 40.0, "cpu60": 50.0, "mem10": 10.0}
MEM_SHORT_SHARE = 0.25  # memory counts as short below the reserve plus this share of total RAM
PSI_URGENT = {"cpu10": 80.0, "cpu60": 90.0, "mem10": 25.0}


PSI_CALM = (15.0, 20.0)  # cpu some avg10 / avg60 below both: far under the gate, so a new grant cannot push it over before avg10 shows it


def pressure_calm(r: AdmitReading) -> bool:
    """CPU pressure is under the calm level on both averages (PSI_CALM): the gate is far from refusing."""
    return (r.cpu_some10 is not None and r.cpu_some10 < PSI_CALM[0]
            and (r.cpu_some60 is None or r.cpu_some60 < PSI_CALM[1]))


def grant_wait(r: AdmitReading, f: AdmitFacts) -> float:
    """How long after a grant the next one waits for pressure to show it (issue 106). With PSI: none while the machine is
    calm (avg10 < 15 and avg60 < 20), otherwise the configured grant interval. Without PSI always the interval."""
    if r.cpu_some10 is None:
        return f.grant_interval_s
    if r.cpu_some10 < PSI_CALM[0] and (r.cpu_some60 is None or r.cpu_some60 < PSI_CALM[1]):
        return 0.0
    return f.grant_interval_s


def decide(r: AdmitReading, f: AdmitFacts, disks: tuple[DiskFact, ...],
           urgent: bool = False, *, burst: bool = True) -> AdmitVerdict:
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
    if r.mem_available_gb < f.reserve_mem_gb:
        return no(f"memory {r.mem_available_gb:.1f} GB free < {f.reserve_mem_gb:g} GB reserve")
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
    wait_s = grant_wait(r, f)
    if burst and r.since_grant_s is not None and 0 <= r.since_grant_s < wait_s:
        return no(f"a run was admitted {r.since_grant_s:.0f} s ago; waiting {wait_s - r.since_grant_s:.0f} s "
                  f"for its load to show up (grant interval {wait_s:g} s)")
    return AdmitVerdict(True, "; ".join(warnings) or "ok", r)


HEAD_FRESH_S = 180.0  # a head not seen asking for this long is not waiting at this moment (its asker polls every ~2.5 min): it blocks nobody

WAITING_REASONS = ("cpu pressure", "a run was admitted")  # refusals that are a wait for room: the asker takes a ticket


QUEUE_LOCK_S = 5.0  # the queue lock is held for a few small file operations; waiting longer means something is stuck
QUEUE_ERRORS_FILE = "queue-errors.jsonl"


def ask_key(cwd: str, cmd: str) -> str:
    """Who is asking, stable across a fresh shell per poll (the decision log's asker): directory and command line.
    Known limit: two identical commands in one directory share one ticket."""
    return _digest(cwd, cmd)


def ticketed_decide(r: AdmitReading, f: AdmitFacts, disks: tuple[DiskFact, ...], *, d: str, key: str, pid: int,
                    now: float, kind: str = "plain", urgent: bool = False) -> tuple[AdmitVerdict, float]:
    """The gate with the queue (issues 35, 106): the pressure gate (`decide`), and while an older asker waits for CPU
    pressure a newcomer is held behind it, so a newcomer cannot keep taking each dip. Below the calm level everyone is
    granted what the gate allows; between calm and the gate asks go oldest first, one grant per grant interval (`decide`
    holds the interval); above the gate all wait. A refusal for pressure or the grant interval writes this asker's ticket
    (its first refusal keeps its arrival time). Returns the verdict and how long this asker has waited. A grant is settled
    by `settle_grant`, once the caller knows it is final."""
    try:
        with _flock(d, "wait.lock", QUEUE_LOCK_S):
            tickets = ticket.read_tickets(d, now, _pid_alive)
            mine = next((t for t in tickets if t.key == key), None)
            head = ticket.head_of([t for t in tickets if t.key != key], mine)
            waited = now - mine.time if mine else 0.0
            lg = _last_grant(d, key)
            if lg is not None and 0 <= now - lg and (r.since_grant_s is None or now - lg < r.since_grant_s):
                r = dataclasses.replace(r, since_grant_s=now - lg)
            queued = kind != "seed" and not urgent  # seeds and the urgent class never wait behind another ask
            v = decide(r, f, disks, urgent, burst=not urgent)  # urgent skips the grant interval: floors and its own limits only
            # the queue orders asks only while pressure is not calm and the head is actually waiting (seen lately): under calm
            # pressure the machine would idle between the head's polls, so everyone is granted what the gate allows
            if (v.start and head is not None and head.why == ticket.WHY_CPU and queued
                    and now - head.seen <= HEAD_FRESH_S and not pressure_calm(r)):
                v = AdmitVerdict(False, f"cpu pressure queue: an older ask (waiting {now - head.time:.0f} s) for CPU goes first", r)
            if not v.start and v.reason.startswith(WAITING_REASONS) and queued:
                why = ticket.WHY_CPU if v.reason.startswith("cpu pressure") else (mine.why if mine else "")
                ticket.write_ticket(d, ticket.Ticket(key=key, pid=pid, time=mine.time if mine else now, seen=now,
                                                     kind=kind, why=why))
            elif mine is not None:
                ticket.drop_ticket(d, key)  # refused for memory or disk, or granted: not waiting for room any more
            return v, waited
    except Exception as e:  # noqa: BLE001 - a queue that cannot be read, written or locked never stops an admit: the gate alone, no ticket
        with contextlib.suppress(Exception):
            jsonlog.append(os.path.join(d, QUEUE_ERRORS_FILE), {"time": round(now, 3), "key": key, "error": f"{type(e).__name__}: {e}"[:300]})
        return decide(r, f, disks, urgent), 0.0


LAST_GRANT_FILE = "last-grant.json"


def _last_grant(d: str, key: str) -> float | None:
    """When the newest grant to anyone else was made, for the grant interval."""
    try:
        with open(os.path.join(d, LAST_GRANT_FILE), encoding="utf-8") as f:
            t, k = json.load(f)
        return None if k == key else float(t)
    except (OSError, ValueError, TypeError):
        return None


def settle_grant(d: str, key: str, now: float) -> None:
    """A grant is final: drop the asker's ticket and note the grant time, so the grant interval spaces grants:
    avg10 needs a few seconds to show a started build."""
    with contextlib.suppress(Exception):
        with _flock(d, "wait.lock", QUEUE_LOCK_S):
            ticket.drop_ticket(d, key)
            tmp = os.path.join(d, f"{LAST_GRANT_FILE}.{os.getpid()}.tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump([now, key], f)
            os.replace(tmp, os.path.join(d, LAST_GRANT_FILE))


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"], capture_output=True,
                                 text=True, timeout=30, check=False, stdin=subprocess.DEVNULL, **spawn.kw()).stdout
        except (OSError, subprocess.SubprocessError):
            return True  # cannot tell: the time bound still ends the claim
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


# ---------------------------------------------------------------- process identity and the lock

class LockBusy(Exception):
    """The admit lock stayed held too long (Windows locking gives up after about 10 s): the answer is wait."""


def _state_lock(d: str):
    """One writer at a time over the admit directory: admission is decided and its grant recorded as one step."""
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


NO_PSI = ("no CPU pressure signal: /proc/pressure/cpu or memory is unreadable on this WSL kernel; "
          "run `stile doctor` (D-X11) and fix it before running heavy work")


def lacks_psi(p: Placement, r: AdmitReading) -> bool:
    """WSL admission is built on PSI; without it the gate would silently be memory and disk only. Windows has no PSI and says so."""
    return p == "wsl" and r.cpu_some10 is None


def admit_floors(m: Machine, p: Placement, *, reading: AdmitReading | None = None) -> AdmitVerdict:
    """Admission for the background class (idle CPU weight): only the read-only, disk and memory floors. No load ceiling, no
    grant interval and no queue ticket, because an idle-weight job takes no CPU from anyone."""
    facts = m.placements[p]
    r = reading or gather(m, p)
    if lacks_psi(p, r):
        return AdmitVerdict(False, NO_PSI, r)
    return decide(dataclasses.replace(r, load1=None, cpu_some10=None, cpu_some60=None, mem_full10=None, since_grant_s=None),
                  facts.admit, facts.disks, burst=False)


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
    follow_main worktree counts, and only when the repo's follow_main has producer_admits (the producer admits its own steps); the env var alone, set anywhere else, changes nothing."""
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


def decision_entry(p: Placement, payload: dict, now: float, cwd: str, argv0: str, cmd: str = "") -> dict:
    """One line of the decision log for an admit answer: when, who asked, what was asked, the verdict and the numbers behind it."""
    r = payload.get("reading") or {}
    kind = "seed" if payload.get("seed_producer") else "plain"
    return {"time": round(now, 3), "placement": p, "cwd": cwd, "argv0": argv0, "caller_cmd": cmd, "kind": kind,
            "start": bool(payload.get("start")), "reason": payload.get("reason", ""),
            "load1": r.get("load1"), "load5": r.get("load5"), "load15": r.get("load15"),
            "cpu_some10": r.get("cpu_some10"), "cpu_some60": r.get("cpu_some60"), "mem_full10": r.get("mem_full10"), "waited_s": payload.get("waited_s"),
            "mem_available_gb": r.get("mem_available_gb"), "disks_free_gb": r.get("disks_free_gb")}


PENDING_PREFIX = "refusals."  # <state>/admit/refusals.<key>.json: a refusal run being counted
PENDING_LOCK = "refusals.lock"
PENDING_IDLE_S = 600.0  # a refusal run with no new refusal for this long is a finished one


def _digest(*parts: object) -> str:
    import hashlib
    return hashlib.sha1("\0".join(str(x) for x in parts).encode("utf-8", "replace")).hexdigest()[:16]


def _asker(entry: dict) -> str:
    """Who is asking, stable across a fresh shell per poll: the directory and the caller's command line."""
    return _digest(entry["cwd"], entry.get("caller_cmd", ""))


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
    """Append `entry` to the decision log. A refusal repeating an earlier one with the same (cwd, caller command line,
    reason) is counted in one pending record (`count`, first time, `last_time`; `caller_pid` is the first caller's)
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


def request(m: Machine, p: Placement, *, key: str, pid: int, urgent: bool = False, argv0: str = "", cmd: str = "",
            now: float | None = None, reading: AdmitReading | None = None, state_dir: str | None = None) -> dict:
    """One admission ask, from `stile run --class` (the only way in). The decision and its grant are one step under the state
    lock, so two asks cannot both pass one reading. `key` names the asker's ticket (the run's own pid), `pid` is its process.
    A producer of a follow-main seed (STILE_SEED_PRODUCER=1 in the repo's follow_main worktree) takes its own key and never
    queues behind waiters. Returns {start, reason, reading, waited_s, _exit} and appends the decision log."""
    cwd = safe_cwd()
    seed_repo = seed_producer_repo(m, p, cwd) if seed_env_on() else None
    d = state_dir or _admit_dir(p)
    now = time.time() if now is None else now
    try:
        with contextlib.ExitStack() as stack:
            try:
                stack.enter_context(_state_lock(d))
            except OSError:
                pass  # an unwritable state folder: decide without the lock, as the queue does without its files
            facts = m.placements[p]
            r = reading or gather(m, p)
            k = f"seed:{seed_repo}" if seed_repo else key
            no_psi = lacks_psi(p, r)
            if no_psi and not urgent:
                v, waited = AdmitVerdict(False, NO_PSI, r), 0.0
            else:
                v, waited = ticketed_decide(r, facts.admit, facts.disks, d=d, key=k, pid=pid, now=now, urgent=urgent,
                                            kind="seed" if seed_repo else "plain")
            payload: dict = {"start": v.start, "reason": v.reason, "reading": v.reading.to_json(),
                             "_exit": 0 if v.start else 10, "waited_s": round(waited, 1)}
            if no_psi and urgent and v.start:
                payload["warning"] = "no CPU pressure signal (D-X11, `stile doctor`): this urgent run passed on memory and disk only"
            if seed_repo:
                payload["seed_producer"] = seed_repo
                if v.start:
                    payload["reason"] = f"seed producer {seed_repo}: {v.reason}"
            if v.start:
                settle_grant(d, k, now)
    except LockBusy:
        payload = {"start": False, "reason": "another admission holds the admit lock; wait", "_exit": 10}
    with contextlib.suppress(Exception):  # the log is a record, never a reason to fail an ask
        record_decision(d, decision_entry(p, payload, time.time(), cwd, argv0, cmd))
    return payload
