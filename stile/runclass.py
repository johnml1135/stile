"""`stile run --class urgent|normal|background`: run a command in a transient user scope under a priority slice (ADR 0012).

Two processes. The caller (`run_classed`) admits the run, holds its lease for its own lifetime, and starts
`systemd-run --user --scope --slice=stile-<class>.slice --unit=<name> --collect -- python -m stile.runclass ...`.
systemd-run execs into that wrapper inside the scope. The wrapper (`scope_main`) starts the real command, forwards
SIGTERM, SIGHUP and SIGQUIT to it, and when it exits reads the scope's own cgroup (cpu.stat usage_usec, memory.peak) while
the scope is still alive, adds the totals to a small aggregate and rewrites a node_exporter textfile. Reading from inside
the scope is what gets the last seconds a cAdvisor scrape misses. See docs/run-class.md.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Mapping

from . import admit, spawn
from .errors import Usage

CLASSES = ("urgent", "normal", "background")
POLL_S = 5.0
WARN_EVERY_S = 60.0
MAX_KEYS = 200  # aggregate keys (class, repo, kind) kept; more fold into kind "other"
TEXTFILE_NAME = "stile_run"
PART_MAX = 24
CGROUP_ROOT = "/sys/fs/cgroup"


def part(s: str) -> str:
    """One unit-name component: letters, digits and underscore only, at most PART_MAX characters. Everything else (dash,
    colon, dot, space, backslash, anything a repo or pane id or label may hold) becomes `_`, so a component never holds a
    dash and cannot be read as extra structure, and systemd needs no escaping."""
    out = re.sub(r"[^A-Za-z0-9]", "_", s)[:PART_MAX].strip("_")
    return out or "x"


def kind_of(label: str | None, cmd: list[str]) -> str:
    if label:
        return part(label)
    return part(os.path.basename(cmd[0])) if cmd else "x"


def unit_name(klass: str, repo: str, worktree: str, pane: str | None, kind: str, suffix: str) -> str:
    return "-".join(("stile", klass, part(repo), part(worktree), part(pane) if pane else "nopane", kind, suffix)) + ".scope"


def worktree_of(cwd: str) -> str:
    try:
        out = subprocess.run(["git", "-C", cwd, "rev-parse", "--show-toplevel"], capture_output=True, text=True, timeout=30,
                             check=False, stdin=subprocess.DEVNULL, **spawn.kw()).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        out = ""
    return os.path.basename((out or cwd).rstrip("/\\")) or "x"


def scope_argv(unit: str, klass: str, inner: list[str]) -> list[str]:
    # systemd-run expands dollar words in the command (found by the real check: a doubled dollar reached the command as one),
    # so every dollar sign is doubled; percent signs and backslashes pass through untouched.
    dollar = chr(36)
    return ["systemd-run", "--user", "--scope", f"--slice=stile-{klass}.slice", f"--unit={unit}", "--collect", "--quiet",
            "--", *(a.replace(dollar, dollar * 2) for a in inner)]


def systemd_available(which: Callable[[str], str | None] = shutil.which, environ: Mapping[str, str] = os.environ,
                      exists: Callable[[str], bool] = os.path.exists) -> bool:
    """systemd-run is on PATH and the user manager's bus is reachable (its runtime dir holds the socket)."""
    if os.name == "nt" or not which("systemd-run"):
        return False
    rt = environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return exists(os.path.join(rt, "bus")) or bool(environ.get("DBUS_SESSION_BUS_ADDRESS"))


# ---------------------------------------------------------------- admission

def admit_wait(m, p, klass: str, jobs: int, reason: str, *, holder: int | None = None, admit_fn: Callable | None = None,
               floors_fn: Callable | None = None, sleep: Callable[[float], None] = time.sleep,
               warn: Callable[[str], None] | None = None, now: Callable[[], float] = time.monotonic) -> str:
    """Block until the class is admitted; return the admit reason. normal: `stile admit --lease` for this process. urgent:
    the same, and when that waits, the release-blocker path (load ceiling doubled, jobs cap skipped; memory and disk floors
    and the repo's single release-blocker lease stay). background: only the memory and disk floors, no lease."""
    holder = os.getpid() if holder is None else holder
    warn = warn or (lambda s: print(s, file=sys.stderr))
    last = -WARN_EVERY_S
    while True:
        if klass == "background":
            v = (floors_fn or admit.admit_floors)(m, p, jobs)
            ok, why = v.start, v.reason
        else:
            args = _admit_args(jobs, holder, reason if klass == "urgent" else None)
            r = (admit_fn or admit.cmd_admit)(m, p, args)
            ok, why = bool(r.get("start")), str(r.get("reason", ""))
        if ok:
            return why
        t = now()
        if t - last >= WARN_EVERY_S:
            warn(f"stile run: waiting for {klass} admission: {why}")
            last = t
        sleep(POLL_S)


def _admit_args(jobs: int, holder: int, blocker: str | None):
    import argparse
    return argparse.Namespace(jobs=jobs, release_blocker=blocker, lease=True, hold_pid=holder, shrink=False, release=False,
                              json=True)


# ---------------------------------------------------------------- the aggregate and the textfile

def _esc(v: str) -> str:
    return v.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def render(agg: Mapping[str, Mapping]) -> list[str]:
    """Prometheus text lines for the aggregate. One series set per (class, repo, kind), never per run."""
    spec = (("stile_run_total", "counter", "runs", 1), ("stile_run_failed_total", "counter", "failed", 1),
            ("stile_run_unscoped_total", "counter", "unscoped", 1),
            ("stile_run_cpu_seconds_total", "counter", "cpu_usec", 1e-6),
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


def update_aggregate(agg: dict, klass: str, repo: str, kind: str, *, exit_code: int, cpu_usec: int | None,
                     mem_peak: int | None, scoped: bool, end: float) -> None:
    key = f"{klass}|{repo}|{kind}"
    if key not in agg and len(agg) >= MAX_KEYS:
        key = f"{klass}|{repo}|other"
    a = agg.setdefault(key, {"runs": 0, "failed": 0, "unscoped": 0, "cpu_usec": 0, "mem_peak_max": 0})
    a["runs"] += 1
    a["failed"] += 1 if exit_code != 0 else 0
    a["unscoped"] += 0 if scoped else 1
    a["last_exit"], a["last_end"] = exit_code, end
    if cpu_usec is not None:
        a["cpu_usec"] += cpu_usec
        a["last_cpu_usec"] = cpu_usec
    if mem_peak is not None:
        a["mem_peak_max"] = max(a["mem_peak_max"], mem_peak)
        a["last_mem_peak"] = mem_peak


def _write_textfile(textfile_dir: str, lines: list[str]) -> None:
    try:
        from .textfile import write_metrics  # issue 101: the shared atomic writer
    except ImportError:
        write_metrics = None
    if write_metrics is not None:
        write_metrics(TEXTFILE_NAME, lines)
        return
    os.makedirs(textfile_dir, exist_ok=True)
    path = os.path.join(textfile_dir, TEXTFILE_NAME + ".prom")
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(tmp, path)


def record_exit(state_dir: str, textfile_dir: str, klass: str, repo: str, kind: str, **fields) -> None:
    """Add one finished run to the aggregate (state_dir/run-class.json) and rewrite the textfile. Under a lock, so two
    scopes ending together lose nothing."""
    with admit._flock(state_dir, "run-class.lock", 10):
        path = os.path.join(state_dir, "run-class.json")
        try:
            with open(path, encoding="utf-8") as f:
                agg = json.load(f)
        except (OSError, ValueError):
            agg = {}
        update_aggregate(agg, klass, repo, kind, **fields)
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


def rusage_children() -> tuple[int, int]:
    """(cpu usec, peak RSS bytes) of the waited-for children: the unscoped fallback's stand-in for the cgroup."""
    import resource
    u = resource.getrusage(resource.RUSAGE_CHILDREN)
    return int((u.ru_utime + u.ru_stime) * 1e6), int(u.ru_maxrss) * 1024


def exit_code_of(rc: int) -> int:
    return 128 - rc if rc < 0 else rc


# ---------------------------------------------------------------- the wrapper (runs inside the scope)

def scope_main(argv: list[str], *, popen=subprocess.Popen, cgroup: Callable[[], str | None] = cgroup_dir) -> int:
    """argv: --class C --repo R --kind K --state DIR --textfile DIR [--unscoped] -- cmd...
    Start the command, pass signals on, return its exit code, write the exit record."""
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
    try:
        child = popen(cmd)
    except OSError as e:
        print(f"stile run: {e}", file=sys.stderr)
        return 127
    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT):
        signal.signal(sig, lambda n, f, _c=child: _c.send_signal(n))
    signal.signal(signal.SIGINT, signal.SIG_IGN)  # a terminal sends it to the whole group, the command included
    rc = child.wait()
    code = exit_code_of(rc)
    if unscoped:
        cpu, peak = rusage_children()
    else:
        cpu, peak = read_scope(cgroup())
    try:
        record_exit(opts["state"], opts["textfile"], opts["class"], opts["repo"], opts["kind"], exit_code=code,
                    cpu_usec=cpu, mem_peak=peak, scoped=not unscoped, end=time.time())
    except Exception as e:  # a record is never a reason to change the command's exit code
        print(f"stile run: exit record not written: {e}", file=sys.stderr)
    return code


# ---------------------------------------------------------------- the caller

def run_classed(m, p, klass: str, cmd: list[str], *, jobs: int = 1, label: str | None = None, state_dir: str,
                textfile_dir: str, cwd: str | None = None, environ: Mapping[str, str] = os.environ,
                popen=subprocess.Popen, available: bool | None = None, admit_wait_fn: Callable | None = None,
                release_fn: Callable | None = None, suffix: str | None = None) -> tuple[int, dict]:
    """Admit, then run `cmd` in class `klass`. Returns (exit code, info). info: unit, scoped, fallback reason."""
    if klass not in CLASSES:
        raise Usage(f"--class must be one of {', '.join(CLASSES)}")
    if not cmd:
        raise Usage("give the command after --, e.g. stile run --class background -- cargo build")
    if jobs < 1:
        raise Usage("--jobs must be at least 1")
    cwd = cwd or admit.safe_cwd()
    repo = admit.repo_of(cwd)
    kind = kind_of(label, cmd)
    unit = unit_name(klass, repo, worktree_of(cwd), environ.get("HERDR_PANE_ID"), kind, suffix or secrets.token_hex(3))
    info: dict = {"unit": unit, "class": klass, "repo": repo, "kind": kind}
    if os.name == "nt":  # no cgroups or slices: run directly; background gets BELOW_NORMAL priority
        (admit_wait_fn or admit_wait)(m, p, klass, jobs, f"stile run {kind}")
        flags = 0x4000 if klass == "background" else 0  # BELOW_NORMAL_PRIORITY_CLASS
        info["scoped"] = False
        info["fallback"] = "windows: run directly" + (" at below-normal priority" if flags else "")
        try:
            return exit_code_of(popen(cmd, creationflags=flags).wait()), info
        except OSError as e:
            print(f"stile run: {e}", file=sys.stderr)
            return 127, info
        finally:
            (release_fn or admit.release_lease)(p, os.getpid())
    (admit_wait_fn or admit_wait)(m, p, klass, jobs, f"stile run --class {klass} {kind}")
    scoped = systemd_available(environ=environ) if available is None else available
    env = dict(environ)
    pkg_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env["PYTHONPATH"] = pkg_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    inner = [sys.executable, "-m", "stile.runclass", "--class", klass, "--repo", repo, "--kind", kind, "--state", state_dir,
             "--textfile", textfile_dir] + ([] if scoped else ["--unscoped"]) + ["--", *cmd]
    argv = scope_argv(unit, klass, inner) if scoped else inner
    info["scoped"] = scoped
    if not scoped:
        info["fallback"] = "systemd-run or the user manager is unavailable: ran without a scope"
        print(f"stile run: warning: {info['fallback']}; the {klass} class does not apply (recorded as unscoped)", file=sys.stderr)
    try:
        child = popen(argv, env=env)
    except OSError as e:
        print(f"stile run: {e}", file=sys.stderr)
        (release_fn or admit.release_lease)(p, os.getpid())
        return 127, info
    old = {}
    for sig in (signal.SIGTERM, signal.SIGHUP):
        old[sig] = signal.signal(sig, lambda n, f, _c=child: _c.send_signal(n))
    old[signal.SIGINT] = signal.signal(signal.SIGINT, signal.SIG_IGN)  # the terminal already sent it to the child
    try:
        rc = child.wait()
    finally:
        for sig, h in old.items():
            signal.signal(sig, h)
        (release_fn or admit.release_lease)(p, os.getpid())
    return exit_code_of(rc), info


if __name__ == "__main__":
    sys.exit(scope_main(sys.argv[1:]))
