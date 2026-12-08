"""stile worktree adopt: classify a registration and move it into this placement's clone (spec 4.10.3, 4.10.4, 4.4.8).

Every step is journalled before and after to <state>/adopt/<repo>.jsonl, and everything replaced is backed up first
under S/.git/stile-adopted/<id>-<ts>/. S (the source clone) is not changed before A8, and A8 runs only after a verify
that the worktree's HEAD, branch, index, status and cached diff are unchanged. Every git call is the real git.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, fields, replace
from enum import StrEnum
from typing import Literal

from . import cli, gitx, placement, spawn, worktrees
from .errors import Refused, StileError, Usage
from .machine import Machine, Placement, RepoFacts

AdoptKind = Literal["wsl-from-windows", "wsl-from-wsl-clone", "windows-repair", "orphan"]
Kind = AdoptKind | Literal["keep", "missing", "duplicate"]
WSL_KINDS = ("wsl-from-windows", "wsl-from-wsl-clone")
SIDE_LOCKS = ("windows", "wsl", "")
BUSY_RETRY_S = 60
BRANCH_MOVED = "branch moved in Windows clone; left as is"
_NO_LOCKS = {"GIT_OPTIONAL_LOCKS": "0"}
_PIPE_TIMEOUT_S = 3600
_HEX = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_ZERO = re.compile(r"^0+$")
_DRIVE = re.compile(r"^([A-Za-z]):[\\/]")
_DRIVE_FWD = re.compile(r"^[A-Za-z]:/")
_MNT = re.compile(r"^/mnt/([A-Za-z])(?=/|$)")
_UNC = re.compile(r"^[\\/]{2}wsl(?:\.localhost|\$)[\\/][^\\/]+(?P<rest>[\\/].*)?$", re.IGNORECASE)
# Files in A naming other commits than HEAD; their ids must reach T (A2). The autostash ones hold uncommitted work.
_EXTRA_HEADS = ("ORIG_HEAD", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "MERGE_AUTOSTASH",
                "rebase-merge/orig-head", "rebase-merge/onto", "rebase-merge/autostash",
                "rebase-apply/orig-head", "rebase-apply/onto", "rebase-apply/autostash")


class AdoptStep(StrEnum):
    CHECK = "CHECK"
    OBJECTS = "OBJECTS"
    BRANCH = "BRANCH"
    ADMIN = "ADMIN"
    GITFILE = "GITFILE"
    REPAIR = "REPAIR"
    VERIFY = "VERIFY"
    RETIRE = "RETIRE"
    DONE = "DONE"


_ORDER = list(AdoptStep)


@dataclass(frozen=True, slots=True)
class Snapshot:
    head: str
    branch: str | None
    status_v2: str
    cached_stat: str
    index_sha256: str
    submodules: str | None = None  # `git submodule status`, when the worktree has a .gitmodules


@dataclass(frozen=True, slots=True)
class AdoptPlan:
    worktree: str
    repo: str
    kind: AdoptKind
    source_clone: str
    source_admin: str
    target_clone: str
    admin_id: str            # id' in T (spec 4.10.4 A0); the source id is basename(source_admin)
    snapshot: Snapshot | None
    branch: str | None
    keep_lock: str | None
    skip: str | None         # skip reason, or None to proceed


@dataclass(frozen=True, slots=True)
class AdoptRecord:
    """One journal line. The first six fields are the spec's; the rest carry what rollback and resume need."""
    worktree: str
    repo: str
    step: AdoptStep
    at: float
    backup: str
    error: str | None
    phase: str = "end"       # begin | end | branch-created | failed | rolled_back | skipped
    kind: str | None = None
    source_clone: str | None = None
    source_admin: str | None = None
    target_clone: str | None = None
    admin_id: str | None = None
    branch: str | None = None
    s: str | None = None
    head: str | None = None
    created_branch: bool = False
    copied_config: bool = False
    index_sha256: str | None = None  # A's index at A1: what T's copy must still be for rollback to be safe
    head_file: str | None = None     # A/HEAD's text at A1
    old_gitfile: str | None = None   # P/.git's text before A5 (or before windows-repair and orphan)
    old_gitdir: str | None = None    # the admin gitdir's text before windows-repair
    old_exclude: str | None = None   # unused since fix round 2 (S's excludes no longer touch T's info/exclude)

    def to_json(self) -> dict:
        return {**asdict(self), "step": str(self.step)}


class _Busy(Exception):
    pass


class _BusyUnknown(Exception):
    """The Windows process query could not run: neither busy nor idle is known."""


class _Abort(Exception):
    """A changed after VERIFY: stop before A8 and roll back."""


WINDOWS_BUSY_UNKNOWN = "windows-busy-unknown"
POWERSHELL = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
# Keys that change what status or checkout sees; T's copy of each worktree gets S's effective values (fix round 1).
PARITY_KEYS = ("core.filemode", "core.symlinks", "core.ignorecase", "core.autocrlf", "core.eol", "core.safecrlf")


def _after_step(step: AdoptStep, rec: AdoptRecord | None = None) -> None:
    """Test seam: runs after each step's closing journal line."""


def _before_retire(rec: AdoptRecord | None = None) -> None:
    """Test seam: runs just before A8's last check of A and its rename."""


# ---- spellings ----

def to_view(path: str, view: Placement, distro: str | None = None) -> str | None:
    """An absolute path, as either placement spells it, in `view`'s spelling; None when `view` cannot name it."""
    if view == "wsl":
        d = _DRIVE.match(path)
        if d:
            return f"/mnt/{d.group(1).lower()}/" + path[3:].replace("\\", "/")
        u = _UNC.match(path)
        if u:
            return (u.group("rest") or "/").replace("\\", "/")
        return path if path.startswith("/") else None
    mnt = _MNT.match(path)
    if mnt:
        return f"{mnt.group(1).upper()}:\\" + path[mnt.end():].lstrip("/").replace("/", "\\")
    if _DRIVE.match(path) or _UNC.match(path):
        return path
    if path.startswith("/"):
        return rf"\\wsl.localhost\{distro}" + path.replace("/", "\\") if distro else None
    return None


def spell(path: str, as_p: Placement) -> str | None:
    """How placement `as_p` writes an absolute path: the text the /home, /mnt and D:/ tests of 4.10.3 look at.
    The same as to_view here; tests make them differ, since their files live at temp paths."""
    return to_view(path, as_p)


def _is_abs(pointer: str) -> bool:
    return pointer.startswith(("/", "\\")) or bool(_DRIVE.match(pointer))


def _local(pointer: str, base: str, view: Placement, distro: str | None = None) -> str | None:
    """A pointer git wrote (in either spelling, or relative to `base`) as a path this view can open."""
    if _is_abs(pointer):
        v = to_view(pointer, view, distro)
        return os.path.normpath(v) if v else None
    return os.path.normpath(os.path.join(base, pointer))


def _same(a: str, b: str) -> bool:
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def _fwd(path: str) -> str:
    return path.replace("\\", "/") if os.sep == "\\" else path


def _read(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8", errors="replace", newline="") as f:
            return f.read()
    except OSError:
        return None


def _read_bytes(path: str) -> bytes | None:
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return None


def _gitfile_target(text: str | None) -> str | None:
    if text is None or not text.startswith("gitdir:"):
        return None
    return text[len("gitdir:"):].strip() or None


def _lock_text(raw: str | None) -> str | None:
    return None if raw is None else raw.rstrip("\r\n")


def _distro(m: Machine) -> str | None:
    wsl = m.placements.get("wsl")
    return wsl.distro if wsl else None


# ---- classification (spec 4.10.3) ----

def keep_lock(admin: str) -> str | None:
    """The lock text to carry to the new admin directory: an owner's note. Side locks (windows, wsl, empty) drop."""
    raw = _read(os.path.join(admin, "locked"))
    text = _lock_text(raw)
    return raw if text is not None and text not in SIDE_LOCKS else None


def _pointer_owner(g: str, admin: str) -> Placement | None:
    """Rows 4 and 5: the owner from how the back-pointer is spelled (relative: resolved from each view)."""
    if g.startswith("/") or _UNC.match(g):
        return "wsl"                                    # row 4
    if _DRIVE.match(g):
        return "windows"                                # row 5
    local = os.path.normpath(os.path.join(admin, g))
    spelled = spell(local, "wsl")
    if spelled and spelled.startswith(("/home/", "/mnt/")):
        return "wsl"
    spelled = spell(local, "windows")
    if spelled and _DRIVE.match(spelled):
        return "windows"
    return None


def _keep_key(path: str) -> str:
    """One spelling for a keep-list match: forward slashes, /mnt/<x> as x:, the drive letter lower case."""
    t = path.replace("\\", "/").rstrip("/")
    mnt = _MNT.match(t)
    if mnt:
        t = f"{mnt.group(1)}:" + t[mnt.end():]
    if _DRIVE.match(t + "/"):
        t = t[0].lower() + t[1:]
    return t


def _kept(g: str, admin: str, keep: tuple[str, ...] | list[str]) -> bool:
    """machine.toml adopt_keep: the folder `gitdir` names, in either placement's spelling, is on the list."""
    if not keep:
        return False
    if _is_abs(g):
        folders = {_keep_key(os.path.dirname(g.replace("\\", "/")))}
    else:
        local = os.path.dirname(os.path.normpath(os.path.join(admin, g)))
        folders = {_keep_key(x) for x in (spell(local, "wsl"), spell(local, "windows")) if x}
    return any(_keep_key(k) in folders for k in keep)


def _probe(path: str, stat: Callable = os.stat) -> Literal["exists", "absent", "unknown"]:
    """Only a FileNotFoundError under a parent that answers is a definite absence; any other error is unknown."""
    try:
        stat(path)
        return "exists"
    except FileNotFoundError:
        try:
            stat(os.path.dirname(os.path.dirname(path)))  # P's parent: P/.git is missing when P is
        except OSError:
            return "unknown"
        return "absent"
    except OSError:
        return "unknown"


def classify(source_clone: str, admin_id: str, *, view: Placement, exists: Callable[[str], bool] | None = None,
             read: Callable[[str], str | None] = _read, distro: str | None = None,
             stat: Callable = os.stat, keep: tuple[str, ...] | list[str] = ()) -> tuple[Kind, Placement | None]:
    """Classify S/.git/worktrees/<admin_id> (spec 4.10.3).

    The owner comes from the lock, else the pointer. A folder on machine.toml's `adopt_keep` list is always `keep`.
    `missing` needs a definite absence seen from the owner's own view; a view that is not the owner's, or any other
    error, gives `keep`, never `missing`.
    """
    admin = os.path.join(source_clone, ".git", "worktrees", admin_id)
    g = (read(os.path.join(admin, "gitdir")) or "").strip()
    lock = _lock_text(read(os.path.join(admin, "locked")))
    if lock == "wsl":
        owner: Placement | None = "wsl"                                     # row 2
    elif lock == "windows":
        owner = "windows"                                                   # row 3
    else:
        owner = _pointer_owner(g, admin) if g else None                     # rows 4 and 5
    if g and _kept(g, admin, keep):
        return "keep", owner
    if owner is None:
        return "keep", None
    pgit = _local(g, admin, view, distro) if view == owner else None
    if pgit is None:
        return "keep", owner                                                # cannot judge from the owner's view
    if exists is not None:
        seen = "exists" if exists(pgit) else "absent"
    else:
        seen = _probe(pgit, stat)
    if seen == "absent":
        return "missing", owner                                             # row 6
    if seen == "unknown":
        return "keep", owner
    if os.path.isdir(pgit):
        return "duplicate", owner                                           # row 1: a whole repo sits there
    text = read(pgit)
    if text is None:
        return "keep", owner                                                # unreadable: never guess
    target = _gitfile_target(text)
    if target is None:
        return "duplicate", owner                                           # row 1: not a gitfile
    here = _local(target, os.path.dirname(pgit), view, distro)
    if here is not None and not _same(here, admin):
        return "duplicate", owner                                           # row 1: names another admin dir
    if owner == "wsl":
        spelled = spell(source_clone, "wsl")
        on_l = spelled is not None and not _MNT.match(spelled)
        return ("wsl-from-wsl-clone" if on_l else "wsl-from-windows"), "wsl"  # rows 2 and 4
    if lock == "windows" and (not _DRIVE_FWD.match(g) or not _DRIVE_FWD.match(target)):
        return "windows-repair", "windows"   # row 3: a pointer Windows git cannot use as written
    return "keep", "windows"                                                # rows 3 and 5


# ---- journal ----

def journal_path(repo: str) -> str:
    from .paths import paths_for
    return os.path.join(paths_for(placement.detect(), os.environ).state, "adopt", f"{repo}.jsonl")


def _append(rec: AdoptRecord) -> AdoptRecord:
    path = journal_path(rec.repo)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec.to_json()) + "\n")
        f.flush()
        os.fsync(f.fileno())
    return rec


_RECORD_FIELDS = {f.name for f in fields(AdoptRecord)}


def read_journal(repo: str) -> dict[str, AdoptRecord]:
    """The last record of each worktree. A torn last line (a crash mid-write) is ignored."""
    out: dict[str, AdoptRecord] = {}
    try:
        with open(journal_path(repo), encoding="utf-8") as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        return out
    for line in lines:
        try:
            raw = json.loads(line)
            raw = {k: v for k, v in raw.items() if k in _RECORD_FIELDS}
            rec = AdoptRecord(**{**raw, "step": AdoptStep(raw["step"])})
        except (ValueError, TypeError, KeyError):
            continue
        out[rec.worktree] = rec
    return out


def resume_state(repo: str) -> dict[str, AdoptStep]:
    return {w: r.step for w, r in read_journal(repo).items()}


def _last(journal: dict[str, AdoptRecord], worktree: str) -> AdoptRecord | None:
    if worktree in journal:
        return journal[worktree]
    key = os.path.normcase(os.path.normpath(worktree))
    found = None
    for w, rec in journal.items():
        if os.path.normcase(os.path.normpath(w)) == key and (found is None or rec.at >= found.at):
            found = rec
    return found


class _Ctx:
    """The state of one adoption, written into every journal line."""

    def __init__(self, plan: AdoptPlan, backup: str) -> None:
        self.plan = plan
        self.kind = plan.kind
        self.worktree, self.repo = plan.worktree, plan.repo
        self.S, self.A, self.T, self.id2 = plan.source_clone, plan.source_admin, plan.target_clone, plan.admin_id
        self.branch, self.backup = plan.branch, backup
        self.s: str | None = None
        self.head: str | None = None
        self.created_branch = False
        self.copied_config = False
        self.before: Snapshot | None = None
        self.index_sha256: str | None = None
        self.head_file: str | None = None
        self.old_gitfile: str | None = None
        self.old_gitdir: str | None = None
        self.old_exclude: str | None = None
        self.warnings: list[str] = []

    @classmethod
    def from_record(cls, rec: AdoptRecord) -> "_Ctx":
        plan = AdoptPlan(rec.worktree, rec.repo, rec.kind or "wsl-from-windows", rec.source_clone or "",
                         rec.source_admin or "", rec.target_clone or "", rec.admin_id or "", None, rec.branch, None,
                         None)
        ctx = cls(plan, rec.backup)
        ctx.s, ctx.head = rec.s, rec.head
        ctx.created_branch, ctx.copied_config = rec.created_branch, rec.copied_config
        ctx.index_sha256, ctx.head_file = rec.index_sha256, rec.head_file
        ctx.old_gitfile, ctx.old_gitdir, ctx.old_exclude = rec.old_gitfile, rec.old_gitdir, rec.old_exclude
        return ctx

    @property
    def tadmin(self) -> str:
        return os.path.join(self.T, ".git", "worktrees", self.id2)

    def record(self, step: AdoptStep, phase: str, error: str | None = None) -> AdoptRecord:
        return _append(AdoptRecord(self.worktree, self.repo, step, time.time(), self.backup, error, phase, self.kind,
                                   self.S, self.A, self.T, self.id2, self.branch, self.s, self.head,
                                   self.created_branch, self.copied_config, self.index_sha256, self.head_file,
                                   self.old_gitfile, self.old_gitdir, self.old_exclude))


# ---- the per-repo lock (fix round 1) ----

class RepoLock:
    """An exclusive, non-blocking lock on <state>/adopt/<repo>.lock for a whole adopt run. The OS drops it when the
    process dies, so a crash never leaves it stuck."""

    def __init__(self, repo: str) -> None:
        self.path = os.path.join(os.path.dirname(journal_path(repo)), f"{repo}.lock")
        self.repo = repo
        self.f = None

    def __enter__(self) -> "RepoLock":
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        f = open(self.path, "a+b")
        try:
            if os.name == "nt":
                import msvcrt
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            f.close()
            raise Refused(f"another stile worktree adopt is running for {self.repo} ({self.path})") from None
        self.f = f
        return self

    def __exit__(self, *exc) -> None:
        if self.f is not None:
            try:
                if os.name == "nt":
                    import msvcrt
                    self.f.seek(0)
                    msvcrt.locking(self.f.fileno(), msvcrt.LK_UNLCK, 1)
            finally:
                self.f.close()
                self.f = None


# ---- git helpers ----

def _git(m: Machine, p: Placement, cwd: str, *args: str, **kw) -> gitx.GitResult:
    return gitx.run_git(m, p, cwd, *args, **kw)


def _rev(m: Machine, p: Placement, clone: str, ref: str) -> str | None:
    r = _git(m, p, clone, "rev-parse", "--verify", "--quiet", ref, check=False)
    return r.out.strip() if r.code == 0 and r.out.strip() else None


def _missing(m: Machine, p: Placement, clone: str, ids: list[str]) -> set[str]:
    if not ids:
        return set()
    out = _git(m, p, clone, "cat-file", "--batch-check", stdin=("\n".join(ids) + "\n").encode()).out
    return {line.split()[0] for line in out.splitlines() if line.endswith(" missing")}


def _pipe(m: Machine, p: Placement, src: str, src_args: list[str], dst: str, dst_args: list[str], data: bytes) -> None:
    """git -C src <src_args> | git -C dst <dst_args>, bytes untouched (run_git decodes text)."""
    g = gitx.real_git(m, p)
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    with tempfile.TemporaryFile() as e1, tempfile.TemporaryFile() as e2:
        a = subprocess.Popen([g, "-C", src, *src_args], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=e1,
                             env=env, **spawn.kw())
        b = subprocess.Popen([g, "-C", dst, *dst_args], stdin=a.stdout, stdout=subprocess.DEVNULL, stderr=e2, env=env,
                             **spawn.kw())
        a.stdout.close()
        try:
            a.stdin.write(data)
            a.stdin.close()
        except BrokenPipeError:
            pass
        try:
            ra, rb = a.wait(timeout=_PIPE_TIMEOUT_S), b.wait(timeout=_PIPE_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            a.kill()
            b.kill()
            raise StileError(f"object transfer from {src} to {dst} timed out") from None
        if ra or rb:
            e1.seek(0)
            e2.seek(0)
            err = (e1.read() + e2.read()).decode("utf-8", "replace").strip()
            raise StileError(f"object transfer from {src} to {dst} failed: {err[:500]}")


def _sha256(path: str) -> str:
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except FileNotFoundError:
        return ""


def _sorted_v2(out: str) -> str:
    """`status --porcelain=v2 -z` records sorted by path; a rename record carries one more NUL field."""
    items = out.split("\0")
    recs: list[tuple[str, str]] = []
    i = 0
    while i < len(items):
        item = items[i]
        i += 1
        if not item:
            continue
        rec = item
        if item.startswith("2 ") and i < len(items):
            rec = item + "\0" + items[i]
            i += 1
        kind, path = item[:1], ""
        if kind == "1":
            path = item.split(" ", 8)[-1]
        elif kind == "2":
            path = item.split(" ", 9)[-1]
        elif kind == "u":
            path = item.split(" ", 10)[-1]
        elif kind in "?!":
            path = item[2:]
        recs.append((path, rec))
    return "\0".join(r for _, r in sorted(recs))


def _snapshot(m: Machine, p: Placement, P: str, *, index: str, git_dir: str | None = None) -> Snapshot:
    """A1(d) with git_dir=A (S's context), A7 without it (T's, through P/.git). Never takes optional locks."""
    pre =(f"--git-dir={git_dir}", f"--work-tree={P}") if git_dir else ()

    def run(*a: str, check: bool = True) -> gitx.GitResult:
        return _git(m, p, P, *pre, *a, env=_NO_LOCKS, check=check)

    head = run("rev-parse", "--verify", "HEAD").out.strip()
    sym = run("symbolic-ref", "-q", "HEAD", check=False)
    if sym.code not in (0, 1):
        raise StileError(f"symbolic-ref HEAD failed in {P}: {sym.err.strip()}")
    status = _sorted_v2(run("status", "--porcelain=v2", "-z", "--untracked-files=all").out)
    cached = run("diff", "--cached", "--raw", "-z", "--no-renames").out
    subs = run("submodule", "status").out if os.path.exists(os.path.join(P, ".gitmodules")) else None
    return Snapshot(head, sym.out.strip() if sym.code == 0 else None, status, cached, _sha256(index), subs)


def _write_atomic(path: str, data: bytes) -> None:
    tmp = path + ".stile-new"
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _head_branch(admin: str) -> str | None:
    """The branch a worktree has checked out: its symbolic HEAD, or the branch a rebase in progress will return to."""
    head = (_read(os.path.join(admin, "HEAD")) or "").strip()
    if head.startswith("ref: refs/heads/"):
        return head[len("ref: refs/heads/"):]
    for d in ("rebase-merge", "rebase-apply"):
        name = (_read(os.path.join(admin, d, "head-name")) or "").strip()
        if name.startswith("refs/heads/"):
            return name[len("refs/heads/"):]
    return None


def _checked_out(common: str, branch: str, exclude: str | None = None) -> bool:
    """Does the clone's root checkout, or any registration of the clone (but `exclude`), have `branch` checked out?"""
    admins = [common]
    wt = os.path.join(common, "worktrees")
    if os.path.isdir(wt):
        admins += [os.path.join(wt, n) for n in os.listdir(wt)]
    return any(_head_branch(a) == branch for a in admins if not (exclude and _same(a, exclude)))


def _ref_path(root: str, branch: str) -> str:
    return os.path.join(root, *branch.split("/"))


# ---- A0: plan ----

def _repo_for(m: Machine, p: Placement, worktree: str, source: str, repo: str | None) -> RepoFacts | None:
    if repo:
        return m.repo(repo)
    for f in m.repos:
        for q in f.placements:
            c = to_view(f.clone(m, q), p, _distro(m))
            if c and _same(c, source):
                return f
    return m.repo_at(worktree, p)


def _skip(worktree: str, repo: str, kind: AdoptKind, source: str, target: str, reason: str) -> AdoptPlan:
    return AdoptPlan(worktree, repo, kind, source, "", target, "", None, None, None, reason)


def _submodule_paths(worktree: str) -> list[str]:
    text = _read(os.path.join(worktree, ".gitmodules")) or ""
    return [m.group(1).strip() for m in re.finditer(r"^\s*path\s*=\s*(.+?)\s*$", text, re.M)]


def _dependents(S: str, A: str, p: Placement, distro: str | None) -> list[str]:
    """Other registered worktrees of S whose submodule gitfiles (nested ones too) resolve into admin dir A. Retiring A
    would break them: seen in a repo where three worktrees' external/ submodules lived in another worktree's admin."""
    found: list[str] = []
    wt = os.path.join(S, ".git", "worktrees")
    try:
        names = sorted(os.listdir(wt))
    except OSError:
        return found
    for name in names:
        admin = os.path.join(wt, name)
        if _same(admin, A):
            continue
        g = (_read(os.path.join(admin, "gitdir")) or "").strip()
        back = _local(g, admin, p, distro) if g else None
        root = os.path.dirname(back) if back else None
        if root is None or not os.path.isdir(root):
            continue
        todo, seen = [root], 0
        while todo and seen < 200:
            d = todo.pop()
            seen += 1
            for sub in _submodule_paths(d):
                sd = os.path.join(d, *sub.split("/"))
                gf = os.path.join(sd, ".git")
                target = _gitfile_target(_read(gf)) if os.path.isfile(gf) else None
                here = _local(target, sd, p, distro) if target else None
                if here is not None:
                    rel = os.path.relpath(here, A)
                    if not (rel == os.pardir or rel.startswith(os.pardir + os.sep) or os.path.isabs(rel)):
                        found.append(root)
                        todo = []
                        break
                todo.append(sd)
    return found


def plan(m: Machine, p: Placement, worktree: str, *, source: str, repo: str | None = None) -> AdoptPlan:
    """A0 PLAN: find A from P/.git, check that both pointers agree, classify, and choose id' in T."""
    P = worktree
    nominal: AdoptKind = "wsl-from-windows" if p == "wsl" else "windows-repair"
    facts = _repo_for(m, p, P, source, repo)
    if facts is None:
        return _skip(P, "", nominal, source, "", "unknown repo")
    T = facts.clone(m, p)
    skip = lambda reason: _skip(P, facts.name, nominal, source, T, reason)  # noqa: E731
    distro = _distro(m)
    target = _gitfile_target(_read(os.path.join(P, ".git")))
    if target is None:
        return skip("no .git file")
    X = _local(target, P, p, distro)
    worktrees_dir = os.path.join(source, ".git", "worktrees")
    if X is None or not _same(os.path.dirname(X), worktrees_dir):
        return skip("mismatch")
    admin_id = os.path.basename(X)
    A = os.path.join(worktrees_dir, admin_id)
    if not os.path.isdir(A):
        return skip("orphan")
    g = (_read(os.path.join(A, "gitdir")) or "").strip()
    back = _local(g, A, p, distro)
    if back is None or not _same(back, os.path.join(P, ".git")):
        return skip("mismatch")
    if _kept(g, A, m.adopt_keep):
        return skip("on adopt_keep")
    kind, _owner = classify(source, admin_id, view=p, distro=distro, keep=m.adopt_keep)
    if kind == "duplicate":
        return skip("mismatch")
    if p == "wsl" and kind not in WSL_KINDS:
        return skip("not wsl-owned")
    if p == "windows" and kind != "windows-repair":
        return skip(f"not windows-repair ({kind})")
    if kind in WSL_KINDS:
        deps = _dependents(source, A, p, distro)
        if deps:
            return skip(f"other worktrees' submodules live in {admin_id}'s admin directory, which adopt would retire: "
                        f"{', '.join(deps)}; move or re-clone those submodules first")
    id2 = admin_id
    if kind in WSL_KINDS:
        n = 0
        while os.path.exists(os.path.join(T, ".git", "worktrees", id2)):
            n += 1
            id2 = f"{admin_id}-a{n}"
    return AdoptPlan(P, facts.name, kind, source, A, T if kind in WSL_KINDS else source, id2, None, _head_branch(A),
                     keep_lock(A), None)


def plan_orphan(m: Machine, p: Placement, worktree: str, *, branch: str, repo: str | None = None) -> AdoptPlan:
    """`--orphan --branch B <P>`: a folder whose .git names a missing admin directory, on this placement only."""
    P = worktree
    facts = m.repo(repo) if repo else m.repo_at(P, p)
    if facts is None:
        target = _gitfile_target(_read(os.path.join(P, ".git")))
        X = _local(target, P, p, _distro(m)) if target else None
        if X is not None:
            facts = _repo_for(m, p, P, os.path.dirname(os.path.dirname(os.path.dirname(X))), None)
    if facts is None:
        return _skip(P, "", "orphan", "", "", "unknown repo")
    T = facts.clone(m, p)
    skip = lambda reason: _skip(P, facts.name, "orphan", T, T, reason)  # noqa: E731
    if not placement.own_fs(P, p):
        return skip(f"not on the {p} filesystem")
    target = _gitfile_target(_read(os.path.join(P, ".git")))
    if target is None:
        return skip("no .git file")
    X = _local(target, P, p, _distro(m))
    if X is not None and os.path.isdir(X):
        return skip("not an orphan: its admin directory exists")
    return AdoptPlan(P, facts.name, "orphan", T, X or target, T, "", None, branch, None, None)


# ---- A1 to A9 ----

def _on_mnt(path: str) -> bool:
    spelled = spell(path, "wsl")
    return bool(spelled and _MNT.match(spelled))


def _check(m: Machine, p: Placement, ctx: _Ctx, l_busy: Callable[[str], bool],
           cmdlines: Callable[[], list[str] | None]) -> None:
    P, A = ctx.worktree, ctx.A
    locks = [os.path.join(A, "index.lock"), os.path.join(A, "HEAD.lock"), os.path.join(ctx.T, ".git", "index.lock")]
    if ctx.branch:
        locks.append(_ref_path(os.path.join(ctx.S, ".git", "refs", "heads"), ctx.branch) + ".lock")
    if any(os.path.exists(x) for x in locks):
        raise _Busy("busy")
    if p == "wsl" and l_busy(P):
        raise _Busy("busy")
    if p == "wsl" and ctx.kind == "wsl-from-windows" and _on_mnt(P):
        lines = cmdlines()
        if lines is None:
            raise _BusyUnknown(WINDOWS_BUSY_UNKNOWN)
        name = os.path.basename(os.path.normpath(P)).lower()
        if any(name in line.lower() for line in lines):
            raise _Busy("busy")
    ctx.before = _snapshot(m, p, P, git_dir=A, index=os.path.join(A, "index"))
    ctx.head = ctx.before.head
    ctx.index_sha256 = ctx.before.index_sha256
    ctx.head_file = _read(os.path.join(A, "HEAD"))
    ctx.old_gitfile = _read(os.path.join(P, ".git"))


def _ids_in(path: str) -> list[str]:
    out = []
    for line in (_read(path) or "").splitlines():
        word = line.split(maxsplit=1)[0] if line.strip() else ""
        if _HEX.match(word) and not _ZERO.match(word):
            out.append(word)
    return out


def _objects(m: Machine, p: Placement, ctx: _Ctx) -> None:
    A, S, T, P = ctx.A, ctx.S, ctx.T, ctx.worktree
    extras = [i for rel in _EXTRA_HEADS for i in _ids_in(os.path.join(A, *rel.split("/")))]
    for line in (_read(os.path.join(A, "logs", "HEAD")) or "").splitlines():
        parts = line.split(" ", 2)
        if len(parts) > 1 and _HEX.match(parts[1]) and not _ZERO.match(parts[1]):
            extras.append(parts[1])
    extras = list(dict.fromkeys(extras))
    gone_in_s = _missing(m, p, S, extras)  # already lost in S: nothing to carry, and nothing worse than before
    commits = list(dict.fromkeys([ctx.before.head] + [i for i in extras if i not in gone_in_s]))
    ls = _git(m, p, P, f"--git-dir={A}", f"--work-tree={P}", "ls-files", "-s", "-z", env=_NO_LOCKS).out
    blobs = []
    for rec in ls.split("\0"):
        if rec:
            mode, oid = rec.split(" ", 2)[:2]
            if mode != "160000":  # a gitlink names a submodule commit, not an object of this repo
                blobs.append(oid)
    blobs = list(dict.fromkeys(blobs))
    want_c = sorted(_missing(m, p, T, commits))
    if want_c:
        tips = [t for t in _git(m, p, T, "for-each-ref", "--format=%(objectname)").out.split()]
        tips = list(dict.fromkeys(tips))
        have = [t for t in tips if t not in _missing(m, p, S, tips)]
        data = "\n".join(want_c + ["--not"] + have) + "\n"
        _pipe(m, p, S, ["pack-objects", "--revs", "--stdout", "-q"], T, ["index-pack", "--stdin", "--fix-thin"],
              data.encode())
    want_b = sorted(_missing(m, p, T, blobs))
    if want_b:
        _pipe(m, p, S, ["pack-objects", "--stdout", "-q"], T, ["index-pack", "--stdin"],
              ("\n".join(want_b) + "\n").encode())
    still = _missing(m, p, T, commits + blobs)
    if still:
        raise StileError(f"{len(still)} object(s) still missing in {T}: {', '.join(sorted(still)[:5])}")


def _branch(m: Machine, p: Placement, ctx: _Ctx) -> None:
    b = ctx.branch
    if not b:
        return
    S, T = ctx.S, ctx.T
    s = _rev(m, p, S, f"refs/heads/{b}^{{commit}}")
    if s is None:
        raise StileError(f"branch {b} does not exist in {S}")
    ctx.s = s
    t = _rev(m, p, T, f"refs/heads/{b}^{{commit}}")
    if t is None:
        _git(m, p, T, "update-ref", f"refs/heads/{b}", s, "")
        ctx.created_branch = True
        ctx.record(AdoptStep.BRANCH, "branch-created")
        log = _ref_path(os.path.join(S, ".git", "logs", "refs", "heads"), b)
        if os.path.isfile(log):
            dst = _ref_path(os.path.join(T, ".git", "logs", "refs", "heads"), b)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(log, dst)
    elif t != s:
        raise StileError("branch diverged between clones")
    remote = _git(m, p, S, "config", "--get", f"branch.{b}.remote", check=False).out.strip()
    if remote == "origin" and _git(m, p, T, "config", "--get", f"branch.{b}.remote", check=False).code != 0:
        merge = _git(m, p, S, "config", "--get", f"branch.{b}.merge", check=False).out.strip()
        _git(m, p, T, "config", f"branch.{b}.remote", "origin")
        if merge:
            _git(m, p, T, "config", f"branch.{b}.merge", merge)
        ctx.copied_config = True


def _admin(m: Machine, p: Placement, ctx: _Ctx) -> None:
    A, dst = ctx.A, ctx.tadmin
    if os.path.exists(dst):
        raise StileError(f"{dst} already exists")

    def ignore(d: str, names: list[str]) -> set[str]:
        drop = {n for n in names if n.endswith(".lock")}
        if d == A:
            drop |= {"gitdir", "commondir", "locked"} & set(names)
        return drop

    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.copytree(A, dst, copy_function=shutil.copy2, ignore=ignore)
    with open(os.path.join(dst, "commondir"), "w", newline="\n") as f:
        f.write("../..\n")
    with open(os.path.join(dst, "gitdir"), "w", newline="\n") as f:
        f.write(_fwd(os.path.join(ctx.worktree, ".git")) + "\n")
    lock = ctx.plan.keep_lock
    if lock is not None:
        with open(os.path.join(dst, "locked"), "w", newline="") as f:
            f.write(lock)
    _config_parity(m, p, ctx)
    _worktree_exclude(m, p, ctx)


_DEFAULTS = {"core.filemode": "true", "core.symlinks": "true", "core.ignorecase": "false",
             "core.autocrlf": "false", "core.eol": "native", "core.safecrlf": "warn"}


def _config_parity(m: Machine, p: Placement, ctx: _Ctx) -> None:
    """Fix round 1: T's effective config for this worktree equals S's for every key that changes status or checkout.
    S's values go into T/.git/worktrees/<id'>/config.worktree, with extensions.worktreeConfig on in T."""
    A, P, T, dst = ctx.A, ctx.worktree, ctx.T, ctx.tadmin
    in_s = (f"--git-dir={A}", f"--work-tree={P}")
    in_t = (f"--git-dir={dst}",)

    def get(ctx_args: tuple, key: str) -> str | None:
        r = _git(m, p, P, *ctx_args, "config", "--get", key, env=_NO_LOCKS, check=False)
        return r.out.strip() if r.code == 0 else None

    cw = os.path.join(dst, "config.worktree")
    s_live = (get(in_s, "extensions.worktreeConfig") or "").lower() in ("true", "yes", "on", "1")
    if os.path.exists(cw) and not s_live:
        os.replace(cw, cw + ".stile-inert")  # inert in S; it must not come alive in T
    _git(m, p, T, "config", "extensions.worktreeConfig", "true")
    wanted: dict[str, str] = {}
    for key in PARITY_KEYS:
        value = get(in_s, key)
        if value is None and get(in_t, key) is not None:
            value = _DEFAULTS[key]  # S uses git's default; T sets the key, so say the default explicitly
        if value is not None:
            wanted[key] = value
    r = _git(m, p, P, *in_s, "config", "--get-regexp", r"^(filter|diff)\.", env=_NO_LOCKS, check=False)
    for line in r.out.splitlines() if r.code == 0 else []:
        key, _, value = line.partition(" ")
        wanted[key] = value
    for key, value in wanted.items():
        if get(in_t, key) != value:
            _git(m, p, T, "config", "--file", cw, key, value)
    # Fix round 3 (N1): `git worktree add` run inside this worktree copies this file; the marker names its owner.
    _git(m, p, T, "config", "--file", cw, PARITY_MARK, ctx.id2)


PARITY_MARK = "stile.parityFor"


def _git_config_values(text: str) -> dict[str, str]:
    """The last value of each `section[.subsection].key` in a git config file; section and key lower-cased."""
    out: dict[str, str] = {}
    section = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line[0] in "#;":
            continue
        if line.startswith("["):
            head = line[1:line.find("]")] if "]" in line else line[1:]
            name, _, sub = head.partition(" ")
            sub = sub.strip().strip('"')
            section = name.lower() + (f".{sub}" if sub else "")
            continue
        key, eq, value = line.partition("=")
        value = value.strip() if eq else "true"
        for mark in (" #", " ;", "\t#", "\t;"):
            if not value.startswith('"') and mark in value:
                value = value[:value.index(mark)].rstrip()
        if len(value) >= 2 and value[0] == value[-1] == '"':
            value = value[1:-1]
        out[f"{section}.{key.strip().lower()}"] = value
    return out


def _fold_path(path: str) -> str:
    t = path.replace("\\", "/").rstrip("/")
    return t.lower() if _DRIVE.match(t + "/") else t


def inherited_configs(clone: str, *, listdir: Callable[[str], list[str]] | None = None,
                      read: Callable[[str], bytes | None] = _read_bytes,
                      join: Callable[..., str] = os.path.join) -> list[dict]:
    """Fix round 3 (N1): worktrees of `clone` whose config.worktree came from another worktree. `git worktree add`
    run inside an adopted worktree copies its config.worktree: S's parity keys and a core.excludesFile in the other
    worktree's admin directory. Flagged when stile.parityFor is not the worktree's own admin id, or core.excludesFile
    lies outside its own admin directory. Stripping after checkout would leave its files dirty, so heal (heal_inherited_config) re-owns it instead."""
    def default_listdir(d: str) -> list[str]:
        try:
            return sorted(os.listdir(d))
        except OSError:
            return []

    base = join(clone, ".git", "worktrees")
    found = []
    for name in (listdir or default_listdir)(base):
        admin = join(base, name)
        data = read(join(admin, "config.worktree"))
        if data is None:
            continue
        values = _git_config_values(data.decode("utf-8", "replace"))
        problems, row = [], {"clone": clone, "admin_id": name}
        owner = values.get(PARITY_MARK.lower())
        if owner is not None and owner != name:
            row["parity_for"] = owner
            problems.append(f"its config.worktree is stile's parity file for {owner}")
        excludes = values.get("core.excludesfile")
        if excludes is not None and not _fold_path(excludes).startswith(_fold_path(admin) + "/"):
            row["excludes_file"] = excludes
            problems.append(f"core.excludesFile {excludes} is outside its own admin directory")
        if problems:
            row["problem"] = "; ".join(problems)
            found.append(row)
    return found


EXCLUDE_FILE = "stile-exclude"  # in T's admin directory for the worktree


def _worktree_exclude(m: Machine, p: Placement, ctx: _Ctx) -> None:
    """Fix round 2: S's info/exclude lines that T's lacks apply to this worktree only. They go into a file in T's admin
    directory for it, named by core.excludesFile in its config.worktree; T's shared info/exclude is never touched.
    That setting replaces the user-wide excludes file for this worktree, so the file S used is carried along too.
    Both live in T's admin directory, so a rollback, which moves it aside, takes them away."""
    src = _read(os.path.join(ctx.S, ".git", "info", "exclude"))
    if not src:
        return
    have = set((_read(os.path.join(ctx.T, ".git", "info", "exclude")) or "").splitlines())
    extra = [x for x in dict.fromkeys(src.splitlines()) if x.strip() and not x.startswith("#") and x not in have]
    if not extra:
        return
    in_s = (f"--git-dir={ctx.A}", f"--work-tree={ctx.worktree}")
    r = _git(m, p, ctx.worktree, *in_s, "config", "--path", "--get", "core.excludesFile", env=_NO_LOCKS, check=False)
    if r.code == 0 and r.out.strip():
        user_wide = r.out.strip()
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
        user_wide = os.path.join(xdg, "git", "ignore")
    carried = _read(user_wide) or ""
    text = ("# S's info/exclude lines that T's lacks (stile worktree adopt)\n" + "".join(x + "\n" for x in extra)
            + (f"# carried from {user_wide}, which core.excludesFile here replaces\n" + carried if carried else ""))
    path = os.path.join(ctx.tadmin, EXCLUDE_FILE)
    _write_atomic(path, text.encode())
    _git(m, p, ctx.T, "config", "--file", os.path.join(ctx.tadmin, "config.worktree"), "core.excludesFile",
         _fwd(path))


def _backup_file(src: str, dst: str) -> None:
    """Copy and fsync, so a crash never leaves a truncated backup to restore from."""
    data = _read_bytes(src)
    if data is None:
        raise StileError(f"cannot read {src} to back it up")
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    with open(dst, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


def _gitfile(m: Machine, p: Placement, ctx: _Ctx) -> None:
    P = ctx.worktree
    _backup_file(os.path.join(P, ".git"), os.path.join(ctx.backup, "gitfile"))
    _write_atomic(os.path.join(P, ".git"), f"gitdir: {_fwd(ctx.tadmin)}\n".encode())


def _rewrite_submodules(m: Machine, p: Placement, ctx: _Ctx) -> None:
    """Spec 7.5: submodule .git files inside P that point into S/.git/modules or A/modules now name T's copies."""
    P, S, A, T = ctx.worktree, ctx.S, ctx.A, ctx.T
    if not os.path.exists(os.path.join(P, ".gitmodules")):
        return
    ls = _git(m, p, P, "ls-files", "-s", "-z", env=_NO_LOCKS).out
    links = [rec.split("\t", 1)[1] for rec in ls.split("\0") if rec.startswith("160000 ")]
    roots = [(os.path.join(A, "modules"), os.path.join(ctx.tadmin, "modules")),
             (os.path.join(S, ".git", "modules"), os.path.join(T, ".git", "modules"))]
    saved: list[dict] = []
    index_file = os.path.join(ctx.backup, "submodules", "submodules.json")
    for i, path in enumerate(links):
        gf = os.path.join(P, *path.split("/"), ".git")
        target = _gitfile_target(_read(gf)) if os.path.isfile(gf) else None
        here = _local(target, os.path.dirname(gf), p, _distro(m)) if target else None
        if here is None:
            continue
        for old_root, new_root in roots:
            rel = os.path.relpath(here, old_root)
            if rel == os.pardir or rel.startswith(os.pardir + os.sep) or os.path.isabs(rel):
                continue
            new = os.path.normpath(os.path.join(new_root, rel))
            if not os.path.isdir(new):
                raise StileError(f"submodule {path}: {new} does not exist")
            name = f"{i}.git"
            _backup_file(gf, os.path.join(os.path.dirname(index_file), name))
            saved.append({"path": gf, "backup": name})
            with open(index_file, "w", encoding="utf-8") as f:
                json.dump(saved, f)
            _write_atomic(gf, f"gitdir: {_fwd(new)}\n".encode())
            # core.worktree is relative to the module directory: read it where it was written, point it from new.
            cw = _git(m, p, P, "config", "--file", os.path.join(here, "config"), "--get", "core.worktree",
                      check=False).out.strip()
            if cw:
                work = os.path.normpath(os.path.join(here, cw)) if not _is_abs(cw) else cw
                _git(m, p, P, "config", "--file", os.path.join(new, "config"), "core.worktree",
                     _fwd(os.path.relpath(work, new)))
            break
    if saved:  # only submodule.<name>.url and .active for P's own submodules, where T's config lacks them
        names = _git(m, p, P, "config", "--file", os.path.join(P, ".gitmodules"), "--get-regexp",
                     r"^submodule\..*\.path$", check=False).out.splitlines()
        for line in names:
            sub = line.partition(" ")[0][len("submodule."):-len(".path")]
            for leaf in ("url", "active"):
                key = f"submodule.{sub}.{leaf}"
                value = _git(m, p, S, "config", "--get", key, check=False)
                if value.code == 0 and _git(m, p, T, "config", "--get", key, check=False).code != 0:
                    _git(m, p, T, "config", key, value.out.strip())


def _repair(m: Machine, p: Placement, ctx: _Ctx) -> None:
    """A6 without `git worktree repair`, which sweeps every registration of the clone (fix round 1). A4 and A5
    wrote both pointers; this rewrites P's submodule gitfiles and checks, read-only, that P resolves to T's copy."""
    _rewrite_submodules(m, p, ctx)
    got = _git(m, p, ctx.worktree, "rev-parse", "--absolute-git-dir", env=_NO_LOCKS).out.strip()
    if not _same(got, ctx.tadmin):
        raise StileError(f"{ctx.worktree} resolves to {got}, not {ctx.tadmin}")


def _verify(m: Machine, p: Placement, ctx: _Ctx) -> None:
    P, before = ctx.worktree, ctx.before
    after = _snapshot(m, p, P, index=os.path.join(ctx.tadmin, "index"))
    diff = [f.name for f in fields(Snapshot) if getattr(before, f.name) != getattr(after, f.name)]
    if _sha256(os.path.join(ctx.A, "index")) != before.index_sha256:
        diff.append("source index changed during adopt")
    if diff:
        raise StileError(f"verify failed: {', '.join(diff)} differ")
    out = _git(m, p, ctx.T, "worktree", "list", "--porcelain", "-z").out
    if not any(item.startswith("worktree ") and _same(item[len("worktree "):], P) for item in out.split("\0")):
        raise StileError(f"{ctx.T} does not list {P}")


def _retire(m: Machine, p: Placement, ctx: _Ctx) -> None:
    """A8; each part is idempotent, so a resume finishes it."""
    S, A, b, s = ctx.S, ctx.A, ctx.branch, ctx.s
    moved = os.path.join(ctx.backup, "admin")
    if os.path.isdir(A):
        os.makedirs(ctx.backup, exist_ok=True)
        os.rename(A, moved)
    try:
        main = m.repo(ctx.repo).main
    except StileError:
        main = None
    if b and b == main:
        ctx.warnings.append(f"branch {b} is the repo's main; left in S")
    elif b and (_checked_out(os.path.join(ctx.T, ".git"), b, exclude=ctx.tadmin)
                or _checked_out(os.path.join(S, ".git"), b, exclude=A)):
        ctx.warnings.append(f"branch {b} is checked out in another worktree; left in S")
    elif b and s:
        cur = _rev(m, p, S, f"refs/heads/{b}")
        if cur is None:
            pass  # already moved aside (a resumed A8) or gone
        elif cur != s:
            ctx.warnings.append(BRANCH_MOVED)
        else:
            _git(m, p, S, "update-ref", f"refs/stile-adopted/heads/{b}", s)
            if _git(m, p, S, "update-ref", "-d", f"refs/heads/{b}", s, check=False).code != 0:
                ctx.warnings.append(BRANCH_MOVED)
            else:
                r = _git(m, p, S, "config", "--remove-section", f"branch.{b}", check=False)
                if r.code not in (0, 128):
                    ctx.warnings.append(f"could not remove branch.{b} from {S}'s config: {r.err.strip()}")
    manifest = {"path": ctx.worktree, "id": os.path.basename(A), "id'": ctx.id2, "head": ctx.head, "branch": b,
                "s": s, "kind": ctx.kind, "at": time.time()}
    with open(os.path.join(ctx.backup, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)


_STEPS: list[tuple[AdoptStep, Callable]] = [
    (AdoptStep.OBJECTS, _objects), (AdoptStep.BRANCH, _branch), (AdoptStep.ADMIN, _admin),
    (AdoptStep.GITFILE, _gitfile), (AdoptStep.REPAIR, _repair), (AdoptStep.VERIFY, _verify),
    (AdoptStep.RETIRE, _retire),
]


def _new_backup(S: str, admin_id: str) -> str:
    root = os.path.join(S, ".git", "stile-adopted")
    stamp = time.strftime("%Y%m%dT%H%M%S")
    name, n = f"{admin_id}-{stamp}", 0
    while os.path.exists(os.path.join(root, name)):
        n += 1
        name = f"{admin_id}-{stamp}-{n}"
    return os.path.join(root, name)


def _adopted(ctx: _Ctx) -> dict:
    return {"worktree": ctx.worktree, "admin_id": ctx.id2, "head": ctx.head, "branch": ctx.branch,
            "backup": ctx.backup, "_warnings": list(ctx.warnings)}


def _retire_blocker(ctx: _Ctx) -> str | None:
    """I5: a git that resolved A before A5 may still have written it after VERIFY."""
    A = ctx.A
    if any(os.path.exists(os.path.join(A, n)) for n in ("index.lock", "HEAD.lock")):
        return "the source admin directory is locked by a running git"
    if ctx.index_sha256 is not None and _sha256(os.path.join(A, "index")) != ctx.index_sha256:
        return "the source index changed after verify"
    if ctx.head_file is not None and _read(os.path.join(A, "HEAD")) != ctx.head_file:
        return "the source HEAD changed after verify"
    return None


def _run_steps(m: Machine, p: Placement, ctx: _Ctx, steps: list[tuple[AdoptStep, Callable]], *,
               resuming: bool = False) -> tuple[str, dict]:
    for step, fn in steps:
        if step == AdoptStep.RETIRE and os.path.isdir(ctx.A):
            _before_retire(None)
            problem = _retire_blocker(ctx)
            if problem:
                if resuming:  # A8 had begun: no automatic rollback, leave both for a person
                    ctx.record(step, "failed", problem)
                    return "failed", {"worktree": ctx.worktree, "step": str(step), "error": problem}
                rec = ctx.record(AdoptStep.VERIFY, "failed", problem)  # A8 never began; S is untouched
                msg = problem
                try:
                    rollback(rec, m=m, p=p)
                except Exception as r:  # noqa: BLE001
                    msg = f"{msg}; rollback failed: {r}"
                return "failed", {"worktree": ctx.worktree, "step": str(step), "error": msg}
        ctx.record(step, "begin")
        try:
            fn(m, p, ctx)
        except Exception as e:  # noqa: BLE001 - every failure is journalled, and rolled back before A8
            msg = str(e) or type(e).__name__
            rec = ctx.record(step, "failed", msg)
            if _ORDER.index(step) < _ORDER.index(AdoptStep.RETIRE):
                try:
                    rollback(rec, m=m, p=p)
                except Exception as r:  # noqa: BLE001
                    msg = f"{msg}; rollback failed: {r}"
            return "failed", {"worktree": ctx.worktree, "step": str(step), "error": msg}
        _after_step(step, ctx.record(step, "end"))
    _after_step(AdoptStep.DONE, ctx.record(AdoptStep.DONE, "end"))
    return "adopted", _adopted(ctx)


def _adopt_wsl(m: Machine, p: Placement, plan_: AdoptPlan, *, dry_run: bool, l_busy, cmdlines) -> tuple[str, dict]:
    ctx = _Ctx(plan_, _new_backup(plan_.source_clone, os.path.basename(plan_.source_admin)))
    if dry_run:
        try:
            _check(m, p, ctx, l_busy, cmdlines)
        except _Busy:
            return "busy", {}
        except _BusyUnknown:
            return "skipped", {"worktree": ctx.worktree, "reason": WINDOWS_BUSY_UNKNOWN}
        except Exception as e:  # noqa: BLE001
            return "failed", {"worktree": ctx.worktree, "step": "CHECK", "error": str(e)}
        return "planned", {"worktree": ctx.worktree, "kind": ctx.kind, "admin_id": ctx.id2, "head": ctx.head,
                           "branch": ctx.branch}
    ctx.record(AdoptStep.CHECK, "begin")
    try:
        _check(m, p, ctx, l_busy, cmdlines)
    except _Busy:
        ctx.record(AdoptStep.CHECK, "skipped", "busy")
        return "busy", {}
    except _BusyUnknown:
        ctx.record(AdoptStep.CHECK, "skipped", WINDOWS_BUSY_UNKNOWN)
        return "skipped", {"worktree": ctx.worktree, "reason": WINDOWS_BUSY_UNKNOWN}
    except Exception as e:  # noqa: BLE001
        ctx.record(AdoptStep.CHECK, "failed", str(e))
        return "failed", {"worktree": ctx.worktree, "step": "CHECK", "error": str(e)}
    _after_step(AdoptStep.CHECK, ctx.record(AdoptStep.CHECK, "end"))
    return _run_steps(m, p, ctx, _STEPS)


# ---- rollback and resume ----

def _gitfile_names(gitfile: str, admin: str, p: Placement) -> bool:
    target = _gitfile_target(_read(gitfile))
    here = _local(target, os.path.dirname(gitfile), p) if target else None
    return here is not None and _same(here, admin)


def rollback(rec: AdoptRecord, *, m: Machine | None = None, p: Placement | None = None) -> None:
    """Undo one adoption stopped before A8, driven by its journal record (spec 4.10.4).

    It refuses when P was used through T's admin directory after A5 (T's index or HEAD no longer match what A had at
    A1), because going back to A would lose that work. A change made through A meanwhile is kept by going back.
    T's admin directory is moved aside within T/.git, never deleted.
    """
    if rec.step in (AdoptStep.RETIRE, AdoptStep.DONE):
        raise Refused(f"{rec.worktree}: adopt reached {rec.step}; there is no automatic rollback after A8")
    if m is None:
        from .machine import load
        m = load()
    p = p or placement.detect()
    P, A, T = rec.worktree, rec.source_admin or "", rec.target_clone or ""
    gitfile = os.path.join(P, ".git")
    tadmin = os.path.join(T, ".git", "worktrees", rec.admin_id) if T and rec.admin_id else ""
    on_t = bool(tadmin) and os.path.isdir(tadmin) and _gitfile_names(gitfile, tadmin, p)
    if on_t:
        # Safe to go back only when nothing exists only in T: T's index and HEAD still equal A's at A1 or A's now,
        # and the adopted branch in T has not moved (a commit through T leaves the index bytes unchanged).
        t_index, t_head = _sha256(os.path.join(tadmin, "index")), _read(os.path.join(tadmin, "HEAD"))
        moved = (rec.branch and rec.s
                 and _rev(m, p, T, f"refs/heads/{rec.branch}") not in (rec.s, None))
        if (t_index not in (rec.index_sha256, _sha256(os.path.join(A, "index")))
                or t_head not in (rec.head_file, _read(os.path.join(A, "HEAD"))) or moved):
            raise Refused(f"{P}: work exists only in T ({tadmin}"
                          + (f", branch {rec.branch} moved" if moved else "")
                          + f"); it stays registered in T. Compare it with {A} by hand")
    elif os.path.exists(gitfile) and not _gitfile_names(gitfile, A, p):
        raise Refused(f"{P}/.git names neither {A} nor T's copy; left as is")
    # Submodule gitfiles, then P/.git, go back first, so P never names a missing admin directory.
    subs = os.path.join(rec.backup, "submodules")
    try:
        with open(os.path.join(subs, "submodules.json"), encoding="utf-8") as f:
            saved = json.load(f)
    except (OSError, ValueError):
        saved = []
    for item in saved:
        data = _read_bytes(os.path.join(subs, item["backup"]))
        if data and data.startswith(b"gitdir:"):
            _write_atomic(item["path"], data)
    if on_t:
        # The first valid source wins: the fsynced backup, the text journalled at A1, or a pointer rebuilt from A.
        original = _read_bytes(os.path.join(rec.backup, "gitfile"))
        if not (original and original.startswith(b"gitdir:")):
            original = rec.old_gitfile.encode() if rec.old_gitfile and rec.old_gitfile.startswith("gitdir:") else \
                f"gitdir: {_fwd(A)}\n".encode()
        _write_atomic(gitfile, original)
    try:
        os.remove(gitfile + ".stile-new")
    except FileNotFoundError:
        pass
    if tadmin and os.path.isdir(tadmin):
        back = _gitfile_target("gitdir: " + ((_read(os.path.join(tadmin, "gitdir")) or "").strip()))
        here = _local(back, tadmin, p) if back else None
        if here is None or _same(here, gitfile):  # absent (a partial copy) or ours; never another worktree's
            aside = os.path.join(T, ".git", "stile-rolled-back")
            os.makedirs(aside, exist_ok=True)
            name, n = f"{rec.admin_id}-{time.strftime('%Y%m%dT%H%M%S')}", 0
            while os.path.exists(os.path.join(aside, name)):
                n += 1
                name = f"{rec.admin_id}-{time.strftime('%Y%m%dT%H%M%S')}-{n}"
            os.rename(tadmin, os.path.join(aside, name))
    problem = None
    if rec.created_branch and rec.branch and rec.s and T and not _checked_out(os.path.join(T, ".git"), rec.branch):
        if _rev(m, p, T, f"refs/heads/{rec.branch}") is not None:
            if _git(m, p, T, "update-ref", "-d", f"refs/heads/{rec.branch}", rec.s, check=False).code != 0:
                problem = f"rolled back, but T's branch {rec.branch} moved and was left in place"
        if rec.copied_config and problem is None:
            _git(m, p, T, "config", "--remove-section", f"branch.{rec.branch}", check=False)
    _append(replace(rec, at=time.time(), phase="rolled_back", error=problem))
    if problem:
        raise StileError(problem)


# ---- windows-repair and orphan ----

def _windows_repair(m: Machine, p: Placement, plan_: AdoptPlan) -> tuple[str, dict]:
    S, A, P = plan_.source_clone, plan_.source_admin, plan_.worktree
    ctx = _Ctx(plan_, _new_backup(S, os.path.basename(A)))
    ctx.record(AdoptStep.CHECK, "begin")
    files = {"gitfile": os.path.join(P, ".git"), "gitdir": os.path.join(A, "gitdir"),
             "locked": os.path.join(A, "locked")}
    step = AdoptStep.CHECK
    try:
        if any(os.path.exists(os.path.join(A, n)) for n in ("index.lock", "HEAD.lock")):
            ctx.record(step, "skipped", "busy")
            return "busy", {}
        before = _snapshot(m, p, P, git_dir=A, index=os.path.join(A, "index"))
        ctx.head = before.head
        step = AdoptStep.REPAIR
        _git(m, p, S, "config", "worktree.useRelativePaths", "false")
        for name, path in files.items():
            if os.path.isfile(path):
                _backup_file(path, os.path.join(ctx.backup, name))
        ctx.old_gitfile, ctx.old_gitdir = _read(files["gitfile"]), _read(files["gitdir"])
        ctx.record(step, "begin")
        # Both pointers written directly, absolute: `git worktree repair` would sweep every registration of S.
        _write_atomic(files["gitfile"], f"gitdir: {_fwd(A)}\n".encode())
        _write_atomic(files["gitdir"], f"{_fwd(os.path.join(P, '.git'))}\n".encode())
        if _lock_text(_read(files["locked"])) in SIDE_LOCKS:
            os.remove(files["locked"])
        step = AdoptStep.VERIFY
        got = _git(m, p, P, "rev-parse", "--absolute-git-dir", env=_NO_LOCKS).out.strip()
        if not _same(got, A):
            raise StileError(f"{P} resolves to {got}, not {A}")
        after = _snapshot(m, p, P, index=os.path.join(A, "index"))
        if (after.head, after.status_v2) != (before.head, before.status_v2):
            raise StileError("verify failed: HEAD or status differ after the repair")
    except Exception as e:  # noqa: BLE001 - put every backed-up file back (by replace: Git hides .git files)
        for name, path in files.items():
            saved = _read_bytes(os.path.join(ctx.backup, name))
            if saved is not None and _read_bytes(path) != saved:
                _write_atomic(path, saved)
        ctx.record(step, "failed", str(e))
        return "failed", {"worktree": P, "step": str(step), "error": str(e)}
    ctx.id2 = os.path.basename(A)
    ctx.record(AdoptStep.DONE, "end")
    return "adopted", _adopted(ctx)


def _orphan(m: Machine, p: Placement, plan_: AdoptPlan) -> tuple[str, dict]:
    T, P, B = plan_.target_clone, plan_.worktree, plan_.branch or ""
    name = os.path.basename(os.path.normpath(P))
    ctx = _Ctx(plan_, _new_backup(T, f"orphan-{name}"))
    tmp_root = os.path.join(T, ".git", "stile-tmp")
    n = 0
    while os.path.exists(os.path.join(tmp_root, str(n))):
        n += 1
    tmp = os.path.join(tmp_root, str(n))
    gitfile = os.path.join(P, ".git")
    ctx.record(AdoptStep.ADMIN, "begin")
    admin = None
    try:
        os.makedirs(tmp)
        wt = os.path.join(tmp, name)
        _git(m, p, T, "worktree", "add", "--no-checkout", wt, B)
        admin = _local(_gitfile_target(_read(os.path.join(wt, ".git"))) or "", wt, p)
        if admin is None or not os.path.isdir(admin):
            raise StileError(f"worktree add made no admin directory for {wt}")
        ctx.id2 = os.path.basename(admin)
        _backup_file(gitfile, os.path.join(ctx.backup, "gitfile"))
        ctx.old_gitfile = _read(gitfile)
        ctx.record(AdoptStep.ADMIN, "gitfile-saved")
        # Both pointers written directly (step 4 without `git worktree repair`, which sweeps every registration).
        _write_atomic(gitfile, f"gitdir: {_fwd(admin)}\n".encode())
        _write_atomic(os.path.join(admin, "gitdir"), f"{_fwd(gitfile)}\n".encode())
        os.remove(os.path.join(wt, ".git"))
        _git(m, p, P, "reset", "-q")
        ctx.head = _rev(m, p, P, "HEAD")
    except Exception as e:  # noqa: BLE001 - put P/.git back and set the new registration aside
        saved = _read_bytes(os.path.join(ctx.backup, "gitfile"))
        if saved is not None and _read_bytes(gitfile) != saved:
            _write_atomic(gitfile, saved)
        if admin and os.path.isdir(admin):
            aside = os.path.join(T, ".git", "stile-rolled-back")
            os.makedirs(aside, exist_ok=True)
            os.rename(admin, os.path.join(aside, f"{os.path.basename(admin)}-{time.strftime('%Y%m%dT%H%M%S')}"))
        ctx.record(AdoptStep.ADMIN, "failed", str(e))
        return "failed", {"worktree": P, "step": "ADMIN", "error": str(e)}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    ctx.record(AdoptStep.DONE, "end")
    return "adopted", _adopted(ctx)


# ---- the batch ----

def windows_git_cmdlines() -> list[str] | None:
    """A1(c): the command lines of Windows' git.exe processes, one query per pass; None when Windows did not answer.
    powershell.exe by absolute path: L's PATH has no Windows directories (appendWindowsPath=false)."""
    query = "Get-CimInstance Win32_Process -Filter \"Name='git.exe'\" | % CommandLine"
    try:
        r = subprocess.run([POWERSHELL, "-NoProfile", "-c", query], capture_output=True, text=True,
                           timeout=60, stdin=subprocess.DEVNULL, **spawn.kw())
    except (OSError, subprocess.TimeoutExpired):
        return None
    return [line for line in r.stdout.splitlines() if line.strip()] if r.returncode == 0 else None


def _replan(m: Machine, p: Placement, pl: AdoptPlan) -> AdoptPlan:
    if pl.kind == "orphan":
        return plan_orphan(m, p, pl.worktree, branch=pl.branch or "", repo=pl.repo or None)
    return plan(m, p, pl.worktree, source=pl.source_clone, repo=pl.repo or None)


STUCK = "stuck"  # journal phase: recovery was refused; a person resolves it, then runs --clear-stuck


def _incomplete(rec: AdoptRecord) -> bool:
    if rec.step == AdoptStep.CHECK and rec.phase == "failed":
        return False  # CHECK changes nothing, so a failure there has nothing to finish or roll back
    return rec.kind in WSL_KINDS and rec.step != AdoptStep.DONE and rec.phase not in ("rolled_back", "skipped", STUCK)


def _stuck_entry(rec: AdoptRecord) -> dict:
    return {"worktree": rec.worktree, "admin_id": rec.admin_id, "step": str(rec.step), "error": rec.error}


def _recover(m: Machine, p: Placement, rec: AdoptRecord) -> tuple[str, dict]:
    """Finish A8, or roll back, an adoption a crash or a refusal left unfinished. Returns adopted, rolled_back, stuck
    (the rollback was refused: journalled so later runs skip it) or failed."""
    if _ORDER.index(rec.step) >= _ORDER.index(AdoptStep.RETIRE):
        return _run_steps(m, p, _Ctx.from_record(rec), [(AdoptStep.RETIRE, _retire)], resuming=True)
    try:
        rollback(rec, m=m, p=p)
    except Refused as e:
        stuck = _append(replace(rec, at=time.time(), phase=STUCK, error=f"rollback refused: {e}"))
        return STUCK, _stuck_entry(stuck)
    except Exception as e:  # noqa: BLE001
        return "failed", {"worktree": rec.worktree, "step": str(rec.step), "error": f"rollback: {e}"}
    return "rolled_back", {}


def _consistency(m: Machine, p: Placement, rec: AdoptRecord) -> str | None:
    """None when P/.git names exactly one of A and T's copy, that one's gitdir names P/.git back, and the other
    (if it is still there) does not claim P."""
    P, A, T, distro = rec.worktree, rec.source_admin or "", rec.target_clone or "", _distro(m)
    tadmin = os.path.join(T, ".git", "worktrees", rec.admin_id) if T and rec.admin_id else ""
    gitfile = os.path.join(P, ".git")

    def claims(admin: str) -> bool:
        back = _local((_read(os.path.join(admin, "gitdir")) or "").strip(), admin, p, distro)
        return back is not None and _same(back, gitfile)

    live = [x for x in (A, tadmin) if x and os.path.isdir(x) and _gitfile_names(gitfile, x, p)]
    if len(live) != 1:
        return f"{gitfile} names neither {A} nor {tadmin}"
    if not claims(live[0]):
        return f"{live[0]}/gitdir does not name {gitfile}"
    other = tadmin if live[0] == A else A
    if other and os.path.isdir(other) and claims(other):
        return f"{other} still claims {P}; move it aside first"
    return None


def clear_stuck(m: Machine, p: Placement, admin_id: str, *, repo: str | None = None) -> dict:
    """`--clear-stuck <admin-id>`: forget a stuck adoption, once a person has made both pointers and both admin
    directories agree. Only the journal entry is removed; nothing else is touched."""
    found = []
    for f in [m.repo(repo)] if repo else list(m.repos):
        for w, rec in read_journal(f.name).items():
            if rec.phase == STUCK and admin_id in (rec.admin_id, os.path.basename(rec.source_admin or "")):
                found.append((f.name, rec))
    if not found:
        raise Refused(f"no stuck adoption has admin id {admin_id}")
    if len(found) > 1:
        raise Refused(f"admin id {admin_id} is stuck in {', '.join(n for n, _ in found)}; give --repo")
    name, rec = found[0]
    with RepoLock(name):
        problem = _consistency(m, p, rec)
        if problem:
            raise Refused(f"{rec.worktree}: {problem}; it stays stuck")
        path = journal_path(name)
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()

        def other(line: str) -> bool:
            try:
                return not _same(json.loads(line).get("worktree", ""), rec.worktree)
            except (ValueError, AttributeError):
                return True

        _write_atomic(path, "".join(line + "\n" for line in lines if other(line)).encode())
    return {"cleared": {"worktree": rec.worktree, "admin_id": admin_id, "repo": name}}


def _one(m: Machine, p: Placement, pl: AdoptPlan, *, dry_run: bool, l_busy, cmdlines,
         journal: Callable[[str], dict[str, AdoptRecord]]) -> tuple[str, dict]:
    last = _last(journal(pl.repo), pl.worktree) if pl.repo else None
    if last is not None and last.step == AdoptStep.DONE and pl.skip is not None:
        return "skipped", {"worktree": pl.worktree, "reason": "already adopted"}
    if last is not None and _incomplete(last):  # only on a dry run: a real run recovered it first
        return "skipped", {"worktree": pl.worktree, "reason": f"interrupted at {last.step}; run again without "
                                                              f"--dry-run to resume"}
    if pl.skip is not None:
        return "skipped", {"worktree": pl.worktree, "reason": pl.skip}
    if pl.kind in WSL_KINDS:
        return _adopt_wsl(m, p, pl, dry_run=dry_run, l_busy=l_busy, cmdlines=cmdlines)
    if dry_run:
        return "planned", {"worktree": pl.worktree, "kind": pl.kind, "admin_id": pl.admin_id, "head": None,
                           "branch": pl.branch}
    return (_windows_repair if pl.kind == "windows-repair" else _orphan)(m, p, pl)


def adopt(m: Machine, p: Placement, plans: list[AdoptPlan], *, dry_run: bool, busy_retry: int,
          sleep: Callable[[float], None] = time.sleep, windows_busy: Callable[[], list[str] | None] | None = None,
          l_busy: Callable[[str], bool] | None = None, proc_root: str = "/proc") -> dict:
    """Adopt each planned worktree (spec 4.4.8 JSON). Busy ones are retried `busy_retry` more passes, 60 s apart.

    Fix round 1: the run holds each repo's adopt lock throughout (a second run is refused, exit 1), and first
    finishes or rolls back every adoption the journal shows unfinished, before any new one starts."""
    windows_busy = windows_busy or windows_git_cmdlines
    l_busy = l_busy or (lambda path: bool(worktrees._busy(path, proc_root, git_only=True)))
    out: dict = {"adopted": [], "skipped": [], "failed": [], "warnings": [], STUCK: []}
    if dry_run:
        out["planned"] = []
    pending, seen = [], set()
    for pl in plans:  # one adoption per folder, however often it is named
        key = os.path.normcase(os.path.normpath(pl.worktree))
        if key not in seen:
            seen.add(key)
            pending.append(pl)
    repos = sorted({pl.repo for pl in pending if pl.repo})
    with contextlib.ExitStack() as stack:
        for repo in repos if not dry_run else ():  # a dry run writes nothing, not even a lock file
            stack.enter_context(RepoLock(repo))
        recovered: dict[str, str] = {}
        for repo in repos:  # fix round 2: a stuck entry is reported on every run, and blocks nothing else
            for w, rec in read_journal(repo).items():
                if rec.phase == STUCK:
                    recovered[os.path.normcase(os.path.normpath(w))] = STUCK
                    out[STUCK].append(_stuck_entry(rec))
        pending = [pl for pl in pending if os.path.normcase(os.path.normpath(pl.worktree)) not in recovered]
        if not dry_run:
            for repo in repos:
                for w, rec in read_journal(repo).items():
                    if not _incomplete(rec):
                        continue
                    what, entry = _recover(m, p, rec)
                    recovered[os.path.normcase(os.path.normpath(w))] = what
                    if what != "rolled_back":
                        out["warnings"] += [{"worktree": w, "warning": x} for x in entry.pop("_warnings", [])]
                        out[what].append(entry)
            todo = []
            for pl in pending:
                what = recovered.get(os.path.normcase(os.path.normpath(pl.worktree)))
                if what == "rolled_back":
                    todo.append(_replan(m, p, pl))
                elif what is None:
                    todo.append(pl)
            pending = todo
        passes = 1 if dry_run else max(0, busy_retry) + 1  # a dry run plans and checks once
        for attempt in range(passes):
            if attempt:
                sleep(BUSY_RETRY_S)
                pending = [_replan(m, p, pl) for pl in pending]
            asked: list = []
            journals: dict[str, dict[str, AdoptRecord]] = {}

            def cmdlines() -> list[str] | None:
                if not asked:
                    asked.append(windows_busy())
                return asked[0]

            def journal(repo: str) -> dict[str, AdoptRecord]:
                # Read once per pass: a worktree's own earlier records are all that its resume needs.
                if repo not in journals:
                    journals[repo] = read_journal(repo)
                return journals[repo]

            busy = []
            for pl in pending:
                what, entry = _one(m, p, pl, dry_run=dry_run, l_busy=l_busy, cmdlines=cmdlines, journal=journal)
                if what == "busy":
                    busy.append(pl)
                    continue
                out["warnings"] += [{"worktree": pl.worktree, "warning": w} for w in entry.pop("_warnings", [])]
                out[what].append(entry)
            pending = busy
            if not pending:
                break
    out["skipped"] += [{"worktree": pl.worktree, "reason": "busy"} for pl in pending]
    out["inherited_config"] = []
    for repo in repos:  # N1: worktrees made with git worktree add from inside an adopted one
        try:
            clone = m.repo(repo).clone(m, p)
        except StileError:
            continue
        out["inherited_config"] += inherited_configs(clone)
    return out


# ---- CLI ----

def _default_source(m: Machine, p: Placement, facts: RepoFacts) -> str:
    """The other placement's clone of R as this placement sees it; on W, windows-repair works in W's own clone."""
    if p == "windows":
        return facts.clone(m, "windows")
    spelled = to_view(facts.clone(m, "windows"), "wsl", _distro(m))
    if spelled is None:
        raise Refused(f"{facts.name}: cannot name the Windows clone from WSL; give --from")
    return spelled


def _repo_of_path(m: Machine, p: Placement, path: str) -> RepoFacts | None:
    facts = m.repo_at(path, p)
    if facts is not None:
        return facts
    target = _gitfile_target(_read(os.path.join(path, ".git")))
    X = _local(target, path, p, _distro(m)) if target else None
    if X is None:
        return None
    clone = os.path.dirname(os.path.dirname(os.path.dirname(X)))
    for f in m.repos:
        for q in f.placements:
            c = to_view(f.clone(m, q), p, _distro(m))
            if c and _same(c, clone):
                return f
    return None


def _args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("paths", nargs="*")
    sub.add_argument("--repo")
    sub.add_argument("--all", action="store_true", dest="all")
    sub.add_argument("--orphan", action="store_true")
    sub.add_argument("--branch")
    sub.add_argument("--from", dest="source", metavar="CLONE")
    sub.add_argument("--dry-run", action="store_true", dest="dry_run")
    sub.add_argument("--busy-retry", type=int, default=0, dest="busy_retry", metavar="N")
    sub.add_argument("--clear-stuck", dest="clear_stuck", metavar="ADMIN_ID")


def _plans_for_all(m: Machine, p: Placement, facts: RepoFacts, source: str) -> list[AdoptPlan]:
    wanted = WSL_KINDS if p == "wsl" else ("windows-repair",)
    plans, seen = [], []
    root = os.path.join(source, ".git", "worktrees")
    for admin_id in sorted(os.listdir(root)) if os.path.isdir(root) else []:
        kind, _ = classify(source, admin_id, view=p, distro=_distro(m), keep=m.adopt_keep)
        if kind not in wanted:
            continue
        admin = os.path.join(root, admin_id)
        back = _local((_read(os.path.join(admin, "gitdir")) or "").strip(), admin, p, _distro(m))
        if back is None:
            continue
        P = os.path.dirname(back)
        seen.append(P)
        plans.append(plan(m, p, P, source=source, repo=facts.name))
    for w, rec in read_journal(facts.name).items():  # an adoption stopped in A8 is no longer registered in S
        if rec.step != AdoptStep.DONE and rec.phase not in ("rolled_back", "skipped") \
                and not any(_same(w, s) for s in seen):
            plans.append(plan(m, p, w, source=rec.source_clone or source, repo=facts.name))
    return plans


def cmd_worktree_adopt(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    if args.busy_retry < 0:
        raise Usage("--busy-retry takes a count of 0 or more")
    if args.clear_stuck:
        if args.paths or args.all or args.orphan or args.dry_run:
            raise Usage("--clear-stuck takes an admin id and, optionally, --repo R")
        res = clear_stuck(m, p, args.clear_stuck, repo=args.repo)
        if not args.json:
            c = res["cleared"]
            res["text"] = f"cleared\t{c['worktree']}\t{c['admin_id']}\n"
        return res
    if args.orphan:
        if not args.branch or len(args.paths) != 1 or args.all:
            raise Usage("--orphan takes --branch B and exactly one path")
        plans = [plan_orphan(m, p, args.paths[0], branch=args.branch, repo=args.repo)]
    elif args.all:
        if not args.repo or args.paths:
            raise Usage("--all takes --repo R and no paths")
        facts = m.repo(args.repo)
        plans = _plans_for_all(m, p, facts, args.source or _default_source(m, p, facts))
    else:
        if not args.paths:
            raise Usage("worktree adopt needs a path, --repo R --all, or --orphan --branch B <path>")
        plans = []
        for path in args.paths:
            facts = m.repo(args.repo) if args.repo else _repo_of_path(m, p, path)
            if facts is None:
                plans.append(_skip(path, "", "wsl-from-windows" if p == "wsl" else "windows-repair",
                                   args.source or "", "", "unknown repo"))
                continue
            plans.append(plan(m, p, path, source=args.source or _default_source(m, p, facts), repo=facts.name))
    res = adopt(m, p, plans, dry_run=args.dry_run, busy_retry=args.busy_retry)
    if res["failed"] or res[STUCK]:  # the report is printed first; then the run exits 1
        res["_exit"] = 1
    if not args.json:
        lines = [f"adopted\t{a['worktree']}\t{a['branch'] or '(detached)'}" for a in res["adopted"]]
        lines += [f"planned\t{a['worktree']}\t{a['kind']}" for a in res.get("planned", [])]
        lines += [f"skipped\t{s['worktree']}\t{s['reason']}" for s in res["skipped"]]
        lines += [f"failed\t{f['worktree']}\t{f['step']}\t{f['error']}" for f in res["failed"]]
        lines += [f"stuck\t{f['worktree']}\t{f['admin_id']}\t{f['error']}" for f in res[STUCK]]
        lines += [f"warning\t{w['worktree']}\t{w['warning']}" for w in res["warnings"]]
        lines += [f"inherited-config\t{c['clone']}\t{c['admin_id']}\t{c['problem']}" for c in res["inherited_config"]]
        res["text"] = "".join(line + "\n" for line in lines)
    return res


cli.register("worktree adopt", _args, cmd_worktree_adopt)
