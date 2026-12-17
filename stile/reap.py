"""`stile reap <pid>...`: kill a process only when the caller can prove it owns it (Linux and WSL only).

Agents run under a permission classifier that denies plain `kill`. This one narrow command can be allowed instead:
a PID is signalled only when (a) it is in a pid file inside the caller's working tree and the process is not newer
than that file (PID reuse), (b) it descends from the caller or its parent shell (never mere session membership: lanes
share a session), or (c) its cwd, or an absolute path in its command line (its own, never a parent's), lies inside the
caller's lane root. The lane root is the caller's git top level or, outside a git tree, the top-level directory directly
under the work root that holds the cwd; the work root itself, home and / are never a lane root. Anything else is refused
with the owner named and what would satisfy each check. System
services, earlyoom, herdr, agents' own CLIs and other users' processes are never signalled. Every call is logged to
<state>/reap/reap.jsonl.
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import os
import signal as _signal
import subprocess
import time
from dataclasses import dataclass, field

from . import cli, spawn, worktree_state
from .errors import NotGone, Refused, Usage
from .machine import Machine, Placement
from .paths import paths_for

START_SLACK_S = 2.0  # clock ticks are 10 ms and mtime is coarser; a process may start in the same second
PROTECTED = frozenset({
    "systemd", "init", "systemd-journald", "systemd-logind", "dbus-daemon", "sshd", "cron", "earlyoom", "herdr",
    "herdr-x", "claude", "codex", "agy", "wslservice", "wsl-pro-service", "login", "agetty", "snapd", "containerd", "dockerd",
})
_HOSTS = frozenset({"node", "python", "python3", "bash", "sh", "env", "dotnet", "bun", "deno"})
# SIGKILL does not exist on Windows; the name stays selectable so the CLI imports, and reap() refuses it there.
_SIGNALS = {"TERM": _signal.SIGTERM, "KILL": getattr(_signal, "SIGKILL", None)}
_ROOT_FLAGS = ("--root", "--project")
NO_LANE = ("the caller has no lane root: run stile from a git tree or a lane folder directly under {0}, "
           "not from {0} itself, home or /")


@dataclass
class Proc:
    pid: int
    ppid: int
    sid: int
    uid: int
    user: str
    start: float  # epoch seconds
    cwd: str
    argv: list[str]
    comm: str
    state: str = ""  # /proc state letter: R, S, D, T (stopped), t, Z (zombie)


def read_proc(pid: int) -> Proc | None:
    """One process from /proc, or None when it is gone or unreadable. comm, argv and cwd come from the same reader the
    worktree snapshot uses (worktree_state.proc_basics); the rest (state, times, owner) is reap's own."""
    base = f"/proc/{pid}"
    if (basics := worktree_state.proc_basics("/proc", pid)) is None:
        return None
    comm, argv, cwd = basics
    try:
        with open(f"{base}/stat", encoding="utf-8", errors="replace") as f:
            stat = f.read()
        rest = stat[stat.rindex(")") + 2:].split()  # fields from 3 (state) onward
        state = rest[0]
        ppid, sid, start_ticks = int(rest[1]), int(rest[3]), int(rest[19])
        with open(f"{base}/status", encoding="utf-8", errors="replace") as f:
            status = f.read()
        uid = next(int(line.split()[1]) for line in status.splitlines() if line.startswith("Uid:"))
        with open("/proc/stat", encoding="utf-8") as f:
            btime = next(int(line.split()[1]) for line in f if line.startswith("btime"))
    except (OSError, ValueError, StopIteration, IndexError):
        return None
    try:
        import pwd
        user = pwd.getpwuid(uid).pw_name
    except (ImportError, KeyError):
        user = str(uid)
    return Proc(pid, ppid, sid, uid, user, btime + start_ticks / os.sysconf("SC_CLK_TCK"), cwd, argv, comm, state)


def inside(path: str, root: str) -> bool:
    path, root = os.path.realpath(path), os.path.realpath(root)
    return path == root or path.startswith(root.rstrip("/") + "/")


def tree_of(cwd: str, work_root: str) -> str | None:
    """The caller's working tree: its git top level, when that lies strictly below the work root."""
    try:
        top = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=cwd, capture_output=True, text=True,
                             timeout=20, stdin=subprocess.DEVNULL, **spawn.kw()).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):  # not a git tree: no tree
        top = ""
    if not top:
        return None
    top = os.path.realpath(top)
    return top if inside(top, work_root) and top != os.path.realpath(work_root) else None


_SHARED_DIRS = frozenset({"tmp", "accum-bin", ".orphans", "_briefs"})


def _holds_checkout(folder: str) -> bool:
    """True when a git checkout (.git dir or file) sits one or two levels below folder: a container, not a lane."""
    try:
        for child in list(os.scandir(folder)):
            if not child.is_dir(follow_symlinks=False):
                continue
            if os.path.lexists(os.path.join(child.path, ".git")):
                return True
            try:
                if any(g.is_dir(follow_symlinks=False) and os.path.lexists(os.path.join(g.path, ".git"))
                       for g in list(os.scandir(child.path))):
                    return True
            except OSError:
                pass
    except OSError:
        return True  # unreadable: do not guess
    return False


_SHARED_PATTERNS = ("bin", "lib", "*-bin", "bin-*", "*-data", "*-build", "*.worktrees", "*-lanes", ".*")


def _container_rule(name: str, folder: str, extra: tuple[str, ...] = ()) -> str | None:
    """The shared/container rule that makes this top-level folder never a lane, or None."""
    if name in _SHARED_DIRS or name in extra:
        return f"{name} is a shared folder"
    for pat in _SHARED_PATTERNS:
        if fnmatch.fnmatchcase(name, pat):
            return f"the name matches the shared-folder pattern {pat}"
    if _holds_checkout(folder):
        return "it holds git checkouts one or two levels down (a container of lanes)"
    return None


def lane_check(cwd: str, work_root: str, shared_dirs: tuple[str, ...] = ()) -> tuple[str | None, str]:
    """(lane root, reason there is none). See lane_of. `shared_dirs` adds machine-file folder names to the built-in shared ones."""
    top = tree_of(cwd, work_root)
    if top:
        return top, ""
    root = os.path.realpath(work_root)
    home = os.path.realpath(os.path.expanduser("~"))
    cwd = os.path.realpath(cwd)
    if root in (home, "/"):
        return None, f"the work root {root} is home or /"
    if cwd == root or not cwd.startswith(root.rstrip("/") + "/"):
        return None, f"{cwd} is not inside a folder under {root}"
    first = cwd[len(root) + 1:].split("/", 1)[0]
    lane = os.path.join(root, first)
    if not os.path.isdir(lane):
        return None, f"{lane} is not a directory"
    rule = _container_rule(first, lane, shared_dirs)
    return (None, f"{lane} is not a lane: {rule}") if rule else (lane, "")


def lane_of(cwd: str, work_root: str) -> str | None:
    """The caller's lane root: its git top level, else the top-level directory under the work root holding the cwd.

    The fallback refuses shared folders: dot-dirs, `*.worktrees`, `*-lanes`, tmp, accum-bin, .orphans, _briefs, bin,
    lib, `*-bin`, `bin-*`, `*-data`, `*-build`, and any folder that holds a git checkout one or two levels down
    (it contains lanes, it is not one)."""
    return lane_check(cwd, work_root)[0]


def path_args(argv: list[str], cwd: str) -> list[str]:
    """Every path a command line names: absolute arguments, `--flag=/abs`, and --root/--project values.

    Any absolute argument counts: an orphan whose own command line points into your lane is yours. Only the target's own
    argv is read, never a parent's (shared wrappers and locks sit in ancestors)."""
    out = root_args(argv, cwd)
    for a in argv[1:]:
        val = a.split("=", 1)[1] if a.startswith("--") and "=" in a else a
        if val.startswith("/") and val != "/":
            out.append(val)
    return out


def root_args(argv: list[str], cwd: str) -> list[str]:
    """The directories named by --root / --project (also --flag=value) in a command line."""
    out: list[str] = []
    for i, a in enumerate(argv):
        for flag in _ROOT_FLAGS:
            val = None
            if a == flag and i + 1 < len(argv):
                val = argv[i + 1]
            elif a.startswith(flag + "="):
                val = a[len(flag) + 1:]
            if val:
                out.append(val if os.path.isabs(val) else os.path.join(cwd or "/", val))
    return out


def protected_name(pr: Proc) -> str | None:
    names = {pr.comm, os.path.basename(pr.argv[0]) if pr.argv else ""}
    if pr.argv and os.path.basename(pr.argv[0]) in _HOSTS:
        for a in pr.argv[1:4]:
            if not a.startswith("-"):
                names.add(os.path.basename(a))
                break
    hit = sorted(n for n in names if n in PROTECTED or n.startswith("systemd"))
    return hit[0] if hit else None


def pid_file_pids(path: str) -> set[int]:
    with open(path, encoding="utf-8", errors="replace") as f:
        return {int(t) for t in f.read().split() if t.isdigit()}


def owner_info(pr: Proc) -> dict:
    return {"user": pr.user, "cwd": pr.cwd, "cmdline": " ".join(pr.argv) or f"[{pr.comm}]",
            "start": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(pr.start))}


@dataclass
class Caller:
    pid: int
    ppid: int
    sid: int
    uid: int
    cwd: str
    tree: str | None
    work_root: str
    pid_file: str | None = None
    pid_file_error: str | None = None
    lane_reason: str = ""
    pid_file_pids: set[int] = field(default_factory=set)
    pid_file_mtime: float = 0.0


def make_caller(pid_file: str | None, work_root: str, cwd: str | None = None,
                shared_dirs: tuple[str, ...] = ()) -> Caller:
    cwd = os.path.realpath(cwd or os.getcwd())
    me = read_proc(os.getpid())
    c = Caller(os.getpid(), os.getppid(), me.sid if me else os.getsid(0), os.getuid(), cwd, None, work_root)
    c.tree, c.lane_reason = lane_check(cwd, work_root, shared_dirs)
    if pid_file:
        path = os.path.realpath(os.path.join(cwd, pid_file))
        c.pid_file = path
        if c.tree is None:
            c.pid_file_error = NO_LANE.format(work_root) + ": " + c.lane_reason
        elif not inside(path, c.tree):
            c.pid_file_error = f"{path} is not inside the lane root {c.tree}; write the pid file inside it"
        else:
            try:
                c.pid_file_mtime = os.stat(path).st_mtime
                c.pid_file_pids = pid_file_pids(path)
            except OSError as e:
                c.pid_file_error = f"cannot read {path}: {e.strerror}"
    return c


def descends_from(pr: Proc, ancestors: set[int], reader=read_proc) -> bool:
    seen: set[int] = set()
    cur = pr
    while cur.ppid > 1 and cur.ppid not in seen:
        if cur.ppid in ancestors:
            return True
        seen.add(cur.ppid)
        nxt = reader(cur.ppid)
        if nxt is None:
            return False
        cur = nxt
    return False


def judge(pr: Proc, c: Caller, reader=read_proc) -> tuple[str | None, list[str]]:
    """(allowing check, reasons it failed). A hard refusal returns (None, [reason]) with no ownership check made."""
    if pr.pid <= 1 or pr.pid == c.pid or pr.pid == c.ppid:
        return None, ["never: init, stile itself or its parent shell"]
    if pr.uid != c.uid:
        return None, [f"never: owned by another user ({pr.user})"]
    if not pr.argv:
        return None, ["never: a kernel thread or a process with no command line"]
    name = protected_name(pr)
    if name:
        return None, [f"never: {name} is a system service, earlyoom, herdr or an agent's own CLI"]
    fails: list[str] = []
    # (a) pid file
    if c.pid_file is None:
        fails.append("(a) no --pid-file given; pass one inside your lane root that lists the pid")
    elif c.pid_file_error:
        fails.append(f"(a) {c.pid_file_error}")
    elif pr.pid not in c.pid_file_pids:
        fails.append(f"(a) pid {pr.pid} is not listed in {c.pid_file}; add it to that file")
    elif pr.start > c.pid_file_mtime + START_SLACK_S:
        fails.append(f"(a) pid {pr.pid} started after {c.pid_file} was written: the PID was reused")
    else:
        return "pid-file", []
    # (b) true descendant of the caller or its parent shell. Session membership proves nothing: every lane of one
    # Claude session shares it.
    if descends_from(pr, {c.pid, c.ppid}, reader):
        return "descendant", []
    fails.append("(b) not a descendant of the caller or its parent shell; start it from this shell, or satisfy (a) or (c)")
    # (c) lane root: cwd, then absolute path arguments of the process itself (a parent's never grant a child)
    if c.tree is None:
        fails.append("(c) " + NO_LANE.format(c.work_root) + ": " + c.lane_reason)
    else:
        if pr.cwd and inside(pr.cwd, c.tree):
            return "cwd", []
        for r in path_args(pr.argv, pr.cwd):
            if inside(r, c.tree):
                return "path-arg", []
        fails.append(f"(c) cwd {pr.cwd or '?'} and the absolute paths in its own command line are outside "
                     f"the lane root {c.tree}; a shared bin directory does not count. Run stile from the lane that owns "
                     f"it, or pass --pid-file inside your lane")
    return None, fails


def log_path(p: Placement) -> str:
    return os.path.join(paths_for(p, os.environ).state, "reap", "reap.jsonl")


def log_records(p: Placement, results: list[dict], signal_name: str, dry: bool, extra: dict) -> None:
    try:
        path = log_path(p)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "ab") as f:
            for r in results:
                rec = {"at": time.time(), **extra, "signal": signal_name, "dry_run": dry, **r}
                f.write((json.dumps(rec) + "\n").encode("utf-8"))
    except OSError:
        pass  # a log failure must not stop a kill that was already allowed


def log_results(p: Placement, results: list[dict], signal_name: str, dry: bool, c: Caller) -> None:
    log_records(p, results, signal_name, dry, {"caller_pid": c.pid, "caller_cwd": c.cwd, "tree": c.tree})


GRACE_S = 20.0  # how long a signalled process gets to exit before SIGKILL; --grace 0 never escalates
SETTLE_S = 5.0  # with --grace 0: how long to wait for the one signal to take effect before reporting the survivor
STOPPED = frozenset("Tt")
REUSED = "reused"


def _gone(pid: int, pr: Proc, reader) -> str | None:
    """None when the judged process is gone (a zombie counts: it is dead, only its parent has yet to collect it),
    REUSED when the pid now belongs to a process with a different start time, else its state."""
    cur = reader(pid)
    if cur is None or cur.state == "Z":
        return None
    if cur.start != pr.start:
        return REUSED
    return cur.state or "?"


def _wait_gone(pid: int, pr: Proc, reader, timeout: float) -> str | None:
    deadline = time.monotonic() + timeout
    while True:
        state = _gone(pid, pr, reader)
        if state is None or state == REUSED or time.monotonic() >= deadline:
            return state
        time.sleep(0.05)


def _terminate(pid: int, pr: Proc, signal_name: str, reader, killer, grace: float,
               settle: float = SETTLE_S) -> tuple[str | None, list[str]]:
    """Signal a judged process until it is gone: SIGCONT first when stopped (a stopped process never acts on SIGTERM),
    then the requested signal, then SIGKILL after the grace period (never when grace is 0). Before every signal the pid's
    start time is re-read; a different one means the pid was reused, so nothing more is sent.
    Returns (survivor's state, None when gone, REUSED when the pid changed hands; the names of the signals sent)."""
    sent: list[str] = []

    def send(name: str, sig) -> bool:
        if _gone(pid, pr, reader) == REUSED:
            return False
        killer(pid, sig)
        sent.append(name)
        return True

    sigcont = getattr(_signal, "SIGCONT", None)
    if signal_name == "TERM" and pr.state in STOPPED and sigcont is not None:
        if not send("CONT", sigcont):
            return REUSED, sent
    if not send(signal_name, _SIGNALS[signal_name]):
        return REUSED, sent
    state = _wait_gone(pid, pr, reader, grace if grace > 0 else settle)
    sigkill = _SIGNALS["KILL"]
    if state is not None and state != REUSED and signal_name != "KILL" and sigkill is not None and grace > 0:
        if not send("KILL", sigkill):
            return REUSED, sent
        state = _wait_gone(pid, pr, reader, grace)
    return state, sent


def reap(pids: list[int], c: Caller, signal_name: str, dry: bool, *, reader=read_proc, killer=os.kill,
         grace: float = GRACE_S, settle: float = SETTLE_S) -> list[dict]:
    if _SIGNALS[signal_name] is None:
        raise Usage(f"--signal {signal_name} is not available on this platform")
    results: list[dict] = []
    for pid in pids:
        pr = reader(pid)
        if pr is None:
            results.append({"pid": pid, "status": "gone", "message": "no such process (or unreadable)"})
            continue
        via, fails = judge(pr, c, reader)
        rec = {"pid": pid, "owner": owner_info(pr)}
        if via is None:
            results.append({**rec, "status": "refused", "failed": fails})
            continue
        if dry:
            results.append({**rec, "status": "would-reap", "via": via})
            continue
        try:
            left, sent = _terminate(pid, pr, signal_name, reader, killer, grace, settle)
            escalated = "KILL" in sent and signal_name != "KILL"
            names = "/".join("SIG" + n for n in sent)
            if left == REUSED:
                results.append({**rec, "status": "gone", "via": via, "escalated": escalated, "sent": sent,
                                "message": f"pid {pid} changed hands (start time differs); not signalled again"
                                           + (f" (sent {names} before)" if sent else "")})
            elif left is None:
                results.append({**rec, "status": "reaped", "via": via, "signal": signal_name,
                                "escalated": escalated, "sent": sent})
            else:
                results.append({**rec, "status": "survived", "via": via, "signal": signal_name, "state": left,
                                "escalated": escalated, "sent": sent,
                                "message": f"still running in state {left} after {names}"})
        except ProcessLookupError:
            results.append({**rec, "status": "gone", "via": via, "message": "exited before the signal"})
        except PermissionError as e:
            results.append({**rec, "status": "refused", "failed": [f"the OS refused the signal: {e}"]})
    return results


def judge_dead_owner(pr: Proc, uid: int) -> list[str]:
    """Why a process whose owning session is gone must still not be signalled; empty when the hard rules allow it. The
    ownership proof is the dead CLAUDE_PID the caller established; every other refusal of `judge` applies unchanged."""
    if pr.pid <= 1 or pr.pid == os.getpid() or pr.pid == os.getppid():
        return ["never: init, stile itself or its parent shell"]
    if pr.uid != uid:
        return [f"never: owned by another user ({pr.user})"]
    if not pr.argv:
        return ["never: a kernel thread or a process with no command line"]
    if name := protected_name(pr):
        return [f"never: {name} is a system service, earlyoom, herdr or an agent's own CLI"]
    return []


def reap_dead_owner(procs: list[Proc], dry: bool, *, signal_name: str = "TERM", reader=read_proc, killer=os.kill,
                    grace: float = GRACE_S, settle: float = SETTLE_S) -> list[dict]:
    """Signal a process tree (root first) whose owning session is dead. All or nothing: if any member is refused by the
    hard rules, nothing in the tree is signalled. Each signal re-reads the start time, so a reused pid is never hit."""
    uid = os.getuid()
    results: list[dict] = []
    refused = [(pr, judge_dead_owner(pr, uid)) for pr in procs]
    if any(why for _, why in refused):
        for pr, why in refused:
            results.append({"pid": pr.pid, "owner": owner_info(pr), "status": "refused",
                            "failed": why or ["another process of the same tree is refused, so none is signalled"]})
        return results
    for pr in procs:
        rec = {"pid": pr.pid, "owner": owner_info(pr), "via": "dead-owner"}
        if dry:
            results.append({**rec, "status": "would-reap"})
            continue
        try:
            left, sent = _terminate(pr.pid, pr, signal_name, reader, killer, grace, settle)
        except ProcessLookupError:
            results.append({**rec, "status": "gone", "message": "exited before the signal"})
            continue
        except PermissionError as e:
            results.append({**rec, "status": "refused", "failed": [f"the OS refused the signal: {e}"]})
            continue
        if left == REUSED:
            results.append({**rec, "status": "gone", "sent": sent, "message": "the pid changed hands; not signalled again"})
        elif left is None:
            results.append({**rec, "status": "reaped", "signal": signal_name, "sent": sent})
        else:
            results.append({**rec, "status": "survived", "signal": signal_name, "state": left, "sent": sent,
                            "message": f"still running in state {left}"})
    return results


def _configure(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("pids", nargs="+", type=int, metavar="pid")
    sub.add_argument("--signal", default="TERM", choices=sorted(_SIGNALS), type=str.upper,
                     help="TERM (default; a stopped process is continued first, and SIGKILL follows after --grace) "
                     "or KILL")
    sub.add_argument("--grace", type=float, default=GRACE_S, metavar="SECONDS",
                     help=f"seconds a TERMed process gets before SIGKILL (default {GRACE_S:g}); 0 never escalates")
    sub.add_argument("--dry-run", action="store_true", help="judge and print, signal nothing")
    sub.add_argument("--pid-file", help="a pid file inside your lane root that lists the pid")


def _text(results: list[dict]) -> str:
    lines = []
    for r in results:
        o = r.get("owner")
        who = f" [{o['user']}, cwd {o['cwd']}, started {o['start']}, `{o['cmdline'][:200]}`]" if o else ""
        if r["status"] == "refused":
            lines.append(f"refused {r['pid']}{who}: " + "; ".join(r["failed"]))
        elif r["status"] == "survived":
            lines.append(f"survived {r['pid']} via {r['via']}{who}: {r['message']}")
        elif r["status"] == "gone":
            lines.append(f"gone {r['pid']}: {r['message']}")
        else:
            lines.append(f"{r['status']} {r['pid']} via {r['via']}{who}" + (" (escalated to SIGKILL)" if r.get("escalated") else ""))
    return "\n".join(lines) + "\n"


def cmd_reap(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    if p != "wsl":
        raise Usage("stile reap works on WSL only (it reads /proc)")
    work_root = m.placements["wsl"].repos_root
    c = make_caller(args.pid_file, work_root, shared_dirs=m.placements["wsl"].shared_dirs)
    results = reap(args.pids, c, args.signal, args.dry_run, grace=args.grace)
    log_results(p, results, args.signal, args.dry_run, c)
    refused = [r for r in results if r["status"] == "refused"]
    survived = [r for r in results if r["status"] == "survived"]
    payload: dict = {"results": results, "text": _text(results)}
    if refused:
        payload["ok"] = False
        payload["error"] = {"kind": Refused.kind,
                            "message": f"refused {len(refused)} of {len(results)}: " + _text(refused).strip()}
        payload["_exit"] = Refused.exit_code
    elif survived:
        payload["ok"] = False
        payload["error"] = {"kind": NotGone.kind, "message": "not gone: " + "; ".join(
            f"pid {r['pid']} still in state {r['state']} ({r['message']})" for r in survived)}
        payload["_exit"] = NotGone.exit_code
    return payload


cli.register("reap", _configure, cmd_reap)
