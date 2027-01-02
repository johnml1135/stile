"""`stile run --class urgent|normal|gpu|background`: run a command in a transient user scope under a priority slice (ADR 0012).

Two processes. The caller (`run_classed`) admits the run and starts
`systemd-run --user --scope --slice=stile-<class>.slice --unit=<name> --collect -- python -m stile.runclass ...`.
systemd-run execs into that wrapper inside the scope. The wrapper (`scope_main`) starts the real command, forwards
SIGTERM, SIGHUP and SIGQUIT to it (and then ends the rest of the scope), and when it exits reads the scope's own cgroup (cpu.stat usage_usec, memory.peak) while
the scope is still alive, adds the totals to a small aggregate and rewrites a node_exporter textfile. Reading from inside
the scope is what gets the last seconds a cAdvisor scrape misses. See docs/run-class.md.
"""
from __future__ import annotations

import contextlib
import json
import os
import posixpath
import re
import secrets
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Mapping

from . import admit, spawn
from .errors import Refused, Usage

CLASSES = ("urgent", "normal", "gpu", "background")
POLL_S = 5.0
WARN_EVERY_S = 60.0
MAX_KEYS = 200  # aggregate keys (class, repo, kind) kept; when full, the least recently used key is dropped
BACKGROUND_SPACING_S = 10.0  # one background start per this many seconds, so the next memory reading includes the last start
TEXTFILE_NAME = "stile_run"
PART_MAX = 24
CGROUP_ROOT = "/sys/fs/cgroup"
PIPED = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE}  # a keyed or detached run's output is copied to its log
STOP_GRACE_S = 10.0  # after a stop signal: how long the command gets before the whole scope is ended
STOP_KILL_S = 10.0  # after TERM to what is left in the scope: how long until KILL
SCOPE_ENV = "STILE_RUN_SCOPE"  # <class>:<run id>:<1 if the outer run has a memory cap, else 0>, set for the outer run's command
# `dotnet build` defaults to node reuse, shared Roslyn compilation, and the MSBuild server,
# leaving MSBuild/VBCSCompiler workers alive in scopes after exit (stile#239).
DEFAULT_CHILD_ENV = {
    "MSBUILDDISABLENODEREUSE": "1",
    "UseSharedCompilation": "false",
    "DOTNET_CLI_USE_MSBUILD_SERVER": "0",
}


def _child_env(environ: Mapping[str, str]) -> dict[str, str]:
    env = dict(environ)
    if is_windows():
        present = {k.upper() for k in env}
        for k, v in DEFAULT_CHILD_ENV.items():
            if k.upper() not in present:
                env[k] = v
    else:
        for k, v in DEFAULT_CHILD_ENV.items():
            env.setdefault(k, v)
    return env


def is_windows() -> bool:
    """The platform switch, a function so a test can run either path anywhere."""
    return os.name == "nt"


def process_start(pid: int) -> int | None:
    """An opaque start stamp of a live process (Windows: creation FILETIME; Linux: /proc start ticks), None when it is gone."""
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return None
        try:
            c, e, k, u = (wintypes.FILETIME() for _ in range(4))
            if not k32.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(k), ctypes.byref(u)):
                return None
            if (e.dwHighDateTime << 32 | e.dwLowDateTime) != 0:  # has exited (the handle only keeps its record)
                return None
            return c.dwHighDateTime << 32 | c.dwLowDateTime
        finally:
            k32.CloseHandle(h)
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as f:
            return int(f.read().rsplit(")", 1)[1].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def live_record(pid: int, start_fn: Callable[[int], int | None] | None = None) -> str:
    return json.dumps({"pid": pid, "start": (start_fn or process_start)(pid)})


def live_is_alive(path: str, start_fn: Callable[[int], int | None] | None = None) -> bool:
    """True when the live-run file names a process that is still running and has the start stamp it was written with."""
    try:
        with open(path, encoding="utf-8") as f:
            rec = json.load(f)
        pid, start = int(rec["pid"]), rec["start"]
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return start is not None and (start_fn or process_start)(pid) == start


def drop_live(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def sweep_live(live_dir: str, start_fn: Callable[[int], int | None] | None = None) -> None:
    """Remove the live-run files of outer runs that were killed hard (their pid is gone or reused)."""
    try:
        names = os.listdir(live_dir)
    except OSError:
        return
    for n in names:
        path = os.path.join(live_dir, n)
        if not live_is_alive(path, start_fn):
            drop_live(path)


def job_name(rid: str) -> str:
    return f"stile-run-{rid}"


def part(s: str) -> str:
    """One unit-name component: letters, digits and underscore only, at most PART_MAX characters. Everything else (dash,
    colon, dot, space, backslash, anything a repo or pane id or label may hold) becomes `_`, so a component never holds a
    dash and cannot be read as extra structure, and systemd needs no escaping."""
    out = re.sub(r"[^A-Za-z0-9]", "_", s)[:PART_MAX].strip("_")
    return out or "x"


def strip_counter(kind: str) -> str:
    """Drop a counter that follows a separator (`_`, `-`, `.`, space), once or repeated: `review_1785` and `review-1786`
    are both `review`. Digits joined to letters stay (`python3`, `pangloss_linux_x64`). A name with no letter left
    (all digits and separators) becomes `x`."""
    out = re.sub(r"(?:[\W_]+\d+)+[\W_]*$", "", kind)
    return out if re.search(r"[^\W\d_]", out) else "x"


def kind_of(label: str | None, cmd: list[str]) -> str:
    """The run's kind: the label or the program name, without a trailing counter (an agent's `review_1785` would make a
    new aggregate key per run)."""
    if label:
        return part(strip_counter(label))
    return part(strip_counter(os.path.basename(cmd[0]))) if cmd else "x"


def unit_name(klass: str, repo: str, worktree: str, pane: str | None, kind: str, suffix: str) -> str:
    return "-".join(("stile", klass, part(repo), part(worktree), part(pane) if pane else "nopane", kind, suffix)) + ".scope"


def worktree_of(cwd: str) -> str:
    try:
        out = subprocess.run(["git", "-C", cwd, "rev-parse", "--show-toplevel"], capture_output=True, text=True, timeout=30,
                             check=False, stdin=subprocess.DEVNULL, **spawn.kw()).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        out = ""
    return os.path.basename((out or cwd).rstrip("/\\")) or "x"


def labels(m, p: str, cmd: list[str], cwd: str) -> tuple[str, str]:
    """(repo, worktree) a run is labelled with: the start folder's. Started outside every declared repo, the repo and
    worktree that the paths of the command name, when they all name one repo (stile#220)."""
    from .actson import paths_of  # lazy: the wrapper in the scope needs none of the guard
    from .guard.decide import Call
    from .guard.rules import simple_commands
    here = admit.repo_of(cwd), worktree_of(cwd)
    try:
        if m.repo_at(cwd, p):
            return here
        call = Call("claude", p, tuple(cmd), None, cwd, os.environ, None)
        named = set()
        for s in simple_commands(call) or ():
            for path in ([s.cwd] if s.cwd else []) + paths_of(s, p, os.environ):
                if repo := m.repo_at(path, p):
                    base = repo.worktrees[p].rstrip("/\\") + "/"
                    inside = path.replace("\\", "/")
                    under = inside[len(base):].split("/")[0] if inside.startswith(base.replace("\\", "/")) else ""
                    named.add((repo.name, under or repo.name))
    except Exception:  # noqa: BLE001 - a label is never a reason to fail a run
        return here
    repos, trees = {r for r, _ in named}, {t for _, t in named}
    if len(repos) != 1:
        return here
    return repos.pop(), trees.pop() if len(trees) == 1 else here[1]


_SIZE = re.compile(r"^(\d+(?:\.\d+)?)([KMGT]?)B?$", re.I)


def parse_size(text: str) -> int:
    """Bytes from `8G`, `512M`, `64K`, `1.5G` or a plain byte count (powers of 1024, as systemd reads them)."""
    m = _SIZE.match(text.strip())
    if not m or float(m.group(1)) <= 0:
        raise Usage(f"--memory-max {text!r}: give a size such as 8G, 512M or 64K")
    return int(float(m.group(1)) * 1024 ** ("KMGT".index(m.group(2).upper()) + 1 if m.group(2) else 0))


def format_size(n: int) -> str:
    """`8G`, `1536M`: the largest suffix that divides `n` exactly, else one decimal of G."""
    for power, suffix in ((3, "G"), (2, "M"), (1, "K")):
        if n % 1024 ** power == 0:
            return f"{n // 1024 ** power}{suffix}"
    return f"{n / 1024 ** 3:.1f}G"


CAP_OPTIONS = "--memory-max SIZE raises it, --memory-max none removes it"


def cap_hit_line(cap: int, code: int = 1) -> str:
    what = (f"a process in the run was killed at the memory cap of {format_size(cap)}; the run itself exited 0" if code == 0
            else f"the run hit its memory cap of {format_size(cap)}")
    return f"stile run: {what}; {CAP_OPTIONS}"


def near_cap_line(peak: int, cap: int) -> str:
    """Windows: a job limit only makes allocations fail, so all that is known is how close the peak came."""
    used = f"{peak / 1024 ** 3:.1f}G" if peak >= 1024 ** 3 else f"{peak // 1024 ** 2}M"
    return f"stile run: peak memory was {used} of the cap {format_size(cap)}; {CAP_OPTIONS}"


def cap_kills(d: str | None) -> tuple[int, int]:
    """(memory cap, processes the kernel killed) of cgroup `d`; (0, 0) without a cap or when it cannot be read. `oom` counts
    the cgroup reaching its own limit, so a kill only because the whole machine ran out does not count."""
    if not d:
        return 0, 0
    try:
        with open(os.path.join(d, "memory.max"), encoding="utf-8") as f:
            cap = int(f.read())  # "max" (no cap) is a ValueError
        with open(os.path.join(d, "memory.events"), encoding="utf-8") as f:
            events = dict(line.split() for line in f)
        return cap, int(events["oom_kill"]) if int(events["oom"]) else 0
    except (OSError, ValueError, KeyError):
        return 0, 0


def caller_service(proc_cgroup: str = "/proc/self/cgroup") -> str | None:
    """The user-manager `.service` unit this process runs in (below user@<uid>.service), else None: a pane or other scope,
    a system service, the manager itself, or an unreadable cgroup. Sub-cgroups below the service count as the service."""
    try:
        with open(proc_cgroup, encoding="utf-8") as f:
            path = next((ln[3:].strip() for ln in f if ln.startswith("0::")), "")
    except OSError:
        return None
    segs = iter(path.split("/"))
    if not any(re.fullmatch(r"user@\d+\.service", s) for s in segs):
        return None
    for seg in segs:  # what is left: slices, then the unit, then the unit's own sub-cgroups
        name = seg.removeprefix("_")  # systemd puts `_` before a cgroup name that would clash with a kernel file
        if not name.endswith(".slice"):
            return name if name.endswith(".service") else None
    return None


def scope_argv(unit: str, klass: str, inner: list[str], memory_max: int | None = None,
               part_of: str | None = None) -> list[str]:
    # systemd-run expands dollar words in the command (found by the real check: a doubled dollar reached the command as one),
    # so every dollar sign is doubled; percent signs and backslashes pass through untouched.
    # `part_of` stops the scope when that unit is stopped. systemd-run unquotes the value, so a backslash in an escaped unit
    # name (`\x2d`) is doubled. A unit that is gone or stopping by then does not stop the scope from starting.
    dollar = chr(36)
    return ["systemd-run", "--user", "--scope", f"--slice=stile-{klass}.slice", f"--unit={unit}", "--collect", "--quiet",
            *([f"--property=PartOf={part_of.replace(chr(92), chr(92) * 2)}"] if part_of else []),
            *([f"--property=MemoryMax={memory_max}", "--property=MemorySwapMax=0", "--property=OOMPolicy=continue"] if memory_max else []),
            "--", *(a.replace(dollar, dollar * 2) for a in inner)]


def systemd_available(which: Callable[[str], str | None] = shutil.which, environ: Mapping[str, str] = os.environ,
                      exists: Callable[[str], bool] = os.path.exists) -> bool:
    """systemd-run is on PATH and the user manager's bus is reachable (its runtime dir holds the socket)."""
    if is_windows() or not which("systemd-run"):
        return False
    rt = environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return exists(posixpath.join(rt, "bus")) or bool(environ.get("DBUS_SESSION_BUS_ADDRESS"))


# ---------------------------------------------------------------- admission

def admit_wait(m, p, klass: str, reason: str, *, admit_fn: Callable | None = None,
               floors_fn: Callable | None = None, sleep: Callable[[float], None] = time.sleep,
               warn: Callable[[str], None] | None = None, now: Callable[[], float] = time.monotonic,
               state_dir: str | None = None, clock: Callable[[], float] = time.time) -> str:
    """Block until the class is admitted; return the admit reason. normal: the queued pressure, memory and disk gate, ticketed by
    this process's pid. urgent: the same with the urgent pressure limits. gpu and background: the memory, swap and disk floors
    with start spacing (no CPU PSI queue)."""
    holder = os.getpid()
    warn = warn or (lambda s: print(s, file=sys.stderr))
    last = -WARN_EVERY_S
    while True:
        if klass in ("background", "gpu"):
            ok, why = background_gate(m, p, floors_fn=floors_fn, state_dir=state_dir, clock=clock, klass=klass)
        else:
            r = (admit_fn or admit.request)(m, p, key=f"pid{holder}", pid=holder, urgent=klass == "urgent", argv0="stile",
                                            cmd=reason)
            ok, why = bool(r.get("start")), str(r.get("reason", ""))
            if r.get("warning"):
                warn(f"stile run: {r['warning']}")
        if not ok and why == admit.NO_PSI:
            raise Refused(why)  # waiting cannot fix a missing signal
        if ok:
            return why
        t = now()
        if t - last >= WARN_EVERY_S:
            warn(f"stile run: waiting for {klass} admission: {why}")
            last = t
        sleep(POLL_S)


def background_gate(m, p, *, floors_fn: Callable | None = None, state_dir: str | None = None,
                    clock: Callable[[], float] = time.time, klass: str = "background") -> tuple[bool, str]:
    """One floor-gated (background or gpu) start per BACKGROUND_SPACING_S. Under a small lock: if the last start is younger
    than that, wait; else read the floors afresh (MemAvailable now includes what the previous start has allocated) and, when
    they pass, stamp the start. Several runs that pass the floors on one reading would otherwise start together and starve
    memory. No CPU PSI queue."""
    d = state_dir or admit._admit_dir(p)
    try:
        with admit._flock(d, "background-start.lock", 5.0):
            stamp = os.path.join(d, "background-start")
            try:
                with open(stamp, encoding="utf-8") as f:
                    last = float(f.read().strip())
            except (OSError, ValueError):
                last = 0.0
            now = clock()
            if 0 <= now - last < BACKGROUND_SPACING_S:
                return False, f"another {klass} run started {now - last:.0f} s ago; spacing starts {BACKGROUND_SPACING_S:g} s apart"
            v = (floors_fn or admit.admit_floors)(m, p)
            if v.start:
                with open(stamp, "w", encoding="utf-8") as f:
                    f.write(repr(now))
            return v.start, v.reason
    except admit.LockBusy:
        return False, f"another {klass} start holds the spacing lock"


# ---------------------------------------------------------------- the aggregate and the textfile

def _esc(v: str) -> str:
    return v.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def render(agg: Mapping[str, Mapping]) -> list[str]:
    """Prometheus text lines for the aggregate. One series set per (class, repo, kind), never per run."""
    spec = (("stile_run_total", "counter", "runs", 1), ("stile_run_failed_total", "counter", "failed", 1),
            ("stile_run_unscoped_total", "counter", "unscoped", 1),
            ("stile_run_cpu_seconds_total", "counter", "cpu_usec", 1e-6),
            ("stile_run_write_bytes_total", "counter", "write_bytes", 1),
            ("stile_run_read_bytes_total", "counter", "read_bytes", 1),
            ("stile_run_io_estimated_total", "counter", "io_estimated", 1),
            ("stile_run_reused_total", "counter", "reused", 1),
            ("stile_run_joined_total", "counter", "joined", 1),
            ("stile_run_memory_peak_max_bytes", "gauge", "mem_peak_max", 1),
            ("stile_run_last_exit_code", "gauge", "last_exit", 1),
            ("stile_run_last_cpu_seconds", "gauge", "last_cpu_usec", 1e-6),
            ("stile_run_last_memory_peak_bytes", "gauge", "last_mem_peak", 1),
            ("stile_run_last_end_timestamp_seconds", "gauge", "last_end", 1))
    lines: list[str] = []
    for name, typ, key, scale in spec:
        lines.append(f"# TYPE {name} {typ}")
        for k in sorted(agg):
            klass, repo, kind = k.split("|", 2)
            v = agg[k].get(key)
            if v is None:
                continue
            lines.append(f'{name}{{class="{_esc(klass)}",repo="{_esc(repo)}",kind="{_esc(kind)}"}} {v * scale:.15g}')
    return lines


def _entry(agg: dict, key: str) -> dict:
    while key not in agg and len(agg) >= MAX_KEYS:
        # Full (or over, from an older file): drop the least recently used key (last_end is its last-seen time). Its series disappears from the
        # textfile; the keys that stay only ever grow. A dropped key that comes back starts again at 0, which rate()
        # reads as a counter reset.
        del agg[min(agg, key=lambda k: agg[k].get("last_end", 0))]
    return agg.setdefault(key, {"runs": 0, "failed": 0, "unscoped": 0, "cpu_usec": 0, "mem_peak_max": 0})


def update_aggregate(agg: dict, klass: str, repo: str, kind: str, *, exit_code: int, cpu_usec: int | None,
                     mem_peak: int | None, scoped: bool, end: float,
                     io: tuple[int, int, bool] | None = None, exit_reason: str | None = None) -> None:
    """`io` is (read bytes, write bytes, estimated): the run's own block io; estimated means getrusage
    blocks x 512, or a process left in the scope that could not be read."""
    a = _entry(agg, f"{klass}|{repo}|{kind}")
    a["runs"] += 1
    a["failed"] += 1 if exit_code != 0 else 0
    a["unscoped"] += 0 if scoped else 1
    a["last_exit"], a["last_end"] = exit_code, end
    if exit_reason:
        a["last_exit_reason"] = exit_reason
        a.setdefault("exit_reasons", {})[exit_reason] = a.get("exit_reasons", {}).get(exit_reason, 0) + 1
    if cpu_usec is not None:
        a["cpu_usec"] += cpu_usec
        a["last_cpu_usec"] = cpu_usec
    if io is not None:
        a["read_bytes"] = a.get("read_bytes", 0) + io[0]
        a["write_bytes"] = a.get("write_bytes", 0) + io[1]
        a["io_estimated"] = a.get("io_estimated", 0) + (1 if io[2] else 0)
    if mem_peak is not None:
        a["mem_peak_max"] = max(a["mem_peak_max"], mem_peak)
        a["last_mem_peak"] = mem_peak


_warned: set[str] = set()


def _warn_once(key: str, msg: str) -> None:
    if key not in _warned:
        _warned.add(key)
        print(f"stile run: {msg}", file=sys.stderr)


def _write_textfile(textfile_dir: str, lines: list[str]) -> None:
    """Issue 101's atomic writer when it exists (`write_metrics(name, lines, *, directory) -> bool`), else, or when it
    returns False (folder missing), our own atomic write that also creates the folder. A TypeError (a changed signature) is
    reported once on stderr and also falls back, so metrics never vanish silently."""
    try:
        from .textfile import write_metrics  # issue 101
    except ImportError:
        write_metrics = None
    if write_metrics is not None:
        try:
            if write_metrics(TEXTFILE_NAME, lines, directory=textfile_dir):
                return
        except TypeError as e:
            _warn_once("textfile-api", f"stile.textfile.write_metrics does not take (name, lines, directory=): {e}; using the local writer")
    os.makedirs(textfile_dir, exist_ok=True)
    path = os.path.join(textfile_dir, TEXTFILE_NAME + ".prom")
    tmp = os.path.join(textfile_dir, f".{TEXTFILE_NAME}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(tmp, path)


def record_exit(state_dir: str, textfile_dir: str, klass: str, repo: str, kind: str, **fields) -> None:
    """Add one finished run to the aggregate (state_dir/run-class.json) and rewrite the textfile. Under a lock, so two
    scopes ending together lose nothing."""
    _change_aggregate(state_dir, textfile_dir, lambda agg: update_aggregate(agg, klass, repo, kind, **fields))


def record_reuse(state_dir: str, textfile_dir: str, klass: str, repo: str, kind: str, how: str) -> None:
    """Count a call answered by another run (`how`: reused or joined). It is not a run."""
    def count(agg: dict) -> None:
        a = _entry(agg, f"{klass}|{repo}|{kind}")
        a[how] = a.get(how, 0) + 1
    _change_aggregate(state_dir, textfile_dir, count)


def _change_aggregate(state_dir: str, textfile_dir: str, change: Callable[[dict], None]) -> None:
    with admit._flock(state_dir, "run-class.lock", 10):
        path = os.path.join(state_dir, "run-class.json")
        try:
            with open(path, encoding="utf-8") as f:
                agg = json.load(f)
        except (OSError, ValueError):
            agg = {}
        change(agg)
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(agg, f)
        os.replace(tmp, path)
        _write_textfile(textfile_dir, render(agg))


# ---------------------------------------------------------------- reading the scope's cgroup

def cgroup_dir(proc_cgroup: str = "/proc/self/cgroup", root: str = CGROUP_ROOT) -> str | None:
    try:
        with open(proc_cgroup, encoding="utf-8") as f:
            for line in f:
                if line.startswith("0::"):
                    return root + line[3:].strip()
    except OSError:
        pass
    return None


def read_scope(d: str | None) -> tuple[int | None, int | None]:
    """(cpu usage_usec, memory.peak bytes) of cgroup directory `d`; None for what cannot be read."""
    cpu = peak = None
    if d:
        try:
            with open(os.path.join(d, "cpu.stat"), encoding="utf-8") as f:
                for line in f:
                    if line.startswith("usage_usec "):
                        cpu = int(line.split()[1])
        except (OSError, ValueError):
            pass
        try:
            with open(os.path.join(d, "memory.peak"), encoding="utf-8") as f:
                peak = int(f.read().strip())
        except (OSError, ValueError):
            pass
    return cpu, peak


def read_scope_io(d: str | None) -> tuple[int, int] | None:
    """(read bytes, write bytes) summed over the devices of the scope's io.stat, or None when it is unreadable. On a
    user manager without the io controller (WSL) the file does not exist, so the caller falls back to an estimate."""
    if not d:
        return None
    try:
        with open(os.path.join(d, "io.stat"), encoding="utf-8") as f:
            r = w = 0
            seen = False
            for line in f:
                for field in line.split()[1:]:
                    k, _, v = field.partition("=")
                    if k in ("rbytes", "wbytes"):
                        seen = True
                        if k == "rbytes":
                            r += int(v)
                        else:
                            w += int(v)
            return (r, w) if seen else None
    except (OSError, ValueError):
        return None


def proc_io(path: str = "/proc/self/io") -> tuple[int, int] | None:
    """(read_bytes, write_bytes) of this process from /proc/self/io, or None when unreadable. Once the child is reaped its
    counters are folded in, and write_bytes counts at page-dirty time, so writeback still pending is covered."""
    try:
        v = {}
        with open(path, encoding="utf-8") as f:
            for line in f:
                k, _, n = line.partition(":")
                v[k] = int(n)
        return v["read_bytes"], v["write_bytes"]
    except (OSError, ValueError, KeyError):
        return None


def own_scope(d: str | None, klass: str, environ: Mapping[str, str] = os.environ) -> str | None:
    """`d` when it is the cgroup directory of this run's own scope (the class and run id of the run's marker), else None."""
    parts = environ.get(SCOPE_ENV, "").split(":")
    if not d or len(parts) != 3 or parts[0] != klass or not parts[1]:
        return None
    name = os.path.basename(d)
    return d if name.startswith(f"stile-{klass}-") and name.endswith(f"-{parts[1]}.scope") else None


def scope_pids(d: str | None) -> tuple[set[int], bool]:
    """(processes in cgroup `d` and below without this one, True when part of the list could not be read)."""
    missed = False
    pids: set[int] = set()
    for path, _, _ in os.walk(d) if d else ():
        try:
            with open(os.path.join(path, "cgroup.procs"), encoding="utf-8") as f:
                pids.update(int(line) for line in f)
        except (OSError, ValueError):
            missed = missed or os.path.exists(path)
    pids.discard(os.getpid())
    return pids, missed


def end_scope(d: str) -> None:
    """TERM, then KILL after STOP_KILL_S, every process in cgroup `d` and below but this one. The pidfd is opened before the
    membership check, so a pid that was reused is never signalled."""
    for sig in (signal.SIGTERM, signal.SIGKILL, signal.SIGKILL):
        for pid in scope_pids(d)[0]:
            with contextlib.suppress(OSError):
                fd = os.pidfd_open(pid)
                try:
                    at = cgroup_dir(f"/proc/{pid}/cgroup") or ""
                    if at == d or at.startswith(d + "/"):
                        signal.pidfd_send_signal(fd, sig)
                finally:
                    os.close(fd)
        end = time.monotonic() + (STOP_KILL_S if sig == signal.SIGTERM else 1.0)  # after KILL: only until they are gone
        while scope_pids(d)[0] and time.monotonic() < end:
            time.sleep(0.05)


def leftover_io(d: str | None, proc: str = "/proc") -> tuple[int, int, bool]:
    """(read bytes, write bytes, missed) of the processes still in cgroup `d` and below, without this one: what has not been
    reaped into our own /proc/self/io. missed means one that is still there could not be read, so the sums are a lower bound.
    Read after our own io, so a child we reap in between is not counted twice."""
    r = w = 0
    pids, missed = scope_pids(d)
    for pid in sorted(pids):  # a parent mostly before its child, so a child it reaps meanwhile is not counted twice
        io = proc_io(f"{proc}/{pid}/io")
        if io:
            r, w = r + io[0], w + io[1]
        else:
            missed = missed or os.path.exists(f"{proc}/{pid}")
    return r, w, missed


def rusage_io() -> tuple[int, int]:
    """(read bytes, write bytes) of the waited-for children, as ru_inblock/ru_oublock x 512. An estimate: it counts block
    io the kernel charged to those tasks, so buffered writes written back later by a flusher thread are not in it."""
    import resource
    u = resource.getrusage(resource.RUSAGE_CHILDREN)
    return int(u.ru_inblock) * 512, int(u.ru_oublock) * 512


def rusage_children() -> tuple[int, int]:
    """(cpu usec, peak RSS bytes) of the waited-for children: the unscoped fallback's stand-in for the cgroup."""
    import resource
    u = resource.getrusage(resource.RUSAGE_CHILDREN)
    return int((u.ru_utime + u.ru_stime) * 1e6), int(u.ru_maxrss) * 1024


def exit_code_of(rc: int) -> int:
    return 128 - rc if rc < 0 else rc


# ---------------------------------------------------------------- the wrapper (runs inside the scope)

def forward_signals() -> list[int]:
    """The signals the forwarder handles. SIGHUP and SIGQUIT do not exist on Windows."""
    sigs = [signal.SIGTERM, signal.SIGINT]
    if os.name == "posix":
        sigs += [signal.SIGHUP, signal.SIGQUIT]
    return sigs


class Forwarder:
    """Signal handlers that exist before the child does: a signal that arrives while the child is being spawned is kept and
    sent as soon as it exists. TERM, HUP and QUIT always go on; INT goes on only when stdin is not a terminal (a terminal's
    Ctrl-C already reaches the whole foreground group, so forwarding it too would send it twice)."""

    def __init__(self, isatty: Callable[[], bool] | None = None, on_stop: Callable[[], object] = lambda: None) -> None:
        self.child = None
        self.pending: list[int] = []
        self.stopped = self.tty_int = False  # a stop signal arrived; a terminal's Ctrl-C arrived
        self.on_stop = on_stop  # set before the handlers exist, so no stop signal can miss it
        self._isatty = isatty or (lambda: os.isatty(0))
        self.old: dict[int, object] = {}
        for sig in forward_signals():
            self.old[sig] = signal.signal(sig, self._on)

    def _on(self, n, frame) -> None:
        if n == signal.SIGINT and self._isatty():
            self.tty_int = True
            return
        if not self.stopped:
            self.stopped = True
            self.on_stop()
        if self.child is None:
            self.pending.append(n)
        else:
            self._send(n)

    def _send(self, n: int) -> None:
        try:
            self.child.send_signal(n)
        except (OSError, ProcessLookupError, ValueError):  # ValueError: Windows cannot send SIGINT to a child (the console does)
            pass

    def attach(self, child) -> None:
        self.child = child
        for n in self.pending:
            self._send(n)
        self.pending.clear()

    def restore(self) -> None:
        for sig, h in self.old.items():
            signal.signal(sig, h)


def log_line(path: str, line: str) -> None:
    with contextlib.suppress(OSError), open(path, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def scope_main(argv: list[str], *, popen=subprocess.Popen, cgroup: Callable[[], str | None] = cgroup_dir) -> int:
    """argv: --class C --repo R --kind K --state DIR --textfile DIR [--run-id ID] [--unscoped] -- cmd...
    Start the command, pass signals on, return its exit code, write the exit record. With --run-id (a keyed or detached
    run) the output is also logged and the result recorded."""
    from . import results
    opts: dict[str, str] = {}
    i = 0
    unscoped = False
    while i < len(argv) and argv[i] != "--":
        if argv[i] == "--unscoped":
            unscoped = True
            i += 1
        else:
            opts[argv[i][2:]] = argv[i + 1]
            i += 2
    cmd = argv[i + 1:]
    own = None if unscoped else own_scope(cgroup(), opts["class"])
    ended: list[tuple[int, int, bool]] = []  # once the scope is ended: the io of what was still in it
    if own:  # a stop signal ends the whole scope, at the latest STOP_GRACE_S later
        def overdue(n, frame) -> None:
            ended.append((0, 0, True))  # the command is still there; reaping it counts its io, the rest is lost
            end_scope(own)
        signal.signal(signal.SIGALRM, overdue)
    fwd = Forwarder(on_stop=(lambda: signal.setitimer(signal.ITIMER_REAL, STOP_GRACE_S)) if own else lambda: None)
    io0 = proc_io()
    rid = opts.get("run-id")
    if rid:
        results.update(opts["state"], rid, state="running", started=time.time(), pid=os.getpid())
    try:
        child = popen(cmd, **(PIPED if rid else {}))
    except OSError as e:
        print(f"stile run: {e}", file=sys.stderr)
        if rid:
            results.finish(opts["state"], rid, 127)
        return 127
    tee = results.Tee(child, results.log_path(opts["state"], rid)) if rid else None
    fwd.attach(child)
    rc = child.wait()
    code = exit_code_of(rc)
    if own:
        signal.setitimer(signal.ITIMER_REAL, 0)
        # a terminal's Ctrl-C is a stop only when the command ended by it: a debugger or REPL handles it and goes on
        if not ended and (fwd.stopped or (fwd.tty_int and code == 128 + signal.SIGINT)):
            ended.append(leftover_io(own))
            end_scope(own)
    cap, kills = cap_kills(own)
    if kills:
        print(cap_hit_line(cap, code), file=sys.stderr)
        if code == 0:  # something in the run was cut short: its 0 is no pass to reuse
            if rid:
                results.void(opts["state"], rid)
            else:
                results.touch_outer(os.environ)
    if unscoped:
        cpu, peak = rusage_children()
    else:
        cpu, peak = read_scope(cgroup())
    io1 = proc_io()
    exact = None if unscoped else read_scope_io(cgroup())
    if exact:
        io = (*exact, False)
    elif io0 and io1:  # the wrapper's own io is near zero; the delta is the reaped child's, pending writeback included
        left = ended[0] if ended else (0, 0, False) if unscoped else leftover_io(own)
        io = (max(0, io1[0] - io0[0]) + left[0], max(0, io1[1] - io0[1]) + left[1], left[2])
    else:
        io = (*rusage_io(), True)
    try:
        record_exit(opts["state"], opts["textfile"], opts["class"], opts["repo"], opts["kind"], exit_code=code,
                    cpu_usec=cpu, mem_peak=peak, scoped=not unscoped, end=time.time(), io=io)
    except Exception as e:  # a record is never a reason to change the command's exit code
        print(f"stile run: exit record not written: {e}", file=sys.stderr)
    if tee:  # after the stop handling, which ends the processes that would hold the pipes open
        tee.close()
        if kills:  # a detached run has no stderr: its log is what is left
            log_line(results.log_path(opts["state"], rid), cap_hit_line(cap, code))
        results.finish(opts["state"], rid, code, stopped=fwd.stopped or fwd.tty_int or rc < 0)
    elif fwd.stopped or fwd.tty_int or rc < 0:
        results.touch_outer(os.environ)  # a stopped run inside a keyed run leaves that one's check incomplete
    return code


# ---------------------------------------------------------------- the caller

# Windows process priority per class (CreateProcess flags): urgent above normal, normal/gpu below normal, background idle.
CREATE_SUSPENDED = 0x00000004
MEMORY_HIT_FRACTION = 0.9
INTERRUPT_GRACE_S = 5.0  # after Ctrl-C: how long the command gets to stop before it is terminated
WIN_PRIORITY = {"urgent": 0x00008000, "normal": 0x00004000, "gpu": 0x00004000, "background": 0x00000040}
WIN_PRIORITY_NAME = {"urgent": "above-normal", "normal": "below-normal", "gpu": "below-normal", "background": "idle"}


def run_windows(klass: str, repo: str, kind: str, cmd: list[str], *, state_dir: str, textfile_dir: str, cwd: str | None,
                environ: Mapping[str, str], popen=subprocess.Popen, job_factory: Callable | None = None, info: dict,
                memory_max: int | None = None, run_id: str | None = None) -> int:
    """Run `cmd` in the caller's console at the class's priority, in a job object that counts its CPU, peak memory and io, and
    write the same exit record a scope gives on Linux (metrics kind and class are the same). The environment, the working
    directory and the exit code pass through. Without a job (it cannot be made or assigned) the run goes ahead, recorded as
    unscoped with no figures. Ctrl-C: the command gets INTERRUPT_GRACE_S to stop, the record is written and stile exits 130.
    If stile itself is killed the command keeps running (as a systemd scope outlives its wrapper on Linux) with no record."""
    from . import results
    from . import winjob
    rid = environ.get(SCOPE_ENV, "::").split(":")[1]
    job = (job_factory or (lambda: winjob.Job.open(WIN_PRIORITY[klass], memory_max, name=job_name(rid) if rid else None)))()
    info["scoped"] = False
    info["priority"] = WIN_PRIORITY_NAME[klass]
    exe = shutil.which(cmd[0], path=environ.get("PATH")) if cmd else None  # PATHEXT: `code` finds code.cmd
    if exe:
        cmd = [exe, *cmd[1:]]
    flags = WIN_PRIORITY[klass] | (CREATE_SUSPENDED if job else 0)  # suspended until it is in the job
    try:
        child = popen(cmd, creationflags=flags, cwd=cwd, env=_child_env(environ), **(PIPED if run_id else {}))
    except OSError as e:
        print(f"stile run: {e}", file=sys.stderr)
        if job:
            job.close()
        if run_id:
            results.finish(state_dir, run_id, 127)
        return 127
    tee = None
    if run_id:
        results.update(state_dir, run_id, state="running", started=time.time(), pid=os.getpid())
        tee = results.Tee(child, results.log_path(state_dir, run_id))
    accounted = bool(job and job.assign(child))
    if memory_max and not accounted:
        print(f"stile run: warning: the memory cap of {format_size(memory_max)} is not applied: no job object", file=sys.stderr)
    if job and not getattr(job, "limits_ok", True):
        info["limits_unapplied"] = True
        print("stile run: warning: the job's priority class or memory cap could not be set; the run is not capped", file=sys.stderr)
    if job:
        try:
            resumed = job.resume(child) is not False
        except Exception as e:  # noqa: BLE001 - reported below, never raised
            print(f"stile run: resume: {e}", file=sys.stderr)
            resumed = False
        if not resumed:
            info["resume_failed"] = True
            print("stile run: warning: the suspended command could not be resumed; it may hang", file=sys.stderr)
    interrupted = False
    try:
        code = exit_code_of(child.wait())
    except KeyboardInterrupt:  # Ctrl-C reached the child through the shared console too; give it a moment, then stop it
        interrupted = True
        try:
            code = exit_code_of(child.wait(timeout=INTERRUPT_GRACE_S))
        except (subprocess.TimeoutExpired, KeyboardInterrupt):
            if not (job and job.terminate()):  # the job ends grandchildren too; without one only the direct child
                child.terminate()
            try:
                child.wait(timeout=INTERRUPT_GRACE_S)
            except (subprocess.TimeoutExpired, KeyboardInterrupt):
                pass
            code = 130
        code = 130 if code == 0 or code < 0 else code
    figures = job.usage() if accounted else None
    if job:
        job.close()
    info["scoped"] = figures is not None
    if figures is None:
        info["fallback"] = f"windows: no job object accounted the run; it ran at {WIN_PRIORITY_NAME[klass]} priority, recorded unscoped"
    cpu, peak, rd, wr = figures if figures else (None, None, None, None)
    # A job memory limit makes allocations fail, so the peak stays just under the limit: 90% and a failing exit counts as a hit.
    reason = "memory-max" if memory_max and peak is not None and peak >= MEMORY_HIT_FRACTION * memory_max and code != 0 else None
    if reason:
        info["exit_reason"] = reason
    near = near_cap_line(peak, memory_max) if reason and not interrupted else None
    if near:
        print(near, file=sys.stderr)
    try:
        record_exit(state_dir, textfile_dir, klass, repo, kind, exit_code=code, cpu_usec=cpu, mem_peak=peak,
                    scoped=figures is not None, end=time.time(), io=(rd, wr, False) if figures else None, exit_reason=reason)
    except Exception as e:  # a record is never a reason to change the command's exit code
        print(f"stile run: exit record not written: {e}", file=sys.stderr)
    if tee:
        tee.close()
        if near:
            log_line(results.log_path(state_dir, run_id), near)
        results.finish(state_dir, run_id, 130 if interrupted else code, stopped=interrupted)
    elif interrupted:
        results.touch_outer(environ)
    return 130 if interrupted else code


def nested_outer(environ: Mapping[str, str], state_dir: str, *, proc_cgroup: str = "/proc/self/cgroup",
                 windows: bool | None = None) -> tuple[str, bool] | None:
    """(outer class, outer has a memory cap) when this process runs inside an admitted `stile run --class`, else None.
    The env marker alone is not trusted: a daemon started from inside a run inherits it. Linux also needs this process's
    cgroup to be that run's own scope (`stile-<class>-...-<run id>.scope`); Windows needs a live run record for the id whose process is still the one that wrote it, and (when the run has a job) this process inside the run's named job."""
    parts = environ.get(SCOPE_ENV, "").split(":")
    if len(parts) != 3 or parts[0] not in CLASSES or not re.fullmatch(r"[0-9a-f]{6}", parts[1]) or parts[2] not in ("0", "1"):
        return None
    klass, rid, cap = parts
    if is_windows() if windows is None else windows:
        if not live_is_alive(os.path.join(state_dir, "live", rid)):
            return None
        from . import winjob  # the run's named job, when it got one: this process must be in it (None: no job, the file alone)
        return None if winjob.in_named_job(job_name(rid)) is False else (klass, cap == "1")
    try:
        with open(proc_cgroup, encoding="utf-8") as f:
            lines = [ln[3:].strip() for ln in f if ln.startswith("0::")]
    except OSError:
        return None
    for path in lines:
        for seg in path.split("/"):
            if seg.startswith(f"stile-{klass}-") and seg.endswith(f"-{rid}.scope"):
                return klass, cap == "1"
    return None


def run_in_place(outer: tuple[str, bool], klass: str, cmd: list[str], memory_max: int | None, *, cwd: str | None,
                 environ: Mapping[str, str], popen=subprocess.Popen, state_dir: str = "", run_id: str | None = None) -> int:
    """Inside an admitted run: no admission, scope, job or exit record. The command runs here; its exit code passes through.
    A keyed run (`run_id`) still logs its output and records its result."""
    from . import results
    oklass, ocap = outer
    if CLASSES.index(klass) < CLASSES.index(oklass):
        print(f"stile run: note: already inside an admitted {oklass} run; keeping {oklass} (not {klass})", file=sys.stderr)
    if memory_max or (memory_max == 0 and ocap):  # None: not given; 0 ("none") loses only to a cap
        print("stile run: note: --memory-max ignored inside an admitted run; "
              + ("the outer run's cap governs" if ocap else "the outer run has no cap"), file=sys.stderr)
    scope = cgroup_dir() if run_id else None  # the outer run's: a kill in it while this command runs voids this pass
    killed = cap_kills(scope)[1]
    fwd = Forwarder()
    try:
        child = popen(cmd, env=_child_env(environ), cwd=cwd, **(PIPED if run_id else {}))
    except OSError as e:
        print(f"stile run: {e}", file=sys.stderr)
        fwd.restore()
        if run_id:
            results.finish(state_dir, run_id, 127)
        return 127
    tee = None
    if run_id:
        results.update(state_dir, run_id, state="running", started=time.time(), pid=os.getpid())
        tee = results.Tee(child, results.log_path(state_dir, run_id))
    try:
        fwd.attach(child)
        rc = child.wait()
        code = exit_code_of(rc)
    finally:
        fwd.restore()
    if tee:
        tee.close()
        if code == 0 and cap_kills(scope)[1] > killed:
            results.void(state_dir, run_id)
        results.finish(state_dir, run_id, code, stopped=fwd.stopped or fwd.tty_int or rc < 0)
    elif fwd.stopped or fwd.tty_int or rc < 0:
        results.touch_outer(environ)
    return code


def run_classed(m, p, klass: str, cmd: list[str], *, label: str | None = None, state_dir: str,
                textfile_dir: str, cwd: str | None = None, environ: Mapping[str, str] = os.environ,
                popen=subprocess.Popen, available: bool | None = None, admit_wait_fn: Callable | None = None,
                suffix: str | None = None, job_factory: Callable | None = None,
                memory_max: int | None = None, proc_cgroup: str = "/proc/self/cgroup",
                run_id: str | None = None) -> tuple[int, dict]:
    """Admit, then run `cmd` in class `klass`. Returns (exit code, info). info: unit, scoped, fallback reason.
    If the caller dies mid-run the command keeps running: it still has its scope and its exit record. Stopping a user service
    the caller runs in stops the scope too."""
    from . import results
    if klass not in CLASSES:
        raise Usage(f"--class must be one of {', '.join(CLASSES)}")
    if not cmd:
        raise Usage("give the command after --, e.g. stile run --class background -- cargo build")
    outer = nested_outer(environ, state_dir)
    if outer:
        code = run_in_place(outer, klass, cmd, memory_max, cwd=cwd, environ=environ, popen=popen, state_dir=state_dir,
                            run_id=run_id)
        return code, {"nested": True, "class": outer[0]}
    cwd = cwd or admit.safe_cwd()
    repo, tree = labels(m, p, cmd, cwd)
    kind = kind_of(label, cmd)
    suffix = run_id or suffix or secrets.token_hex(3)
    # memory_max: None = --memory-max not given, 0 = "none". Only a background run has a default.
    cap_source = "--memory-max"
    if memory_max is None and klass == "background":
        memory_max = m.placements[p].background_memory_max
        cap_source = "default for background; --memory-max to change"
    memory_max = memory_max or None
    cap_line = (f"stile run: memory cap {format_size(memory_max)} ({cap_source})"
                if memory_max and klass == "background" else None)
    unit = unit_name(klass, repo, tree, environ.get("HERDR_PANE_ID"), kind, suffix)
    marked = {**environ, SCOPE_ENV: f"{klass}:{suffix}:{1 if memory_max else 0}"}
    info: dict = {"unit": unit, "class": klass, "repo": repo, "kind": kind}
    if is_windows():  # no cgroups or slices: run directly at the class's process priority, accounted by a job object
        live = os.path.join(state_dir, "live", suffix)
        try:
            (admit_wait_fn or admit_wait)(m, p, klass, f"stile run --class {klass} {kind}")
            try:  # without the record a nested run just gets its own admission
                os.makedirs(os.path.dirname(live), exist_ok=True)
                sweep_live(os.path.dirname(live))
                with open(live, "w", encoding="utf-8") as f:
                    f.write(live_record(os.getpid()))
            except OSError:
                pass
            if cap_line:
                print(cap_line, file=sys.stderr)
            code = run_windows(klass, repo, kind, cmd, state_dir=state_dir, textfile_dir=textfile_dir, cwd=cwd, environ=marked,
                               popen=popen, job_factory=job_factory, info=info, memory_max=memory_max, run_id=run_id)
        finally:
            drop_live(live)
        return code, info
    (admit_wait_fn or admit_wait)(m, p, klass, f"stile run --class {klass} {kind}")
    scoped = systemd_available(environ=environ) if available is None else available
    env = _child_env(marked if scoped else environ)  # no marker without a scope: the cgroup check could never pass
    pkg_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env["PYTHONPATH"] = pkg_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    inner = [sys.executable, "-m", "stile.runclass", "--class", klass, "--repo", repo, "--kind", kind, "--state", state_dir,
             "--textfile", textfile_dir] + (["--run-id", run_id] if run_id else []) + ([] if scoped else ["--unscoped"]) + ["--", *cmd]
    argv = scope_argv(unit, klass, inner, memory_max, caller_service(proc_cgroup)) if scoped else inner
    info["scoped"] = scoped
    if memory_max and not scoped:
        print(f"stile run: warning: the memory cap {format_size(memory_max)} needs a systemd scope and is not applied",
              file=sys.stderr)
    elif cap_line:
        print(cap_line, file=sys.stderr)
    if not scoped:
        info["fallback"] = "systemd-run or the user manager is unavailable: ran without a scope"
        print(f"stile run: warning: {info['fallback']}; the {klass} class does not apply (recorded as unscoped)", file=sys.stderr)
    fwd = Forwarder()  # before the spawn: a TERM in the spawn window is forwarded once the child exists
    child = None
    try:
        try:
            child = popen(argv, env=env)
        except OSError as e:
            print(f"stile run: {e}", file=sys.stderr)
            if run_id:
                results.finish(state_dir, run_id, 127)
            return 127, info
        if run_id:  # the wrapper outlives a killed caller: it owns the record from the moment it exists
            results.update(state_dir, run_id, only_waiting=True, pid=child.pid)
        fwd.attach(child)
        rc = child.wait()
    finally:
        fwd.restore()
    return exit_code_of(rc), info


if __name__ == "__main__":
    sys.exit(scope_main(sys.argv[1:]))
