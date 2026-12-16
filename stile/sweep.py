"""`stile worktree sweep`: remove finished, idle worktrees (and their local branches), one hourly pass (docs/worktrees.md).

This module decides nothing about safety. It picks candidates (finished and idle, below) and hands each to
`worktree_state`, the single owner of deletion (ADR 0002): `survey` and `verdict` with the `remove-branch` action, then
`remove(delete_branch=True)`, never forced and never rescued. Every refusal `stile worktree remove` has (dirty or untracked
work, unpushed commits, keep markers, the seed, the root clone, locks, busy processes, nested repos, ...) therefore applies.

A worktree is a candidate only when all of these hold:
- its repo does not set `auto_remove = false`, and main is merged on this placement or on origin (`merge` is `pr`, `direct` or `wsl`);
- it is a linked worktree under the repo's worktrees root, on a local branch that does not belong to the other placement;
- it is finished: for a `pr` repo, a pull request from the same branch was merged in the last 7 days and the worktree's HEAD is
  exactly that pull request's head commit (extra commits, or the branch name reused for a new PR, keep it; a closed,
  unmerged PR never counts); for a `direct` or `wsl` repo, its HEAD is an ancestor of origin/<main> after a fetch;
- it is idle: nothing under it and none of its git admin files changed for 2 h, and no process has it as cwd, executable,
  mapped file or open file (the same signals as `worktree trim`).
Without `--apply` nothing is removed. The hourly timer (`stile-worktree-cleanup.timer`) runs `sweep --apply`, then
`trim --auto --apply`.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import shutil
import subprocess
import time
from collections import Counter
from collections.abc import Callable

from . import autoclean, cli, gitx, placement, removal_log, spawn, trim, worktree_state, worktrees
from .errors import Refused, StileError, Usage
from .machine import Machine, Placement, RepoFacts
from .paths import paths_for

SWEEP_IDLE_S = 2 * 3600
PR_DAYS = 7
GH_LIMIT = 100
GH_TIMEOUT_S = 60
FETCH_TIMEOUT_S = 180
GH_FIELDS = "headRefName,headRefOid,mergedAt,number,baseRefName,isCrossRepository"
_SLUG = re.compile(r"github\.com[/:]([^/]+/[^/]+?)(?:\.git)?/?$")

GhMerged = Callable[..., "list[dict] | None"]  # (repo, clone, since, head=None) -> rows; raises Refused (or returns None) when gh could not say
Fetch = Callable[[Machine, Placement, RepoFacts, str], None]


_TOKEN = re.compile(r"\b(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]+")


def gh_merged(exe: str, repo: RepoFacts, clone: str, since: float, head: str | None = None) -> list[dict]:
    """The pull requests of `repo` merged since `since`, one call of the configured gh (`exe`, machine.toml `gh`; with `head`,
    only those from that branch: asked when the list of the whole repo was cut off at the limit). Raises Refused saying
    which way gh failed: could not start (with the PATH), timed out, exited non-zero (code and first stderr line), or garbled."""
    mo = _SLUG.search(repo.origin)
    if mo is None:
        raise Refused(f"origin {repo.origin!r} is not a GitHub remote")
    day = datetime.datetime.fromtimestamp(since, datetime.timezone.utc).strftime("%Y-%m-%d")
    try:
        r = subprocess.run([exe, "pr", "list", "-R", mo.group(1), "--state", "merged", "--search", f"merged:>={day}",
                            "--limit", str(GH_LIMIT), "--json", GH_FIELDS, *(["--head", head] if head else [])], cwd=clone, capture_output=True, text=True,
                           timeout=GH_TIMEOUT_S, stdin=subprocess.DEVNULL, check=False, **spawn.kw())
    except OSError as e:
        raise Refused(f"gh could not be run: {exe!r}: {e.strerror or e}; PATH={os.environ.get('PATH', '')} "
                      "(set gh for this placement in machine.toml, or put it on the PATH of the unit)") from e
    except subprocess.TimeoutExpired as e:
        raise Refused(f"gh timed out after {GH_TIMEOUT_S}s") from e
    if r.returncode != 0:
        first = _TOKEN.sub("<token>", ((r.stderr or "").strip().splitlines() or [""])[0])[:200]
        raise Refused(f"gh exited {r.returncode}: {first}")
    try:
        rows = json.loads(r.stdout or "[]")
    except ValueError as e:
        raise Refused("gh printed something that is not JSON") from e
    if not isinstance(rows, list):
        raise Refused("gh printed JSON that is not a list")
    return rows


def fetch_main(m: Machine, p: Placement, repo: RepoFacts, clone: str) -> None:
    """Bring origin/<main> up to date (only that remote-tracking ref); raises on any failure."""
    r = gitx.run_git(m, p, clone, "fetch", "--quiet", "--no-tags", "origin",
                     f"+refs/heads/{repo.main}:refs/remotes/origin/{repo.main}", check=False, timeout_s=FETCH_TIMEOUT_S)
    if r.code != 0 or r.timed_out:
        raise Refused(f"git fetch origin {repo.main} failed: {(r.err or 'timed out').strip()[:200]}")


def _row(repo: str, reg, status: str, code: str, reason: str, **more) -> dict:
    return {"repo": repo, "path": reg.path, "branch": reg.branch, "head": reg.head, "status": status, "code": code,
            "reason": reason, "pr": None, "bytes": 0, **more}


def _kept(repo: str, reg, code: str, reason: str) -> dict:
    return _row(repo, reg, "kept", code, reason)


def _finished_pr(reg, prs: list[dict], since: float) -> tuple[dict | None, str, str]:
    """(the merged pull request this worktree is the head of, or None; code; reason when None)."""
    mine = []
    for x in prs:
        if x.get("headRefName") != reg.branch or x.get("isCrossRepository") is True:
            continue
        merged = x.get("mergedAt")
        try:
            at = datetime.datetime.fromisoformat(str(merged).replace("Z", "+00:00")).timestamp()
        except ValueError:
            continue
        if at >= since:
            mine.append(x)
    for x in mine:
        if x.get("headRefOid") == reg.head:
            return x, "", ""
    if mine:
        n = ", ".join(f"#{x.get('number')}" for x in mine[:3])
        return None, "not-finished", (f"HEAD is not the head commit of the merged pull request {n} from this branch "
                                      "(extra commits since the merge, or the branch name was reused)")
    return None, "not-finished", f"no pull request from this branch was merged in the last {PR_DAYS} days"


def _has_own_work(m: Machine, p: Placement, r: RepoFacts, branch: str) -> bool:
    """False when the branch's reflog holds only its creation: a worktree made at origin/main for planned work is an ancestor of
    main too, but nothing finished. An empty or unreadable reflog is "no": it cannot show the branch ever had a commit."""
    out = gitx.run_git(m, p, r.clone(m, p), "reflog", "show", "--format=%gs", f"refs/heads/{branch}", check=False)
    if out.code != 0:
        return False
    return any(line.strip() and not line.startswith("branch: Created") for line in out.out.splitlines())


def _idle_refusal(wt: str, now: float, idle_s: float, proc_root: str) -> str | None:
    if (why := trim.busy_reason(wt, proc_root=proc_root)) is not None:
        return f"busy: {why}"
    last = worktree_state._last_activity(wt)  # the worktree's git admin files (HEAD, index, HEAD reflog)
    if last is not None and now - last < idle_s:
        return f"not idle: its git state changed {(now - last) / 3600:.1f} h ago (limit {idle_s / 3600:g} h)"
    if (hit := trim.recent_write(wt, now - idle_s)) is not None:
        return f"not idle: {os.path.relpath(hit, wt)} changed within {idle_s / 3600:g} h"
    return None


def _sweep_repo(m: Machine, p: Placement, r: RepoFacts, *, apply: bool, now: float, idle_s: float, proc_root: str, procs,
                fetch: Fetch, gh: GhMerged, errors: list[str], state: str) -> list[dict]:
    clone = worktrees._norm(r.clone(m, p))
    try:
        regs = worktrees.registrations(m, p, r)
    except Refused as e:
        errors.append(f"{r.name}: {e}")
        return []
    root = worktrees._norm(worktrees._worktree_root(m, p, r))
    linked = [x for x in regs if worktrees._norm(x.path) != clone]
    rows: list[dict] = []
    if not r.auto_remove:
        return [_kept(r.name, x, "opted-out", "the repo sets auto_remove = false") for x in linked]
    if r.merge not in ("pr", "direct", p):
        return [_kept(r.name, x, "main-elsewhere", f"main of {r.name} is merged on the {r.merge} placement; "
                      "this sweep cannot tell here whether a branch landed") for x in linked]
    if not linked:
        return []
    clone_path = r.clone(m, p)
    prs: list[dict] | None = None
    since = now - PR_DAYS * 86400
    main_ref = f"refs/remotes/origin/{r.main}"
    base: str | None = None
    try:
        if r.merge == "pr":
            prs = gh(r, clone_path, since)
            if prs is None:
                raise Refused("gh could not list the merged pull requests")
        else:
            fetch(m, p, r, clone_path)
            base = main_ref
            if gitx.run_git(m, p, clone_path, "rev-parse", "--verify", "--quiet", main_ref + "^{commit}", check=False).code != 0:
                raise Refused(f"{main_ref} does not exist")
    except (Refused, StileError) as e:
        errors.append(f"{r.name}: {e}")
        return [_kept(r.name, x, "not-looked-at", f"not looked at: {e}") for x in linked]
    gh_cache: dict = {}
    more = None
    if prs is not None:  # the one gh answer also serves the removal's own check of the pull request (worktree_state._pr_merged)
        cut = len(prs) >= GH_LIMIT  # a busy repo: more merged than gh listed, so a branch missing from it is asked about singly
        gh_cache[clone_path] = (prs, False)  # every candidate's branch is added below, so the removal asks gh nothing

        def more(branch: str) -> bool:  # noqa: F811
            if not cut or any(y.get("headRefName") == branch for y in prs):
                return True
            try:
                got = gh(r, clone_path, since, head=branch)
            except Refused:
                return False
            if got is None:
                return False
            prs.extend(got)
            return True
    other = placement.other(p)
    for x in linked:
        try:
            row = _one(m, p, r, x, root=root, since=since, now=now, idle_s=idle_s, proc_root=proc_root, procs=procs, prs=prs,
                       base=base, gh_cache=gh_cache, other=other, apply=apply, errors=errors, more=more)
        except Exception as e:  # noqa: BLE001 - one worktree's surprise never stops the run
            errors.append(f"{r.name}: {x.path}: {type(e).__name__}: {e}")
            row = _kept(r.name, x, "error", f"error {type(e).__name__}: {e}")
        if row["status"] == "removed":  # logged now, not at the end: a crash later cannot lose the record
            autoclean.log_entry(state, "sweep", {"kind": "sweep", "repo": row["repo"], "path": row["path"], "branch": row["branch"],
                                                 "pr": row["pr"], "bytes": row["bytes"]}, now=now)
        rows.append(row)
    return rows


def _one(m: Machine, p: Placement, r: RepoFacts, x, *, root: str, since: float, now: float, idle_s: float, proc_root: str,
         procs, prs, base, gh_cache: dict, other: str, apply: bool, errors: list[str], more) -> dict:
    wt = x.path
    pr = None
    if not worktrees._norm(wt).startswith(root + os.sep):
        return _kept(r.name, x, "outside-root", "not under the repo's worktrees root")
    if x.prunable or not os.path.isdir(wt):
        return _kept(r.name, x, "missing", "the folder is gone; `stile heal` owns a stale registration")
    if x.branch is None:
        return _kept(r.name, x, "detached", "a detached HEAD has no branch to match; not swept")
    if x.branch.startswith(f"{other}/"):
        return _kept(r.name, x, "other-placement", f"{x.branch} belongs to the {other} placement")
    if x.locked is not None:
        return _kept(r.name, x, "locked", f"locked by git ({x.locked})")
    if prs is not None:
        if not more(x.branch):
            errors.append(f"{r.name}: gh could not list the merged pull requests of {x.branch}")
            return _kept(r.name, x, "not-looked-at", "not looked at: gh could not answer for this branch")
        pr, code, why = _finished_pr(x, prs, since)
        if pr is None:
            return _kept(r.name, x, code, why)
    else:
        anc = gitx.run_git(m, p, r.clone(m, p), "merge-base", "--is-ancestor", x.head, base, check=False)
        if anc.code == 1:
            return _kept(r.name, x, "not-finished", f"HEAD is not in origin/{r.main}")
        if anc.code != 0:
            return _kept(r.name, x, "not-finished", f"git could not say whether HEAD is in origin/{r.main}")
        if not _has_own_work(m, p, r, x.branch):
            return _kept(r.name, x, "no-commits-yet", "no commits yet: the branch's reflog shows only its creation (a fresh worktree is not finished work)")
    if (why := _idle_refusal(wt, now, idle_s, proc_root)) is not None:
        return _kept(r.name, x, "busy" if why.startswith("busy") else "not-idle", why)
    number = pr.get("number") if pr else None
    try:
        st = worktree_state.survey(m, p, wt, procs=procs, landing=True, base=base, deep=prs is not None, merged=True,
                                   rescue_check=True, gh=gh_cache)
        v = worktree_state.verdict(st, "remove-branch")
    except StileError as e:
        return _kept(r.name, x, "unknown", f"could not be surveyed: {e}")
    if not v.may_remove:
        codes = ",".join(b.code for b in v.blockers)
        return _kept(r.name, x, f"blocked:{codes}", f"stile worktree remove would refuse: {v.blockers[0].detail}")
    size = removal_log.tree_bytes(wt)
    row = _row(r.name, x, "remove", "finished", "finished and idle" + (f" (pull request #{number} merged)" if number else
               f" (in origin/{r.main})"), pr=number, bytes=size)
    if not apply:
        return row
    try:
        out = worktree_state.remove(m, p, wt, force=False, rescue=False, proc_root=proc_root, busy_wait_s=0.0,
                                    delete_branch=True, base=base, deep=prs is not None, gh=gh_cache).branch_result or {}
    except Refused as e:  # RemovalRefused is one: it was removable a moment ago and no longer is
        return _kept(r.name, x, "refused", f"stile worktree remove refused it just now: {e}")
    except StileError as e:
        errors.append(f"{r.name}: {wt}: {e}")
        return {**row, "status": "failed", "code": "failed", "reason": str(e)}
    row["status"] = "removed"
    if "branch_deleted" in out:
        row["branch_deleted"] = True
    else:
        row["branch_deleted"] = False
        row["reason"] += f"; branch kept: {out.get('branch_reason')}"
    return row


def sweep(m: Machine, p: Placement, *, repo: str | None = None, apply: bool = False, state: str | None = None,
          now: float | None = None, idle_s: float = SWEEP_IDLE_S, proc_root: str = "/proc", fetch: Fetch = fetch_main,
          gh: GhMerged | None = None) -> dict:
    if p != "wsl":
        raise Refused("worktree sweep runs on the wsl placement only (it reads /proc; the Windows placement has no equivalent idle check yet)")
    if repo and repo not in {r.name for r in m.repos}:
        raise Usage(f"unknown repo {repo!r}")
    state = state or paths_for(p, os.environ).state
    now = time.time() if now is None else now
    exe = m.placements[p].gh
    gh = gh or (lambda r, clone, since, head=None: gh_merged(exe, r, clone, since, head))
    procs = worktree_state.ProcSnapshot(proc_root, once=True)
    errors: list[str] = []
    rows: list[dict] = []
    for r in m.repos:
        if (repo and r.name != repo) or p not in r.placements or not os.path.isdir(r.clone(m, p)):
            continue
        try:
            rows += _sweep_repo(m, p, r, apply=apply, now=now, idle_s=idle_s, proc_root=proc_root, procs=procs, fetch=fetch, gh=gh,
                                errors=errors, state=state)
        except Exception as e:  # noqa: BLE001 - one repo's surprise never stops the others
            errors.append(f"{r.name}: {type(e).__name__}: {e}")
    if apply:
        done = [{"kind": "sweep", "repo": x["repo"], "path": x["path"], "branch": x["branch"], "pr": x["pr"], "bytes": x["bytes"]}
                for x in rows if x["status"] == "removed"]
        autoclean.record(state, "sweep", done, now=now, stamp=not errors, logged=True)
    return {"schema": 1, "apply": apply, "worktrees": rows, "errors": errors}


def summary(rows: list[dict], apply: bool) -> list[str]:
    """One line per repo: how many go, and the reasons the rest stay."""
    out = []
    for name in dict.fromkeys(x["repo"] for x in rows):
        mine = [x for x in rows if x["repo"] == name]
        go = [x for x in mine if x["status"] in ("remove", "removed")]
        why = Counter(x["code"] for x in mine if x["status"] not in ("remove", "removed"))
        verb = "removed" if apply else "would remove"
        out.append(f"{name}: {verb} {len(go)} of {len(mine)}" + ("; kept: " + ", ".join(f"{n} {c}" for c, n in why.most_common()) if why else ""))
    return out


def _args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("--repo", help="only this repo's worktrees")
    sub.add_argument("--apply", action="store_true", help="remove (the default is a dry run that removes nothing)")


def cmd_sweep(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    payload = sweep(m, p, repo=args.repo, apply=bool(args.apply))
    rows = payload["worktrees"]
    lines = []
    for x in rows:
        tag = {"remove": "would remove", "removed": "removed"}.get(x["status"], x["status"])
        lines.append(f"{x['repo']}\t{x['path']}\t{x['branch']}\t{tag}\t{x['reason']}")
    lines += summary(rows, bool(args.apply))
    lines += [f"error: {e}" for e in payload["errors"]]
    if not args.apply:
        lines.append("dry run; --apply removes")
    payload["text"] = "\n".join(lines) + "\n"
    if payload["errors"]:
        payload["ok"] = False
        payload["error"] = {"kind": Refused.kind, "message": "; ".join(payload["errors"])[:500]}
        payload["_exit"] = Refused.exit_code
    return payload


cli.register("worktree sweep", _args, cmd_sweep)
