"""What state a worktree is in, and may it be deleted (epic: one module decides).

`survey` gathers facts (nothing is decided there); `verdict` turns facts into blockers; `remove` surveys again right
before acting and raises RemovalRefused when the verdict says no. A fact that could not be learned is None and fails
closed: it blocks removal (overridable with force when only the safety of the work is unknown, never otherwise).
"""
from __future__ import annotations

import os
import re
import subprocess
import time
from dataclasses import asdict, dataclass, replace
from typing import Protocol

from . import gitx, placement, worktrees
from .errors import GitError, Refused
from .machine import Machine, Placement

_GIT_TIMEOUT_S = 60
BUSY_WAIT_S = worktrees.BUSY_WAIT_S

KEEP_ROOT_FILE = ".herdr-keep-build"  # same markers herdr's buildout.py defines; stile cannot import herdr
KEEP_FILE = ".keep"
BUILD_NAMES = {"bin", "obj", "Obj", "Bin", "Bld", "Output", "packages", "artifacts", "TestResults", "target",
               "node_modules", ".venv", ".tmp", "dist", "build", "__pycache__", ".pytest_cache", ".mypy_cache"}
RESCUE_PREFIX = "refs/stile/rescue/"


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
    kind: str  # "cwd" | "exe" | "map"


class ProcSnapshot:
    """A point-in-time view of /proc (or a fake dir in tests): which processes hold a path. Each `holders` call reads
    the directory afresh, so a snapshot is as old as its last call; callers that wait take a new one each poll."""

    def __init__(self, root: str = "/proc"):
        self.root = root

    def holders(self, path: str) -> tuple[Holder, ...]:
        base = worktrees._norm(path).rstrip(os.sep) + os.sep
        found: list[Holder] = []
        try:
            entries = os.listdir(self.root)
        except OSError:
            return ()

        def under(p: str) -> bool:
            return worktrees._norm(p.removesuffix(" (deleted)")).startswith(base)
        for pid in entries:
            if not pid.isdigit() or int(pid) == os.getpid():
                continue
            d = os.path.join(self.root, pid)
            try:  # exe, then maps: unreadable ones (other users', non-dumpable) are skipped, as in herdr's procs.py
                if under(os.readlink(os.path.join(d, "exe"))):
                    found.append(Holder(pid, "exe"))
                    continue
            except OSError:
                pass
            try:
                with open(os.path.join(d, "maps"), errors="replace") as f:
                    if any(len(parts) == 6 and parts[5].startswith("/") and under(parts[5])
                           for parts in (line.rstrip("\n").split(None, 5) for line in f)):
                        found.append(Holder(pid, "map"))
                        continue
            except OSError:
                pass
            try:
                cwd = os.readlink(os.path.join(d, "cwd")).removeprefix("\\\\?\\")
            except OSError:
                continue
            if (worktrees._norm(cwd).rstrip(os.sep) + os.sep).startswith(base):
                found.append(Holder(pid, "cwd"))
        return tuple(found)


class _Procs(Protocol):
    def holders(self, path: str) -> tuple[Holder, ...]: ...


@dataclass(frozen=True, slots=True)
class SubmoduleFact:
    path: str  # relative to the worktree
    dirty: int | None  # uncommitted changes; None = could not tell
    unpushed: int | None  # commits on a branch or HEAD that no remote has; None = could not tell
    stash: int | None  # stash entries; None = could not tell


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

    def to_json(self) -> dict:
        d = asdict(self)
        d["holders"] = [asdict(h) for h in self.holders]
        return d


def _keep_marker(path: str, depth: int = 6) -> str | None:
    """Why `path` must not be removed whole: .herdr-keep-build at its root, or .keep in a build dir under it."""
    if os.path.lexists(os.path.join(path, KEEP_ROOT_FILE)):
        return f"a {KEEP_ROOT_FILE} marker at its root"

    def walk(d: str, level: int) -> str | None:
        try:
            entries = list(os.scandir(d))
        except OSError:
            return None
        for e in entries:
            if e.name == ".git" or not e.is_dir(follow_symlinks=False):
                continue
            if e.name in BUILD_NAMES and os.path.lexists(os.path.join(e.path, KEEP_FILE)):
                return e.path
            if level < depth and (hit := walk(e.path, level + 1)):
                return hit
        return None
    hit = walk(path, 1)
    return f"a {KEEP_FILE} marker in its build dir {hit}" if hit else None


def _git(m: Machine, p: Placement, cwd: str, *args: str):
    """A git result, or None when git could not run or timed out."""
    try:
        r = gitx.run_git(m, p, cwd, *args, timeout_s=_GIT_TIMEOUT_S, check=False)
    except (GitError, subprocess.TimeoutExpired):
        return None
    return None if r.timed_out or r.code != 0 else r


def _count(r) -> int | None:
    return int(r.out.strip()) if r is not None and r.out.strip().isdigit() else None


def _submodules(m: Machine, p: Placement, path: str) -> tuple[SubmoduleFact, ...] | None:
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
        facts.append(SubmoduleFact(
            fields[1], worktrees._count_dirty(m, p, sub),
            _count(_git(m, p, sub, "rev-list", "--count", "HEAD", "--branches", "--not", "--remotes")),
            None if stash is None else len([x for x in stash.out.splitlines() if x.strip()])))
    return tuple(facts)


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


def survey(m: Machine, p: Placement, path: str, *, work: bool = True, procs: _Procs | None = None,
           holders_waited_s: float = 0.0) -> WorktreeState:
    """Gather the facts about the worktree at `path`. With work=False the dirty and submodule facts are left unknown
    (callers that will force the removal skip those slow reads); a verdict without force then blocks on them."""
    if not placement.own_fs(path, p):
        return WorktreeState(path, p, own_placement=False)
    found = None
    listed = True
    for f in m.repos:
        if p not in f.placements or not os.path.isdir(f.clone(m, p)):
            continue
        try:
            regs = worktrees.registrations(m, p, f)
        except GitError:
            listed = False
            continue
        for i, r in enumerate(regs):
            if worktrees._norm(r.path) == worktrees._norm(path):
                found = (f, r, i == 0)
    if found is None:
        return WorktreeState(path, p, registered=False if listed else None)
    f, row, is_main = found
    exists = os.path.isdir(path)
    detached = None
    if row.branch is None:
        if row.head:
            n = _count(_git(m, p, f.clone(m, p), "rev-list", "--count", row.head, "--not", "--branches", "--tags",
                            "--remotes", "--glob=refs/stile/*"))
            detached = n
        else:
            detached = None
    else:
        detached = 0
    dirty = subs = None
    if work and exists:
        subs = _submodules(m, p, path)
        dirty = worktrees._count_dirty(m, p, path)
    elif not exists:
        dirty, subs = 0, ()
    return WorktreeState(
        path, p, True, True, f.name, row.branch, row.head, is_main, exists, row.locked, dirty, subs,
        procs.holders(path) if procs is not None else (), holders_waited_s,
        _keep_marker(path) if exists else None, _last_activity(path) if exists else None, detached)


def verdict(state: WorktreeState, action: str = "remove", *, force: bool = False, rescue: bool = False) -> Verdict:
    """May the worktree go? Every blocker that applies is listed, in the order the old remover checked them."""
    if action != "remove":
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

    def add(code: str, detail: str, overridable: bool = True) -> None:
        out.append(Blocker(code, detail, overridable))
    if state.main_checkout:
        add("main-checkout", f"{path} is the main checkout of {state.repo}, not a linked worktree", False)
    if state.locked is not None:
        note = "" if state.locked == "locked" else f": {state.locked}"
        add("locked", f"{path} is locked by git{note}; run git worktree unlock first", False)
    if state.keep:
        add("keep", f"{path} has {state.keep} (its build output is meant to stay); delete the marker first to remove it",
            False)
    if state.holders:
        waited = f" (still there after {state.holders_waited_s:g} s)" if state.holders_waited_s else ""
        files = [h for h in state.holders if h.kind in ("exe", "map")]
        if files:
            pids = ", ".join(h.pid for h in files[:5])
            add("busy", f"{path} is busy: process {pids} is running an executable or mapped file under it{waited}",
                False)
        else:
            pids = ", ".join(h.pid for h in state.holders[:5])
            add("busy", f"{path} is busy: process {pids} has its cwd inside it{waited}", False)
    if state.submodules is None:
        add("unknown-submodules", f"{path}: could not list its submodules; use --force to remove it anyway")
    else:
        for s in state.submodules:
            if s.dirty is None:
                add("unknown-submodules",
                    f"submodule {s.path} of {path}: could not tell whether it is dirty; use --force to remove it anyway")
            elif s.dirty:
                add("submodule-dirty",
                    f"submodule {s.path} of {path} has {s.dirty} uncommitted change(s); use --force to remove it anyway")
            elif s.unpushed is None:
                add("unknown-submodules", f"submodule {s.path} of {path}: could not tell whether it has unpushed "
                    "commits; use --force to remove it anyway")
            elif s.unpushed:
                add("submodule-unpushed", f"submodule {s.path} of {path} has {s.unpushed} unpushed commit(s) (on no "
                    "remote); push them or use --force to remove it anyway")
            elif s.stash is None:
                add("unknown-submodules",
                    f"submodule {s.path} of {path}: could not tell whether it has stashed changes; use --force to "
                    "remove it anyway")
            elif s.stash:
                add("submodule-stash", f"submodule {s.path} of {path} has {s.stash} stash entr"
                    f"{'y' if s.stash == 1 else 'ies'}; apply or drop it, or use --force to remove it anyway")
    if state.dirty is None:
        add("unknown-dirty", f"{path}: could not tell whether it is dirty; use --force to remove it anyway")
    elif state.dirty:
        add("dirty", f"{path} has {state.dirty} uncommitted change(s); use --force to remove it anyway")
    if state.branch is None and state.detached_unique is None:
        add("unknown-detached", f"{path}: could not tell whether its detached HEAD holds commits that are on no "
            "branch", False)
    elif state.branch is None and state.detached_unique and not rescue:
        add("detached-unique", f"{path} is detached with {worktrees._n(state.detached_unique)} on no branch, tag or "
            "remote; removing it loses them; use --rescue to keep them under refs/stile/rescue/", False)
    blockers = tuple(b for b in out if not (force and b.overridable))
    return Verdict(not blockers, blockers)


@dataclass(frozen=True, slots=True)
class Removed:
    path: str
    repo: str
    branch: str | None
    head: str | None
    rescued: str | None = None
    branch_unpushed: int | None = None  # commits on the surviving branch that no remote has

    def to_json(self) -> dict:
        out = {"removed": self.path, "branch": self.branch, "head": self.head}
        if self.branch_unpushed:
            out["branch_unpushed"] = self.branch_unpushed
            out["branch_note"] = (f"branch {self.branch} kept: {worktrees._n(self.branch_unpushed)} "
                                  "not on any remote")
        if self.rescued:
            out["rescued"] = self.rescued
        return out


def _rescue_ref(m: Machine, p: Placement, clone: str, state: WorktreeState) -> str:
    """refs/stile/rescue/<name>-<sha12> with the worktree's name made safe for a ref; the sha alone if even that fails."""
    sha = (state.head or "")[:12]
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", os.path.basename(state.path.rstrip("/\\")))
    name = re.sub(r"\.{2,}", ".", name).strip(".-")
    if name.endswith(".lock"):
        name = name[:-5].rstrip(".-")
    for ref in ((f"{RESCUE_PREFIX}{name}-{sha}",) if name else ()) + (f"{RESCUE_PREFIX}{sha}",):
        if _git(m, p, clone, "check-ref-format", ref) is not None:
            return ref
    raise Refused(f"{state.path}: could not make a rescue ref name for {sha}")


LOCK_REASON = "stile: removing this worktree"


def remove(m: Machine, p: Placement, path: str, *, force: bool = False, rescue: bool = False,
           proc_root: str | None = None, busy_wait_s: float = BUSY_WAIT_S, sleep=time.sleep,
           clock=time.monotonic, procs: _Procs | None = None) -> Removed:
    """Remove the worktree at `path` if its verdict allows. Facts are read again after any wait for holders; then the
    worktree is locked with git so nothing new can be added by git, and read once more (HEAD must be unchanged and
    the work still clean unless forced) before acting. A blocker raises RemovalRefused and nothing is touched."""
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
    state = survey(m, p, path, work=not force, procs=procs, holders_waited_s=waited)
    v = verdict(state, force=force, rescue=rescue)
    if not v.may_remove:
        raise RemovalRefused(v)
    clone = m.repo(state.repo).clone(m, p)
    try:
        gitx.run_git(m, p, clone, "worktree", "lock", "--reason", LOCK_REASON, path)
    except GitError as e:
        raise Refused(f"{path}: could not lock it for removal (is it already locked?): {e}") from e
    rescued = None
    locked = True
    try:
        again = survey(m, p, path, work=not force, procs=procs, holders_waited_s=waited)
        if again.locked == LOCK_REASON:
            again = replace(again, locked=None)  # our own lock
        v = verdict(again, force=force, rescue=rescue)
        if not v.may_remove:
            raise RemovalRefused(v)
        if again.head != state.head:
            raise Refused(f"{path}: its HEAD moved from {(state.head or '')[:12]} to {(again.head or '')[:12]} while "
                          "it was being checked; nothing was removed")
        if rescue and again.branch is None and again.detached_unique:
            rescued = _rescue_ref(m, p, clone, again)
            gitx.run_git(m, p, clone, "update-ref", rescued, again.head)
        # The lock has done its job; unlock so git's own clean check is the last guard when the caller did not force
        # (git refuses a worktree holding submodules without one --force; the checks above proved them clean).
        gitx.run_git(m, p, clone, "worktree", "unlock", path)
        locked = False
        gitx.run_git(m, p, clone, "worktree", "remove", *(("--force",) if force or again.submodules else ()), path)
    except GitError as e:
        if locked:
            _unlock(m, p, clone, path)
        if rescued:
            raise Refused(f"{e}; the commits were saved first at {rescued}") from e
        if not force:
            raise Refused(f"{path}: git refused to remove it, so it changed after it was checked "
                          f"(uncommitted or untracked work?): {e}") from e
        raise
    except BaseException:
        if locked:
            _unlock(m, p, clone, path)
        raise
    unpushed = None
    if state.branch:
        unpushed = _count(_git(m, p, clone, "rev-list", "--count", f"refs/heads/{state.branch}", "--not", "--remotes"))
    return Removed(path, state.repo, state.branch, state.head, rescued, unpushed or None)


def _unlock(m: Machine, p: Placement, clone: str, path: str) -> None:
    try:
        gitx.run_git(m, p, clone, "worktree", "unlock", path, check=False)
    except GitError:
        pass
