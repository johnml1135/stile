"""Disk reclaim: what `stile heal` frees when a `[disks]` entry is below its `warn_gb` (ADR 0010).

Everything here deletes, never compacts. Three kinds of thing may go, each only when it sits on a low disk:
  * sccache entries beyond the machine file's cache cap (oldest first),
  * stale temp folders and files that no live process holds,
  * clean, landed, idle worktrees, through the worktree remover and its verdict (never forced).
The functions return plain facts; `heal.heal_disk_reclaim` turns them into logged heal actions.
"""
from __future__ import annotations

import bisect
import ntpath
import os
import posixpath
import shutil
import stat
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass

from . import spawn
from .machine import DiskFact, Placement

GIB = 1024 ** 3
LANDED = ("at-base", "merged", "squash-merged", "patch-merged", "pr-merged")  # HEAD's work is in the base branch


def gb(n: float) -> str:
    return f"{n / GIB:.2f} GB"


# ---------------------------------------------------------------- which disk, and is it low

def disk_of(p: Placement, path: str, disks: tuple[DiskFact, ...]) -> DiskFact | None:
    """The `[disks]` entry that holds `path`: the longest matching root on WSL, the same drive on Windows."""
    if p == "windows":
        drive = ntpath.splitdrive(path)[0].lower()
        best = next((d for d in disks if drive and ntpath.splitdrive(d.path)[0].lower() == drive), None)
    else:
        best = None
        for d in disks:
            root = d.path.rstrip("/")
            if (path == d.path or path == root or path.startswith(root + "/")) and (best is None or len(d.path) > len(best.path)):
                best = d
    if best is None:
        return None
    try:
        want = os.stat(path).st_dev
    except OSError:
        return best  # a path that is not there (a pure-logic question): the root decides
    try:
        got = os.stat(best.path).st_dev
    except OSError:
        return None
    return best if got == want else None  # another mount (tmpfs, a drive mapped in) than the listed disk: not that disk's space


def free_gb(path: str) -> float | None:
    try:
        return shutil.disk_usage(path).free / GIB
    except OSError:
        return None


def low_disks(disks: tuple[DiskFact, ...], free_of: Callable[[str], float | None] = free_gb) -> list[tuple[DiskFact, float]]:
    """Disks whose free space is known and below warn_gb. An unreadable disk is not "low": reclaim never acts on a guess."""
    out = []
    for d in disks:
        free = free_of(d.path)
        if free is not None and free < d.warn_gb:
            out.append((d, free))
    return out


# ---------------------------------------------------------------- sizes and ages

@dataclass(frozen=True, slots=True)
class Tree:
    size: int
    newest: float  # newest mtime of anything in it
    foreign: bool  # something in it belongs to another user
    special: bool  # a socket, fifo or device: a live process may be talking through it
    checkout: bool  # a .git inside: a git checkout or worktree, which only the worktree remover may delete


def inspect(path: str, uid: int | None) -> Tree:
    """Size, newest mtime and the two "do not touch" facts of a file or folder (links are never followed)."""
    size, newest, foreign, special, checkout = 0, 0.0, False, False, False
    stack = [path]
    while stack:
        cur = stack.pop()
        try:
            st = os.lstat(cur)
        except OSError:
            continue
        checkout = checkout or os.path.basename(cur) == ".git"
        size += st.st_size
        newest = max(newest, st.st_mtime, st.st_ctime)  # tar, cp -a and unzip keep old mtimes; ctime is when it really arrived
        if uid is not None and st.st_uid != uid:
            foreign = True
        if stat.S_ISDIR(st.st_mode) and not os.path.isjunction(cur):  # a junction is a link: never walked
            try:
                with os.scandir(cur) as it:
                    stack.extend(e.path for e in it)
            except OSError:
                special = True  # a folder we cannot read is not one we may delete
        elif not (stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode) or os.path.isjunction(cur)):
            special = True
    return Tree(size, newest, foreign, special, checkout)


# ---------------------------------------------------------------- who holds a path

class Holders:
    """A snapshot of what live processes hold: working directories, executables, mapped files and open files (/proc),
    and each command line. A process whose fds cannot be read (another user's) is counted in `blind`, not guessed at."""

    def __init__(self, root: str = "/proc", self_pid: int | None = None):
        self.root = root
        self.paths: list[tuple[str, str]] = []
        self.cmdlines: list[tuple[str, str]] = []  # (pid, command line)
        self.claude_cwds: list[str] = []
        self.blind: list[str] = []  # live processes (not kernel threads) whose files and folders could not be read
        self.live = True
        try:
            pids = [x for x in os.listdir(root) if x.isdigit()]
        except OSError:
            self.live = False  # no process list: nothing can be shown to be unheld
            return
        for pid in pids:
            self._read(pid)
        self.paths.sort()
        self._keys = [x[0] for x in self.paths]

    def _read(self, pid: str) -> None:
        base = os.path.join(self.root, pid)
        try:
            with open(os.path.join(base, "cmdline"), "rb") as f:
                cmd = f.read().replace(b"\0", b" ").decode("utf-8", "replace")
        except OSError:
            return  # gone
        if cmd.strip():
            self.cmdlines.append((pid, cmd))
        seen_any = False
        cwd = ""
        for link in ("cwd", "exe", "root"):
            try:
                target = os.readlink(os.path.join(base, link)).removesuffix(" (deleted)")
            except OSError:
                continue
            seen_any = True
            if link == "cwd":
                cwd = target
            if link != "root" and target.startswith("/"):
                self.paths.append((target, pid))
        try:
            for fd in os.listdir(os.path.join(base, "fd")):
                try:
                    t = os.readlink(os.path.join(base, "fd", fd)).removesuffix(" (deleted)")
                except OSError:
                    continue
                if t.startswith("/"):
                    self.paths.append((t, pid))
            seen_any = True
        except OSError:
            pass
        try:
            with open(os.path.join(base, "maps"), errors="replace") as f:
                mapped = set()
                for line in f:
                    parts = line.rstrip("\n").split(None, 5)
                    if len(parts) == 6 and parts[5].startswith("/"):
                        mapped.add(parts[5].removesuffix(" (deleted)"))
            self.paths.extend((t, pid) for t in mapped)
        except OSError:
            pass
        if not seen_any and cmd.strip():  # kernel threads have no command line and hold no temp files
            self.blind.append(pid)
        if "claude" in cmd.lower() and cwd:
            self.claude_cwds.append(cwd)

    def holder(self, path: str) -> str | None:
        """The pid of a process holding `path` or anything under it, else None."""
        if not self.live:
            return "?"
        i = bisect.bisect_left(self._keys, path)
        if i < len(self._keys) and self._keys[i] == path:
            return self.paths[i][1]
        prefix = path.rstrip("/") + "/"
        i = bisect.bisect_left(self._keys, prefix)
        if i < len(self._keys) and self._keys[i].startswith(prefix):
            return self.paths[i][1]
        for pid, cmd in self.cmdlines:
            if path in cmd:
                return pid
        return None

    def claude_slug_live(self, name: str) -> bool:
        """True when a live Claude session works in the project whose slug (its cwd with / as -) is `name`."""
        return any(c.replace("/", "-") == name for c in self.claude_cwds)


def windows_cmdlines(run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> list[str] | None:
    """Every Windows process's executable path and command line, or None when they cannot be read."""
    try:
        r = run(["powershell.exe", "-NoProfile", "-Command",
                 "Get-CimInstance Win32_Process | ForEach-Object { $_.ExecutablePath + ' ' + $_.CommandLine }"],
                capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL, **spawn.kw())
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.splitlines() if r.returncode == 0 else None


# ---------------------------------------------------------------- temp folders

def temp_root(env: dict | None = None) -> str | None:
    """The temp folder of this user: TMPDIR (else /tmp) on WSL, %TEMP% on Windows. None when Windows names none."""
    env = os.environ if env is None else env
    if os.name == "nt":
        return windows_own_temp(env)
    names = ("TMPDIR",)
    for name in names:
        if env.get(name):
            return os.path.realpath(env[name])
    return "/tmp"


def windows_own_temp(env: dict) -> str | None:
    """%TEMP% only when it lies inside the current user's own profile (never C:\\Windows\\Temp or another profile)."""
    profile = env.get("USERPROFILE")
    temp = env.get("TEMP") or env.get("TMP")
    if not profile or not temp:
        return None
    prof, tmp = ntpath.normcase(ntpath.realpath(profile)).rstrip("\\") + "\\", ntpath.normcase(ntpath.realpath(temp))
    return ntpath.realpath(temp) if (tmp + "\\").startswith(prof) and tmp != prof.rstrip("\\") else None


def _candidates(root: str) -> list[str]:
    """Direct children of the temp root. `claude-*` folders hold Claude sessions' task folders, so they are never taken
    whole: their children are the candidates (and a session that is alive keeps its own)."""
    out = []
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return out
    for name in names:
        path = os.path.join(root, name)
        if name.startswith("claude-") and os.path.isdir(path) and not os.path.islink(path):
            try:
                out.extend(os.path.join(path, n) for n in sorted(os.listdir(path)))
            except OSError:
                pass
        else:
            out.append(path)
    return out


@dataclass(frozen=True, slots=True)
class Stale:
    path: str
    size: int
    age_h: float


def stale_temp(root: str, age_hours: float, now: float, *, uid: int | None, holders: Holders | None = None,
               windows_lines: list[str] | None = None, windows: bool = False) -> tuple[list[Stale], dict[str, int]]:
    """Temp entries older than `age_hours` that are safe to delete, and a count of each reason something was kept.
    Kept: not ours, a link, changed recently, holds a socket/fifo/device, a live process holds it (cwd, fd, executable,
    mapped file or command line), or a live Claude session owns it. Windows has no /proc: its processes' command lines
    stand in, and the rename probe in `delete_entry` refuses anything a process still has open."""
    kept: dict[str, int] = {}

    def keep(why: str) -> None:
        kept[why] = kept.get(why, 0) + 1
    cutoff = now - age_hours * 3600
    old: list[tuple[str, Tree]] = []
    for path in _candidates(root):
        try:
            st = os.lstat(path)
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode) or os.path.isjunction(path) or not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)):
            keep("not a plain file or folder")
            continue
        if uid is not None and st.st_uid != uid:
            keep("another user's")
            continue
        t = inspect(path, uid)
        if t.foreign:
            keep("holds another user's files")
        elif t.checkout:
            keep("holds a git checkout (only the worktree remover deletes those)")
        elif t.special:
            keep("holds a socket, pipe, device or unreadable folder")
        elif t.newest > cutoff:
            keep("changed within the age limit")
        else:
            old.append((path, t))
    snapshot = holders if holders is not None else (None if windows else Holders())
    blind_cutoff = now - BLIND_IDLE_H * 3600
    out = []
    for path, t in old:  # the process list is read after the cheap checks, so it is as fresh as the deletion
        if snapshot is not None and snapshot.blind and t.newest > blind_cutoff:
            # A process we cannot read may hold it. Unlinking does not break an open file on Linux, so the only risk is a
            # process still using the path; a tree untouched for BLIND_IDLE_H shows none, a newer one is kept.
            keep(f"changed within {BLIND_IDLE_H} h while {len(snapshot.blind)} process(es) could not be read")
            continue
        if snapshot is not None:
            pid = snapshot.holder(path)
            if pid:
                keep("held by a live process")
                continue
            if snapshot.claude_slug_live(os.path.basename(path)) and os.path.basename(os.path.dirname(path)).startswith("claude-"):
                keep("a live Claude session's folder")
                continue
        if windows and (windows_lines is None or any(path.lower() in line.lower() for line in windows_lines)):
            keep("held by a live process (or its processes could not be listed)")
            continue
        out.append(Stale(path, t.size, (now - t.newest) / 3600))
    return out, kept


def _clear_readonly(func, path, exc) -> None:
    """rmtree's error handler: clear a read-only bit (Windows refuses to delete such a file) and retry once."""
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
        func(path)
    except OSError:
        raise exc


def delete_entry(path: str, *, windows: bool = False) -> str | None:
    """Delete one temp file or folder; None on success, else why not. On Windows the entry is first renamed beside itself:
    the rename fails while any process has a file in it open or its folder as working directory, so a held folder is kept
    whole instead of half deleted."""
    target = path
    try:
        if windows:
            target = f"{path}.stile-reclaim-{os.getpid()}"
            os.rename(path, target)
        if os.path.isdir(target) and not os.path.islink(target):
            shutil.rmtree(target, onexc=_clear_readonly)
        else:
            os.remove(target)
    except OSError as e:
        return f"{type(e).__name__}: {e}"
    return None


# ---------------------------------------------------------------- sccache

def default_sccache_dir(env: dict, windows: bool) -> str | None:
    if env.get("SCCACHE_DIR"):
        return env["SCCACHE_DIR"]
    if windows:
        base = env.get("LOCALAPPDATA")
        return ntpath.join(base, "Mozilla", "sccache", "cache") if base else None
    home = env.get("HOME")
    return posixpath.join(env.get("XDG_CACHE_HOME") or posixpath.join(home, ".cache"), "sccache") if home else None


def trim_plan(cache_dir: str, cap_bytes: int) -> tuple[int, list[tuple[str, int]]]:
    """(current size, the oldest files whose removal brings the cache down to the cap). sccache evicts only when it next
    writes, and has no trim command, so heal evicts the least recently written entries itself while the server is stopped."""
    files: list[tuple[float, str, int]] = []
    total = 0
    for dirpath, _dirs, names in os.walk(cache_dir):
        for n in names:
            full = os.path.join(dirpath, n)
            try:
                st = os.lstat(full)
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                files.append((st.st_mtime, full, st.st_size))
                total += st.st_size
    excess = total - cap_bytes
    drop: list[tuple[str, int]] = []
    for _m, full, size in sorted(files):
        if excess <= 0:
            break
        drop.append((full, size))
        excess -= size
    return total, drop


def evict(files: list[tuple[str, int]]) -> tuple[int, list[str]]:
    """Remove cache entry files; (bytes freed, errors)."""
    freed, errors = 0, []
    for full, size in files:
        try:
            os.remove(full)
            freed += size
        except FileNotFoundError:
            pass
        except OSError as e:
            errors.append(f"{full}: {e}")
    return freed, errors


# ---------------------------------------------------------------- the record

BLIND_IDLE_H = 24  # with an unreadable process around, an entry must be idle at least this long (whatever temp_age_hours says)
SMALL = 10 * 1024 ** 2   # below this a temp entry is deleted only when the disk can still reach warn_gb
LOUD = 100 * 1024 ** 2   # at or above this a deleted entry gets its own heal line; the rest are in the detail file
KEEP_FILES = 10


def write_detail(state_dir: str, lines: list[str], now: float, dry: bool) -> str | None:
    """Every deletion of one run, one per line, in `<state>/heal/reclaim-<time>.txt`; the last KEEP_FILES are kept."""
    d = os.path.join(state_dir, "heal")
    try:
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, f"reclaim-{'dry-' if dry else ''}{time.strftime('%Y%m%dT%H%M%S', time.gmtime(now))}.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        old = sorted(n for n in os.listdir(d) if n.startswith("reclaim-") and n.endswith(".txt"))
        for n in old[:-KEEP_FILES]:
            os.remove(os.path.join(d, n))
        return path
    except OSError:
        return None
