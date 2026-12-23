"""What state a worktree is in, and may it be deleted (epic: one module decides).

`survey` gathers facts (nothing is decided there); `verdict` turns facts into blockers; `remove` surveys again right
before acting and raises RemovalRefused when the verdict says no. A fact that could not be learned is None and fails
closed: it blocks removal (overridable with force when only the safety of the work is unknown, never otherwise).
"""
from __future__ import annotations

import atexit
import base64
import bisect
import fnmatch
import glob
import hashlib
import os
import json
import re
import signal
import subprocess
import sys
import threading
import time
import shutil
import stat
import zipfile
import zlib
from dataclasses import asdict, dataclass, replace
from typing import Callable, Protocol

from . import gitx, pathglob, placement, removal_log, rescue_files, spawn, worktrees
from .errors import GitError, Refused
from .machine import Machine, Placement

_GIT_TIMEOUT_S = 60
BUSY_WAIT_S = worktrees.BUSY_WAIT_S

KEEP_FILE = ".keep"
BUILD_NAMES = {"bin", "obj", "Obj", "Bin", "Bld", "Output", "packages", "artifacts", "TestResults", "target",
               "node_modules", ".venv", ".tmp", "dist", "build", "__pycache__", ".pytest_cache", ".mypy_cache"}
PACKAGE_TREES = {"node_modules", ".venv"}  # never entered: a .keep inside one is not honoured
# Directories that are regenerable whole (issues 92, 120): a downloaded VS Code and its test profile, whose user-data holds
# SQLite and journal files. Like a package tree nothing in one is project data, work or rescued, but only while the directory
# is a real directory, git-ignored and holds no tracked file (project_data asks git; the ignored scan already has git's word).
# Tracked files in it, and data files anywhere else, still block.
REGENERABLE_TREES = frozenset({".vscode-test"})
# Ignored content that is reproducible and so may go with the worktree. A directory counts only when git reports it as
# wholly ignored and its own name is one of DISPOSABLE_DIRS (or it sits below such a directory); a file counts by its own
# name or suffix. A parent that is not wholly ignored never makes its children disposable (`packages/web/.env.local` is
# work even though `packages` is a build name). Every other ignored path (a local .env, a database, notes) is work: it
# blocks removal until it is moved or the person forces. SECRET_PATTERNS are never disposable wherever they sit.
# Tool caches count at any depth; the rest only beside a project file (see PROJECT_FILES), and the web caches only beside package.json.
ANYWHERE_DIRS = frozenset({"__pycache__", ".pytest_cache", ".hypothesis", ".mypy_cache", ".ruff_cache", ".turbo"})
BESIDE_PROJECT_DIRS = frozenset({"bin", "obj", "target", "node_modules", ".gradle", ".tox", ".nox"})
BESIDE_PACKAGE_JSON_DIRS = frozenset({".parcel-cache", ".next"})
DISPOSABLE_DIRS = ANYWHERE_DIRS | BESIDE_PROJECT_DIRS | BESIDE_PACKAGE_JSON_DIRS  # a repo adds its own under [build] outputs in its manifest
DISPOSABLE_DIR_PREFIXES: tuple[str, ...] = ()
# A file matching one of these is data, never build output, whatever directory it sits in (a repo adds to them under
# [build] data in its manifest).
# A name is data when it holds a base at a dot boundary, followed by any tail or none (`x.fwbackup.1`, `p.fwdata.2026-12-09`,
# `x.sqlite-wal`, `x.fwdata~`), unless its final extension is a code, binary or package type (`Microsoft.Data.Sqlite.dll`). Exports
# and dumps (`.json`, `.xml`, `.txt`, `.cache`) are data; `_NugetTwins.exempt` excuses the few that are package content.
# Bare `-wal`/`-shm`/`-journal` names are SQLite sidecars of a database with any name and stay data.
DATA_BASES = (".sqlite", ".sqlite3", ".db", ".fwdata", ".fwbackup", ".motif.db", ".mdb")
NOT_DATA_EXTENSIONS = frozenset((
    "dll exe pdb so dylib a lib o obj nupkg nuspec sha512 metadata targets props cs fs vb rs py ts js deps runtimeconfig resx").split())
# A build directory name counts only at the worktree root or in a directory that holds one of these project files, so
# `local/bin/helper.sh` (a person's own `bin`) is work, while `src/App/bin` beside App.csproj is build output.
PROJECT_FILES = ("*.csproj", "*.sln", "*.fsproj", "*.vbproj", "Cargo.toml", "package.json", "pyproject.toml", "setup.py",
                 "CMakeLists.txt", "build.gradle*", "go.mod")
DISPOSABLE_FILES = {"CMakeCache.txt", ".coverage", ".DS_Store", "Thumbs.db", ".eslintcache"}
DISPOSABLE_SUFFIXES = (".pyc", ".pyo", ".o", ".obj", ".class", ".tsbuildinfo", ".egg-info")
SECRET_PATTERNS = (".env*", "*.pem", "*.key", "id_rsa*", "id_ed25519*", "id_ecdsa*", "id_dsa*", "credentials*", "*.secret", "gradle.properties", "*.netrc")
TOKEN_FILES = (".npmrc", ".pypirc")  # secret when they hold a token or password
MAX_LISTED = 20  # paths per list in the state JSON; counts are exact
# Ref namespaces git keeps per worktree: they live in the worktree's admin dir and go when it does.
PER_WORKTREE_REFS = ("refs/bisect", "refs/worktree", "refs/rewritten")
RESCUE_PREFIX = "refs/stile/rescue/"
# How HEAD landed in the base. All but the last two (not landed; on a remote or on none) mean its work is in the base, so deleting the branch loses nothing.
LANDINGS = ("at-base", "merged", "squash-merged", "patch-merged", "pr-merged", "pushed-unmerged", "unpushed")
_GH_TIMEOUT_S = 20
TAGS_TIMEOUT_S = 15  # the one network call a removal may make, per submodule
# `git cherry` computes a patch id for every commit on both sides of the fork. Past these counts it is skipped and the
# landing is "unknown" (a blocker, never a guess): a branch that old needs a person, not a loop over thousands of commits.
CHERRY_MAX_BASE = 2000  # commits the base gained since the fork
CHERRY_MAX_HEAD = 500  # commits the branch has that the base lacks
# `merged`: how HEAD reached the base, in the words a sweeper wants. Every value but "no" and "unknown" means no unique work.
MERGED_OF = {"at-base": "ancestor", "merged": "ancestor", "patch-merged": "patch-id", "squash-merged": "squash",
             "pr-merged": "squash", "pushed-unmerged": "no", "unpushed": "no"}
LANDED_MERGED = frozenset({"ancestor", "patch-id", "squash"})
CACHE_LIMIT = 5000
PATCH_ID_LIMIT = 200000  # commits whose patch id is kept between runs
PATCH_ID_REPO_BUDGET_S = 20.0  # wall time per repo a survey spends diffing commits; the cache keeps the progress
TOO_BIG = "!"  # patch-id cache entry: this commit's diff could not be read within the git timeout
PATCH_ID_CHUNK = 4
PATCH_ID_TIMEOUT_S = 25  # one git log of a chunk (or of a single commit: past this its diff is TOO_BIG)  # commits diffed per git log
STATE_BUDGET_S = 75.0  # wall time a survey spends measuring landings; past it, uncached rows answer unknown
STATE_THREADS = 16  # most worktrees read at once by a survey of many
STATE_THREADS_MIN = 8  # fewest, however loaded the machine is
GH_PR_LIMIT = 1000  # merged pull requests listed per repo in one gh call


@dataclass(frozen=True, slots=True)
class Blocker:
    code: str
    detail: str
    overridable: bool  # force overrides it


@dataclass(frozen=True, slots=True)
class Verdict:
    may_remove: bool
    blockers: tuple[Blocker, ...]

    def to_json(self) -> dict:
        return {"may_remove": self.may_remove, "blockers": [asdict(b) for b in self.blockers]}


class RemovalRefused(Refused):
    """A refusal that carries the verdict; its text is the first blocker's detail, so callers see the usual message."""

    def __init__(self, verdict: Verdict):
        first, rest = verdict.blockers[0], verdict.blockers[1:]
        more = f" (also: {', '.join(b.code for b in rest)})" if rest else ""
        super().__init__(first.detail + more)
        self.verdict = verdict


@dataclass(frozen=True, slots=True)
class Holder:
    pid: str
    kind: str  # "cwd" | "exe" | "map" | "fd"


def proc_basics(root: str, pid: str | int) -> tuple[str, list[str], str] | None:
    """(comm, argv, cwd) of one process read from a /proc-shaped directory, or None when it is gone or unreadable
    (cwd is "" when only that is unreadable). The one reader of these files: the snapshot below and `stile reap` use it."""
    base = os.path.join(root, str(pid))
    try:
        with open(os.path.join(base, "comm"), encoding="utf-8", errors="replace") as f:
            comm = f.read().strip()
        with open(os.path.join(base, "cmdline"), "rb") as f:
            argv = [a.decode("utf-8", "replace") for a in f.read().split(b"\0") if a]
    except OSError:
        return None
    try:
        cwd = os.readlink(os.path.join(base, "cwd")).removeprefix("\\\\?\\")
    except OSError:
        cwd = ""
    return comm, argv, cwd


GIT_LOCK_NAMES = ("index.lock", "HEAD.lock")  # git's own lock files in a git dir while it writes the index or HEAD


def git_locks(dirs, extra=()) -> list[str]:
    """Git lock files that exist now: index.lock and HEAD.lock in each of `dirs`, and each path in `extra`. A lock may be
    live (a git is writing) or left by a dead one; deciding which is the caller's policy."""
    paths = [os.path.join(d, n) for d in dirs for n in GIT_LOCK_NAMES] + list(extra)
    return [x for x in paths if os.path.exists(x)]


class ProcSnapshot:
    """A view of /proc (or a fake dir in tests): which processes hold a path, and which git processes run. By default each
    call reads the directory afresh, so callers that wait take a new look each poll. With once=True the first call reads
    /proc and every later call answers from that one scan (a survey of many worktrees); `scans` counts the reads."""

    def __init__(self, root: str = "/proc", *, once: bool = False):
        self.root = root
        self.once = once
        self.scans = 0
        self._index: list[tuple[str, str, str]] | None = None
        self._git = False

    def _scan(self) -> tuple[list[tuple[str, str, str]], bool]:
        """Every (path, pid, kind) any process holds, sorted by path, so one path's holders are a prefix range; and whether
        any git process runs."""
        self.scans += 1
        out: list[tuple[str, str, str]] = []
        git = False
        try:
            entries = os.listdir(self.root)
        except OSError:
            return out, git
        for pid in entries:
            if not pid.isdigit() or int(pid) == os.getpid():
                continue
            d = os.path.join(self.root, pid)
            if (basics := proc_basics(self.root, pid)) is not None and basics[0] == "git":
                git = True
            try:  # exe, then maps: unreadable ones (other users', non-dumpable) are skipped, as in herdr's procs.py
                out.append((worktrees._norm(os.readlink(os.path.join(d, "exe")).removesuffix(" (deleted)")), pid, "exe"))
            except OSError:
                pass
            try:
                with open(os.path.join(d, "maps"), errors="replace") as f:
                    seen = set()
                    for line in f:
                        parts = line.rstrip("\n").split(None, 5)
                        if len(parts) == 6 and parts[5].startswith("/") and parts[5] not in seen:
                            seen.add(parts[5])
                            out.append((worktrees._norm(parts[5].removesuffix(" (deleted)")), pid, "map"))
            except OSError:
                pass
            try:
                fds = os.listdir(os.path.join(d, "fd"))
            except OSError:
                fds = []
            opened = set()
            for n in fds:
                try:
                    opened.add(os.readlink(os.path.join(d, "fd", n)).removesuffix(" (deleted)"))
                except OSError:
                    pass
            out += [(os.path.normcase(os.path.normpath(t)).rstrip(os.sep) + os.sep, pid, "fd")
                    for t in opened if t.startswith("/")]  # the kernel's targets are resolved; pipes and sockets are not paths
            try:
                cwd = os.readlink(os.path.join(d, "cwd")).removeprefix("\\\\?\\")
            except OSError:
                continue
            out.append((worktrees._norm(cwd).rstrip(os.sep) + os.sep, pid, "cwd"))
        out.sort()
        return out, git

    def _load(self) -> list[tuple[str, str, str]]:
        if self.once and self._index is not None:
            return self._index
        index, self._git = self._scan()
        if self.once:
            self._index = index
        return index

    def holders(self, path: str) -> tuple[Holder, ...]:
        base = worktrees._norm(path).rstrip(os.sep) + os.sep
        index = self._load()
        rank = {"exe": 0, "map": 1, "cwd": 2, "fd": 3}
        best: dict[str, str] = {}
        for i in range(bisect.bisect_left(index, (base,)), len(index)):
            p_, pid, kind = index[i]
            if not p_.startswith(base):
                break
            if pid not in best or rank[kind] < rank[best[pid]]:
                best[pid] = kind
        return tuple(Holder(pid, kind) for pid, kind in best.items())

    def git_running(self) -> bool:
        """Is any git process running (a lock file may then be live)?"""
        self._load()
        return self._git


def pool_size() -> int:
    """Worktrees read at once: the cores the machine's load leaves free, at least STATE_THREADS_MIN and at most
    STATE_THREADS, so a survey on a busy machine (load above the core count) takes the minimum rather than adding to it."""
    try:
        free = (os.cpu_count() or 4) - os.getloadavg()[0]
    except (OSError, AttributeError):
        free = STATE_THREADS
    return int(min(STATE_THREADS, max(STATE_THREADS_MIN, free)))


class _Procs(Protocol):
    def holders(self, path: str) -> tuple[Holder, ...]: ...


@dataclass(frozen=True, slots=True)
class SubmoduleFact:
    path: str  # relative to the worktree
    dirty: int | None  # uncommitted changes; None = could not tell
    unpushed: int | None  # commits on a branch or HEAD that no remote branch or tag has; None = could not tell
    stash: int | None  # stash entries; None = could not tell
    why: str = ""  # why local tags could not be checked against the remote (they then count for nothing)


@dataclass(frozen=True, slots=True)
class RuleHit:
    """A path the repo's manifest `[worktree]` rules decided: `rule` is `keep` (blocks), or `clean` with effect `data-name-wins`
    (a clean rule matched a data or secret name, which stays a blocker). A clean match that made a path disposable is not listed."""
    path: str  # relative, "/" separated
    rule: str  # "keep" | "clean"
    pattern: str
    effect: str  # "blocks" | "data-name-wins"


@dataclass(frozen=True, slots=True)
class WorktreeState:
    path: str
    placement: Placement | None = None
    own_placement: bool = True
    registered: bool | None = None  # None: git could not list the clone's worktrees
    repo: str | None = None
    branch: str | None = None
    head: str | None = None
    main_checkout: bool = False
    exists: bool = True
    locked: str | None = None  # git's lock note ("locked" when it has none); None = not locked
    dirty: int | None = None  # None = not gathered or could not tell
    submodules: tuple[SubmoduleFact, ...] | None = None  # None = not gathered or could not list
    holders: tuple[Holder, ...] = ()
    holders_waited_s: float = 0.0
    keep: str | None = None  # why its build output must stay
    last_activity: float | None = None  # newest mtime among the worktree's git admin files
    detached_unique: int | None = None  # commits on HEAD in no branch, tag, remote or stile ref; None = unknown
    landing: str | None = None  # HEAD against the base: one of LANDINGS; None = not asked or could not tell
    landing_base: str | None = None  # the base ref the landing was measured against
    landing_unique: int | None = None  # commits on HEAD that the base does not have
    default_branch: str | None = None  # the repo's default branch (never deleted)
    branch_elsewhere: str | None = None  # another worktree that has this branch checked out
    ignored_count: int | None = None  # ignored paths that are work, not build output; None = not gathered or could not tell
    ignored: tuple[str, ...] = ()  # the first MAX_LISTED of them
    nested_repos: tuple[tuple[str, str], ...] = ()  # (path, "dirty" | "unpushed" | "unknown") for ignored nested git repos that are work
    worktree_refs: tuple[tuple[str, str], ...] | None = None  # (ref, sha) in refs/bisect, refs/worktree, refs/rewritten; None = unknown
    merged: str | None = None  # HEAD in the default branch: ancestor | patch-id | squash | no | unknown; None = not asked
    stale: str | None = None  # why it is stale: idle longer than the machine's [lanes] stale_days; None = not stale
    hidden_changes: int = 0  # tracked files git hides from status (assume-unchanged, skip-worktree) whose bytes differ from the index
    unsaveable: tuple[rescue_files.Unsaveable, ...] | None = ()  # work files no rescue commit can hold; None = could not tell
    project_data: tuple[tuple[str, int], ...] | None = ()  # (path, size) of every data file in the tree; None = could not tell
    rule_hits: tuple[RuleHit, ...] = ()  # paths the manifest's [worktree] keep/clean rules decided against removal
    manifest_error: str = ""  # the repo's manifest failed validation: its keep rules are unknown, so nothing may go
    # The ignored work and untracked files that are also in project_data: all of them, never cut short. `--delete-data`
    # of one takes it out of the `ignored_count` or `dirty` it was counted in.
    ignored_data: tuple[str, ...] = ()
    untracked_data: tuple[str, ...] = ()

    def to_json(self) -> dict:
        d = asdict(self)
        d.pop("rule_hits")
        d.pop("manifest_error")  # shown through the verdict's manifest-error blocker
        d["rules"] = [asdict(h) for h in self.rule_hits[:MAX_LISTED]]
        d["holders"] = [asdict(h) for h in self.holders]
        d.pop("hidden_changes")
        d.pop("project_data")
        d.pop("unsaveable")  # a removal fact, shown through the verdict's rescue-incomplete blocker
        d.pop("ignored_data")
        d.pop("untracked_data")
        return d


_KEEP_MNT = re.compile(r"^/mnt/([A-Za-z])(?=/|$)")
_KEEP_DRIVE = re.compile(r"^[A-Za-z]:[\\/]")


def keep_key(path: str) -> str:
    """One spelling for an adopt_keep match: forward slashes, /mnt/<x> as x:, the drive letter lower case."""
    t = path.replace("\\", "/").rstrip("/")
    mnt = _KEEP_MNT.match(t)
    if mnt:
        t = f"{mnt.group(1)}:" + t[mnt.end():]
    if _KEEP_DRIVE.match(t + "/"):
        t = t[0].lower() + t[1:]
    return t


def spell(path: str, as_p: str) -> str | None:
    """How placement `as_p` writes an absolute path; None when it has no spelling for it."""
    if as_p == "wsl":
        if re.match(r"^[A-Za-z]:[\\/]", path):
            return f"/mnt/{path[0].lower()}/" + path[3:].replace("\\", "/")
        unc = re.match(r"^[\\/]{2}wsl(?:\.localhost|\$)[\\/][^\\/]+(?P<rest>[\\/].*)?$", path, re.IGNORECASE)
        if unc:
            return (unc.group("rest") or "/").replace("\\", "/")
        return path if path.startswith("/") else None
    mnt = re.match(r"^/mnt/([A-Za-z])(?=/|$)", path)
    if mnt:
        return f"{mnt.group(1).upper()}:\\" + path[mnt.end():].lstrip("/").replace("/", "\\")
    return path if re.match(r"^([A-Za-z]:[\\/]|[\\/]{2}wsl)", path, re.IGNORECASE) else None


def on_adopt_keep(keep, folders) -> bool:
    """Is any of these spellings of one worktree folder on machine.toml's `adopt_keep` list (`keep`)?"""
    wanted = {keep_key(x) for x in folders}
    return any(keep_key(k) in wanted for k in keep)


def keep_reason(m: Machine, p: Placement, repo, path: str, exists: bool = True) -> str | None:
    """Why `path` must stay, first match wins: machine config (adopt_keep), then a marker file. Config speaks even when
    the folder is missing; markers need the folder."""
    if m.adopt_keep:
        if on_adopt_keep(m.adopt_keep, [path, *(x for x in (spell(path, "wsl"), spell(path, "windows")) if x)]):
            return "an entry in machine.toml adopt_keep"
    return _keep_marker(path, m.lanes.markers) if exists else None


def _keep_marker(path: str, markers: tuple[str, ...], depth: int = 6) -> str | None:
    """Why `path` must not be removed whole: one of the machine's root markers (`.stile-keep` and the `[lanes] keep_markers`)
    at its root, or .keep in a build dir under it."""
    for name in markers:
        if os.path.lexists(os.path.join(path, name)):
            return f"a {name} marker at its root"

    def walk(d: str, level: int) -> str | None:
        try:
            entries = list(os.scandir(d))
        except OSError:
            return None
        for e in entries:
            if e.name == ".git" or e.name in PACKAGE_TREES or not e.is_dir(follow_symlinks=False):
                continue
            if e.name in BUILD_NAMES and os.path.lexists(os.path.join(e.path, KEEP_FILE)):
                return e.path
            if level < depth and (hit := walk(e.path, level + 1)):
                return hit
        return None
    hit = walk(path, 1)
    return f"a {KEEP_FILE} marker in its build dir {hit}" if hit else None


# The survey's hard stop (monotonic seconds), set by a Survey given a budget. Past it no new git call starts (the fact is
# unknown), and a call that starts shortly before it is cut off at deadline + GRACE_S, so the overshoot is the grace plus
# the status/submodule/ignored reads already running (each bounded by its own git timeout, _GIT_TIMEOUT_S).
_HARD_DEADLINE: float | None = None
GRACE_S = 10.0


def _git_timeout(limit: float = _GIT_TIMEOUT_S) -> float | None:
    """The timeout for a git call about to start, or None when the survey's time is up (do not start it)."""
    if _HARD_DEADLINE is None:
        return limit
    left = _HARD_DEADLINE + GRACE_S - time.monotonic()
    return None if left <= 0 else min(limit, max(2.0, left))


def _git(m: Machine, p: Placement, cwd: str, *args: str, raw: bool = False, stdin: bytes | None = None,
         limit: float = _GIT_TIMEOUT_S):
    """A git result, or None when git could not run, timed out, or the survey's time was up. With raw, `.raw` holds
    stdout's bytes (names git printed that are not UTF-8 survive there)."""
    t = _git_timeout(limit)
    if t is None:
        return None
    try:
        r = gitx.run_git(m, p, cwd, *args, timeout_s=t, check=False, raw=raw, stdin=stdin)
    except (GitError, subprocess.TimeoutExpired):
        return None
    return None if r.timed_out or r.code != 0 else r


def _patch_ids(m: Machine, p: Placement, clone: str, rng: str, cache: "PatchIdCache | None" = None,
                gave_up=None) -> set[str] | None:
    """The verbatim patch ids of the non-merge commits in `rng`, or None when git could not tell. Verbatim: git's default
    patch id (and `git cherry`) ignores whitespace, and in Python or YAML the indentation is the work. The diffs go to
    `git patch-id` as raw bytes, so no decoding can make two different changes look alike. A commit's patch id never
    changes, so with a `cache` each commit is diffed once, ever: a later range asks git only for the commits it lacks."""
    cache = cache if cache is not None else PatchIdCache(None)
    listed = _git(m, p, clone, "rev-list", "--no-merges", rng)
    if listed is None:
        return None
    commits = listed.out.split()
    missing = [c for c in commits if cache.get(c) is None]
    todo = [missing[i:i + PATCH_ID_CHUNK] for i in range(0, len(missing), PATCH_ID_CHUNK)]
    while todo:
        if gave_up is not None and gave_up():
            return None  # out of time: what is diffed so far stays cached for the next run
        chunk = todo.pop()
        t = _git_timeout(PATCH_ID_TIMEOUT_S)
        if t is None:
            return None
        try:
            log = gitx.run_git(m, p, clone, "log", "--no-walk=unsorted", "--stdin", "-p", "--no-color", "--no-ext-diff",
                               "--format=commit %H", timeout_s=t, check=False, raw=True,
                               stdin=("\n".join(chunk) + "\n").encode())
            ids = None
            if not log.timed_out and log.code == 0:
                ids = gitx.run_git(m, p, clone, "patch-id", "--verbatim", timeout_s=_git_timeout(PATCH_ID_TIMEOUT_S) or 2.0,
                                   check=False, stdin=log.raw)
        except (GitError, subprocess.TimeoutExpired):
            return None
        if ids is not None and not ids.timed_out and ids.code == 0:
            found = {}
            for line in ids.out.splitlines():
                parts = line.split()
                if len(parts) == 2:
                    found[parts[1]] = parts[0]
            for c in chunk:
                cache.put(c, found.get(c, ""))  # "" = a commit with no diff: nothing to match, but never asked twice
        elif log.timed_out or (ids is not None and ids.timed_out):
            if len(chunk) > 1:  # a few huge diffs: one by one, so the rest still lands in the cache
                todo += [[c] for c in reversed(chunk)]
            else:
                cache.put(chunk[0], TOO_BIG)  # one diff too big to read in time: never retried, the range is unknown
                return None
        else:
            return None
    if any(cache.get(c) == TOO_BIG for c in commits):
        return None
    return {pid for c in commits if (pid := cache.get(c))}


def _count(r) -> int | None:
    return int(r.out.strip()) if r is not None and r.out.strip().isdigit() else None


def _origin_goes_too(m: Machine, p: Placement, sub: str, doomed: tuple[str, ...], opts: tuple[str, ...] = ()) -> bool:
    """Is the origin of this submodule or nested repo a local repository inside one of the `doomed` folders, or one that
    cannot be shown to lie outside them? Its tags are then no other copy of anything."""
    r = _git(m, p, sub, *opts, "ls-remote", "--get-url", "origin")
    url = "::" if r is None else r.out.strip()
    if url.lower().startswith("file://"):
        url = re.sub(r"^/(?=[A-Za-z]:)", "", url[7:])
    elif "::" in url:  # a remote helper: where it leads is unknown
        return True
    elif "://" in url or re.match(r"[^/\\]{2,}:", url):  # a URL or host:path; a single letter is a Windows drive
        return False
    real = worktrees._norm(os.path.join(sub, url))
    common = _git(m, p, real, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if common is None:
        return True
    return any((x + os.sep).startswith(worktrees._norm(d) + os.sep)
               for x in (real, worktrees._norm(common.out.strip())) for d in doomed)


# What a submodule or nested repo holds locally: every ref and every worktree's HEAD. The stash is reported on its own,
# prefetch refs are copies of the remote's. `--all` does not reach the reflog, or another worktree's per-worktree refs.
LOCAL_REVS = ("--exclude=refs/stash", "--exclude=refs/prefetch/*", "--all")
# `git -C <a .git/modules entry>` fails when the folder its core.worktree names is gone (a submodule removed upstream).
AS_GIT_DIR = ("--git-dir=.", "--work-tree=.")


def _sub_revs(tags: dict | None) -> tuple[str, ...]:
    """LOCAL_REVS for a submodule. A listing or the sweep (no `tags`) cannot ask origin, so it leaves off-branch tags to
    the removal, which counts them."""
    return LOCAL_REVS if tags is not None else ("--exclude=refs/tags/*", *LOCAL_REVS)


class _Kind(str):
    """A kind of work in a nested repo, with what holds it there: "" is the repo's own checkout, branches and tags."""

    def __new__(cls, kind: str, where: tuple[str, ...] = ("",)):
        self = super().__new__(cls, kind)
        self.where = where
        return self


def _unpushed(m: Machine, p: Placement, sub: str, tips: tuple[str, ...], tags: dict | None,
              doomed: tuple[str, ...], opts: tuple[str, ...] = ()) -> tuple[int | None, str]:
    """(commits of `tips` that the remote does not have, why tags did not count), for a submodule or a nested repo. Only
    a removal passes `tags`, its cache of origin's answers; without it no tag counts and nothing is asked. A commit under
    a tag counts as on the remote only when origin lists that tag with the same object id; origin is asked only when a
    local tag holds some of the commits no remote branch has."""
    revs = (*tips, "--not", "--remotes")
    n = _count(_git(m, p, sub, *opts, "rev-list", "--count", *revs))
    if not n or tags is None:
        return n, ""
    untagged = _count(_git(m, p, sub, *opts, "rev-list", "--count", *revs, "--tags"))
    if untagged is None or untagged == n:
        return n, ""
    local = _git(m, p, sub, *opts, "for-each-ref", "--format=%(objectname)%09%(refname)", "refs/tags")
    if local is None:
        return n, ""
    if _origin_goes_too(m, p, sub, doomed, opts):
        return n, ("origin is not shown to outlive this removal (a local path inside what it deletes, or one git cannot "
                   "read), so its tags count for nothing")
    if sub not in tags:
        tags[sub] = _git(m, p, sub, *opts, "ls-remote", "--tags", "origin", limit=TAGS_TIMEOUT_S)
    remote = tags.get(sub)
    if remote is None:
        return n, ("could not ask origin which tags it has (git failed or timed out), so commits under a local tag "
                   "count as unpushed")
    # Whole "<id>\t<ref>" lines: the same name and the same object. An annotated tag's "^{}" line matches no local ref.
    pushed = set(local.out.splitlines()) & set(remote.out.splitlines())
    if not pushed:
        return n, ""
    exclude = "".join(f"^{line.split()[0]}\n" for line in sorted(pushed)).encode()
    left = _count(_git(m, p, sub, *opts, "rev-list", "--count", "--stdin", *revs, stdin=exclude))
    return (n if left is None else left), ""


def _submodules(m: Machine, p: Placement, path: str, tags: dict | None,
                doomed: tuple[str, ...]) -> tuple[SubmoduleFact, ...] | None:
    r = _git(m, p, path, "submodule", "status", "--recursive")
    if r is None:
        return None
    facts = []
    for line in r.out.splitlines():
        if not line.strip() or line[0] == "-":  # "-" is registered but not initialised: nothing there to lose
            continue
        fields = line[1:].split(" ", 2)
        if len(fields) < 2:
            continue
        sub = os.path.join(path, fields[1])
        stash = _git(m, p, sub, "stash", "list")
        dirty = worktrees._count_dirty(m, p, sub)
        unpushed, why = _unpushed(m, p, sub, _sub_revs(tags), tags, doomed)
        facts.append(SubmoduleFact(
            fields[1], dirty, unpushed,
            None if stash is None else len([x for x in stash.out.splitlines() if x.strip()]), why))
    return tuple(facts)


def _is_secret(full: str, name: str) -> bool:
    low = name.lower()
    if any(fnmatch.fnmatchcase(low, pat) for pat in SECRET_PATTERNS):
        return True
    if low in TOKEN_FILES:
        try:
            with open(full, encoding="utf-8", errors="replace") as f:
                text = f.read(65536).lower()
        except OSError:
            return True
        return "token" in text or "password" in text
    return False


def _disposable_dir(name: str, outputs: frozenset[str] = frozenset()) -> bool:
    return name in DISPOSABLE_DIRS or name in outputs


def _holds_project(path: str, rel: str, cache: dict, files: tuple[str, ...] = PROJECT_FILES) -> bool:
    """Does the directory `rel` ("" = the root) hold a project file (one matching `files`)?"""
    if (rel, files) not in cache:
        try:
            names = [e.name for e in os.scandir(os.path.join(path, rel) if rel else path)]
        except OSError:
            names = []
        cache[(rel, files)] = any(fnmatch.fnmatchcase(n, pat) for n in names for pat in files)
    return cache[(rel, files)]


def _build_dir_here(path: str, rel: str, outputs: frozenset[str], cache: dict) -> bool:
    """Is the directory `rel` (relative, "/" separated) a build directory by its name and where it sits?"""
    parent, _, name = rel.rstrip("/").rpartition("/")
    if name in BESIDE_PACKAGE_JSON_DIRS:
        return bool(_holds_project(path, parent, cache, ("package.json",)))
    if name in ANYWHERE_DIRS or not parent:
        return _disposable_dir(name, outputs)
    return _disposable_dir(name, outputs) and _holds_project(path, parent, cache)


def _is_data(name: str, extra: tuple[str, ...] = ()) -> bool:
    low = name.lower()
    if any(fnmatch.fnmatchcase(low, pat.lower()) for pat in extra):
        return True
    if low.endswith(("-wal", "-shm", "-journal")):
        return True
    if "." in low and low.rsplit(".", 1)[1] in NOT_DATA_EXTENSIONS:
        return False
    return any(b in low for b in DATA_BASES)


def _is_nuget_cache(parent: str, name: str) -> bool:
    """`<...>/.nuget/packages`."""
    return name == "packages" and os.path.basename(parent.rstrip("/\\")) == ".nuget"


def _skip_tree(parent: str, name: str) -> bool:
    return name in PACKAGE_TREES


def _nested_git(top: str) -> bool:
    """Is there a `.git` (folder or file: a clone or worktree) at any depth below `top`, symlinks not followed? Unreadable counts as yes."""
    stack = [top]
    while stack:
        try:
            with os.scandir(stack.pop()) as it:
                for e in it:
                    if e.name == ".git":
                        return True
                    if e.is_dir(follow_symlinks=False):
                        stack.append(e.path)
        except OSError:
            return True
    return False


def _regenerable_tree(m: Machine, p: Placement, top: str, full: str) -> bool:
    """Is `full` (a directory in the worktree `top`) a REGENERABLE_TREES directory that git ignores and holds no tracked file in?
    A symlink never is. Any doubt (git could not say) is no."""
    if os.path.basename(full) not in REGENERABLE_TREES or os.path.islink(full) or _nested_git(full):
        return False
    rel = os.path.relpath(full, top).replace(os.sep, "/") + "/"
    tracked = _git(m, p, top, "ls-files", "-z", "--", rel, raw=True)
    return tracked is not None and not tracked.raw and _git(m, p, top, "check-ignore", "-q", "--", rel) is not None


_INDEX_CAP = 500_000  # entries listed per cache; past it the list is incomplete and a file not found is simply not package content
_USER_INDEX: list = []  # one slot: [root, index] for the user's cache, built once per process
_Entry = tuple  # (nupkg path, entry name, size, crc32)


def _version_dirs(root: str) -> list[str]:
    out = []
    try:
        for pkg in os.scandir(root):
            if pkg.is_dir(follow_symlinks=False):
                out += [v.path for v in os.scandir(pkg.path) if v.is_dir(follow_symlinks=False)]
    except OSError:
        pass
    return out


_NUPKG_MAX_BYTES = 1 << 30
_NUPKG_MAX_ENTRIES = 200_000
_ZIP_MEMO: dict[tuple[str, int, int, bool], list[_Entry]] = {}
_ZIP_MEMO_CAP = 4096  # zip directories remembered per process; the memo is emptied when it fills


def _user_root() -> str:
    return os.environ.get("NUGET_PACKAGES") or os.path.join(os.path.expanduser("~"), ".nuget", "packages")


def _sha512_matches(nupkg: str) -> bool:
    """NuGet writes `<id>.<ver>.nupkg.sha512`, the base64 SHA-512 of the nupkg: the package is intact and is what was restored."""
    try:
        with open(nupkg + ".sha512", "rb") as f:
            want = f.read(4096).strip()
        h = hashlib.sha512()
        with open(nupkg, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return base64.b64encode(h.digest()) == want
    except Exception:
        return False


def _zip_entries(path: str, need_sha: bool) -> list[_Entry]:
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_size > _NUPKG_MAX_BYTES:
            return []
        key = (path, st.st_size, st.st_mtime_ns, need_sha)
        if key in _ZIP_MEMO:
            return _ZIP_MEMO[key]
        out: list[_Entry] = []
        if not need_sha or _sha512_matches(path):
            with zipfile.ZipFile(path) as z:
                infos = z.infolist()
                if len(infos) <= _NUPKG_MAX_ENTRIES:
                    out = [(path, i.filename, i.file_size, i.CRC) for i in infos if not i.is_dir()]
        if len(_ZIP_MEMO) >= _ZIP_MEMO_CAP:
            _ZIP_MEMO.clear()
        _ZIP_MEMO[key] = out
        return out
    except Exception:  # a damaged package is simply not trusted
        return []


def _nupkg_entries(ver: str, need_sha: bool | None = None) -> list[_Entry]:
    """The zip directory of every `.nupkg` directly in a package version dir (the package itself is the authority). A
    package outside the user's own cache counts only when its `.nupkg.sha512` matches it."""
    if need_sha is None:
        need_sha = not os.path.normcase(os.path.abspath(ver)).startswith(os.path.normcase(os.path.abspath(_user_root())) + os.sep)
    out: list[_Entry] = []
    try:
        names = [n for n in os.listdir(ver) if n.lower().endswith(".nupkg")]
    except OSError:
        return out
    for n in names:
        out += _zip_entries(os.path.join(ver, n), need_sha)
    return out


def _index_cache(root: str, index: dict[str, list[_Entry]], need_sha: bool | None = None) -> None:
    n = 0
    for ver in _version_dirs(root):
        for e in _nupkg_entries(ver, need_sha):
            index.setdefault(e[1].rsplit("/", 1)[-1].lower(), []).append(e)
            n += 1
        if n >= _INDEX_CAP:
            return


def _user_index() -> dict[str, list[_Entry]]:
    root = _user_root()
    if not _USER_INDEX or _USER_INDEX[0] != root:
        index: dict[str, list[_Entry]] = {}
        if os.path.isdir(root):
            _index_cache(root, index, False)
        _USER_INDEX[:] = [root, index]
    return _USER_INDEX[1]


def _entry_matches(full: str, size: int, entry: _Entry) -> bool:
    """Do the file's bytes equal the nupkg entry's: size, then the zip CRC32, then SHA-256 of the decompressed bytes."""
    nupkg, name, esize, crc = entry
    if esize != size:
        return False
    try:
        c = 0
        with open(full, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                c = zlib.crc32(chunk, c)
        if c & 0xFFFFFFFF != crc:
            return False
        h = hashlib.sha256()
        with zipfile.ZipFile(nupkg) as z, z.open(name) as src:
            for chunk in iter(lambda: src.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest() == _sha(full)
    except Exception:  # a damaged package, an unreadable file: not a match
        return False


class _NugetTwins:
    """Which data-named files are package content rather than a person's data. A file is excused only when
    - it is a doc-comment `Foo.xml` with a regular `Foo.dll` beside it, or
    - it sits in a cache version dir `.nuget/packages/<pkg>/<ver>/` whose `.nupkg` holds an entry at the same relative path
      with the same bytes, or
    - it is in a build directory and is byte-identical to an entry of a `.nupkg` in a NuGet cache (the worktree's own
      `**/.nuget/packages`, or the user's: $NUGET_PACKAGES, else ~/.nuget/packages).
    A dir's shape (a `.nuspec` beside) proves nothing; the package does. Zip directories are read lazily, the user's cache
    once per process. A symlink is never package content."""

    def __init__(self, root: str):
        self.root = root
        self._local: dict[str, list[_Entry]] | None = None

    def _build_local(self) -> dict[str, list[_Entry]]:
        index: dict[str, list[_Entry]] = {}
        for d, dirs, _ in os.walk(self.root):
            if ".git" in dirs:
                dirs.remove(".git")
            dirs[:] = [x for x in dirs if x not in PACKAGE_TREES]
            if "packages" in dirs and _is_nuget_cache(d, "packages"):
                _index_cache(os.path.join(d, "packages"), index)
                dirs.remove("packages")
        return index

    def exempt(self, full: str, name: str, in_build: bool) -> bool:
        try:
            st = os.lstat(full)
        except OSError:
            return False
        if not stat.S_ISREG(st.st_mode):
            return False
        low = name.lower()
        d = os.path.dirname(full)
        if low.endswith(".xml"):
            dll = os.path.join(d, name[:-4] + ".dll")
            try:
                if stat.S_ISREG(os.lstat(dll).st_mode):
                    with open(dll, "rb") as f:
                        if f.read(2) == b"MZ":
                            return True
            except OSError:
                pass
        parts = full.replace("\\", "/").split("/")
        for i in range(len(parts) - 1, 3, -1):  # .nuget/packages/<pkg>/<ver>/<rel...>: parts[i-4:i] = .nuget packages pkg ver
            if parts[i - 4] == ".nuget" and parts[i - 3] == "packages":
                ver = "/".join(parts[:i])
                rel = "/".join(parts[i:]).lower()
                if any(e[1].lower() == rel and _entry_matches(full, st.st_size, e) for e in _nupkg_entries(ver)):
                    return True
                break
        if not in_build:
            return False
        if self._local is None:
            self._local = self._build_local()
        cands = [e for idx in (self._local, _user_index()) for e in idx.get(low, ()) if e[2] == st.st_size]
        return any(_entry_matches(full, st.st_size, e) for e in cands)


def _in_build_path(rel: str, outputs: frozenset[str]) -> bool:
    return any(c in DISPOSABLE_DIRS or c in outputs for c in rel.rstrip("/").split("/")[:-1])


def _data_here(twins: _NugetTwins, full: str, name: str, data: tuple[str, ...], in_build: bool) -> bool:
    """Is this file project data: a data name that is not package content?"""
    return _is_data(name, data) and not twins.exempt(full, name, in_build)


def _sha(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def build_rules(m: Machine, repo: str | None) -> tuple[frozenset[str], tuple[str, ...]]:
    """(extra build-output directory names, extra data patterns) the repo's manifest declares under [build]."""
    try:
        mf = m.repo(repo).manifest if repo else None
    except Exception:  # an unknown repo name: the defaults alone apply
        mf = None
    return (frozenset(mf.build_outputs), tuple(mf.build_data)) if mf else (frozenset(), ())


def path_rules(m: Machine, repo: str | None, p: Placement | None = None) -> tuple[pathglob.Matcher, pathglob.Matcher, str]:
    """(keep, clean, manifest error) from the repo's manifest `[worktree]` table. The error is set only when an invalid
    manifest declares `[worktree]` (or cannot be read), so an unrelated manifest error blocks nothing extra. Precedence is keep, then clean, then the
    built-in lists; the data deny-list beats clean. An invalid manifest is reported, never read as "no rules"."""
    try:
        r = m.repo(repo) if repo else None
    except Exception:  # an unknown repo name: no rules
        r = None
    if r is None:
        return pathglob.Matcher(()), pathglob.Matcher(()), ""
    mf = r.manifest
    err = r.manifest_error if r.worktree_rules_unknown else ""
    if r.manifest_unconfirmed and mf is None:  # nothing cached and origin/main unreadable: keep rules are unknown, not absent
        err = "its manifest could not be confirmed (no cached copy, and origin/main could not be read)"
    # keep ignores case on Windows (git paths keep the case they were created with); clean stays exact, so it fails closed
    return (pathglob.Matcher(mf.worktree_keep if mf else (), ignore_case=p == "windows"),
            pathglob.Matcher(mf.worktree_clean if mf else ()), err)


def untracked_rules(m: Machine, p: Placement, path: str, repo: str | None, data: tuple[str, ...] = (), may_have_untracked: bool = True,
                    records: list[str] | None = None) -> tuple[frozenset[str], tuple[RuleHit, ...]] | None:
    """(untracked files the manifest's `clean` rules make disposable, keep and data-name hits) among the untracked,
    not ignored files; None when git could not say. Tracked changes are never touched by a rule. A caller that subtracts
    these from a count passes the status `records` it counted."""
    keep, clean, _err = path_rules(m, repo, p)
    if not (keep or clean or may_have_untracked):  # a caller that knows nothing is untracked skips the status read
        return frozenset(), ()
    if records is None:
        records = worktrees._status(m, p, path)
    if records is None:
        return None
    cleaned: set[str] = set()
    hits: list[RuleHit] = []
    tagged: dict[str, bool] = {}  # ancestor directory -> carries a valid tag (read lazily, only for candidates)
    for rec in records:
        if not rec.startswith("?? ") or rec.endswith("/"):
            continue
        name = rec[3:]
        base = name.rsplit("/", 1)[-1]
        if pat := keep.match(name):
            hits.append(RuleHit(name, "keep", pat, "blocks"))
        elif pat := clean.match(name):
            if _is_secret(os.path.join(path, name), base) or _is_data(base, data):
                hits.append(RuleHit(name, "clean", pat, "data-name-wins"))
            else:
                cleaned.add(name)
        elif _under_cache_tag(m, p, path, name, tagged):  # build output by its own tag, whatever the directory is called
            if not (_is_secret(os.path.join(path, name), base) or _is_data(base, data)):
                cleaned.add(name)
    return frozenset(cleaned), tuple(hits)


def _disposable_file(name: str) -> bool:
    return name in DISPOSABLE_FILES or name.endswith(DISPOSABLE_SUFFIXES)


CACHEDIR_TAG_SIGNATURE = "Signature: 8a477f597d28d172789f06886806bc55"  # bford.org cache directory tagging spec


def _cache_tag(d: str) -> bool:
    """Does directory `d` hold a CACHEDIR.TAG whose first line is the standard signature (the cachedir spec)?"""
    tag = os.path.join(d, "CACHEDIR.TAG")
    try:
        if not stat.S_ISREG(os.lstat(tag).st_mode):  # a symlinked tag is no tag
            return False
        with open(tag, encoding="utf-8", errors="replace") as f:
            return f.read(len(CACHEDIR_TAG_SIGNATURE)) == CACHEDIR_TAG_SIGNATURE
    except OSError:
        return False


def _under_cache_tag(m: Machine, p: Placement, path: str, rel: str, cache: dict[str, bool]) -> bool:
    """Does the untracked file `rel` sit below a directory (not the worktree root) that carries a valid CACHEDIR.TAG and
    holds no tracked file? Such a directory is build output under any name. A tracked file there, or a git read that
    fails, means the directory is the person's own: no."""
    parts = rel.split("/")[:-1]
    for i in range(1, len(parts) + 1):
        d = "/".join(parts[:i])
        if d not in cache:
            ok = _cache_tag(os.path.join(path, d))
            if ok:
                r = _git(m, p, path, "ls-files", "-z", "--", d + "/", raw=True)
                ok = r is not None and not r.raw
            cache[d] = ok
        if cache[d]:
            return True
    return False


def _self_ignoring_tool_dir(d: str) -> bool:
    """A directory whose own .gitignore is exactly `*` AND that carries a tool marker: a CACHEDIR.TAG with the standard
    signature, pyvenv.cfg (a venv), or a name on the disposable list. A bare `*` alone is not enough: people write it
    into their own scratch or local-data directories."""
    try:
        with open(os.path.join(d, ".gitignore"), encoding="utf-8", errors="replace") as f:
            if f.read(64).strip() != "*":
                return False
    except OSError:
        return False
    if _disposable_dir(os.path.basename(d)) or os.path.lexists(os.path.join(d, "pyvenv.cfg")):
        return True
    return _cache_tag(d)


def _covered_by_ancestor(root: str, x: str, cache: dict) -> bool:
    """Is the ignored entry `x` (relative, "/" separated) inside a directory that is reproducible by its own marker: a
    CMake build dir (holds CMakeCache.txt) or a self-ignoring tool dir (own .gitignore exactly `*` plus a tool marker: see
    _self_ignoring_tool_dir)? The entry's own directory counts when it is one."""
    parts = x.rstrip("/").split("/")
    last = len(parts) if x.endswith("/") else len(parts) - 1
    for i in range(1, last + 1):
        rel = "/".join(parts[:i])
        if rel not in cache:
            d = os.path.join(root, rel)
            marked = os.path.lexists(os.path.join(d, "CMakeCache.txt")) or _self_ignoring_tool_dir(d) or _cache_tag(d)
            cache[rel] = marked
        if cache[rel]:
            return True
    return False


def _secrets_in(root: str, rel: str, data: tuple[str, ...] = (), big: bool = False,
                repos: list[str] | None = None, twins: _NugetTwins | None = None) -> list[str]:
    """Secret-looking or data files inside a directory that is otherwise disposable (package trees are not entered). With
    `big` (a directory the manifest declared as output) a regular file over the rescue limit counts too."""
    out: list[str] = []
    stack = [(root, rel.rstrip("/"))]
    limit = rescue_files.max_bytes()
    while stack:  # never stopped early: a list that decides what is deleted is never cut short
        d, r = stack.pop()
        try:
            entries = list(os.scandir(d))
        except OSError:
            out.append(r + "/")  # cannot look inside: not provably disposable
            continue
        if repos is not None and any(e.name == ".git" for e in entries):
            repos.append(r)  # a nested repo: judged by the caller, never walked here
            continue
        for e in entries:
            if e.is_dir(follow_symlinks=False):
                if not _skip_tree(d, e.name):
                    stack.append((e.path, f"{r}/{e.name}"))
            elif _is_secret(e.path, e.name) or (twins is not None and _data_here(twins, e.path, e.name, data, True)) or (twins is None and _is_data(e.name, data)):
                out.append(f"{r}/{e.name}")
            elif big:
                try:
                    if e.stat(follow_symlinks=False).st_size > limit and e.is_file(follow_symlinks=False):
                        out.append(f"{r}/{e.name}")
                except OSError:
                    out.append(f"{r}/{e.name}")
    return out


def _stream_id(chunks, size: int, algo: str) -> str:
    h = hashlib.new(algo)
    h.update(b"blob %d\0" % size)
    for c in chunks:
        h.update(c)
    return h.hexdigest()


def _same_as_head(m: Machine, p: Placement, repo: str, rel: str, full: str, size: int, entry: tuple[str, str],
                  algo: str) -> bool:
    """Is the file the one HEAD holds? Yes when its raw bytes equal the HEAD blob `entry` = (size, id); or when git itself
    says it is clean against HEAD (eol conversion, attributes and filters applied); or when it equals what checkout would
    write (`cat-file --filters`, streamed). Any doubt is no."""
    def raw():
        if os.path.islink(full):
            yield os.fsencode(os.readlink(full))
        else:
            with open(full, "rb") as f:
                yield from iter(lambda: f.read(1 << 20), b"")
    try:
        if size == int(entry[0]) and _stream_id(raw(), size, algo) == entry[1]:
            return True
    except OSError:
        return False
    if os.path.islink(full):
        return False
    lit = f":(literal){rel}"
    try:
        # git's own verdict, but never for a file hidden from it (assume-unchanged, skip-worktree): git then skips the bytes
        tag = gitx.run_git(m, p, repo, *gitx.SAFETY, "ls-files", "-v", "--", lit, check=False, env={"GIT_OPTIONAL_LOCKS": "0"},
                           timeout_s=_GIT_TIMEOUT_S)
        if not tag.timed_out and tag.code == 0 and tag.out.startswith("H "):
            d = gitx.run_git(m, p, repo, *gitx.SAFETY, "diff", "--quiet", "HEAD", "--", lit, check=False,
                             env={"GIT_OPTIONAL_LOCKS": "0"}, timeout_s=_GIT_TIMEOUT_S)
            if not d.timed_out and d.code == 0:
                return True
    except GitError:
        pass
    try:  # what checkout writes for this path, streamed and compared with the file on disk
        proc = subprocess.Popen([gitx.real_git(m, p), "-C", repo, *gitx.SAFETY, "cat-file", "--filters", f"HEAD:{rel}"],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                **({"start_new_session": True} if os.name != "nt" else {}), **spawn.kw())
    except OSError:
        return False

    def kill() -> None:  # the filter's own children hold the pipe: take the whole group down on POSIX
        try:
            if os.name != "nt":
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        except OSError:
            pass
    timer = threading.Timer(_GIT_TIMEOUT_S, kill)  # a hung filter keeps the block
    timer.start()
    try:
        h = hashlib.new(algo)
        h.update(b"blob %d\0" % size)
        n = 0
        for chunk in iter(lambda: proc.stdout.read(1 << 20), b""):
            n += len(chunk)
            h.update(chunk)
        if proc.wait() != 0 or n != size:
            return False
        return h.hexdigest() == _stream_id(raw(), size, algo)
    except OSError:
        return False
    finally:
        timer.cancel()
        if proc.poll() is None:
            kill()
            proc.wait()


def project_data(m: Machine, p: Placement, path: str, data: tuple[str, ...] = (),
                 over_budget: Callable[[], bool] | None = None,
                 outputs: frozenset[str] = frozenset()) -> list[tuple[str, int]] | None:
    """Every file under the worktree whose name is a data pattern (untracked, ignored, or tracked and different from HEAD;
    a tracked file whose bytes equal its HEAD blob is in the commit and is not listed; package trees are not entered), as
    (relative path, size). A copy in a build directory of a file in a NuGet package cache is not listed, and neither is
    anything under `.nuget/packages`. None when a directory or HEAD could not be read, or `over_budget()` turned true mid-walk."""
    found: list[tuple[str, str, int]] = []
    failed: list[OSError] = []
    for root, dirs, files in os.walk(path, onerror=failed.append):
        if over_budget is not None and over_budget():
            return None
        if root == path and ".git" in dirs:
            dirs.remove(".git")
        dirs[:] = [d for d in dirs if not _skip_tree(root, d) and not _regenerable_tree(m, p, path, os.path.join(root, d))]
        for f in files:
            if _is_data(f, data):
                full = os.path.join(root, f)
                try:
                    size = os.lstat(full).st_size
                except OSError:
                    size = -1
                found.append((os.path.relpath(full, path).replace(os.sep, "/"), full, size))
    if failed:
        return None
    twins = _NugetTwins(path)
    builds = DISPOSABLE_DIRS | outputs
    found = [t for t in found
             if not twins.exempt(t[1], t[0].rsplit("/", 1)[-1], _in_build_path(t[0], builds))]
    if not found:
        return []
    owners: dict[str, list[tuple[str, str, int]]] = {}  # git root that holds the file -> (path inside it, full path, size)
    for rel, full, size in found:
        root = _git_root_of(path, full)
        owners.setdefault(root, []).append((os.path.relpath(full, root).replace(os.sep, "/"), full, size))
    out: list[tuple[str, int]] = []
    for root, items in owners.items():
        head = _head_blobs(m, p, root)
        if head is None:
            if root == path:
                return None
            head = {}  # a nested repo with no readable HEAD holds none of these files: they stay listed
        fmt = _git(m, p, root, "rev-parse", "--show-object-format")
        algo = "sha256" if fmt is not None and fmt.out.strip() == "sha256" else "sha1"
        for rel, full, size in items:
            if rel not in head or not _same_as_head(m, p, root, rel, full, size, head[rel], algo):
                out.append((os.path.relpath(full, path).replace(os.sep, "/"), size))
    return sorted(out)


def _git_root_of(top: str, full: str) -> str:
    """The folder of the nearest git repo (a `.git` folder or file) that holds `full`, never above `top`: a data file in a
    nested clone is judged against that clone's HEAD, since the worktree's own git does not track it."""
    d = os.path.dirname(full)
    while d != top and len(d) > len(top):
        if os.path.exists(os.path.join(d, ".git")):
            return d
        d = os.path.dirname(d)
    return top


def _head_blobs(m: Machine, p: Placement, root: str) -> dict[str, tuple[str, str]] | None:
    """{path: (size, blob id)} of every file in the HEAD tree of the repo at `root`; None when HEAD could not be read."""
    r = _git(m, p, root, "ls-tree", "-r", "-l", "-z", "HEAD", raw=True)
    if r is None:
        return None
    head: dict[str, tuple[str, str]] = {}
    for rec in os.fsdecode(r.raw).split("\0"):
        if rec:
            meta, _, name = rec.partition("\t")
            parts = meta.split()
            if len(parts) == 4:
                head[name] = (parts[3], parts[2])
    return head


def _norm_url(u: str) -> str:
    u = u.strip().rstrip("/")
    return u[:-4] if u.endswith(".git") else u


def _matching_clone(m: Machine, p: Placement, full: str) -> str | None:
    """The machine's own clone (from the repo list, under the repos root) whose origin URL equals the nested clone's."""
    mine = _git(m, p, full, "config", "--get", "remote.origin.url")
    if mine is None or not mine.out.strip():
        return None
    for f in m.repos:
        c = f.clone(m, p) if p in f.placements else None
        if c and os.path.isdir(c):
            theirs = _git(m, p, c, "config", "--get", "remote.origin.url")
            if theirs is not None and _norm_url(theirs.out) == _norm_url(mine.out):
                return c
    return None


def _held_by(m: Machine, p: Placement, full: str, tips: list[str], own: list[tuple[str, str, str]]) -> tuple[str, ...]:
    """What holds the unpushed `tips` of a nested repo, at most 3 names; "" is its own HEAD, branches and tags. `own` is
    (ref, sha, worktree) for the per-worktree refs of its linked worktrees."""
    def under(tip: str, rev: str) -> bool:
        return _git(m, p, full, "merge-base", "--is-ancestor", tip, rev) is not None

    r = _git(m, p, full, "worktree", "list", "--porcelain")
    heads: list[tuple[str, str]] = []  # (folder, head) of the linked worktrees; the first entry is the repo itself
    for block in (r.out.split("\n\n")[1:] if r is not None else []):
        row = dict(line.split(" ", 1) for line in block.splitlines() if " " in line)
        if "HEAD" in row:
            heads.append((row.get("worktree", "?"), row["HEAD"]))
    held: dict[str, None] = {}
    for tip in tips:
        r = _git(m, p, full, "for-each-ref", "--contains", tip, "--format=%(refname)")
        refs = [] if r is None else [x for x in r.out.split()
                                     if not x.startswith(("refs/remotes/", "refs/prefetch/")) and x != "refs/stash"]
        if under(tip, "HEAD") or any(x.startswith(("refs/heads/", "refs/tags/")) for x in refs):
            held[""] = None
        else:
            names = [f"ref {x}" for x in refs] or [f"worktree {w}" for w, head in heads if under(tip, head)] \
                or [f"ref {ref} of worktree {w}" for ref, sha, w in own if under(tip, sha)]
            held.update(dict.fromkeys(names or ["another ref or worktree"]))
        if len(held) >= 3:
            break
    return tuple(held)[:3]


def _nested_repo(m: Machine, p: Placement, full: str, tags: dict | None = None,
                 doomed: tuple[str, ...] = ()) -> list[str]:
    """How an ignored nested git repo stands, judged as a worktree is: the kinds of work it holds ("dirty", "stash",
    "unpushed", "ignored", "unknown"); empty when it is a reproducible clone. Its submodules count as it does. Unpushed
    means a commit of any ref or worktree HEAD (see LOCAL_REVS) that no remote-tracking ref holds, that the machine's
    own clone of the same origin does not hold either (a pin fetched by sha leaves the remote-tracking refs stale) and
    that is under no tag origin lists (see `_unpushed`, which also says what `tags` and `doomed` are)."""
    kinds: list[str] = []
    held: dict[str, dict[str, None]] = {}  # kind -> what holds it (see _Kind)

    def add(kind: str, *where: str) -> None:
        kinds.append(kind)
        held.setdefault(kind, {}).update(dict.fromkeys(where or ("",)))

    top = _git(m, p, full, "rev-parse", "--show-toplevel")
    if top is None or worktrees._norm(top.out.strip()) != worktrees._norm(full):
        return ["unknown"]  # git does not see a repo of its own here (a damaged .git): its state is not known
    dirty = worktrees._count_dirty(m, p, full)
    if dirty is None:
        return ["unknown"]
    if dirty:
        add("dirty")
    stash = _git(m, p, full, "stash", "list")
    if stash is None:
        return ["unknown"]
    if stash.out.strip():
        add("stash")
    common = _common_dir(m, p, full)
    if common is None:
        return ["unknown"]
    own: list[tuple[str, str, str]] = []  # per-worktree refs of linked worktrees, which `--all` leaves out
    for admin in glob.glob(os.path.join(glob.escape(common), "worktrees", "*")):
        refs = _worktree_refs(admin)
        if refs is None or not all(sha for _, sha in refs):
            return ["unknown"]
        try:
            with open(os.path.join(admin, "gitdir"), encoding="utf-8", errors="replace") as fh:
                folder = _pointer_path(admin, fh.read().strip())
        except OSError:
            folder = admin
        own += [(ref, sha, folder) for ref, sha in refs]
    r = _git(m, p, full, "rev-list", "--parents", *(sha for _, sha, _ in own), *LOCAL_REVS, "--not", "--remotes")
    if r is None:
        return ["unknown"]
    rows = [line.split() for line in r.out.splitlines()]
    tips = {row[0] for row in rows} - {parent for row in rows for parent in row[1:]}
    twin = None
    looked = False
    loose = []  # tips that neither the remote-tracking refs nor the twin clone hold
    for tip in sorted(tips):
        if not looked:
            twin, looked = _matching_clone(m, p, full), True
        if twin is None or not (_git(m, p, twin, "branch", "-r", "--contains", tip) or _NONE).out.strip():
            loose.append(tip)
    if loose and _unpushed(m, p, full, tuple(loose), tags, doomed)[0] != 0:
        add("unpushed", *_held_by(m, p, full, loose, own))
    subs = _submodules(m, p, full, tags, doomed)
    if subs is None:
        return kinds + ["unknown"]
    checked_out = set()
    for sub in subs:
        if sub.dirty is None or sub.unpushed is None or sub.stash is None:
            return kinds + ["unknown"]
        for k, n in (("dirty", sub.dirty), ("stash", sub.stash), ("unpushed", sub.unpushed)):
            if n:
                add(k, f"submodule {sub.path}")
        r = _git(m, p, os.path.join(full, sub.path), "rev-parse", "--absolute-git-dir")
        if r is not None:
            checked_out.add(worktrees._norm(r.out.strip()))
    # A deinitialised or removed submodule is not checked out, but its git dir keeps its branches and stash.
    for root, dirs, files in os.walk(os.path.join(common, "modules")):
        if "HEAD" not in files:
            continue  # a part of a submodule's name, like "libs" in "libs/x"
        dirs[:] = [d for d in dirs if d == "modules"]
        if worktrees._norm(root) in checked_out:
            continue
        stash = _git(m, p, root, *AS_GIT_DIR, "for-each-ref", "refs/stash")
        unpushed = _unpushed(m, p, root, _sub_revs(tags), tags, doomed, AS_GIT_DIR)[0]
        if stash is None or unpushed is None:
            return kinds + ["unknown"]
        where = "git dir " + os.path.relpath(os.path.realpath(root), os.path.realpath(full)).replace(os.sep, "/")
        for k, n in (("stash", stash.out.strip()), ("unpushed", unpushed)):
            if n:
                add(k, where)
    got = _ignored(m, p, full, tags=tags, doomed=doomed)
    if got is None:
        return kinds + ["unknown"]
    if got[0]:
        add("ignored")
    for rel, k in got[1]:
        add(k, *(f"repo {rel}" + (f" ({w})" if w else "") for w in getattr(k, "where", ("",))))
    return [_Kind(k, tuple(held[k])) if k in held else k for k in dict.fromkeys(kinds)]


class _NoResult:
    out = ""


_NONE = _NoResult()


_LS_IGNORED = ("ls-files", "--others", "--ignored", "--exclude-standard")


def _has_unreadable_dir(full: str) -> bool:
    bad: list[OSError] = []
    for _ in os.walk(full, onerror=bad.append):
        if bad:
            return True
    return bool(bad)


def _ignored(m: Machine, p: Placement, path: str, rules: tuple[frozenset[str], tuple[str, ...]] = (frozenset(), ()),
             globs: tuple[pathglob.Matcher, pathglob.Matcher] | None = None, tags: dict | None = None,
             doomed: tuple[str, ...] = ()):
    """(work paths, nested repos that are work, rule hits) among the worktree's ignored content, or None when git could not say.
    `rules` is build_rules for the worktree's repo; `globs` is (keep, clean) from path_rules. A path a keep glob matches is
    work; one a clean glob matches is disposable unless its name is data or a secret; keep wins over clean, and both win
    over the built-in lists."""
    outputs, data = rules
    keep, clean = globs if globs is not None else (pathglob.Matcher(()), pathglob.Matcher(()))
    hits: list[RuleHit] = []
    twins = _NugetTwins(path)
    r = _git(m, p, path, *_LS_IGNORED, "--directory", "-z", raw=True)
    if r is None:
        return None
    work: list[str] = []
    nested: list[tuple[str, str]] = []

    cache: dict = {}
    pcache: dict = {}
    tcache: dict = {}

    def below_build(x: str, below: str) -> bool:
        """Is a component under `x` a build directory (by name and place)?"""
        comps = [c for c in below.split("/")[:-1] if c]
        return any(_build_dir_here(path, "/".join([x.rstrip("/"), *comps[:i + 1]]), outputs, pcache) for i in range(len(comps)))

    def in_build_dir(x: str) -> bool:
        """Does `x` sit below a directory that is a build directory by name and place? Git lists the pieces of a cache
        whose own .gitignore is not a bare `*` (Hypothesis writes a comment header) one by one, not as the directory."""
        parts = x.rstrip("/").split("/")[:-1]
        return any(_build_dir_here(path, "/".join(parts[:i]), outputs, pcache) and not holds_tracked("/".join(parts[:i]))
                   for i in range(1, len(parts) + 1))

    def holds_tracked(rel: str) -> bool:
        """A directory with a tracked file is the person's own, whatever its name: what is ignored inside it stays work."""
        if rel not in tcache:
            r = _git(m, p, path, "ls-files", "-z", "--", rel + "/", raw=True)
            tcache[rel] = r is None or bool(r.raw)
        return tcache[rel]

    def classify(x: str, covered: bool, depth: int = 0) -> None:
        full = os.path.join(path, x.rstrip("/"))
        name = x.rstrip("/").rsplit("/", 1)[-1]
        covered = covered or _covered_by_ancestor(path, x, cache) or in_build_dir(x)
        rel = x.rstrip("/")
        cpat = None
        if not x.endswith("/"):
            if kpat := keep.match(rel):
                work.append(x)
                hits.append(RuleHit(rel, "keep", kpat, "blocks"))
                return
            named = _is_secret(full, name) or _data_here(twins, full, name, data, covered and _in_build_path(x, outputs))
            if cpat := clean.match(rel):
                if named:
                    work.append(x)
                    hits.append(RuleHit(rel, "clean", cpat, "data-name-wins"))
                return
            if named or not (covered or _disposable_file(name)):
                work.append(x)
            return
        if os.path.lexists(os.path.join(full, ".git")):
            for kind in _nested_repo(m, p, full, tags, doomed):
                nested.append((rel, kind))
            return
        if kpat := keep.match(rel, True):
            work.append(x)
            hits.append(RuleHit(rel, "keep", kpat, "blocks"))
            return
        cpat = clean.match(rel, True)
        if name in REGENERABLE_TREES and not os.path.islink(full):  # git lists it as one wholly ignored, untracked directory
            if _nested_git(full):  # a clone or worktree at any depth is work, as in trim.content_refusal
                work.append(x)
            return
        if _skip_tree(os.path.dirname(full), name):  # fetched packages: their file names say nothing about the person's secrets
            return
        if covered or cpat or _build_dir_here(path, x, outputs, pcache):
            if keep:  # a disposable directory can still hold one path the repo keeps; a scan that cannot run is a "no"
                inside = _git(m, p, path, *_LS_IGNORED, "-z", "--", x, raw=True)
                if inside is None:
                    work.append(x)
                    hits.append(RuleHit(rel, "keep", "(its content could not be listed to check the keep rules)", "blocks"))
                    return
                for f in os.fsdecode(inside.raw).split("\0"):
                    if f and (kpat := keep.match(f.rstrip("/"))):
                        work.append(f)
                        hits.append(RuleHit(f.rstrip("/"), "keep", kpat, "blocks"))
            repos: list[str] = []
            found = _secrets_in(full, x, data, big=name in outputs and name not in DISPOSABLE_DIRS, repos=repos, twins=twins)
            work.extend(found)
            if cpat and not (covered or _build_dir_here(path, x, outputs, pcache)):  # only the clean rule made it disposable
                hits.extend(RuleHit(f, "clean", cpat, "data-name-wins") for f in found)
            for rel in repos:  # a clone inside a build dir is judged like one anywhere else
                for kind in _nested_repo(m, p, os.path.join(path, rel), tags, doomed):
                    nested.append((rel, kind))
            return
        if _has_unreadable_dir(full):  # git lists nothing below a directory it cannot read: the whole directory is work
            work.append(x)
            return
        inner = _git(m, p, path, *_LS_IGNORED, "-z", "--", x, raw=True) if depth < 4 else None
        if inner is None:
            work.append(x)
            return
        for f in os.fsdecode(inner.raw).split("\0"):
            if f:
                below = f[len(x):] if f.startswith(x) else f
                classify(f, below_build(x, below), depth + 1)
    for x in os.fsdecode(r.raw).split("\0"):
        if x:
            classify(x, False)
    return tuple(dict.fromkeys(work)), tuple(nested), tuple(dict.fromkeys(hits))


def _build_dirs(m: Machine, p: Placement, path: str, rules: tuple[frozenset[str], tuple[str, ...]]
                ) -> dict[str, bool | None] | None:
    """The wholly ignored build directories (relative, "/" separated) the removal's fingerprint does not walk, each with
    how to look inside it after the tree is moved aside: None = not at all (a package tree), False = for data and secrets,
    True = also for any file over the rescue limit (a directory the manifest declared). Every other directory, work or
    not, is fingerprinted. None when git could not say."""
    outputs, _data = rules
    r = _git(m, p, path, *_LS_IGNORED, "--directory", "-z", raw=True)
    if r is None:
        return None
    out: dict[str, bool | None] = {}
    pcache: dict = {}
    cache: dict = {}
    for x in os.fsdecode(r.raw).split("\0"):
        if not x.endswith("/"):
            continue
        rel = x.rstrip("/")
        name = rel.rsplit("/", 1)[-1]
        if _build_dir_here(path, rel, outputs, pcache) or _covered_by_ancestor(path, x, cache):
            out[rel] = None if name in PACKAGE_TREES else (name in outputs and name not in DISPOSABLE_DIRS)
        elif name in REGENERABLE_TREES and not os.path.islink(os.path.join(path, rel)) and not _nested_git(os.path.join(path, rel)):
            out[rel] = None
    return out


def _common_dir(m: Machine, p: Placement, clone: str) -> str | None:
    """The clone's git common dir (where worktrees/<id> live; not <clone>/.git when that is a file), or None."""
    r = _git(m, p, clone, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return r.out.strip() or None if r is not None else None


def _pointer_path(admin: str, back: str) -> str:
    """The worktree folder an admin dir's `gitdir` file names, read the way git reads it: relative to the admin dir when
    it is not absolute, with one trailing `/.git` (or `\\.git`) taken off if there is one, and nothing else changed. A
    pointer with no such suffix names the folder itself; a trailing slash is part of the name."""
    t = os.path.join(admin, back)
    for suffix in ("/.git", "\\.git"):
        if t.endswith(suffix):
            return t[:-len(suffix)]
    return t


def _admin_dir(path: str, clone: str, common: str | None = None) -> str | None:
    """The linked worktree's admin dir (<common>/worktrees/<id>): from its .git file, or, when the folder is gone,
    found by the back-pointer each admin dir keeps. None when it cannot be found or does not point back at `path`."""
    want = worktrees._norm(path)

    def points_back(admin: str) -> bool:
        try:
            with open(os.path.join(admin, "gitdir"), encoding="utf-8", errors="replace") as f:
                back = f.read().strip()
        except OSError:
            return False
        return worktrees._norm(_pointer_path(admin, back)) == want

    try:
        with open(os.path.join(path, ".git"), encoding="utf-8", errors="replace") as f:
            first = f.readline().strip()
    except OSError:
        first = ""
    if first.startswith("gitdir:"):
        admin = os.path.normpath(os.path.join(path, first[len("gitdir:"):].strip()))
        ok = os.path.basename(os.path.dirname(admin)) == "worktrees" and os.path.isdir(admin) and points_back(admin)
        return admin if ok else None
    root = os.path.join(common or os.path.join(clone, ".git"), "worktrees")
    try:
        names = os.listdir(root)
    except OSError:
        return None
    hits = [os.path.join(root, n) for n in names if points_back(os.path.join(root, n))]
    return hits[0] if len(hits) == 1 else None


def _worktree_refs(admin: str | None) -> tuple[tuple[str, str], ...] | None:
    """(ref, sha) for each loose ref under the admin dir in the per-worktree namespaces; sha is "" when the file is not
    a plain object id. Read from disk so a survey of many worktrees costs git nothing. A reftable repo keeps refs
    elsewhere, so it (and a missing admin dir) is unknown."""
    if admin is None or os.path.lexists(os.path.join(admin, "reftable")):
        return None
    out = []
    for ns in PER_WORKTREE_REFS:
        root = os.path.join(admin, *ns.split("/"))
        stack = [root] if os.path.lexists(root) else []
        while stack:
            d = stack.pop()
            try:
                entries = list(os.scandir(d))
            except OSError:
                return None
            for e in entries:
                if e.is_dir(follow_symlinks=False):
                    stack.append(e.path)
                elif not e.name.endswith(".lock"):
                    try:
                        with open(e.path, encoding="utf-8", errors="replace") as f:
                            sha = f.read().strip()
                    except OSError:
                        return None
                    rel = os.path.relpath(e.path, admin).replace(os.sep, "/")
                    out.append((rel, sha if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha) else ""))
    return tuple(sorted(out))


def _last_activity(path: str) -> float | None:
    try:
        with open(os.path.join(path, ".git"), encoding="utf-8", errors="replace") as f:
            first = f.readline().strip()
        admin = first[len("gitdir:"):].strip() if first.startswith("gitdir:") else None
    except OSError:
        return None
    times = []
    for name in (path, *(os.path.join(admin, n) for n in ("HEAD", "index", "logs/HEAD") if admin)):
        try:
            times.append(os.stat(name).st_mtime)
        except OSError:
            pass
    return max(times) if times else None


class Survey:
    """One run's view of the machine: each repo's worktree list and ref tips are read once and shared by every state asked
    for, and one /proc snapshot (when `procs` is a once-snapshot) answers every holder question. Use one Survey per run;
    its caches are never refreshed, so `remove` surveys afresh instead."""

    def __init__(self, m: Machine, p: Placement, procs: _Procs | None = None, *, landing: bool = False,
                 base: str | None = None, deep: bool = False, landed: dict | None = None, merged: bool = False,
                 cache_path: str | None = None, now: float | None = None, budget_s: float | None = None,
                 gh: dict | None = None, tags: dict | None = None):
        self.tags = tags  # a removal's answers from nested repos' remotes; None (every listing) asks nothing
        """With landing=True each state also says how its HEAD landed in `base` (default: the repo's own default branch);
        deep=True lets a closed-merged pull request count, asked of gh when it is installed (never required)."""
        self.m, self.p, self.procs = m, p, procs
        self.want_landing, self.base, self.deep = landing, base, deep
        self.want_merged = merged  # fill `merged` (and a stale worktree's landing) even when landing is not asked
        self.cache = LandedCache(cache_path)
        self.patch_ids = PatchIdCache(os.path.join(os.path.dirname(cache_path), "patchids.json") if cache_path else None,
                                      self._git_version)
        self._gitver: str | None = None
        self._diff_began: dict[str, float] = {}
        self._default: dict[str, str | None] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._gh: dict = {} if gh is None else gh  # per clone: gh's merged pull requests, asked once per run (a caller may seed it)
        self._deadline = None if budget_s is None else time.monotonic() + budget_s
        global _HARD_DEADLINE
        _HARD_DEADLINE = self._deadline
        self._index: dict[str, tuple] | None = None
        self._listed = True
        self.now = now
        self._regs: dict[str, list | None] = {}
        self._tips: dict[str, frozenset[str] | None] = {}
        self._common: dict[str, str | None] = {}
        self._landed: dict[tuple, tuple[str, int | None] | None] = landed if landed is not None else {}
        self._got: dict[str, tuple | None] = {}

    def repos(self) -> list:
        return [f for f in self.m.repos if self.p in f.placements and os.path.isdir(f.clone(self.m, self.p))]

    def regs(self, f) -> list | None:
        """The clone's worktree rows, read once; None when git could not list them."""
        if f.name not in self._regs:
            try:
                self._regs[f.name] = worktrees.registrations(self.m, self.p, f)
            except GitError:
                self._regs[f.name] = None
        return self._regs[f.name]

    def common(self, f) -> str | None:
        """The repo's git common dir, asked of git once."""
        if f.name not in self._common:
            self._common[f.name] = _common_dir(self.m, self.p, f.clone(self.m, self.p))
        return self._common[f.name]

    def tips(self, f) -> frozenset[str] | None:
        """Every commit a branch, tag, remote or stile ref points at, from one for-each-ref."""
        if f.name not in self._tips:
            r = _git(self.m, self.p, f.clone(self.m, self.p), "for-each-ref", "--format=%(objectname)",
                     "refs/heads", "refs/tags", "refs/remotes", "refs/stile")
            self._tips[f.name] = None if r is None else frozenset(r.out.split())
        return self._tips[f.name]

    def landing(self, f, head: str, branch: str | None, base_ref: str | None) -> tuple[str, int | None, str] | None:
        """(landing, commits not in the base, base ref) for `head`; None when git cannot decide. With no explicit base the
        branch counts as landed if it landed in the local default branch or in origin/<default>; the first that says
        so is reported. Cached by repo, head, base commit and branch, so a repeat asks git nothing."""
        clone = f.clone(self.m, self.p)
        if base_ref:
            refs = [base_ref]
        else:
            branch_name = self.default_branch(f)
            if branch_name is None:
                return None  # no default branch could be found: unknown, never a ref that does not exist
            refs = [f"refs/heads/{branch_name}", f"refs/remotes/origin/{branch_name}"]
        first = None
        unknown = False
        for ref in refs:
            r = _git(self.m, self.p, clone, "rev-parse", "--verify", "--quiet", ref + "^{commit}")
            if r is None:
                unknown = unknown or ref == refs[0]  # a missing optional origin ref is not a failure
                continue
            base = r.out.strip()
            key = (f.name, head, base, branch if self.deep else None)
            if key not in self._landed:
                disk = (f.name, head, base)
                self._landed[key] = self.cache.get(disk) or (
                    None if self._over_budget() else  # fail closed: unknown, never a wait without end
                    self._measure(f, clone, head, base, branch, self._base_branch(f, clone, ref)))
                if self._landed[key] is not None:
                    self.cache.put(disk, self._landed[key])
            got = self._landed[key]
            if got is None:
                unknown = True
            elif got[0] not in ("pushed-unmerged", "unpushed"):
                return got[0], got[1], ref
            elif first is None:
                first = (got[0], got[1], ref)
        return None if unknown or first is None else first

    def warm(self) -> None:
        """Fill the caches every state shares (worktree lists, the /proc scan) before states run in threads."""
        self._path_index()
        if self.procs is not None:
            self.procs.holders(os.sep)

    def default_branch(self, f) -> str | None:
        """The repo's default branch, found in this order and only if it exists here (as a local or origin branch):
        origin/HEAD, the branch the machine file names for the repo (when not the plain default `main`), then `main`,
        then `master`. None when none exists. Read once per repo."""
        if f.name not in self._default:
            clone = f.clone(self.m, self.p)

            def exists(b: str) -> bool:
                return any(_git(self.m, self.p, clone, "rev-parse", "--verify", "--quiet", ref + "^{commit}")
                           for ref in (f"refs/heads/{b}", f"refs/remotes/origin/{b}"))

            found = None
            sym = _git(self.m, self.p, clone, "symbolic-ref", "-q", "refs/remotes/origin/HEAD")
            head = sym.out.strip().removeprefix("refs/remotes/origin/") if sym else ""
            for cand in (head, f.main if f.main != "main" else "", "main", "master"):
                if cand and exists(cand):
                    found = cand
                    break
            self._default[f.name] = found
        return self._default[f.name]

    def _git_version(self) -> str:
        """`git --version` of the first clone, asked once (only a too-big marker needs it)."""
        if self._gitver is None:
            fs = self.repos()
            r = _git(self.m, self.p, fs[0].clone(self.m, self.p), "version") if fs else None
            self._gitver = r.out.strip() if r else ""
        return self._gitver

    def over_budget(self) -> bool:
        return self._over_budget()

    def _clone_lock(self, clone: str) -> threading.Lock:
        with _LOCKS_LOCK:
            return self._locks.setdefault(clone, threading.Lock())

    def _over_budget(self) -> bool:
        return self._deadline is not None and time.monotonic() > self._deadline

    def _base_branch(self, f, clone: str, ref: str) -> str | None:
        """The branch name a pull request would have been merged into for this base, or None (not a branch)."""
        for pre in ("refs/heads/", "refs/remotes/origin/"):
            if ref.startswith(pre):
                return ref[len(pre):]
        if ref.startswith("origin/"):
            return ref[len("origin/"):]
        return ref if _git(self.m, self.p, clone, "rev-parse", "--verify", "--quiet", f"refs/heads/{ref}") else None

    def _measure(self, f, clone: str, head: str, base: str, branch: str | None,
                 base_branch: str | None) -> tuple[str, int | None] | None:
        m, p = self.m, self.p
        if head == base:
            return "at-base", 0
        try:
            t = _git_timeout()
            if t is None:
                return None
            anc = gitx.run_git(m, p, clone, "merge-base", "--is-ancestor", head, base, timeout_s=t,
                               check=False)
        except (GitError, subprocess.TimeoutExpired):
            return None
        if anc.timed_out or anc.code not in (0, 1):
            return None
        if anc.code == 0:
            return "merged", 0
        unique = _count(_git(m, p, clone, "rev-list", "--count", f"{base}..{head}"))
        merges = _count(_git(m, p, clone, "rev-list", "--merges", "--count", f"{base}..{head}"))
        if unique is None or merges is None:
            return None
        if not merges:  # a merge commit can hold content no other commit shows (and git cherry skips it)
            try:
                t = _git_timeout()
                if t is None:
                    return None
                mt = gitx.run_git(m, p, clone, "merge-tree", "--write-tree", base, head, timeout_s=t,
                                  check=False)
            except (GitError, subprocess.TimeoutExpired):
                return None
            if mt.timed_out or mt.code not in (0, 1):
                return None
            tree = _git(m, p, clone, "rev-parse", "--verify", "--quiet", base + "^{tree}")
            if tree is None:
                return None
            if mt.code == 0 and mt.out.split()[:1] == [tree.out.strip()]:
                return "squash-merged", unique  # merging it would change nothing (also a commit and its revert)
            ahead = _count(_git(m, p, clone, "rev-list", "--count", f"{head}..{base}"))
            if ahead is None or ahead > CHERRY_MAX_BASE or unique > CHERRY_MAX_HEAD:
                return None  # too far apart to compare patch by patch at a bounded cost
            fork = _git(m, p, clone, "merge-base", base, head)
            if fork is None:
                return None
            with self._clone_lock(clone):  # threads of one repo share the base side: one diffs it, the rest read the cache
                first = self._diff_began.setdefault(clone, time.monotonic())

                def gave_up() -> bool:  # one repo's huge diffs never eat the survey: they finish over later runs
                    return self._over_budget() or time.monotonic() - first > PATCH_ID_REPO_BUDGET_S

                mine = _patch_ids(m, p, clone, f"{base}..{head}", self.patch_ids, gave_up)
                theirs = _patch_ids(m, p, clone, f"{fork.out.strip()}..{base}", self.patch_ids, gave_up)
            if mine is None or theirs is None:
                return None
            if mine and mine <= theirs:  # every patch is in the base, byte for byte: rebased, then merged
                return "patch-merged", unique
        if self.deep and branch and base_branch and _pr_merged(self.m.placements[self.p].gh, clone, branch, head, base_branch, self._gh):
            return "pr-merged", unique
        pushed = _git(m, p, clone, "branch", "-r", "--contains", head)
        if pushed is None:
            return None
        return ("pushed-unmerged" if pushed.out.strip() else "unpushed"), unique

    def state(self, path: str, *, work: bool = True, holders_waited_s: float = 0.0,
              rescue_check: bool = False) -> WorktreeState:
        m, p = self.m, self.p
        if not placement.own_fs(path, p):
            return WorktreeState(path, p, own_placement=False)
        index, listed = self._path_index()
        found = index.get(worktrees._norm(path))
        if found is None:
            return WorktreeState(path, p, registered=False if listed else None)
        f, row, is_main = found
        exists = os.path.isdir(path)
        if row.branch is not None:
            detached = 0
        elif not row.head:
            detached = None
        elif (tips := self.tips(f)) is not None and row.head in tips:
            detached = 0  # some ref already holds this commit; no rev-list needed
        else:
            detached = _count(_git(m, p, f.clone(m, p), "rev-list", "--count", row.head, "--not", "--branches",
                                   "--tags", "--remotes", "--glob=refs/stile/*"))
        last = _last_activity(path) if exists else None  # before the status read below, which can touch the index
        dirty = subs = icount = None
        hits: tuple[RuleHit, ...] = ()
        ignored: tuple[str, ...] = ()
        nested: tuple[tuple[str, str], ...] = ()
        common = self.common(f) if not is_main else None
        admin = os.path.join(path, ".git") if is_main else _admin_dir(path, f.clone(m, p), common)
        wrefs = _worktree_refs(admin)
        tags, doomed = None if admin is None else self.tags, (path, admin or path)  # for `_unpushed`
        got = None
        work = work or rescue_check  # a removal reads the work however it is forced: no force deletes unsaved work
        if work and exists:
            subs = _submodules(m, p, path, tags, doomed)
            records = worktrees._status(m, p, path)  # one read: the count and every name taken out of it
            dirty = None if records is None else len(records)
            got = self._ignored_of(f.name, path, tags, doomed)
            if got is not None:
                icount, ignored, nested = len(got[0]), got[0][:MAX_LISTED], got[1][:MAX_LISTED]
                hits = got[2]
            if dirty is not None:
                unt = untracked_rules(m, p, path, f.name, build_rules(m, f.name)[1], bool(dirty), records)
                if unt is None:
                    dirty = None  # the rules could not be applied to the untracked files: unknown, never "clean"
                else:
                    dirty -= len(unt[0])
                    hits = hits + unt[1]
        elif not exists:
            dirty, subs, icount = 0, (), 0
        unsave, hid, pdata = (), 0, ()
        if rescue_check and exists and not is_main:
            unsave, embedded, hid, pdata = self.at_risk(f.name, path, got, tags, doomed)
            nested = tuple(dict.fromkeys(nested + embedded))
        ignored_data: tuple[str, ...] = ()
        untracked_data: tuple[str, ...] = ()
        if pdata:  # a secret name stays work even when it is a data name too
            names = {f for f, _ in pdata if not _is_secret(os.path.join(path, f), f.rsplit("/", 1)[-1])}
            if got is not None:
                ignored_data = tuple(x for x in got[0] if x in names)
            if dirty:
                untracked_data = tuple(r[3:] for r in records if r.startswith("?? ") and r[3:] in names)
        stale = None
        days = m.lanes.stale_after(f.name)
        if days and not is_main and last is not None:
            idle = ((self.now if self.now is not None else time.time()) - last) / 86400
            if idle >= days:
                stale = f"idle {idle:.1f} days (limit {days:g})"
        landing = lbase = lunique = elsewhere = merged = None
        if self.want_landing or self.want_merged or stale:
            lbase = self.base or f"refs/heads/{self.default_branch(f) or f.main}"
            if row.head:
                got = self.landing(f, row.head, row.branch, self.base)
                if got is not None:
                    landing, lunique, lbase = got
                merged = "unknown" if got is None else MERGED_OF[landing]
            if not self.want_landing:
                landing = lbase = lunique = None  # only `merged` was asked for
        if self.want_landing:
            if row.branch:
                elsewhere = next((r.path for r in self.regs(f) or () if r.branch == row.branch
                                  and worktrees._norm(r.path) != worktrees._norm(path)), None)
        return WorktreeState(
            path, p, True, True, f.name, row.branch, row.head, is_main, exists, row.locked, dirty, subs,
            self.procs.holders(path) if self.procs is not None else (), holders_waited_s,
            keep_reason(m, p, f, path, exists), last, detached,
            landing, lbase, lunique, f.main if self.want_landing else None, elsewhere, icount, ignored, nested, wrefs,
            merged, stale, hid, unsave, pdata, hits, path_rules(m, f.name, p)[2], ignored_data, untracked_data)

    def _ignored_of(self, repo: str | None, path: str, tags: dict | None = None, doomed: tuple[str, ...] = ()):
        """`_ignored` for a worktree, read once per survey (a second look at the same tree reuses it)."""
        if path not in self._got:
            self._got[path] = _ignored(self.m, self.p, path, build_rules(self.m, repo), path_rules(self.m, repo, self.p)[:2],
                                      tags, doomed)
        return self._got[path]

    def at_risk(self, repo: str | None, path: str, got=None, tags: dict | None = None, doomed: tuple[str, ...] = ()):
        """(unsaveable work files or None, embedded repos that are work) for a removal's tree."""
        if self._over_budget():
            return None, (), 0, None  # out of time: unknown (a blocker), never "may remove"
        if got is None:
            got = self._ignored_of(repo, path, tags, doomed)
        data = build_rules(self.m, repo)[1]
        pdata = project_data(self.m, self.p, path, data, self._over_budget, build_rules(self.m, repo)[0])
        files = rescue_files.files_at_risk(self.m, self.p, path, None if got is None else got[0])
        if files is None:
            return None, (), 0, pdata
        names, embedded, bad, hidden = files
        twins = _NugetTwins(path)
        cleaned = untracked_rules(self.m, self.p, path, repo, data, bool(names))
        if cleaned is None:
            return None, (), 0, pdata
        names = [n for n in names if n not in cleaned[0] and not _data_here(
            twins, os.path.join(path, n), n.rsplit("/", 1)[-1], data,
            _in_build_path(n, build_rules(self.m, repo)[0]))]  # project data is blocked, never rescued; a clean-ruled untracked file is not saved
        nested = tuple((e, k) for e in embedded for k in (_nested_repo(self.m, self.p, os.path.join(path, e), tags, doomed) or ()))
        return tuple(bad) + tuple(rescue_files.unsaveable(path, names)), nested, len(hidden), pdata

    def _path_index(self) -> tuple[dict[str, tuple], bool]:
        """Every registered worktree by normalized path (the last repo to list a path wins), built once: a survey of
        hundreds of worktrees must not re-resolve every path for each one."""
        if self._index is None:
            index: dict[str, tuple] = {}
            self._listed = True
            for f in self.repos():
                regs = self.regs(f)
                if regs is None:
                    self._listed = False
                    continue
                for i, r in enumerate(regs):
                    index[worktrees._norm(r.path)] = (f, r, i == 0)
            self._index = index
        return self._index, self._listed

    def all_paths(self, repo: str | None = None) -> list[tuple[str, str]]:
        """(repo, path) for every registered worktree of one repo or all; Refused when a clone's list is unreadable."""
        out = []
        for f in self.repos():
            if repo is not None and f.name != repo:
                continue
            regs = self.regs(f)
            if regs is None:
                raise Refused(f"{f.name}: could not list the worktrees of its clone on the {self.p} placement")
            out.extend((f.name, r.path) for r in regs)
        return out


CACHE_VERSION = 1  # the on-disk format and the way ids are made: a file with another (or no) version is dropped
SAVE_EVERY_S = 5.0  # a long run saves its cache this often, so a killed run loses seconds, not the run
TOO_BIG_DAYS = 7.0  # a "too big" marker is a timing under load, so it is asked again after this long


try:
    import fcntl as _fcntl
except ImportError:  # Windows: the atomic replace still keeps the file whole; only the merge can lose a racing writer
    _fcntl = None


_CACHES: list = []


def save_caches() -> None:
    """Save every open disk cache now (a process about to exit without running atexit hooks)."""
    for c in list(_CACHES):
        c.save()


class _JsonCache:
    """A bounded {key: value} dict kept between runs: `{"version": N, "entries": {...}}`. Saved every SAVE_EVERY_S while
    it fills and at exit; each save merges with what another run wrote meanwhile (under an flock), then replaces the file
    atomically, so concurrent runs keep each other's entries. Unreadable, unwritable or wrong version: simply no cache."""

    def __init__(self, path: str | None, valid, limit: int):
        self.path, self.valid, self.limit = path, valid, limit
        self.data: dict = {}
        self.dirty = False
        self._lock = threading.RLock()
        self._saved = time.monotonic()
        if path:
            self.data = self._read()
            atexit.register(self.save)
            _CACHES.append(self)

    def _read(self) -> dict:
        try:
            with open(self.path, encoding="utf-8") as f:
                loaded = json.load(f)
        except (OSError, ValueError):
            return {}
        if not (isinstance(loaded, dict) and loaded.get("version") == CACHE_VERSION
                and isinstance(loaded.get("entries"), dict)):
            return {}
        return {k: v for k, v in loaded["entries"].items() if self.valid(v)}

    def _set(self, key: str, value) -> None:
        with self._lock:
            self.data[key] = value
            self.dirty = bool(self.path)
            if self.dirty and time.monotonic() - self._saved > SAVE_EVERY_S:
                self.save()

    def save(self) -> None:
        with self._lock:
            if not (self.path and self.dirty):
                return
            tmp = f"{self.path}.{os.getpid()}.tmp"
            try:
                os.makedirs(os.path.dirname(self.path), exist_ok=True)
                with open(self.path + ".lock", "a+") as lock:
                    if _fcntl is not None:
                        _fcntl.flock(lock, _fcntl.LOCK_EX)
                    merged = self._read()
                    merged.update(self.data)
                    for old in list(merged)[:max(0, len(merged) - self.limit)]:
                        del merged[old]
                    with open(tmp, "w", encoding="utf-8") as f:
                        json.dump({"version": CACHE_VERSION, "entries": merged}, f)
                    os.replace(tmp, self.path)
                self.data, self.dirty, self._saved = merged, False, time.monotonic()
            except OSError:
                self._saved = time.monotonic()
                try:
                    os.unlink(tmp)
                except OSError:
                    pass


class LandedCache(_JsonCache):
    """Landings that are final, kept between runs: a commit that is in the base stays there, so (repo, head, base commit)
    never needs asking twice. Only landed answers are kept (not-landed depends on remotes)."""

    def __init__(self, path: str | None):
        super().__init__(path, lambda v: isinstance(v, list) and len(v) == 2, CACHE_LIMIT)

    @staticmethod
    def _key(k: tuple) -> str:
        return "\0".join(k)

    def get(self, k: tuple):
        v = self.data.get(self._key(k))
        return (v[0], v[1]) if v and v[0] in ("merged", "squash-merged", "patch-merged") else None

    def put(self, k: tuple, v: tuple) -> None:
        if self.path and v[0] in ("merged", "squash-merged", "patch-merged") and self._key(k) not in self.data:
            self._set(self._key(k), [v[0], v[1]])


class PatchIdCache(_JsonCache):
    """commit sha -> verbatim patch id ("" for a commit with no diff), kept between runs next to landed.json. Immutable
    facts (a commit's diff never changes). The exception is the too-big marker `!<epoch>|<git version>`: a timing, so it
    lapses after TOO_BIG_DAYS or when git's version changes (`git_version` is asked only then)."""

    def __init__(self, path: str | None, git_version=lambda: ""):
        super().__init__(path, lambda v: isinstance(v, str), PATCH_ID_LIMIT)
        self.git_version = git_version

    def get(self, commit: str) -> str | None:
        v = self.data.get(commit)
        if v is not None and v.startswith(TOO_BIG):
            stamp, _, ver = v[len(TOO_BIG):].partition("|")
            try:
                fresh = time.time() - float(stamp) < TOO_BIG_DAYS * 86400 and ver == self.git_version()
            except ValueError:
                fresh = False
            return TOO_BIG if fresh else None
        return v

    def put(self, commit: str, pid: str) -> None:
        if pid == TOO_BIG:
            pid = f"{TOO_BIG}{time.time():.0f}|{self.git_version()}"
        self._set(commit, pid)


_GH_LOCK = threading.Lock()  # guards only the per-clone gh locks
_LOCKS_LOCK = threading.Lock()  # guards only the lock dicts


def _gh_run(gh: str, clone: str, *args: str):
    try:
        r = subprocess.run([gh, "pr", "list", *args], cwd=clone, capture_output=True, text=True, timeout=_GH_TIMEOUT_S,
                           check=False, **spawn.kw())
        return json.loads(r.stdout or "[]") if r.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, ValueError, AttributeError):
        return None


def _is_pr_of(x, head: str, base_branch: str) -> bool:
    return x.get("headRefOid") == head and x.get("baseRefName") == base_branch and x.get("isCrossRepository") is False


def _pr_merged(gh: str, clone: str, branch: str, head: str, base_branch: str, cache: dict | None = None) -> bool:
    """True when gh says a merged pull request in this repo, from this branch at exactly this commit, went into
    `base_branch`, asked of `gh` (the placement's configured gh). Optional: any failure (no gh, no network, no GitHub remote, not logged in) is False, never an error.
    With a `cache` (one per run) gh is asked once per repo for its recent merged pull requests, not once per branch; a
    branch not among them is asked about singly only when that list was cut off at the limit."""
    if cache is None:
        rows = _gh_run(gh, clone, "--head", branch, "--state", "merged", "--json", "headRefOid,baseRefName,isCrossRepository")
        return bool(rows) and any(_is_pr_of(x, head, base_branch) for x in rows)
    with _GH_LOCK:
        lock = cache.setdefault(("lock", clone), threading.Lock())
    with lock:  # the repo's other threads wait for this one answer; other repos' calls run meanwhile
        with _GH_LOCK:
            known = clone in cache
        if not known:
            rows = _gh_run(gh, clone, "--state", "merged", "--limit", str(GH_PR_LIMIT), "--json",
                           "headRefName,headRefOid,baseRefName,isCrossRepository")
            with _GH_LOCK:
                cache[clone] = None if rows is None else (rows, len(rows) >= GH_PR_LIMIT)
    with _GH_LOCK:
        got = cache[clone]
    if got is None:
        return False
    rows, cut = got
    if any(x.get("headRefName") == branch and _is_pr_of(x, head, base_branch) for x in rows):
        return True
    return _pr_merged(gh, clone, branch, head, base_branch) if cut else False


def survey(m: Machine, p: Placement, path: str, *, work: bool = True, procs: _Procs | None = None,
           holders_waited_s: float = 0.0, landing: bool = False, base: str | None = None,
           deep: bool = False, landed: dict | None = None, merged: bool = False,
           rescue_check: bool = False, gh: dict | None = None, tags: dict | None = None) -> WorktreeState:
    """Gather the facts about the worktree at `path`. With work=False the dirty and submodule facts are left unknown
    (callers that will force the removal skip those slow reads); a verdict without force then blocks on them."""
    return Survey(m, p, procs, landing=landing, base=base, deep=deep, landed=landed, merged=merged, gh=gh,
                  tags=tags).state(
        path, work=work, holders_waited_s=holders_waited_s, rescue_check=rescue_check)


def state_json(state: WorktreeState, v: Verdict) -> dict:
    return {**state.to_json(), "verdict": v.to_json()}


def verdict(state: WorktreeState, action: str = "remove", *, force: bool = False, rescue: bool = False,
            allow: frozenset[str] = frozenset(), rescue_work: bool = False,
            delete_data: frozenset[str] = frozenset()) -> Verdict:
    """May the worktree go? Every blocker that applies is listed, in the order the old remover checked them. With action
    "remove-branch" the question is whether the worktree and its branch may both go: the same blockers plus
    branch_blockers, none of which force overrides (it speaks for the work in the tree, not for commits found nowhere
    else). `allow` names blocker codes a caller with its own policy accepts (a twin's build output): it overrides only
    blockers that `--force` could override too, never busy, keep, locked, refs or any branch blocker. Uncommitted and
    ignored work (dirty, ignored-files) is overridable only when the removal saves it first: `rescue`, or `rescue_work`
    (the files alone, for a caller such as the twin remover that wants no commit rescue). An ignored or untracked
    project-data file named exactly in `delete_data` is not counted in `ignored-files` or `dirty`."""
    if action not in ("remove", "remove-branch"):
        raise ValueError(f"unknown action {action!r}")
    path = state.path
    if not state.own_placement:
        peer = placement.other(state.placement)
        return Verdict(False, (Blocker("other-placement", f"{path} belongs to the {peer} placement; run this on {peer}",
                                       False),))
    if state.registered is None:
        return Verdict(False, (Blocker("unknown-registration",
                                       f"{path}: could not list the clone's worktrees to check it is registered", False),))
    if not state.registered:
        return Verdict(False, (Blocker("unregistered", f"{path} is not registered in any {state.placement} clone",
                                       False),))
    out: list[Blocker] = []
    saves = rescue or rescue_work

    def add(code: str, detail: str, overridable: bool = True) -> None:
        out.append(Blocker(code, detail, overridable))
    if state.main_checkout:
        add("main-checkout", f"{path} is the main checkout of {state.repo}, not a linked worktree", False)
    if state.locked is not None:
        note = "" if state.locked == "locked" else f": {state.locked}"
        add("locked", f"{path} is locked by git{note}; run git worktree unlock first", False)
    if state.manifest_error:
        add("manifest-error", f"{path}: the [worktree] keep rules of {state.repo} are unknown, so nothing may be removed: "
            f"{state.manifest_error}. Fix .stile/manifest.toml on origin/main (or fetch it), then run "
            f"`stile manifest refresh {state.repo}`", False)
    if state.keep:
        add("keep", f"{path} is kept: {state.keep} (its build output is meant to stay); delete the marker or the "
            "machine.toml entry first to remove it", False)
    if state.holders:
        waited = f" (still there after {state.holders_waited_s:g} s)" if state.holders_waited_s else ""
        files = [h for h in state.holders if h.kind in ("exe", "map")]
        opened = [h for h in state.holders if h.kind == "fd"]
        if files:
            pids = ", ".join(h.pid for h in files[:5])
            add("busy", f"{path} is busy: process {pids} is running an executable or mapped file under it{waited}",
                False)
        elif opened:
            pids = ", ".join(h.pid for h in opened[:5])
            add("busy", f"{path} is busy: process {pids} has a file open under it{waited}", False)
        else:
            pids = ", ".join(h.pid for h in state.holders[:5])
            add("busy", f"{path} is busy: process {pids} has its cwd inside it{waited}", False)
    # A nested repo or submodule is never saved by --rescue and --force never deletes its work: these are not overridable.
    if state.submodules is None:
        add("unknown-submodules", f"{path}: could not list its submodules", False)
    else:
        for s in state.submodules:
            if s.dirty is None:
                add("unknown-submodules", f"submodule {s.path} of {path}: could not tell whether it is dirty", False)
            elif s.dirty:
                add("submodule-dirty", f"submodule {s.path} of {path} has {s.dirty} uncommitted change(s); --rescue does "
                    "not save a nested repo, so commit and push them", False)
            elif s.unpushed is None:
                add("unknown-submodules", f"submodule {s.path} of {path}: could not tell whether it has unpushed "
                    "commits", False)
            elif s.unpushed:
                add("submodule-unpushed", f"submodule {s.path} of {path} has {s.unpushed} unpushed commit(s) (on no "
                    "remote); push them" + (f"; {s.why}" if s.why else ""), False)
            elif s.stash is None:
                add("unknown-submodules",
                    f"submodule {s.path} of {path}: could not tell whether it has stashed changes", False)
            elif s.stash:
                add("submodule-stash", f"submodule {s.path} of {path} has {s.stash} stash entr"
                    f"{'y' if s.stash == 1 else 'ies'}; apply or drop it", False)
    if state.project_data is None:
        add("rescue-incomplete", f"{path}: a directory could not be read (or the survey ran out of time), so its project data cannot be listed; fix its "
            "permissions or move it out", False)
    else:
        held = [(f, n) for f, n in state.project_data if f not in delete_data]
        if held:
            shown = "; ".join(f"{rescue_files._show(f)} ({n / 1048576:.1f} MB)" if n >= 0 else rescue_files._show(f)
                              for f, n in held[:20]) + (f"; and {len(held) - 20} more" if len(held) > 20 else "")
            add("project-data", f"{path} holds {len(held)} project data file(s) that stile never removes, rescued or not: "
                f"{shown}. Move or back up the project first. To let one go, name it: --delete-data <path> (once per file); "
                "--force and --rescue do not override this", False)
    if state.unsaveable is None:
        add("rescue-incomplete", f"{path}: could not list the files that would be destroyed (git status or the ignored "
            "list failed), so it cannot be shown that a rescue holds them; fix the git error, or move the work out and "
            "delete the folder by hand; --force does not override this", False)
    elif state.unsaveable:
        add("rescue-incomplete", rescue_files.refusal_text(path, list(state.unsaveable)), False)
    kept = [h for h in state.rule_hits if h.rule == "keep"]
    if kept:
        shown = "; ".join(f"{rescue_files._show(h.path)} (keep = {h.pattern!r})" for h in kept[:5]) \
            + (f"; and {len(kept) - 5} more" if len(kept) > 5 else "")
        add("manifest-keep", f"{path} has {len(kept)} path(s) the repo's manifest says to keep ([worktree] keep): {shown}; "
            "move them out, or --rescue --force saves them first (--force alone never deletes them)", saves)
    if state.dirty is None:
        add("unknown-dirty", f"{path}: could not tell whether it is dirty; use --rescue --force to save what is there and "
            "remove it", saves)
    if state.hidden_changes:
        add("hidden-changes", f"{path} has {state.hidden_changes} tracked file(s) marked assume-unchanged or "
            "skip-worktree whose content differs from the index (git status does not show them); --rescue --force saves "
            "them first", saves)
    dirty = None if state.dirty is None else state.dirty - len(delete_data.intersection(state.untracked_data))
    if dirty:
        add("dirty", f"{path} has {dirty} uncommitted change(s); --rescue --force saves them first (--force alone "
            "never deletes them)", saves)
    if state.ignored_count is None:
        add("unknown-ignored", f"{path}: could not list its ignored files; use --rescue --force to save what is there and "
            "remove it", saves)
    elif n := state.ignored_count - len(named := delete_data.intersection(state.ignored_data)):
        listed = [x for x in state.ignored if x not in named][:5]  # `ignored` is cut short, so it may name none of them
        shown = ", ".join(rescue_files._show(x) for x in listed) + (f" and {n - len(listed)} more" if n > len(listed) else "")
        add("ignored-files", f"{path} has {n} ignored path(s) that are not build output"
            + (f" ({shown})" if listed else "") + "; "
            "git would delete them: move them out, or --rescue --force saves them first (--force alone never deletes them)",
            saves)
    for rel, kind in state.nested_repos:
        where = getattr(kind, "where", ("",))
        if kind == "unknown":
            add("nested-repo-unknown", f"nested git repo {rel} in {path}: could not tell its state", False)
        elif where != ("",):
            names = ", ".join(w or f"{rel} itself" for w in where)
            what = {"dirty": "uncommitted or untracked changes in", "stash": "a stash in",
                    "unpushed": "commits on no remote, held by", "ignored": "ignored files that are work in"}[kind]
            add("nested-repo-work", f"nested git repo {rel} in {path} has {what} {names}; --rescue does not save a nested "
                "repo and --force never deletes its work: save or delete what is there, or move the repo out", False)
        else:
            what = {"dirty": "uncommitted or untracked changes", "stash": "a stash",
                    "unpushed": f"commits on no remote (git -C {rel} fetch, or push them, may clear it)",
                    "ignored": "ignored files that are work"}[kind]
            add("nested-repo-work", f"nested git repo {rel} in {path} has {what}; --rescue does not save a nested repo "
                "and --force never deletes its work: commit and push it, or move it out", False)
    if state.worktree_refs is None:
        add("unknown-refs", f"{path}: could not read its per-worktree refs (bisect, worktree, rewritten; a reftable "
            "repo is not read, and a missing folder whose admin dir cannot be found is left alone: report it, do not prune)", False)
    elif state.worktree_refs and not rescue:
        names = ", ".join(r for r, _ in state.worktree_refs[:5])
        add("worktree-refs", f"{path} has per-worktree ref(s) ({names}) that go with it; use --rescue to keep them "
            f"under {RESCUE_PREFIX}<name>-refs/", False)
    if state.branch is None and state.detached_unique is None:
        add("unknown-detached", f"{path}: could not tell whether its detached HEAD holds commits that are on no "
            "branch", False)
    elif state.branch is None and state.detached_unique and not rescue:
        add("detached-unique", f"{path} is detached with {worktrees._n(state.detached_unique)} on no branch, tag or "
            "remote; removing it loses them; use --rescue to keep them under refs/stile/rescue/", False)
    if stale_unique(state) and not rescue:
        add("stale-unrescued", f"{path} is stale ({state.stale}) and its branch {state.branch} is not known to be in "
            f"the default branch ({state.merged}); removing it needs --rescue, which keeps its HEAD under {RESCUE_PREFIX}", False)
    if action == "remove-branch":
        out.extend(branch_blockers(state))
    blockers = tuple(b for b in out if not (b.overridable and (force or b.code in allow)))
    return Verdict(not blockers, blockers)


def stale_unique(state: WorktreeState) -> bool:
    """A stale worktree on a branch whose commits are not known to be in the default branch: unique work, so removal
    always saves its HEAD first. (A detached HEAD's commits are `detached-unique`, which already needs the rescue.)"""
    return bool(state.stale and state.branch and state.head and state.merged not in LANDED_MERGED)


def branch_blockers(state: WorktreeState) -> tuple[Blocker, ...]:
    """Why the worktree's branch must be kept even once the worktree is gone: it is the default branch, another
    worktree has it, or its commits are not known to be in the base. Needs a state surveyed with landing=True."""
    path, b = state.path, state.branch
    if b is None:
        return (Blocker("no-branch", f"{path} is detached; there is no branch to delete", False),)
    if b == state.default_branch:
        return (Blocker("default-branch", f"{b} is the default branch", False),)
    if state.branch_elsewhere:
        return (Blocker("branch-elsewhere", f"branch is checked out at {state.branch_elsewhere}", False),)
    base = state.landing_base or "its base"
    if state.landing is None:
        return (Blocker("unknown-landing", f"could not tell whether {b} is merged into {base}", False),)
    if state.landing in ("pushed-unmerged", "unpushed"):
        n = state.landing_unique
        where = "; it is on no remote" if state.landing == "unpushed" else ""
        return (Blocker("branch-unmerged", f"not fully merged into {base}: "
                        f"{worktrees._n(n) + ' not on ' + base if n is not None else 'commits not on ' + base}{where}",
                        False),)
    return ()


def _landing_note(state: WorktreeState) -> str | None:
    base = (state.landing_base or "main").removeprefix("refs/heads/")
    return {"squash-merged": f"content already in {base} (squash-merged)",
            "patch-merged": f"every commit already in {base} as an equivalent patch (rebased)",
            "pr-merged": "its pull request was merged"}.get(state.landing or "")


@dataclass(frozen=True, slots=True)
class Removed:
    path: str
    repo: str
    branch: str | None
    head: str | None
    rescued: str | None = None
    files_rescued: tuple[str, int] | None = None  # (ref, file count) of a rescue commit proved to hold every work file
    branch_unpushed: int | None = None  # commits on the surviving branch that no remote has
    branch_result: dict | None = None  # with delete_branch: branch_deleted/branch_note, or branch_kept/branch_reason

    def to_json(self) -> dict:
        out = {"removed": self.path, "branch": self.branch, "head": self.head}
        if self.files_rescued:
            out["files_rescued"] = {"ref": self.files_rescued[0], "count": self.files_rescued[1], "verified": True}
        if self.branch_result is not None:
            out.update(self.branch_result)
            return out
        if self.branch_unpushed:
            out["branch_unpushed"] = self.branch_unpushed
            out["branch_note"] = (f"branch {self.branch} kept: {worktrees._n(self.branch_unpushed)} "
                                  "not on any remote")
        if self.rescued:
            out["rescued"] = self.rescued
        return out


Fingerprint = dict[str, tuple]


def _fingerprint(path: str, skip: frozenset[str] = frozenset()) -> Fingerprint:
    """(size, mtime_ns, ctime_ns, inode, mode) of every file and symlink under `path`, except .git, package trees and the
    wholly ignored directories in `skip` (relative, "/" separated). Two equal fingerprints mean no file was added,
    removed or written in between. Tracked files in a build-named directory are walked."""
    out: Fingerprint = {}
    stack = [""]
    while stack:
        rel = stack.pop()
        try:
            entries = list(os.scandir(os.path.join(path, rel) if rel else path))
        except OSError:
            out[rel + "/?"] = ()
            continue
        for e in entries:
            r = f"{rel}/{e.name}" if rel else e.name
            if not rel and e.name == ".git":
                continue
            try:
                if e.is_dir(follow_symlinks=False) and not getattr(e, "is_junction", lambda: False)():
                    if e.name not in PACKAGE_TREES and r not in skip:
                        stack.append(r)
                    continue
                st = e.stat(follow_symlinks=False)
            except OSError:
                out[r] = ()
                continue
            out[r] = (st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino, st.st_mode)
    return out


def _show_names(names: list[str]) -> str:
    return ", ".join(rescue_files._show(x) for x in names[:5]) + (f" and {len(names) - 5} more" if len(names) > 5 else "")


def _delete_tree(path: str) -> None:
    def retry(fn, p_, exc):  # a read-only file or parent dir (Windows, git objects) must not stop the delete
        for q in (p_, os.path.dirname(p_)):
            try:
                os.chmod(q, 0o700)
            except OSError:
                pass
        if fn in (os.unlink, os.remove, os.rmdir):
            fn(p_)
        elif os.path.isdir(p_) and not os.path.islink(p_):  # 3.12+ also reports os.open, os.scandir, os.lstat
            shutil.rmtree(p_, onerror=lambda f, q, ei: (_ for _ in ()).throw(ei[1]))
        else:
            raise exc
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=retry)
    else:
        shutil.rmtree(path, onerror=lambda fn, p_, ei: retry(fn, p_, ei[1]))


def _rescue_ref(m: Machine, p: Placement, clone: str, state: WorktreeState, refs: bool = False) -> str:
    """refs/stile/rescue/<name>-<sha12> with the worktree's name made safe for a ref; the sha alone if even that fails."""
    sha = (state.head or "")[:12]
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", os.path.basename(state.path.rstrip("/\\")))
    name = re.sub(r"\.{2,}", ".", name).strip(".-")
    if name.endswith(".lock"):
        name = name[:-5].rstrip(".-")
    if refs:  # the base of the per-worktree refs' copies; "-refs" cannot clash with a "-<sha>" rescue ref
        sha = "refs"
    for ref in ((f"{RESCUE_PREFIX}{name}-{sha}",) if name else ()) + (f"{RESCUE_PREFIX}{sha}",):
        if _git(m, p, clone, "check-ref-format", ref) is not None:
            return ref
    raise Refused(f"{state.path}: could not make a rescue ref name for {sha}")


LOCK_REASON = "stile: removing this worktree"


def remove(m: Machine, p: Placement, path: str, *, force: bool = False, rescue: bool = False,
           proc_root: str | None = None, busy_wait_s: float = BUSY_WAIT_S, sleep=time.sleep,
           clock=time.monotonic, procs: _Procs | None = None, delete_branch: bool = False, base: str | None = None,
           deep: bool = False, allow: frozenset[str] = frozenset(), rescue_work: bool = False,
           delete_data: frozenset[str] = frozenset(), gh: dict | None = None) -> Removed:
    """Remove the worktree at `path` if its verdict allows (`allow`: blocker codes the caller accepts, see `verdict`).
    Facts are read again after any wait for holders; then the
    worktree is locked with git so nothing new can be added by git, and read once more (HEAD must be unchanged and
    the work still clean unless forced) before acting. A blocker raises RemovalRefused and nothing is touched.
    With delete_branch the worktree still goes on its own verdict, then the branch is deleted only if the
    "remove-branch" verdict's branch blockers are empty (landed in `base`, default the repo's default branch);
    otherwise it is kept and the reason reported."""
    if procs is None and p == "wsl":
        procs = ProcSnapshot(proc_root or "/proc")
    waited = 0.0
    if procs is not None:
        deadline = clock() + busy_wait_s
        held = procs.holders(path)
        while held and clock() < deadline:
            sleep(0.5)
            held = procs.holders(path)
        waited = busy_wait_s if held else 0.0
    kw = dict(landing=delete_branch, base=base, deep=deep, landed={}, rescue_check=True, gh=gh, tags={})  # one cache: gh is asked once (a caller's own `gh` seeds it)
    delete_data = frozenset(x.replace(os.sep, "/") for x in delete_data)
    vkw = dict(force=force, rescue=rescue, allow=allow, rescue_work=rescue_work, delete_data=delete_data)
    state = survey(m, p, path, work=not force, procs=procs, holders_waited_s=waited, **kw)
    v = verdict(state, **vkw)
    if not v.may_remove:
        raise RemovalRefused(v)
    clone = m.repo(state.repo).clone(m, p)
    try:
        gitx.run_git(m, p, clone, "worktree", "lock", "--reason", LOCK_REASON, path)
    except GitError as e:
        raise Refused(f"{path}: could not lock it for removal (is it already locked?): {e}") from e
    rescued = None
    files_rescued = None
    saved_commit, saved_files = None, []
    locked = True
    moved: str | None = None
    deleting = False
    rec: removal_log.Record | None = None
    nbytes: int | None = None
    old_term = None
    if hasattr(signal, "SIGTERM") and threading.current_thread() is threading.main_thread():
        def _term(signum, frame):
            raise KeyboardInterrupt(f"signal {signum}")
        old_term = signal.signal(signal.SIGTERM, _term)

    def put_back() -> None:
        """Undo the rename when the removal stopped before any deletion; the lock stays if that cannot be done."""
        nonlocal moved
        if moved is not None and not deleting:
            os.rename(moved, path)
            moved = None
    try:
        admin = _admin_dir(path, clone, _common_dir(m, p, clone))
        rules = build_rules(m, state.repo)
        builds = _build_dirs(m, p, path, rules) if os.path.isdir(path) else {}
        skip = frozenset(builds or ())  # build directories are not walked; they are looked at again after the rename
        before = _fingerprint(path, skip) if os.path.isdir(path) else {}  # under the lock, before the re-survey
        if unreadable := sorted(k[:-2] for k in before if k.endswith("/?")):
            # a directory that cannot be listed cannot be shown to hold nothing of value, nor be deleted cleanly
            shown = ", ".join(rescue_files._show(x) for x in unreadable[:5])
            raise RemovalRefused(Verdict(False, (Blocker("rescue-incomplete", f"{path} holds a directory that cannot be "
                f"read ({shown}), so its contents cannot be saved or checked; fix its permissions or move it out; "
                "--force does not override this", False),)))
        again = survey(m, p, path, work=not force, procs=procs, holders_waited_s=waited, **kw)
        if again.locked == LOCK_REASON:
            again = replace(again, locked=None)  # our own lock
        v = verdict(again, **vkw)
        if not v.may_remove:
            raise RemovalRefused(v)
        if again.head != state.head:
            raise Refused(f"{path}: its HEAD moved from {(state.head or '')[:12]} to {(again.head or '')[:12]} while "
                          "it was being checked; nothing was removed")
        if os.path.isdir(path) and admin is None:
            raise Refused(f"{path}: could not find its git admin dir; nothing was removed")
        if rescue and again.branch is None and again.detached_unique:
            rescued = _rescue_ref(m, p, clone, again)
            gitx.run_git(m, p, clone, "update-ref", rescued, again.head)
        if rescue and (stale_unique(state) or stale_unique(again)):  # reading the state can refresh the index and reset the idle clock: either survey counts
            rescued = _rescue_ref(m, p, clone, again)
            gitx.run_git(m, p, clone, "update-ref", rescued, again.head)
        if rescue and again.worktree_refs:
            base_ref = _rescue_ref(m, p, clone, again, refs=True)
            for name, sha in again.worktree_refs:
                if not sha and (got := _git(m, p, path, "rev-parse", "--verify", name)) is not None:
                    sha = got.out.strip()
                if not sha:
                    raise Refused(f"{path}: could not read the per-worktree ref {name}; nothing was removed")
                # The sha is in the name and the write is create-only, so a later rescue of a worktree with the same name
                # can never replace what an earlier one saved.
                copy = f"{base_ref}/{sha[:12]}/{name.removeprefix('refs/')}"
                r = gitx.run_git(m, p, clone, "update-ref", copy, sha, "", check=False)
                if r.code != 0 and (_git(m, p, clone, "rev-parse", "--verify", "--quiet", copy) or r).out.strip() != sha:
                    raise Refused(f"{path}: could not save {name} at {copy}; nothing was removed")
            rescued = rescued or base_ref
        if (rescue or rescue_work) and os.path.isdir(path):
            got = _ignored(m, p, path, build_rules(m, again.repo), path_rules(m, again.repo, p)[:2])
            found = rescue_files.files_at_risk(m, p, path, None if got is None else got[0])
            if found is None:
                raise Refused(f"{path}: could not list the files to rescue; nothing was removed")
            files, _embedded, bad, _hidden = found
            files = rescue_files.savable(path, files)
            twins = _NugetTwins(path)
            cleaned = untracked_rules(m, p, path, again.repo, rules[1])
            if cleaned is None:
                raise Refused(f"{path}: could not apply the manifest's [worktree] rules to its untracked files; nothing was removed")
            files = [f for f in files if f not in cleaned[0] and not _data_here(
                twins, os.path.join(path, f), f.rsplit("/", 1)[-1], rules[1], _in_build_path(f, rules[0]))]  # project data is never stored
            if bad:
                raise Refused(rescue_files.refusal_text(path, bad) + "; nothing was removed")
            if files or rescue_files.index_differs(m, p, path, again.head):
                ref_base = _rescue_ref(m, p, clone, again)
                ref_, count_, saved_commit = rescue_files.save(m, p, path, again.head, files, ref_base)
                files_rescued = (ref_, count_)
                saved_files = files
                rescued = rescued or ref_
        rec = removal_log.Record(p, "worktree", dict(
            path=path, repo=again.repo, branch=again.branch, head=again.head, verdict=v.to_json(), rescue=rescued,
            files_rescued=None if files_rescued is None else {"ref": files_rescued[0], "count": files_rescued[1]},
            flags=dict(force=force, rescue=rescue, rescue_work=rescue_work, delete_branch=delete_branch, deep=deep,
                       base=base, allow=sorted(allow), delete_data=sorted(delete_data)))).begin()
        if os.path.isdir(path):
            # Move the tree aside (one atomic rename: after it no write can reach it by its old path), then check
            # that nothing changed since `before`, and only then delete it. A change is moved back and refused.
            moved = f"{path.rstrip('/' + os.sep)}.stile-removing-{os.getpid()}"
            try:
                os.rename(path, moved)
            except OSError as e:
                moved = None
                raise Refused(f"{path}: could not move it aside to remove it (is something holding it open?): {e}"
                              + (f"; the commits were saved first at {rescued}" if rescued else "")) from e
            if _fingerprint(moved, skip) != before:
                put_back()
                raise Refused(f"{path}: it changed after it was checked (an edit or new file landed while it was "
                              "being removed); nothing was removed")
            saved = set(saved_files) | delete_data
            twins = _NugetTwins(moved)
            for rel, big in (builds or {}).items():
                if big is not None and (late := [x for x in _secrets_in(os.path.join(moved, rel), rel, rules[1], big, twins=twins)
                                               if x not in saved]):
                    put_back()
                    raise Refused(f"{path}: {_show_names(late)} appeared in a build directory after it was checked; "
                                  "nothing was removed")
            if saved_commit:  # the last look before the delete: every byte is still what the rescue commit holds
                try:
                    rescue_files.verify(m, p, moved, saved_commit, saved_files, repo=clone)
                except Refused:
                    put_back()
                    raise
            nbytes = removal_log.tree_bytes(moved)  # a scan an interrupt may stop: the tree is still whole and put back
            deleting = True
            _delete_tree(moved)
            moved = None
        if admin is not None:
            _delete_tree(admin)  # its lock file goes with it
            locked = False
        else:
            gitx.run_git(m, p, clone, "worktree", "unlock", path)
            locked = False
            gitx.run_git(m, p, clone, "worktree", "remove", "--force", path)
    except GitError as e:
        try:
            put_back()
        except OSError:
            locked = False  # could not move it back: leave the lock on and say where it is
        if locked:
            _unlock(m, p, clone, path)
        if rescued:
            raise Refused(f"{e}; the commits were saved first at {rescued}") from e
        raise
    except OSError as e:
        try:
            put_back()
        except OSError:
            pass
        if moved is not None:
            raise Refused(f"{path}: removal stopped part way: {e}; what is left of the files is at {moved}"
                          + (f"; the commits were saved first at {rescued}" if rescued else "")) from e
        if locked:
            _unlock(m, p, clone, path)
        raise Refused(f"{path}: removal failed: {e}" + (f"; the commits were saved first at {rescued}"
                                                       if rescued else "")) from e
    except BaseException:
        try:
            put_back()
        except OSError:
            locked = False  # could not move it back: keep the lock so git does not prune the registration
        if locked and moved is None:
            _unlock(m, p, clone, path)
        raise
    finally:
        if old_term is not None:
            signal.signal(signal.SIGTERM, old_term)
        if rec is not None:
            err = sys.exc_info()[1]
            if err is None:
                rec.finish("removed", bytes_freed=nbytes)
            else:
                rec.finish("failed" if deleting else "not-removed", error=str(err)[:500], bytes_freed=None)
    if delete_branch:
        return Removed(path, state.repo, state.branch, state.head, rescued, files_rescued,
                       branch_result=_delete_branch(m, p, clone, again))
    unpushed = None
    if state.branch:
        unpushed = _count(_git(m, p, clone, "rev-list", "--count", f"refs/heads/{state.branch}", "--not", "--remotes"))
    return Removed(path, state.repo, state.branch, state.head, rescued, files_rescued, unpushed or None)


def _delete_branch(m: Machine, p: Placement, clone: str, state: WorktreeState) -> dict:
    """Delete the branch if the remove-branch verdict allows (judged on `state`, read before the worktree went); else
    keep it and say why. The tip must still be the commit that was judged; git branch -D is safe only because of that."""
    blockers = branch_blockers(state)
    if blockers:
        return {"branch_kept": state.branch, "branch_reason": blockers[0].detail} if state.branch else \
            {"branch_kept": None, "branch_reason": "detached worktree; there is no branch"}
    tip = _git(m, p, clone, "rev-parse", "--verify", "--quiet", f"refs/heads/{state.branch}")
    if tip is None:
        return {"branch_kept": state.branch, "branch_reason": "the branch no longer exists"}
    if tip.out.strip() != state.head:
        return {"branch_kept": state.branch, "branch_reason": "the branch moved after it was checked"}
    rec = removal_log.Record(p, "branch", dict(path=state.path, repo=state.repo, branch=state.branch, head=state.head,
                                               flags=dict(delete_branch=True))).begin()
    try:
        r = gitx.run_git(m, p, clone, "branch", "-D", state.branch, check=False)
    except BaseException as e:
        rec.finish("failed", error=str(e)[:500])
        raise
    if r.code != 0:
        rec.finish("not-removed", error=(r.err or r.out).strip()[:500])
        return {"branch_kept": state.branch, "branch_reason": f"git branch -D refused: {(r.err or r.out).strip()}"}
    rec.finish("removed")
    out = {"branch_deleted": state.branch}
    if note := _landing_note(state):
        out["branch_note"] = note
    return out


def _unlock(m: Machine, p: Placement, clone: str, path: str) -> None:
    try:
        gitx.run_git(m, p, clone, "worktree", "unlock", path, check=False)
    except GitError:
        pass
