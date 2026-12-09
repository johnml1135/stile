"""stile land: fast-forward main on the merge placement to a reviewed branch (spec 4.4.18). Never pushes."""
from __future__ import annotations

import argparse
from dataclasses import dataclass

import sys

from . import cli, clones, fetch, gitx, placement
from .errors import Refused, Usage
from .machine import Machine, Placement, RepoFacts


@dataclass(frozen=True, slots=True)
class LandResult:
    repo: str
    placement: Placement
    main: str
    source_ref: str
    old: str
    new: str
    moved: bool
    note: str | None = None  # set when main followed origin because the bridge was down


def _before_update() -> None:
    """Test seam: runs between reading old and moving main."""


def _resolve(m: Machine, p: Placement, repo: RepoFacts, branch: str) -> str:
    other = placement.other(p)
    if branch.startswith(other + "/") and len(branch) > len(other) + 1:
        name = branch[len(other) + 1:]
        fetch.fetch_other(m, p, repo, [f"refs/heads/{name}"], main=False)
        return f"refs/remotes/{other}/{name}"
    if branch.startswith("refs/heads/") and len(branch) > len("refs/heads/"):
        return branch
    if not branch or branch.startswith(("refs/", "-")):
        raise Usage(f"not a branch name: {branch!r}; give <branch>, refs/heads/<branch> or {other}/<branch>")
    return f"refs/heads/{branch}"


def _rev(m: Machine, p: Placement, clone: str, ref: str, what: str) -> str:
    r = gitx.run_git(m, p, clone, "rev-parse", "--verify", "--quiet", ref + "^{commit}", check=False)
    if r.code != 0:
        raise Refused(f"{what} {ref} does not exist in {clone}")
    return r.out.strip()


def land(m: Machine, p: Placement, repo: RepoFacts, branch: str, *, dry_run: bool) -> LandResult:
    if repo.merge is None:
        raise Refused(f"{repo.name} declares no land route: " + (repo.manifest_error or "its origin/main has no .stile/manifest.toml with land.route")
                      + "; add it in the repo, then `stile manifest refresh " + repo.name + "`")
    if repo.merge == "pr":
        raise Refused(f"{repo.name} lands through pull requests on GitHub")
    if repo.merge == "direct":
        raise Refused(f"{repo.name} lands directly: commit on main (or fast-forward a branch into it) and "
                      "`git push origin main`; there is nothing to land")
    if repo.merge != p:
        raise Refused(f"{repo.name} lands on {repo.merge}; run `stile land` there")
    source = _resolve(m, p, repo, branch)
    _, sync_note = clones.sync_main_report(m, p, repo)
    note = sync_note if sync_note == clones.BRIDGE_DOWN_NOTE else None
    clone = repo.clone(m, p)
    main = repo.main
    main_ref = f"refs/heads/{main}"
    old = _rev(m, p, clone, main_ref, "main")
    new = _rev(m, p, clone, source, "branch")

    def result(moved: bool) -> LandResult:
        return LandResult(repo.name, p, main, source, old, new, moved, note)

    if new == old:
        return result(False)
    if gitx.run_git(m, p, clone, "merge-base", "--is-ancestor", old, new, check=False).code != 0:
        # Name the base and the gap: agents read a bare "rebase onto main" as a stale main here and retried.
        base = gitx.run_git(m, p, clone, "merge-base", old, new, check=False).out.strip()
        behind = gitx.run_git(m, p, clone, "rev-list", "--count", f"{base}..{old}", check=False).out.strip() \
            if base else "?"
        where = f" on {placement.other(p)}" if source.startswith("refs/remotes/") else ""
        raise Refused(f"{branch} is not a fast-forward of {main}: it is based on {base[:9] or 'no common commit'}, "
                      f"{behind} commit(s) behind {main} at {old[:9]} (already synced from its source). "
                      f"In its worktree{where}, rebase onto {old[:9]} (sync that clone's {main} first), "
                      f"re-run its gates, then land again")
    if dry_run:
        clones.check_no_foreign_main(m, p, repo, main)  # report the refusal a real run would hit
        return result(False)
    _before_update()
    clones.fast_forward(m, p, repo, main, new, old)  # CAS, or merge --ff-only in a clean root on main
    return result(_rev(m, p, clone, main_ref, "main") == new)


def _args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("repo")
    sub.add_argument("branch")
    sub.add_argument("--dry-run", action="store_true", dest="dry_run")


def cmd_land(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    r = land(m, p, m.repo(args.repo), args.branch, dry_run=args.dry_run)
    text = (f"{r.repo}: {r.main} {'would stay' if r.old == r.new else 'moves'} {r.old[:12]} -> {r.new[:12]}"
            if args.dry_run else
            f"{r.repo}: {r.main} {r.old[:12]} -> {r.new[:12]}" if r.moved else f"{r.repo}: {r.main} already at {r.new[:12]}")
    out = {"repo": r.repo, "placement": r.placement, "main": r.main, "source_ref": r.source_ref,
           "old": r.old, "new": r.new, "moved": r.moved, "dry_run": args.dry_run, "text": text}
    if r.note:
        print(f"stile: {r.note}", file=sys.stderr)
        out["note"] = r.note
    return out


cli.register("land", _args, cmd_land)
