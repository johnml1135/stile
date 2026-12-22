"""stile worktree new, list and remove (spec 4.4.5 to 4.4.7 and 4.10.2). Owns I1 and I3 at creation time."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import ntpath
import os
import sys
import posixpath
import re
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, replace
from typing import Literal

from . import cli, clones, gitx, placement, spawn
from .errors import GitError, MachineError, Refused, Usage
from .machine import Machine, Placement, RepoFacts
from .paths import paths_for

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


def _hook_env(p: Placement, repo: RepoFacts) -> dict[str, str]:
    """STILE_SEED_HELD: the seed shas a failed no-op check held back (docs/build-seeds.md); a restore script skips them."""
    from . import builds
    try:
        held = builds.held(paths_for(p, os.environ).state, repo.name)
    except MachineError:  # no HOME or LOCALAPPDATA: no state dir, so nothing was held
        held = []
    return {builds.HELD_ENV: ",".join(held)}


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


def _spawn_hook(script: str, path: str, env: dict[str, str] | None = None, prefix: tuple[str, ...] = ()) -> subprocess.CompletedProcess:
    """Runs sh on the script in its own session, so a timeout can kill the whole tree (pwsh, dotnet) and nothing keeps
    writing into the worktree afterwards. stdout and stderr are merged into one stream, in order."""
    posix = os.name == "posix"
    proc = subprocess.Popen([*prefix, "sh", script], cwd=path, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, errors="replace", start_new_session=posix,
                            env={**os.environ, **(env or {})}, **spawn.kw())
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


def _run_repo_hook(p: Placement, path: str, text: str | None, env: dict[str, str] | None = None,
                   prefix: tuple[str, ...] = ()) -> HookRun | None:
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
            proc = _spawn_hook(script, path, env, prefix)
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
                 reset_to_main: bool = False, hook_prefix: tuple[str, ...] = ()) -> NewResult:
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
    hook = _run_repo_hook(p, path, _repo_hook_text(m, p, clone, facts.main), _hook_env(p, facts), hook_prefix)
    if hook is None:
        return NewResult(facts.name, p, path, branch, sha, head, True, reuse=reuse, note=note)
    return NewResult(facts.name, p, path, branch, sha, head, True, hook.note, hook.failed,
                     hook.output if hook.failed else (), reuse, note)


def _status(m: Machine, p: Placement, path: str) -> list[str] | None:
    """One read of the safety status: an "XY name" record per change; None when git could not say. With -z a rename or
    copy is followed by its bare source name, which is dropped here: it is no record, whatever it looks like."""
    try:
        r = gitx.run_git(m, p, path, *gitx.STATUS_ALL, timeout_s=_DIRTY_TIMEOUT_S, check=False, raw=True,
                         env={"GIT_OPTIONAL_LOCKS": "0"})  # a read must not refresh the index (that resets the idle clock)
    except (GitError, subprocess.TimeoutExpired):
        return None
    if r.timed_out or r.code != 0:
        return None
    records: list[str] = []
    names = iter(os.fsdecode(r.raw).split("\0"))
    for rec in names:
        if rec:
            records.append(rec)
            if "R" in rec[:2] or "C" in rec[:2]:
                next(names, None)
    return records


def _count_dirty(m: Machine, p: Placement, path: str) -> int | None:
    records = _status(m, p, path)
    return None if records is None else len(records)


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


BUSY_WAIT_S = 10.0  # a pane just closed leaves its shell exiting for a moment; wait for it before refusing


def remove_worktree(m: Machine, p: Placement, path: str, *, force: bool, delete_branch: bool = False, rescue: bool = False,
                    proc_root: str = "/proc", busy_wait_s: float = BUSY_WAIT_S, sleep=time.sleep,
                    clock=time.monotonic, base: str | None = None, deep: bool = False,
                    allow: frozenset[str] = frozenset(), rescue_work: bool = False,
                    delete_data: frozenset[str] = frozenset()) -> dict:
    """Remove a worktree if worktree_state's verdict allows; with delete_branch also delete its branch when the
    "remove-branch" verdict says it has landed in `base` (default: the repo's default branch)."""
    from . import worktree_state
    return worktree_state.remove(m, p, path, force=force, rescue=rescue, proc_root=proc_root, busy_wait_s=busy_wait_s,
                                 sleep=sleep, clock=clock, delete_branch=delete_branch, base=base, deep=deep, allow=allow, rescue_work=rescue_work,
                                 delete_data=delete_data).to_json()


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
    sub.add_argument("--rescue", action="store_true",
                     help="a detached worktree holding commits on no branch, tag or remote: save them under "
                          "refs/stile/rescue/<name>-<sha12> before removing it; the work files too, in a commit "
                          "checked to hold every one (a file too big or unreadable to save refuses the removal)")
    sub.add_argument("--delete-branch", action="store_true", dest="delete_branch",
                     help="after removing, delete the branch only if it has landed in the base (merged, squash-merged, "
                          "rebased and merged, or with --deep a merged pull request); same verdict as "
                          "`worktree state --action remove-branch`")
    sub.add_argument("--delete-data", action="append", default=[], metavar="PATH", dest="delete_data",
                     help="let this one project-data file (*.motif.db, *.fwdata, *.sqlite, ...) go with the worktree, unsaved; "
                          "repeat it for each file. Without it a data file blocks the removal, with or without --force or "
                          "--rescue; PATH is relative to the worktree")
    sub.add_argument("--base", help="the ref the branch must have landed in (default: the repo's default branch)")
    sub.add_argument("--deep", action="store_true", help="also ask gh whether a pull request for the branch was merged")


def resolve_user_path(p: Placement, path: str) -> str:
    """A path as typed by a caller, made absolute against the caller's cwd on a POSIX placement. Without this a relative
    or ~ path fails own_fs and is wrongly reported as belonging to the other placement."""
    if p == "wsl":
        return os.path.abspath(os.path.expanduser(path))
    return path


def cmd_worktree_remove(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    out = remove_worktree(m, p, resolve_user_path(p, args.path), force=bool(args.force), delete_branch=bool(args.delete_branch),
                          rescue=bool(args.rescue), base=args.base, deep=bool(args.deep),
                          delete_data=frozenset(args.delete_data))
    if args.delete_branch and not args.json:
        if "branch_deleted" in out:
            note = f"deleted branch {out['branch_deleted']} ({out.get('branch_note', 'fully merged into main')})"
        else:
            note = f"kept branch {out['branch_kept']}: {out['branch_reason']}"
        out["text"] = f"removed: {out['removed']}\n{note}\n"
    elif out.get("branch_note") and not args.json:
        out["text"] = f"removed: {out['removed']}\n{out['branch_note']}\n"
    if (fr := out.get("files_rescued")) and not args.json:
        out["text"] = out.get("text", f"removed: {out['removed']}\n") + (
            f"saved {fr['count']} file(s) at {fr['ref']}; the commit's tree was checked to hold every one\n")
    return out


def _state_args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("paths", nargs="*", metavar="path")
    sub.add_argument("--repo", help="every worktree of this repo")
    sub.add_argument("--all", action="store_true", help="every worktree of every repo with a clone on this placement")
    sub.add_argument("--base", help="the ref to measure landing against (default: the repo's default branch); "
                     "with --action remove-branch the branch must have landed in it")
    sub.add_argument("--action", choices=("remove", "remove-branch"), default="remove",
                     help="remove-branch: may the worktree go and its branch be deleted too (refused unless landed)")
    sub.add_argument("--deep", action="store_true", help="also ask gh whether a pull request for the branch was merged")


def _die_cleanly_on_signal() -> None:
    """A SIGTERM or SIGINT mid-survey must never leave a caller an empty stdout that reads as a bad document: say why on
    stderr and exit non-zero (143 / 130) at once, with stdout untouched. (A SIGKILL cannot be caught; its stdout is empty too, and
    the non-zero exit says so.) The caches are saved by their atexit hooks and by their periodic saves."""
    if threading.current_thread() is not threading.main_thread():
        return

    def stop(signum, frame):
        print(f"stile: worktree state interrupted by signal {signum}; no answer", file=sys.stderr)
        from . import worktree_state
        worktree_state.save_caches()
        os._exit(128 + signum)  # not sys.exit: the pool would wait for every git call in flight

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, stop)


def cmd_worktree_state(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    from . import worktree_state
    if sum(map(bool, (args.paths, args.repo, args.all))) != 1:
        raise Usage("give paths, or --repo R, or --all (one of them)")
    _die_cleanly_on_signal()
    from . import admit
    deferred = admit.scan_deferral(m, p) if args.deep else None  # the gh look-ups wait for a quieter machine; verdicts stay fail-closed
    procs = worktree_state.ProcSnapshot(once=True) if p == "wsl" else None
    sv = worktree_state.Survey(m, p, procs, landing=args.base is not None or args.action == "remove-branch",
                               base=args.base, deep=bool(args.deep) and not deferred, merged=True, budget_s=worktree_state.STATE_BUDGET_S,
                               cache_path=os.path.join(paths_for(p, os.environ).state, "landed.json"))
    if args.paths:
        paths = [resolve_user_path(p, x) for x in args.paths]
    else:
        if args.repo and args.repo not in {f.name for f in m.repos}:
            raise Usage(f"unknown repo {args.repo!r}")
        paths = [path for _, path in sv.all_paths(args.repo)]
    def one(path: str):
        # A row not started when the budget is spent is read without the slow status/submodule scans: its dirty facts stay
        # unknown and its landing unknown, so the verdict blocks it (fail closed) rather than the survey hanging.
        st = sv.state(path, work=not sv.over_budget())
        v = worktree_state.verdict(st, args.action)
        if worktree_state.verdict(st, args.action, force=True, rescue=True).may_remove and st.exists and not st.main_checkout:
            # the one more read a removable (or rescue-forceable) worktree needs: could a rescue hold its work files?
            # Rows already refused for another reason skip it; past the survey's time budget it answers unknown.
            unsave, embedded, hid, pdata = sv.at_risk(st.repo, path)
            st = replace(st, unsaveable=unsave, hidden_changes=hid, project_data=pdata,
                         nested_repos=tuple(dict.fromkeys(st.nested_repos + embedded)))
            v = worktree_state.verdict(st, args.action)
        return worktree_state.state_json(st, v)

    if len(paths) > 1:  # read what every state shares once, then the worktrees side by side (git does the waiting)
        sv.warm()
        with ThreadPoolExecutor(worktree_state.pool_size()) as pool:
            rows = list(pool.map(one, paths))
    else:
        rows = [one(path) for path in paths]
    payload: dict = {"schema": 1, "worktrees": rows}
    if deferred:
        payload["deep_deferred"] = deferred
    if not args.json:
        payload["text"] = "".join(
            f"{r['path']}\t{'may-remove' if r['verdict']['may_remove'] else 'blocked'}\t"
            f"{','.join(b['code'] for b in r['verdict']['blockers'])}"
            + "".join(f"\t{x['path']}: {x['rule']} {x['pattern']!r} ({x['effect']})" for x in r["rules"]) + "\n" for r in rows)
        if deferred:
            payload["text"] += f"stile: --deep skipped (pull-request look-ups deferred): {deferred}\n"
    return payload


cli.register("worktree state", _state_args, cmd_worktree_state, read_only=True)
cli.register("worktree new", _new_args, cmd_worktree_new)
cli.register("worktree list", _list_args, cmd_worktree_list, read_only=True)
cli.register("worktree remove", _remove_args, cmd_worktree_remove)
