"""stile worktree new, list and remove (spec 4.4.5 to 4.4.7 and 4.10.2). Owns I1 and I3 at creation time."""
from __future__ import annotations

import argparse
import ntpath
import os
import sys
import posixpath
import re
import signal
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass
from typing import Literal

from . import cli, clones, gitx, placement, spawn
from .errors import GitError, Refused, Usage
from .machine import Machine, Placement, RepoFacts

Mode = Literal["new", "existing", "detached"]
_DIRTY_TIMEOUT_S = 60


@dataclass(frozen=True, slots=True)
class WorktreeRow:
    repo: str
    placement: Placement
    path: str
    branch: str | None
    head: str
    locked: str | None
    prunable: bool
    dirty: int | None

    def to_json(self) -> dict:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class NewResult:
    repo: str
    placement: Placement
    path: str
    branch: str | None
    start: str
    head: str
    created: bool
    hook: str | None = None
    hook_failed: bool = False
    hook_output: tuple[str, ...] = ()
    reuse: dict | None = None  # set when the branch already existed: branch, sha, behind, unique, reset
    note: str | None = None  # set when main followed origin because the bridge was down

    def to_json(self) -> dict:
        d = asdict(self)
        if d["reuse"] is None:
            del d["reuse"]
        else:
            d["reuse"]["message"] = reuse_message(self.reuse)
        if d["hook"] is None:
            del d["hook"]
        if d["note"] is None:
            del d["note"]
        if not d["hook_failed"]:  # a result without a failed hook keeps its old shape
            del d["hook_failed"], d["hook_output"]
        else:
            d["hook_output"] = list(d["hook_output"])
        return d


def _n(n: int, word: str = "commit") -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def _content_in_main(m: Machine, p: Placement, clone: str, main_sha: str, tip: str) -> bool:
    """True when merging `tip` into main would change nothing (a squash-merged branch): the merge tree equals main's."""
    r = gitx.run_git(m, p, clone, "merge-tree", "--write-tree", main_sha, tip, check=False)
    if r.code != 0 or not r.out.strip():
        return False
    tree = gitx.run_git(m, p, clone, "rev-parse", "--verify", "--quiet", main_sha + "^{tree}", check=False)
    return tree.code == 0 and r.out.split()[0] == tree.out.strip()


def reuse_message(r: dict) -> str:
    counts = f"{_n(r['behind'])} behind main, {_n(r['unique'])} not on main"
    if r.get("reset"):
        why = "content already in main (squash-merged)" if r.get("squashed") else "no commit was lost"
        return f"reset existing branch {r['branch']} from {r['sha'][:8]} to main ({counts}); {why}"
    return f"reused existing branch {r['branch']} at {r['sha'][:8]}, {counts}"


def worktree_name(branch: str) -> str:
    return branch.replace("/", "-")


def _facts(m: Machine, repo: str | RepoFacts) -> RepoFacts:
    return repo if isinstance(repo, RepoFacts) else m.repo(repo)


def _join(p: Placement, *parts: str) -> str:
    return (ntpath if p == "windows" else posixpath).join(*parts)


def _norm(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


def _own_clone(m: Machine, p: Placement, repo: RepoFacts) -> str:
    clone = repo.clone(m, p)
    if p not in repo.placements or not placement.own_fs(clone, p) or not os.path.isdir(clone):
        raise Refused(f"{repo.name} has no clone on the {p} placement")
    return clone


def _worktree_root(m: Machine, p: Placement, repo: RepoFacts) -> str:
    return repo.worktrees.get(p) or _join(p, m.placements[p].repos_root, f"{repo.name}.worktrees")


def registrations(m: Machine, p: Placement, repo: RepoFacts, clone: str | None = None) -> list[WorktreeRow]:
    clone = clone or _own_clone(m, p, repo)
    out = gitx.run_git(m, p, clone, "worktree", "list", "--porcelain", "-z").out
    rows: list[WorktreeRow] = []
    cur: dict = {}

    def flush() -> None:
        if cur.get("path"):
            rows.append(WorktreeRow(repo.name, p, cur["path"], cur.get("branch"), cur.get("head", ""),
                                    cur.get("locked"), "prunable" in cur, None))
        cur.clear()

    for item in out.split("\0"):
        if not item:
            flush()
            continue
        key, _, val = item.partition(" ")
        if key == "worktree":
            flush()
            cur["path"] = val
        elif key == "HEAD":
            cur["head"] = val
        elif key == "branch":
            cur["branch"] = val[len("refs/heads/"):] if val.startswith("refs/heads/") else val
        elif key == "locked":
            cur["locked"] = val or "locked"
        elif key == "prunable":
            cur["prunable"] = True
    flush()
    return rows


def _rev(m: Machine, p: Placement, clone: str, ref: str) -> str | None:
    r = gitx.run_git(m, p, clone, "rev-parse", "--verify", "--quiet", ref + "^{commit}", check=False)
    return r.out.strip() if r.code == 0 and r.out.strip() else None


REPO_HOOK = ".stile/on-worktree-new"


def _repo_hook_text(m: Machine, p: Placement, clone: str, main: str) -> str | None:
    """The hook script as committed on the repo's default branch; never the new worktree's own branch."""
    shown = gitx.run_git(m, p, clone, "show", f"refs/heads/{main}:{REPO_HOOK}", check=False)
    return shown.out if shown.code == 0 and shown.out.strip() else None


HOOK_TIMEOUT_S = 300
HOOK_OUTPUT_LINES = 10
HOOK_KEPT = "the worktree is kept at"


@dataclass(frozen=True, slots=True)
class HookRun:
    """How `.stile/on-worktree-new` ended: `note` is the one-line summary; `output` the last lines it printed."""
    note: str
    failed: bool
    output: tuple[str, ...] = ()


class _HookTimeout(Exception):
    def __init__(self, output: str) -> None:
        super().__init__("hook timed out")
        self.output = output


def _spawn_hook(script: str, path: str) -> subprocess.CompletedProcess:
    """Runs sh on the script in its own session, so a timeout can kill the whole tree (pwsh, dotnet) and nothing keeps
    writing into the worktree afterwards. stdout and stderr are merged into one stream, in order."""
    posix = os.name == "posix"
    proc = subprocess.Popen(["sh", script], cwd=path, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, errors="replace", start_new_session=posix, **spawn.kw())
    try:
        out, _ = proc.communicate(timeout=HOOK_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        if posix:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        else:
            proc.kill()
        out, _ = proc.communicate()
        raise _HookTimeout(out or "") from None
    return subprocess.CompletedProcess(proc.args, proc.returncode, out or "", "")


def _run_repo_hook(p: Placement, path: str, text: str | None) -> HookRun | None:
    """Runs the default branch's .stile/on-worktree-new with sh in a worktree just created.

    A non-zero exit, a timeout (300 s) or a launch error is a failure: the caller reports it and exits non-zero, and the
    worktree is kept. Returns None when there is no hook or the placement is windows.
    """
    if p == "windows" or text is None:
        return None
    try:
        with tempfile.TemporaryDirectory(prefix="stile-hook-") as tmp:
            script = os.path.join(tmp, "on-worktree-new.sh")
            with open(script, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
            proc = _spawn_hook(script, path)
    except _HookTimeout as e:
        lines = tuple(e.output.strip().splitlines()[-HOOK_OUTPUT_LINES:])
        return HookRun(f"failed (timeout after {HOOK_TIMEOUT_S} s; its process group was killed)", True, lines)
    except OSError as e:
        return HookRun(f"failed: {e}", True)
    lines = (proc.stdout + proc.stderr).strip().splitlines()
    note = lines[-1] if lines else ""
    if proc.returncode == 0:
        return HookRun(f"ok: {note}", False, tuple(lines[-HOOK_OUTPUT_LINES:]))
    return HookRun(f"failed ({proc.returncode}): {note}", True, tuple(lines[-HOOK_OUTPUT_LINES:]))


def new_worktree(m: Machine, p: Placement, repo: str | RepoFacts, branch: str | None, *, start: str | None,
                 path: str | None, detach: str | None, mode: Mode | None = None,
                 reset_to_main: bool = False) -> NewResult:
    facts = _facts(m, repo)
    clone = _own_clone(m, p, facts)
    branch, start, detach = branch or None, start or None, detach or None
    if detach:
        if branch:
            raise Usage("--detach and a branch are exclusive")
        if mode not in (None, "detached"):
            raise Usage(f"--detach needs mode detached, not {mode}")
        mode, start = "detached", detach
    elif mode == "detached" or (mode is None and not branch):
        if branch:
            raise Usage("mode detached takes no branch")
        mode = "detached"
        if not start:
            raise Usage("a detached worktree needs --start (or --detach SHA)")
    elif not branch:
        raise Usage(f"mode {mode} needs a branch")
    if reset_to_main and (mode == "detached" or mode == "new"):
        raise Usage("--reset-to-main applies to an existing branch (mode existing)")
    if mode != "detached":
        check = gitx.run_git(m, p, clone, "check-ref-format", f"refs/heads/{branch}", check=False)
        if check.code != 0 or branch.startswith("-"):
            raise Usage(f"bad branch name: {branch}")
    if path is not None and not placement.own_fs(path, p):
        raise Refused(f"{path} is not on the {p} filesystem; a clone registers only its own placement's "
                      f"worktrees (I1)")

    main_sha, sync_note = clones.sync_main_report(m, p, facts)
    note = sync_note if sync_note == clones.BRIDGE_DOWN_NOTE else None
    peer = placement.other(p)
    local = _rev(m, p, clone, f"refs/heads/{branch}") if branch else None
    if branch and local is None and _rev(m, p, clone, f"refs/remotes/{peer}/{branch}"):
        raise Refused(f"branch {branch} belongs to {peer}; for a read-only checkout run `stile twin new "
                      f"{facts.name} {peer}/{branch}`")
    if mode == "detached":
        sha = _rev(m, p, clone, start)
        if sha is None:
            raise Refused(f"{facts.name}: cannot resolve {start}")
        default_name = f"detached-{sha[:12]}"
    else:
        if mode is None:
            mode = "existing" if local else "new"
        if mode == "existing":
            if local is None:
                raise Refused(f"{facts.name}: branch {branch} does not exist")
            sha = local
        else:
            sha = _rev(m, p, clone, start or main_sha)
            if sha is None:
                raise Refused(f"{facts.name}: cannot resolve {start}")
        default_name = worktree_name(branch)
    path = path or _join(p, _worktree_root(m, p, facts), default_name)
    if not placement.own_fs(path, p):
        raise Refused(f"{path} is not on the {p} filesystem (I1)")

    regs = registrations(m, p, facts, clone)
    mine = next((r for r in regs if _norm(r.path) == _norm(path)), None)
    if mine is not None:
        same = (mine.branch == branch) if branch else (mine.branch is None and mine.head == sha)
        if same:
            return NewResult(facts.name, p, path, branch, sha, mine.head, False, note=note)
        raise Refused(f"{path} is already a worktree of "
                      f"{mine.branch or 'a detached head at ' + mine.head[:12]}")
    if os.path.exists(path):
        raise Refused(f"{path} already exists and is not a worktree of this {'branch' if branch else 'head'}")
    if branch:
        busy = next((r for r in regs if r.branch == branch), None)
        if busy is not None:
            raise Refused(f"branch {branch} is already checked out at {busy.path}")
        if mode == "new" and local is not None:
            raise Refused(f"branch {branch} already exists; use mode existing")
    reuse = None
    if mode == "existing" and local is not None:
        behind = int(gitx.run_git(m, p, clone, "rev-list", "--count", f"{local}..{main_sha}").out.strip())
        unique = int(gitx.run_git(m, p, clone, "rev-list", "--count", f"{main_sha}..{local}").out.strip())
        squashed = bool(unique) and _content_in_main(m, p, clone, main_sha, local)
        reuse = {"branch": branch, "sha": local, "behind": behind, "unique": unique, "reset": False,
                 "squashed": squashed}
        if reset_to_main:
            if unique and not squashed:
                raise Refused(f"--reset-to-main refused: branch {branch} has {_n(unique)} not on main "
                              f"(it is {behind} behind); resetting would lose them. Use a new branch name, "
                              f"or merge or rebase it yourself")
            reuse["reset"] = True
            sha = main_sha
        elif (unique == 0 and behind > 0) or squashed:
            state = ("content already in main (squash-merged)" if squashed
                     else "0 commits not on main")
            raise Refused(f"branch {branch} already exists at {local[:8]}, {_n(behind)} behind main and with "
                          f"{_n(unique)} not on main ({state}): a leftover. Use a new branch name, or pass --reset-to-main "
                          f"to fast-forward it to main (lossless, nothing is unique to it)")
    elif reset_to_main and local is None:
        raise Refused(f"--reset-to-main: branch {branch} does not exist; nothing to reset")
    argv = {"new": ("worktree", "add", "-b", branch or "", path, sha),
            "existing": ("worktree", "add", path, branch or ""),
            "detached": ("worktree", "add", "--detach", path, sha)}[mode]
    if reuse is not None and reuse["reset"]:
        gitx.run_git(m, p, clone, "branch", "-f", branch, main_sha)  # a fast-forward: nothing is unique to it
    gitx.run_git(m, p, clone, *argv)
    head = gitx.run_git(m, p, path, "rev-parse", "HEAD").out.strip()
    hook = _run_repo_hook(p, path, _repo_hook_text(m, p, clone, facts.main))
    if hook is None:
        return NewResult(facts.name, p, path, branch, sha, head, True, reuse=reuse, note=note)
    return NewResult(facts.name, p, path, branch, sha, head, True, hook.note, hook.failed,
                     hook.output if hook.failed else (), reuse, note)


def _count_dirty(m: Machine, p: Placement, path: str) -> int | None:
    try:
        r = gitx.run_git(m, p, path, "status", "--porcelain=v1", "-z", timeout_s=_DIRTY_TIMEOUT_S, check=False)
    except (GitError, subprocess.TimeoutExpired):
        return None
    if r.timed_out or r.code != 0:
        return None
    recs = [x for x in r.out.split("\0") if x]
    count = i = 0
    while i < len(recs):
        count += 1
        if "R" in recs[i][:2] or "C" in recs[i][:2]:
            i += 1  # a rename or copy carries its source as the next record
        i += 1
    return count


def list_worktrees(m: Machine, p: Placement, repo: str | None, *, dirty: bool) -> list[WorktreeRow]:
    facts = [m.repo(repo)] if repo else [r for r in m.repos if p in r.placements]
    rows: list[WorktreeRow] = []
    for f in facts:
        clone = f.clone(m, p)
        if not os.path.isdir(clone):
            if repo:
                raise Refused(f"{f.name} has no clone on the {p} placement")
            continue
        for r in registrations(m, p, f, clone):
            d = None
            if dirty and not r.prunable and os.path.isdir(r.path):
                d = _count_dirty(m, p, r.path)
            rows.append(WorktreeRow(r.repo, p, r.path, r.branch, r.head, r.locked, r.prunable, d))
    return rows


def _busy(path: str, proc_root: str, *, git_only: bool = False) -> list[str]:
    """Pids with their cwd inside `path`, from a /proc scan. With git_only (adopt's A1 test, spec 4.10.4) only
    processes whose comm is git count, and such a process also counts when its command line names `path`."""
    base = _norm(path)
    found = []
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return found
    for pid in entries:
        if not pid.isdigit():
            continue
        if git_only:
            try:
                with open(os.path.join(proc_root, pid, "comm"), "rb") as f:
                    if f.read().strip() != b"git":
                        continue
                with open(os.path.join(proc_root, pid, "cmdline"), "rb") as f:
                    args = [a.decode("utf-8", "replace") for a in f.read().split(b"\0") if a]
            except OSError:
                continue
            if any(path.rstrip("/\\") in a for a in args):
                found.append(pid)
                continue
        try:
            cwd = os.readlink(os.path.join(proc_root, pid, "cwd")).removeprefix("\\\\?\\")
        except OSError:
            continue
        c = _norm(cwd)
        if c == base or c.startswith(base.rstrip(os.sep) + os.sep):
            found.append(pid)
    return found


KEEP_ROOT_FILE = ".herdr-keep-build"  # same markers herdr's buildout.py defines; stile cannot import herdr
KEEP_FILE = ".keep"
BUILD_NAMES = {"bin", "obj", "Obj", "Bin", "Bld", "Output", "packages", "artifacts", "TestResults", "target",
               "node_modules", ".venv", ".tmp", "dist", "build", "__pycache__", ".pytest_cache", ".mypy_cache"}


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


def _files_in_use(path: str, proc_root: str) -> list[str]:
    """Pids whose running exe or mapped file lies under `path` (a binary in bin/ with its cwd elsewhere). Processes
    whose exe/maps cannot be read (other users', non-dumpable) are skipped, as in herdr's procs.py."""
    base = _norm(path).rstrip(os.sep) + os.sep
    found = []
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return found

    def under(p: str) -> bool:
        p = p.removesuffix(" (deleted)")
        return _norm(p).startswith(base)
    for pid in entries:
        if not pid.isdigit() or int(pid) == os.getpid():
            continue
        try:
            if under(os.readlink(os.path.join(proc_root, pid, "exe"))):
                found.append(pid)
                continue
        except OSError:
            pass
        try:
            with open(os.path.join(proc_root, pid, "maps"), errors="replace") as f:
                if any(len(parts) == 6 and parts[5].startswith("/") and under(parts[5])
                       for parts in (line.rstrip("\n").split(None, 5) for line in f)):
                    found.append(pid)
        except OSError:
            pass
    return found


BUSY_WAIT_S = 10.0  # a pane just closed leaves its shell exiting for a moment; wait for it before refusing


def _wait_not_busy(path: str, proc_root: str, wait_s: float, sleep, clock) -> list[str]:
    """Pids still inside `path` after waiting up to `wait_s` for them to leave (polling every half second)."""
    deadline = clock() + wait_s
    pids = _busy(path, proc_root)
    while pids and clock() < deadline:
        sleep(0.5)
        pids = _busy(path, proc_root)
    return pids


def _wait_files_free(path: str, proc_root: str, wait_s: float, sleep, clock) -> list[str]:
    deadline = clock() + wait_s
    pids = _files_in_use(path, proc_root)
    while pids and clock() < deadline:
        sleep(0.5)
        pids = _files_in_use(path, proc_root)
    return pids


def _submodule_paths(m: Machine, p: Placement, path: str) -> list[str] | None:
    """Initialised submodules under the worktree (recursive), relative to it; None when git could not say."""
    try:
        r = gitx.run_git(m, p, path, "submodule", "status", "--recursive", timeout_s=_DIRTY_TIMEOUT_S, check=False)
    except (GitError, subprocess.TimeoutExpired):
        return None
    if r.timed_out or r.code != 0:
        return None
    paths = []
    for line in r.out.splitlines():
        if not line.strip() or line[0] == "-":  # "-" is registered but not initialised: nothing there to lose
            continue
        fields = line[1:].split(" ", 2)
        if len(fields) >= 2:
            paths.append(fields[1])
    return paths


def _submodule_unsafe(m: Machine, p: Placement, path: str, subs: list[str]) -> str | None:
    """The first submodule with uncommitted or unpushed work, as a refusal reason; None when all are clean."""
    for sub in subs:
        d = _count_dirty(m, p, os.path.join(path, sub))
        if d is None:
            return f"submodule {sub} of {path}: could not tell whether it is dirty; use --force to remove it anyway"
        if d:
            return f"submodule {sub} of {path} has {d} uncommitted change(s); use --force to remove it anyway"
        try:
            r = gitx.run_git(m, p, os.path.join(path, sub), "rev-list", "--count", "HEAD", "--branches", "--not",
                             "--remotes", timeout_s=_DIRTY_TIMEOUT_S, check=False)
        except (GitError, subprocess.TimeoutExpired):
            r = None
        if r is None or r.timed_out or r.code != 0 or not r.out.strip().isdigit():
            return f"submodule {sub} of {path}: could not tell whether it has unpushed commits; use --force to remove it anyway"
        if int(r.out.strip()):
            return (f"submodule {sub} of {path} has {r.out.strip()} unpushed commit(s) (on no remote); "
                    "push them or use --force to remove it anyway")
    return None


def _delete_merged_branch(m: Machine, p: Placement, f: RepoFacts, branch: str) -> dict:
    """git branch -d semantics (never -D): delete only a branch fully merged into main; else say why and keep it."""
    clone = f.clone(m, p)
    if branch == f.main:
        return {"branch_kept": branch, "branch_reason": f"{branch} is the default branch"}
    main = _rev(m, p, clone, f"refs/heads/{f.main}")
    tip = _rev(m, p, clone, f"refs/heads/{branch}")
    if tip is None:
        return {"branch_kept": branch, "branch_reason": "the branch no longer exists"}
    if main is None:
        return {"branch_kept": branch, "branch_reason": f"local {f.main} not found; cannot tell if merged"}
    elsewhere = next((r for r in registrations(m, p, f, clone) if r.branch == branch), None)
    if elsewhere is not None:
        return {"branch_kept": branch, "branch_reason": f"branch is checked out at {elsewhere.path}"}
    unique = int(gitx.run_git(m, p, clone, "rev-list", "--count", f"{main}..{tip}").out.strip())
    if unique:
        if _content_in_main(m, p, clone, main, tip):
            r = gitx.run_git(m, p, clone, "branch", "-D", branch, check=False)  # -d refuses a squash-merged branch
            if r.code != 0:
                return {"branch_kept": branch, "branch_reason": f"git branch -D refused: {(r.err or r.out).strip()}"}
            return {"branch_deleted": branch, "branch_note": "content already in main (squash-merged)"}
        return {"branch_kept": branch, "branch_reason": f"not fully merged into {f.main}: {_n(unique)} not on {f.main}"}
    r = gitx.run_git(m, p, clone, "branch", "-d", branch, check=False)
    if r.code != 0:
        return {"branch_kept": branch, "branch_reason": f"git branch -d refused: {(r.err or r.out).strip()}"}
    return {"branch_deleted": branch}


def remove_worktree(m: Machine, p: Placement, path: str, *, force: bool, delete_branch: bool = False, proc_root: str = "/proc",
                    busy_wait_s: float = BUSY_WAIT_S, sleep=time.sleep, clock=time.monotonic) -> dict:
    if not placement.own_fs(path, p):
        peer = placement.other(p)
        raise Refused(f"{path} belongs to the {peer} placement; run this on {peer}")
    found = None
    for f in m.repos:
        if p not in f.placements or not os.path.isdir(f.clone(m, p)):
            continue
        for r in registrations(m, p, f):
            if _norm(r.path) == _norm(path):
                found = (f, r)
    if found is None:
        raise Refused(f"{path} is not registered in any {p} clone")
    f, row = found
    marker = _keep_marker(path)
    if marker:
        raise Refused(f"{path} has {marker} (its build output is meant to stay); delete the marker first to remove it")
    if p == "wsl":
        pids = _wait_files_free(path, proc_root, busy_wait_s, sleep, clock)
        if pids:
            raise Refused(f"{path} is busy: process {', '.join(pids[:5])} is running an executable or mapped file "
                          f"under it (still there after {busy_wait_s:g} s)")
        pids = _wait_not_busy(path, proc_root, busy_wait_s, sleep, clock)
        if pids:
            raise Refused(f"{path} is busy: process {', '.join(pids[:5])} has its cwd inside it "
                          f"(still there after {busy_wait_s:g} s)")
    has_subs = False
    if not force and os.path.isdir(path):
        subs = _submodule_paths(m, p, path)
        if subs is None:
            raise Refused(f"{path}: could not list its submodules; use --force to remove it anyway")
        why = _submodule_unsafe(m, p, path, subs)
        if why:
            raise Refused(why)
        has_subs = bool(subs)
    if not force:
        d = _count_dirty(m, p, path) if os.path.isdir(path) else 0
        if d is None:
            raise Refused(f"{path}: could not tell whether it is dirty; use --force to remove it anyway")
        if d:
            raise Refused(f"{path} has {d} uncommitted change(s); use --force to remove it anyway")
    # git refuses any worktree holding a submodule without --force; the checks above already proved it clean.
    args = ("worktree", "remove", *(("--force",) if force or has_subs else ()), path)
    gitx.run_git(m, p, f.clone(m, p), *args)
    out = {"removed": path, "branch": row.branch, "head": row.head}
    if delete_branch:
        if row.branch is None:
            out.update(branch_kept=None, branch_reason="detached worktree; there is no branch")
        else:
            out.update(_delete_merged_branch(m, p, f, row.branch))
    return out


# ---- CLI ----

def _new_args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("repo")
    sub.add_argument("branch", nargs="?")
    sub.add_argument("--branch", dest="branch_opt", default=None)
    sub.add_argument("--start")
    sub.add_argument("--path")
    sub.add_argument("--detach", metavar="SHA")
    sub.add_argument("--mode", choices=("new", "existing", "detached"))
    sub.add_argument("--reset-to-main", action="store_true", dest="reset_to_main",
                     help="fast-forward an existing leftover branch (no commits that are not on main) to main; "
                          "refused when the branch has commits not on main")


def cmd_worktree_new(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    branch = args.branch_opt if args.branch_opt is not None else args.branch
    path = None if args.path is None else resolve_user_path(p, args.path)
    res = new_worktree(m, p, args.repo, branch, start=args.start, path=path, detach=args.detach,
                       mode=args.mode, reset_to_main=bool(args.reset_to_main))
    payload = res.to_json()
    if res.note:
        print(f"stile: {res.note}", file=sys.stderr)
    if not args.json:
        what = "created" if res.created else "already present"
        if res.reuse:
            what = f"{what} ({reuse_message(res.reuse)})"
        payload["text"] = f"{what}: {res.branch or 'detached ' + res.head[:12]}\n{res.path}\n"
        if res.hook_failed:
            lines = "".join(f"  {line}\n" for line in res.hook_output)
            payload["text"] = (f"{what}: {res.branch or 'detached ' + res.head[:12]}\n{REPO_HOOK} output (last lines):\n{lines}"
                               f"stile: {REPO_HOOK} FAILED, {res.hook}. The worktree was created and is kept; "
                               f"fix the cause and rerun the hook by hand there, or remove it.\n"
                               f"{res.path}\n")
        elif res.hook:
            payload["text"] += f"{REPO_HOOK}: {res.hook}\n"
    if res.hook_failed:
        # The worktree exists, so the result keeps its fields; ok is false and the exit code is 1 so no caller proceeds as if all went well.
        payload["ok"] = False
        payload["error"] = {"kind": Refused.kind, "message": f"{REPO_HOOK} failed: {res.hook}; {HOOK_KEPT} {res.path}"}
        payload["_exit"] = Refused.exit_code
    return payload


def _list_args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("repo", nargs="?")
    sub.add_argument("--dirty", action="store_true")


def cmd_worktree_list(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    rows = list_worktrees(m, p, args.repo, dirty=args.dirty)
    payload: dict = {"worktrees": [r.to_json() for r in rows]}
    if not args.json:
        payload["text"] = "".join(
            f"{r.repo}\t{r.path}\t{r.branch or '(detached)'}\t{r.head[:12]}"
            + ("" if r.dirty is None else f"\tdirty={r.dirty}") + "\n" for r in rows)
    return payload


def _remove_args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("path")
    sub.add_argument("--force", action="store_true")
    sub.add_argument("--delete-branch", action="store_true", dest="delete_branch",
                     help="after removing, delete the branch only if fully merged into main (git branch -d)")


def resolve_user_path(p: Placement, path: str) -> str:
    """A path as typed by a caller, made absolute against the caller's cwd on a POSIX placement. Without this a relative
    or ~ path fails own_fs and is wrongly reported as belonging to the other placement."""
    if p == "wsl":
        return os.path.abspath(os.path.expanduser(path))
    return path


def cmd_worktree_remove(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    out = remove_worktree(m, p, resolve_user_path(p, args.path), force=bool(args.force), delete_branch=bool(args.delete_branch))
    if args.delete_branch and not args.json:
        if "branch_deleted" in out:
            note = f"deleted branch {out['branch_deleted']} ({out.get('branch_note', 'fully merged into main')})"
        else:
            note = f"kept branch {out['branch_kept']}: {out['branch_reason']}"
        out["text"] = f"removed: {out['removed']}\n{note}\n"
    return out


cli.register("worktree new", _new_args, cmd_worktree_new)
cli.register("worktree list", _list_args, cmd_worktree_list, read_only=True)
cli.register("worktree remove", _remove_args, cmd_worktree_remove)
