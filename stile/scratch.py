"""Scratch folders of ended Claude sessions (ADR 0010, docs/scratch.md): `<tmp>/claude-<uid>/s/<12 digits>/`.

`stile heal` deletes one that is quiet past `delete_after_hours` when the machine file opts in with
`[placements.wsl.scratch]`, and `stile scratch` lists them without touching anything. WSL only: it reads `/proc`.

Every check that cannot answer keeps the folder; only "not found" means absent. A folder holding a git repository is
checked with git and is kept when its local commits, stash, untracked files or non-deletion changes cannot be proven
absent. A session is live when `<config dir>/sessions/<pid>.json` names a pid that runs with that `procStart`; its
folder is the one its own transcript's `scratchpadDirectory` field names. While any live session's folder is not known,
only a folder that an ended session's transcript names may go.
"""
from __future__ import annotations

import argparse
import contextlib
import glob
import json
import os
import re
import shutil
import stat
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from . import cli, confine, gitx, worktree_state
from .machine import Machine, Placement

TMP = "/tmp"
PROC = "/proc"
MOUNTS = "/proc/self/mounts"
KEEP = "KEEP"
UNKNOWN_FOLDER = "a live session's folder is unknown"
_NAME = re.compile(r"[0-9]{12}")


class Unknown(Exception):
    """A check that could not answer; its text says which."""


@dataclass(frozen=True, slots=True)
class Folder:
    path: str
    quiet_since: float | None  # the newest mtime or ctime of anything in it, itself included; None: it could not be judged
    size: int  # bytes on disk
    kept: str | None  # why it must not be deleted, or None
    manual: bool = False  # a repository needs a person's decision
    overlay_work: tuple[str, ...] = ()  # must pass rmdir before any recursive removal


# ---------------------------------------------------------------- which folders are a running session's

def _stat(path: str, follow: bool = True) -> os.stat_result | None:
    """None only when there is no such file; any other error is not an answer."""
    try:
        return os.stat(path, follow_symlinks=follow)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as e:
        raise Unknown(f"cannot look at {path}: {e.strerror}") from None


def _names(folder: str) -> list[str]:
    """The entries of a folder, empty only when there is no such folder."""
    try:
        return os.listdir(folder)
    except (FileNotFoundError, NotADirectoryError):
        return []
    except OSError as e:
        raise Unknown(f"cannot list {folder}: {e.strerror}") from None


def _running(pid: int, proc_start, proc: str) -> bool:
    """False only when the record's process is certainly gone (no such pid, or the pid is another process now)."""
    try:
        with open(os.path.join(proc, str(pid), "stat"), encoding="utf-8", errors="replace") as f:
            text = f.read()
        ticks = text[text.rindex(")") + 2:].split()[19]
    except (FileNotFoundError, ProcessLookupError):
        return False
    except (OSError, ValueError, IndexError):
        return True
    return proc_start is None or str(proc_start) == ticks


def config_dirs(m: Machine, home: str, env=None) -> list[str]:
    """The declared Claude config dirs, `~/.claude`, every `~/.claude-*` and $CLAUDE_CONFIG_DIR: a session missed is a
    folder deleted under it, so more is better."""
    env = os.environ if env is None else env
    found = [home + d[1:] if d == "~" or d.startswith("~/") else d for d in m.agents.config_dirs]
    found += [os.path.join(home, ".claude"), *(os.path.join(home, n) for n in _names(home) if n.startswith(".claude-")),
              env.get("CLAUDE_CONFIG_DIR") or ""]
    return sorted({os.path.realpath(d) for d in found if d and (st := _stat(d)) is not None and stat.S_ISDIR(st.st_mode)})


def _live_sessions(roots: list[str], proc: str) -> dict[str, int]:
    """{session id: pid} of the sessions with a running process."""
    if not roots:
        raise Unknown("no Claude config dir was found, so running sessions are not known")
    live: dict[str, int] = {}
    for root in roots:
        folder = os.path.join(root, "sessions")
        for n in _names(folder):
            if not n.endswith(".json"):
                continue
            path = os.path.join(folder, n)
            pid = int(n[:-5]) if n[:-5].isdigit() else None
            try:
                with open(path, encoding="utf-8") as f:
                    d = json.load(f)
                pid = d["pid"] if isinstance(d.get("pid"), int) else pid
                sid, started = d.get("sessionId"), d.get("procStart")
            except FileNotFoundError:
                continue
            except (OSError, ValueError, AttributeError):
                if pid is not None and not _running(pid, None, proc):
                    continue
                raise Unknown(f"cannot read the session record {path}") from None
            if pid is not None and not _running(pid, started, proc):
                continue
            if pid is None or not isinstance(sid, str) or not sid:
                raise Unknown(f"the session record {path} names no pid or session")
            live[sid] = pid
    return live


def _named_folders(path: str, first: bool = False) -> set[str]:
    """The `scratchpadDirectory` of the transcript's environment records, and of nothing else: the same words in a
    message, or as a key of some tool's result, do not count. With `first`, the first one."""
    out: set[str] = set()
    with open(path, "rb") as f:
        for line in f:
            if b'"scratchpadDirectory"' not in line:
                continue
            try:
                d = json.loads(line)
                value = d["attachment"]["snapshot"]["scratchpadDirectory"] if d["type"] == "attachment" else None
            except (ValueError, KeyError, TypeError):
                continue
            if isinstance(value, str) and value:
                out.add(os.path.realpath(value))
                if first:
                    break
    return out


def _transcripts(root: str, sid: str) -> list[tuple[float, str]]:
    """(mtime, path) of the session's transcripts under one config dir."""
    projects = os.path.join(root, "projects")
    paths = (os.path.join(projects, proj, sid + ".jsonl") for proj in _names(projects))
    return [(st.st_mtime, path) for path in paths if (st := _stat(path)) is not None]


@dataclass(frozen=True, slots=True)
class Live:
    folders: dict[str, int]  # {scratchpad path: pid} of every running session
    sessions: frozenset[str]
    unknown: bool  # some running session's folder is not known


def live_folders(m: Machine, home: str, proc: str) -> Live:
    """The running sessions and the folders their own transcripts name, in any config dir. A session's folder is known
    only when all its transcripts can be read and the newest names one: an older one may name a folder it has left."""
    roots = config_dirs(m, home)
    sessions = _live_sessions(roots, proc)
    folders: dict[str, int] = {}
    unknown = False
    for sid, pid in sessions.items():
        found: list[tuple[float, str]] = []
        for root in roots:
            try:
                found += _transcripts(root, sid)
            except Unknown:
                unknown = True
        newest: set[str] = set()
        for _, path in sorted(found):
            try:
                newest = _named_folders(path)
            except OSError:
                newest, unknown = set(), True
            folders.update(dict.fromkeys(newest, pid))
        unknown = unknown or not newest
    return Live(folders, frozenset(sessions), unknown)


def ended_folders(m: Machine, home: str, live: frozenset[str]) -> set[str]:
    """The scratchpad paths that the transcript of a session that is not running names."""
    out: set[str] = set()
    for root in config_dirs(m, home):
        for path in glob.glob(os.path.join(glob.escape(root), "projects", "*", "*.jsonl")):
            if os.path.basename(path).removesuffix(".jsonl") not in live:
                with contextlib.suppress(OSError):
                    out |= _named_folders(path, first=True)
    return out


# ---------------------------------------------------------------- one folder

@dataclass(slots=True)
class _Walk:
    newest: float
    size: int = 0
    error: str | None = None
    mounted: bool = False
    repos: list[str] = field(default_factory=list)  # folders holding a `.git`, and git dirs not named `.git`
    overlay_work: list[str] = field(default_factory=list)


def _walk(top: str, st: os.stat_result, stop_after: float) -> _Walk:
    """Stats everything under `top` without following a symlink or entering another filesystem. Stops at the first entry
    changed after `stop_after`: such a folder is neither listed nor deleted."""
    w = _Walk(max(st.st_mtime, st.st_ctime), st.st_blocks * 512)
    stack = [(top, st)]
    while stack and w.newest <= stop_after:
        d, dst = stack.pop()
        try:
            try:
                with os.scandir(d) as it:
                    entries = list(it)
            except PermissionError:
                # Overlayfs leaves a mode-000 work directory. Link count alone cannot rule out regular files.
                if (d[len(top):].endswith("/ov/work/work") and dst.st_uid == os.getuid()
                        and stat.S_IMODE(dst.st_mode) == 0 and dst.st_nlink == 2):
                    w.overlay_work.append(d)
                    continue
                raise
            names = {e.name for e in entries}
            if ".git" not in d[len(top):].split(os.sep) and (".git" in names or {"HEAD", "objects", "refs"} <= names):
                w.repos.append(d)
            for e in entries:
                s = e.stat(follow_symlinks=False)
                w.newest = max(w.newest, s.st_mtime, s.st_ctime)
                w.size += s.st_blocks * 512
                if stat.S_ISDIR(s.st_mode):
                    if s.st_dev != st.st_dev:
                        w.mounted = True
                    else:
                        stack.append((e.path, s))
        except OSError as e:
            w.error = f"cannot read {d}: {e.strerror}"
    return w


def _mounted_under(path: str, mounts: str) -> bool:
    try:
        with open(mounts, "rb") as f:
            lines = f.read().split(b"\n")
    except OSError as e:
        raise Unknown(f"cannot read the mount table: {e.strerror}") from None
    for line in lines:
        parts = line.split()
        if len(parts) > 1:
            at = os.fsdecode(re.sub(rb"\\([0-7]{3})", lambda x: bytes([int(x[1], 8)]), parts[1]))
            if at == path or at.startswith(path + os.sep):
                return True
    return False


class _Processes:
    """One look at /proc: who has a cwd, exe, open or mapped file under a folder, or names it on a command line."""

    def __init__(self, proc: str):
        try:
            pids = [n for n in os.listdir(proc) if n.isdigit() and int(n) != os.getpid()]
        except OSError as e:
            raise Unknown(f"cannot list processes: {e.strerror}") from None
        self.snapshot = worktree_state.ProcSnapshot(proc, once=True)
        self.lines = [(pid, "\0".join(b[1])) for pid in pids if (b := worktree_state.proc_basics(proc, pid)) is not None]

    def using(self, path: str) -> str | None:
        if (held := self.snapshot.holders(path)):
            return f"in use: process {held[0].pid} ({held[0].kind})"
        return next((f"in use: process {pid} names it on its command line" for pid, line in self.lines if path in line), None)


def _inside(path: str, top: str) -> bool:
    return path == top or path.startswith(top + os.sep)


def _text(x: str) -> str:
    """A file name that is not UTF-8 must not stop the listing or the log."""
    return os.fsencode(x).decode("utf-8", "replace")


@dataclass
class _Run:
    """The settings of one look and what it read once."""
    m: Machine
    p: Placement
    now: float
    home: str
    proc: str
    mounts: str
    _live: Live | None = None
    _ended: set[str] | None = None
    _procs: _Processes | None = None

    def live(self) -> Live:
        if self._live is None:
            self._live = live_folders(self.m, self.home, self.proc)
        return self._live

    def ended(self) -> set[str]:
        if self._ended is None:
            self._ended = ended_folders(self.m, self.home, self.live().sessions)
        return self._ended

    def procs(self) -> _Processes:
        if self._procs is None:
            self._procs = _Processes(self.proc)
        return self._procs

    def fresh(self) -> "_Run":
        return _Run(self.m, self.p, self.now, self.home, self.proc, self.mounts)

    def _repo_reason(self, path: str) -> str | None:
        """Only an ordinary checkout can be disposable. A git dir may also hold another tree's index and refs."""
        gd = os.path.join(path, ".git")
        st = _stat(gd, follow=False)
        if st is None or not stat.S_ISDIR(st.st_mode):
            return "not a standalone checkout"
        if any(_stat(os.path.join(gd, name), follow=False)
               for name in ("worktrees", "modules", *worktree_state.GIT_LOCK_NAMES)):
            return "has linked worktrees, submodules or git locks"
        if any(k in os.environ for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
                                        "GIT_OBJECT_DIRECTORY", "GIT_NAMESPACE")):
            return "git environment could redirect the check"

        # Pin both paths so git cannot fall back to a parent repository. Keep status from refreshing the index:
        # even a survey would reset the quiet clock. Stop at the first reason, including warnings about unreadable files.
        checks = (
            ("status", "--porcelain=v1", "-z", "-uno", "--ignore-submodules=none"),
            ("ls-files", "-z", "-v", "--cached", "--others", "--exclude-standard"),
            ("stash", "list", "-1"),
            ("rev-list", "-1", "--all", "--not", "--remotes"),
        )
        for command in checks:
            result = gitx.run_git(self.m, self.p, path, "--git-dir=.git", "--work-tree=.", *gitx.SAFETY,
                                  *command, env={"GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1"},
                                  timeout_s=30, check=False)
            if result.code or result.timed_out or result.err:
                return f"git {command[0]} could not be checked"
            if not result.out:
                continue
            if command[0] == "stash":
                return "has a stash"
            if command[0] == "rev-list":
                return "has local-only commits"
            if not result.out.endswith("\0"):
                return f"incomplete git {command[0]} output"
            for row in result.out[:-1].split("\0"):
                if command[0] == "status":
                    if not row.startswith((" D ", "D  ")) or len(row) <= 3:
                        return "has modified files"
                elif not row.startswith("H ") or len(row) <= 2:  # ? untracked, S skip-worktree, lowercase assume-unchanged
                    return "has untracked files or unchecked index entries"
        return None

    def assess(self, path: str, quiet_hours: float) -> Folder | None:
        """The folder's state, or None when it is not a scratch folder of ours or changed within `quiet_hours`."""
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            return None
        if not _NAME.fullmatch(os.path.basename(path)) or not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            return None
        stop = self.now - quiet_hours * 3600
        w = _walk(path, st, stop)
        if w.newest > stop:
            return None
        # A large folder can take many git reads. Do those before the final session, KEEP, mount and process checks.
        if w.repos and not w.error and not w.mounted:
            try:
                if _mounted_under(path, self.mounts):
                    w.mounted = True
                else:
                    for repo in w.repos:
                        if why := self._repo_reason(repo):
                            count = len(w.repos)
                            noun = "repository" if count == 1 else "repositories"
                            reason = f"holds {count} git {noun}, a person decides: {os.path.relpath(repo, path)} {why}"
                            return Folder(path, w.newest, w.size, _text(reason), manual=True)
            except Unknown as e:
                return Folder(path, w.newest, w.size, _text(str(e)))
        reason = self._refusal(path, w)
        return Folder(path, w.newest, w.size, None if reason is None else _text(reason), overlay_work=tuple(w.overlay_work))

    def _refusal(self, path: str, w: _Walk) -> str | None:
        """Why the folder must stay. The order is the walk's answers, then sessions, KEEP, mounts and, last, processes."""
        try:
            if w.error:
                return w.error
            for scratchpad, pid in self.live().folders.items():
                if _inside(scratchpad, path):
                    return f"its session is running (pid {pid})"
            if self.live().unknown and not any(_inside(x, path) for x in self.ended()):
                return UNKNOWN_FOLDER
            if any(_stat(os.path.join(path, sub, KEEP), follow=False) for sub in ("", "scratchpad")):
                return "has a KEEP file"
            if w.mounted or _mounted_under(path, self.mounts):
                return "a filesystem is mounted on or under it"
            return self.procs().using(path)
        except Unknown as e:
            return str(e)


def base_dir(tmp: str) -> str | None:
    """`<tmp>/claude-<uid>/s`, when both are this user's real folders."""
    top = os.path.join(os.path.realpath(tmp), f"claude-{os.getuid()}")
    for d in (top, os.path.join(top, "s")):
        st = _stat(d, follow=False)
        if st is None or not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            return None
    return os.path.join(top, "s")


def _start(m: Machine, p: Placement, now: float | None, tmp: str | None, home: str | None, proc: str | None,
           mounts: str | None) -> tuple[_Run, list[str]]:
    run = _Run(m, p, time.time() if now is None else now, home or os.environ.get("HOME", ""), proc or PROC, mounts or MOUNTS)
    base = base_dir(tmp or TMP)
    return run, [os.path.join(base, n) for n in sorted(_names(base)) if _NAME.fullmatch(n)] if base else []


def survey(m: Machine, p: Placement, *, now: float | None = None, tmp: str | None = None, home: str | None = None,
           proc: str | None = None, mounts: str | None = None) -> list[Folder]:
    """Every scratch folder quiet for list_after_hours or longer. Reads only; empty without the opt-in."""
    if p != "wsl" or (facts := m.placements[p].scratch) is None:
        return []
    run, paths = _start(m, p, now, tmp, home, proc, mounts)
    out = []
    for path in paths:
        try:
            if (f := run.assess(path, facts.list_after_hours)) is not None:
                out.append(f)
        except OSError as e:
            out.append(Folder(path, None, 0, _text(f"cannot be judged: {e}")))
    return out


def _delete(path: str) -> None:
    def retry(fn, failed, exc):  # a read-only folder (a module cache) refuses; chmod folders only, never through a link
        for d in (os.path.dirname(failed), failed):
            if stat.S_ISDIR(os.lstat(d).st_mode):
                os.chmod(d, 0o700)
        if fn not in (os.unlink, os.rmdir):
            raise exc
        fn(failed)
    shutil.rmtree(path, onexc=retry)


def _remove_overlay_work(top: str, work: str) -> None:
    """Prove emptiness with rmdir, without following any parent replaced by a symlink since the survey."""
    parts = os.path.relpath(work, top).split(os.sep)
    with contextlib.ExitStack() as stack:
        parent = None
        for d in (top, *parts[:-1]):
            parent = os.open(d, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            stack.callback(os.close, parent)
        os.rmdir(parts[-1], dir_fd=parent)


def sweep(m: Machine, p: Placement, *, dry: bool, now: float | None = None, tmp: str | None = None, home: str | None = None,
          proc: str | None = None, mounts: str | None = None, delete: Callable[[str], None] = _delete,
          report: Callable[[str, str], None] = lambda status, text: None) -> list[tuple[str, str]]:
    """Delete (or, dry or report_only, name) every folder past delete_after_hours that nothing keeps. Each is judged
    again, from a fresh look, right before it goes; one that is not due is not checked further. (status, text) per
    folder, each also passed to `report` as it happens. One folder's error keeps that folder and no other; a folder that
    vanished (another pass) is no error."""
    if p != "wsl" or (facts := m.placements[p].scratch) is None:
        return []
    run, paths = _start(m, p, now, tmp, home, proc, mounts)
    out: list[tuple[str, str]] = []

    def say(status: str, text: str) -> None:
        out.append((status, _text(text)))
        report(status, _text(text))

    hours = facts.delete_after_hours
    for path in paths:
        try:
            f = run.assess(path, hours)
            if f is None or f.kept:
                continue
            only_name = dry or facts.report_only
            if not only_name:
                f = run.fresh().assess(path, hours)
                if f is None or f.kept:
                    continue
            what = f"{path} ({_mb(f.size)}, unchanged {(run.now - f.quiet_since) / 3600:.0f} h)"
            if only_name:
                say("would", f"would delete {what}" + (" (report-only)" if facts.report_only else ""))
                continue
            # Check every unreadable overlay directory before touching any files.
            for work in f.overlay_work:
                _remove_overlay_work(path, work)
            delete(path)
            say("fixed", f"deleted {what}")
        except Exception as e:  # noqa: BLE001 - it reads foreign files
            if os.path.lexists(path):
                say("failed", f"{path} was not deleted, or not all of it: {type(e).__name__}: {e}")
    return out


# ---------------------------------------------------------------- the listing

def _mb(n: int) -> str:
    return f"{n / 1024 ** 2:.1f} MB"


def _when(t: float) -> str:
    return time.strftime("%Y-%m-%d %H:%MZ", time.gmtime(t))


def lines(folders: list[Folder], facts, now: float) -> list[str]:
    out = []
    for f in folders:
        if f.quiet_since is None:
            out.append(f"{_text(f.path)}: kept: {f.kept}")
            continue
        due = f.quiet_since + facts.delete_after_hours * 3600
        head = f"{_text(f.path)} {_mb(f.size)}, quiet since {_when(f.quiet_since)}: "
        if now >= due:
            out.append(head + (f"kept: {f.kept}" if f.kept else
                               "would be deleted (report-only)" if facts.report_only else "will be deleted at the next heal"))
        else:
            out.append(head + f"will be deleted at {_when(due)}" + (f" unless still kept: {f.kept}" if f.kept else ""))
    return out


def _args(sub: argparse.ArgumentParser) -> None:
    pass


def cmd_scratch(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    facts = m.placements[p].scratch if p == "wsl" else None
    if facts is None:
        return {"placement": p, "folders": [], "text": "scratch cleanup is not declared here ([placements.wsl.scratch])"}
    if (why := confine.confined(p, lane_env=m.lanes.env)):
        return {"placement": p, "confined": why, "folders": [],
                "text": f"stile scratch does not run here ({why}): {confine.HINT}."}
    now = time.time()
    folders = survey(m, p, now=now)
    text = lines(folders, facts, now) or [f"no scratch folder has been quiet for {facts.list_after_hours:g} h"]
    rows = [{"path": f.path, "bytes": f.size, "quiet_since": f.quiet_since, "kept": f.kept,
             "delete_at": None if f.quiet_since is None else f.quiet_since + facts.delete_after_hours * 3600}
            for f in folders]
    return {"placement": p, "report_only": facts.report_only, "folders": rows, "text": "\n".join(text)}


cli.register("scratch", _args, cmd_scratch,
             help="List ended Claude session scratch folders due for deletion or kept (WSL only).")
