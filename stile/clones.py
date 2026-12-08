"""Clone configuration and main sync (spec 4.9.2 "Clone configuration" and 4.10.1)."""
from __future__ import annotations

import argparse
import os
from collections.abc import Callable

from . import cli, gitx, placement
from .errors import GitError, Refused, StileError
from .machine import Machine, Placement, RepoFacts

NO_PUSH = "NO_PUSH"
_ZERO = "0" * 40
BEHIND_NOTE = "origin behind or diverged"
AHEAD_NOTE = "local main is ahead of its source; left as it is"


def _clone(m: Machine, p: Placement, repo: RepoFacts) -> str:
    clone = repo.clone(m, p)
    if not placement.own_fs(clone, p):
        raise Refused(f"{repo.name}: clone {clone} is not on the {p} filesystem")
    return clone


class ConfigReadError(StileError):
    """`git config` failed for a reason other than the key being unset (a corrupt or unreadable config)."""


def bridge_remote_problems(m: Machine, p: Placement, repo: RepoFacts,
                           run: Callable[..., tuple[int, str, str]] | None = None) -> list[str]:
    """What is wrong with the clone's other-placement bridge remote (the D-R4 test); empty when it is right.

    A repo held on one placement only has no such remote. `run(*git_args)` returns (exit code, stdout, stderr) and
    defaults to running git in the clone; doctor passes its own runner. An unset key is exit 1; any other failure
    raises ConfigReadError rather than reading as unset."""
    if len(repo.placements) != 2:
        return []
    clone = repo.clone(m, p)
    peer = placement.other(p)

    def default_run(*args: str) -> tuple[int, str, str]:
        r = gitx.run_git(m, p, clone, *args, check=False)
        return r.code, r.out, r.err

    runner = run or default_run

    def get(key: str, all_: bool = False) -> list[str]:
        code, out, err = runner("config", "--get-all" if all_ else "--get", key)
        if code == 1:
            return []
        if code != 0:
            raise ConfigReadError(f"{repo.name}: cannot read git config {key} (exit {code}): {err.strip()[:200]}")
        return [ln.strip() for ln in out.splitlines() if ln.strip()]

    url, push, fetch = get(f"remote.{peer}.url"), get(f"remote.{peer}.pushurl"), get(f"remote.{peer}.fetch", True)
    want_url, want_spec = repo.bridge_url(m, peer), f"+refs/heads/*:refs/remotes/{peer}/*"
    problems = []
    if not url or url[0] != want_url:
        problems.append(f"url is {url[0] if url else 'unset'}, want {want_url}")
    if not push or push[0] != NO_PUSH:
        problems.append(f"pushurl is {push[0] if push else 'unset'}, want {NO_PUSH}")
    if want_spec not in fetch:
        problems.append(f"fetch refspec is {fetch or 'unset'}, want {want_spec}")
    return problems


def configure(m: Machine, p: Placement, repo: RepoFacts) -> list[str]:
    """Apply the bridge-remote configuration to the clone and return the git commands applied."""
    clone = _clone(m, p, repo)
    peer = placement.other(p)
    url = repo.bridge_url(m, peer)
    have = gitx.run_git(m, p, clone, "remote", "get-url", peer, check=False).code == 0
    steps: list[tuple[str, ...]] = [
        ("remote", "set-url", peer, url) if have else ("remote", "add", peer, url),
        ("remote", "set-url", "--push", peer, NO_PUSH),
        ("config", f"remote.{peer}.fetch", f"+refs/heads/*:refs/remotes/{peer}/*"),
        ("config", f"remote.{peer}.tagOpt", "--no-tags"),
        ("config", "pull.ff", "only"),
        ("config", "worktree.useRelativePaths", "false"),
    ]
    applied = []
    for step in steps:
        gitx.run_git(m, p, clone, *step)
        applied.append(" ".join(("git", "-C", clone, *step)))
    unset = ("config", "--unset-all", "gc.worktreePruneExpire")
    gitx.run_git(m, p, clone, *unset, check=False)  # exit 5 when unset
    applied.append(" ".join(("git", "-C", clone, *unset)))
    return applied


class MainMoved(Refused):
    """Main changed between reading old and updating it (a lost compare-and-swap)."""


def _main_checkouts(m: Machine, p: Placement, clone: str, main: str) -> list[str]:
    """Paths of every worktree (root included) that has refs/heads/<main> checked out."""
    out = gitx.run_git(m, p, clone, "worktree", "list", "--porcelain").out
    paths, cur = [], None
    for line in out.splitlines():
        if line.startswith("worktree "):
            cur = line[len("worktree "):]
        elif line == f"branch refs/heads/{main}" and cur is not None:
            paths.append(cur)
    return paths


def _same_path(a: str, b: str) -> bool:
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def check_no_foreign_main(m: Machine, p: Placement, repo: RepoFacts, main: str) -> list[str]:
    """Refuse when a worktree other than the clone's root has main checked out. Returns the holders (root only)."""
    clone = _clone(m, p, repo)
    holders = _main_checkouts(m, p, clone, main)
    foreign = [h for h in holders if not _same_path(h, clone)]
    if foreign:
        raise Refused(f"main is checked out in {foreign[0]}; detach it (stile will not fast-forward another worktree)")
    return holders


def fast_forward(m: Machine, p: Placement, repo: RepoFacts, main: str, new: str, old: str) -> None:
    """Move refs/heads/<main> from old to new, only when old is an ancestor of new and main still equals old.

    No worktree on main: compare-and-swap update-ref. The clone's clean root on main: merge --ff-only there, so its
    files follow. Any other worktree on main, or a dirty root on main: refused, and nothing is touched."""
    clone = _clone(m, p, repo)
    source = repo.main_source(p)
    ancestor = gitx.run_git(m, p, clone, "merge-base", "--is-ancestor", old, new, check=False)
    if ancestor.code != 0:
        raise Refused(f"local main diverged from {source}")
    holders = check_no_foreign_main(m, p, repo, main)
    if holders:  # the root
        if gitx.run_git(m, p, clone, "status", "--porcelain", "--untracked-files=no").out.strip():
            raise Refused("the clone's root checkout has changes; detach it")
        if _rev(m, p, clone, f"refs/heads/{main}") != old:
            raise MainMoved("main moved; run again")
        if gitx.run_git(m, p, clone, "merge", "--ff-only", new, check=False).code != 0:
            raise MainMoved("main moved; run again")
        return
    swap = gitx.run_git(m, p, clone, "update-ref", f"refs/heads/{main}", new, old, check=False)
    if swap.code != 0:  # main moved under us
        raise MainMoved("main moved; run again")


def _rev(m: Machine, p: Placement, clone: str, ref: str) -> str | None:
    r = gitx.run_git(m, p, clone, "rev-parse", "--verify", "--quiet", ref + "^{commit}", check=False)
    return r.out.strip() if r.code == 0 else None


def sync_main_report(m: Machine, p: Placement, repo: RepoFacts) -> tuple[str, str | None]:
    """Sync local main from its source. Returns (main sha, note); the note is set when main was left alone."""
    clone = _clone(m, p, repo)
    main = repo.main
    source = repo.main_source(p)
    spec = f"+refs/heads/{main}:refs/remotes/{source}/{main}"
    fetched = gitx.run_git(m, p, clone, "fetch", source, spec, check=False)
    if (fetched.code != 0 or fetched.timed_out) and source != "origin":
        # The bridge is down. Origin only ever holds what landed, so main may follow it when it is a fast-forward
        # of local main; anything else still needs the bridge.
        gitx.run_git(m, p, clone, "fetch", "origin", f"+refs/heads/{main}:refs/remotes/origin/{main}")
        o, cur = _rev(m, p, clone, f"refs/remotes/origin/{main}"), _rev(m, p, clone, f"refs/heads/{main}")
        if o is None or cur is None or gitx.run_git(m, p, clone, "merge-base", "--is-ancestor", cur, o,
                                                    check=False).code != 0:
            raise GitError(fetched)
        if cur != o:
            fast_forward(m, p, repo, main, o, cur)
        return o, BRIDGE_DOWN_NOTE
    if fetched.code != 0 or fetched.timed_out:
        raise GitError(fetched)
    new = _rev(m, p, clone, f"refs/remotes/{source}/{main}")
    old = _rev(m, p, clone, f"refs/heads/{main}")
    if new is None:
        raise Refused(f"{source} has no {main}")
    if old is None:
        gitx.run_git(m, p, clone, "update-ref", f"refs/heads/{main}", new, _ZERO)
        return new, None
    if old == new:
        return new, None
    merge_placement = repo.merge in ("windows", "wsl") and repo.merge == p
    if merge_placement:  # main moves by landing; origin only when it is ahead
        ahead = gitx.run_git(m, p, clone, "merge-base", "--is-ancestor", old, new, check=False).code == 0
        if not ahead:
            return old, BEHIND_NOTE
    if source == "origin" and gitx.run_git(m, p, clone, "merge-base", "--is-ancestor", new, old,
                                           check=False).code == 0:
        # e.g. main follows upstream while origin is a stale fork: nothing to sync. A main fed by the bridge that
        # is ahead holds commits made on main here, so it is resynced below like a diverged one.
        return old, AHEAD_NOTE
    if gitx.run_git(m, p, clone, "merge-base", "--is-ancestor", old, new, check=False).code != 0:
        if repo.merge == "direct":  # local main carries unpushed commits: never reset them away
            return old, DIRECT_DIVERGED_NOTE
        backup = resync_main(m, p, repo, main, new, old)
        return new, f"local main had diverged from {source}; reset to {source}/{main}, old main kept as {backup}"
    fast_forward(m, p, repo, main, new, old)
    return new, None


BRIDGE_DOWN_NOTE = ("the bridge did not answer; main followed origin/main instead (a fast-forward), so it may be ahead "
                    "of the other placement's main; when the bridge returns, main is reset to it and the old tip is "
                    "kept as stile/main-backup/<sha>")
DIRECT_DIVERGED_NOTE = "local main has commits origin lacks and origin has commits it lacks; left alone (rebase onto origin/main and push)"
BACKUP_PREFIX = "stile/main-backup/"


def resync_main(m: Machine, p: Placement, repo: RepoFacts, main: str, new: str, old: str) -> str:
    """Repair a local main that diverged from its source on a placement where main only follows that source.

    The old main is kept on a backup branch first, so nothing is lost; then main is set to new. A clean root on
    main is reset with --keep so its files follow; another worktree on main, or a dirty root, is refused untouched.
    Returns the backup branch name."""
    clone = _clone(m, p, repo)
    backup = f"{BACKUP_PREFIX}{old[:12]}"
    gitx.run_git(m, p, clone, "branch", "-f", backup, old)
    holders = check_no_foreign_main(m, p, repo, main)
    if holders:  # the root
        if gitx.run_git(m, p, clone, "status", "--porcelain", "--untracked-files=no").out.strip():
            raise Refused(f"local main diverged and the clone's root checkout has changes; detach it "
                          f"(old main is kept as {backup})")
        if _rev(m, p, clone, f"refs/heads/{main}") != old or \
                gitx.run_git(m, p, clone, "reset", "--keep", new, check=False).code != 0:
            raise MainMoved("main moved; run again")
        return backup
    if gitx.run_git(m, p, clone, "update-ref", f"refs/heads/{main}", new, old, check=False).code != 0:
        raise MainMoved("main moved; run again")
    return backup


def sync_main(m: Machine, p: Placement, repo: RepoFacts) -> str:
    return sync_main_report(m, p, repo)[0]


def _configure_args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("repo")


def _cmd_clone_configure(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    return {"repo": args.repo, "applied": configure(m, p, m.repo(args.repo))}


cli.register("clone-configure", _configure_args, _cmd_clone_configure)
