"""stile twin: detached worktrees at one commit on both placements (spec 4.11)."""
from __future__ import annotations

import argparse
import json
import re
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from . import cli, gitx, placement, removal_log, spawn, worktrees
from .errors import Refused, StileError, Unreachable
from .machine import Machine, Placement

_HEX = re.compile(r"^[0-9a-f]{7,40}$", re.I)
_OTHER_TIMEOUT_S = 300
# A twin is a build mirror of one pinned commit. Its own policy: `twin remove` accepts ignored files that are not on the
# build-output list; rolling back a twin this run just made also accepts what its hook left. Nothing else is
# overridden: edits in a twin, unpushed submodule commits, nested repos, busy, keep and refs still block.
REMOVE_ALLOW = frozenset({"ignored-files"})
ROLLBACK_ALLOW = REMOVE_ALLOW | {"dirty", "unknown-dirty"}


@dataclass(frozen=True, slots=True)
class TwinResult:
    repo: str
    sha: str
    ref: str
    paths: Mapping[Placement, str]

    def to_json(self) -> dict:
        return {"repo": self.repo, "sha": self.sha, "ref": self.ref, "paths": dict(self.paths)}


def twin_ref(sha: str) -> str:
    return f"refs/stile/twin/{sha[:12]}"


def _twin_path(m: Machine, p: Placement, repo, sha: str) -> str:
    return worktrees._join(p, worktrees._worktree_root(m, p, repo), f"twin-{sha[:12]}")


def _resolve(m: Machine, p: Placement, clone: str, ref: str) -> str:
    peer = placement.other(p)
    candidates = [ref] if ref.startswith("refs/") else [f"refs/heads/{ref}", f"refs/remotes/{ref}"]
    if _HEX.match(ref):
        candidates.append(ref)
    for c in candidates:
        if c.startswith("refs/remotes/") and not c.startswith(f"refs/remotes/{peer}/"):
            continue
        sha = worktrees._rev(m, p, clone, c)
        if sha:
            return sha
    raise Refused(f"cannot resolve {ref} (use refs/heads/<b>, <b>, {peer}/<b> or a sha)")


def _call_other(m: Machine, p: Placement, run_other: Callable | None, argv: list[str]) -> dict:
    full = placement.other_placement_argv(m, p, argv)
    run = run_other or subprocess.run
    try:
        if run is subprocess.run:
            res = run(full, capture_output=True, text=True, timeout=_OTHER_TIMEOUT_S, stdin=subprocess.DEVNULL,
                      **spawn.kw())
        else:
            res = run(full)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Unreachable(f"the other placement did not answer ({type(e).__name__}: {e})") from e
    if isinstance(res, dict):  # a cli.Relayed
        payload, code = dict(res), getattr(res, "exit_code", 0 if res.get("ok", True) else 6)
    else:
        code = res.returncode
        try:
            payload = json.loads(res.stdout)
        except (ValueError, TypeError):
            payload = None
        if not isinstance(payload, dict):
            raise Unreachable(f"the other placement gave no JSON (exit {code}): {(res.stderr or '')[:300]}")
    if code != 0 or payload.get("ok") is False:
        msg = (payload.get("error") or {}).get("message", f"exit {code}")
        if code == 5:
            raise Unreachable(msg)
        raise (Refused if code == 1 else StileError)(f"{placement.other(p)}: {msg}")
    return payload


def new_twin(m: Machine, p: Placement, repo: str, ref: str, *, run_other: Callable | None = None) -> TwinResult:
    facts = worktrees._facts(m, repo)
    peer = placement.other(p)
    clone = worktrees._own_clone(m, p, facts)
    sha = _resolve(m, p, clone, ref)
    name = twin_ref(sha)
    had_ref = worktrees._rev(m, p, clone, name) is not None
    own = None
    peer_created = False
    try:
        gitx.run_git(m, p, clone, "update-ref", name, sha)
        own = worktrees.new_worktree(m, p, facts, None, start=None, path=_twin_path(m, p, facts, sha), detach=sha)
        if own.hook_failed:  # the twin fails and rolls back both sides; nothing is left half-made
            raise Refused(f"{worktrees.REPO_HOOK} failed in the {p} twin: {own.hook}; the twin was rolled back")
        # One full ref with its own full destination, so the fetch's prune can touch nothing else.
        _call_other(m, p, run_other, ["fetch-other", facts.name, "--ref", name, "--dest", name, "--json"])
        other_path = _twin_path(m, peer, facts, sha)
        try:
            made = _call_other(m, p, run_other, ["worktree", "new", facts.name, "--detach", sha, "--path", other_path,
                                                 "--json"])
        except Refused as e:
            # A failed hook keeps the peer's worktree, so it must be undone with the rest.
            peer_created = worktrees.HOOK_KEPT in str(e)
            raise
        peer_created = made.get("created") is True
        if made.get("head") != sha:
            raise Refused(f"{peer}: the twin is at {made.get('head')}, not {sha}")
    except StileError as e:
        fresh = own is not None and own.created  # a rerun over an existing twin leaves it alone
        undo: list[Callable[[], object]] = []
        if peer_created:
            undo.append(lambda: _call_other(m, p, run_other,
                                            ["twin", "remove", facts.name, sha[:12], "--local", "--json"]))
        if fresh:
            undo.append(lambda: worktrees.remove_worktree(m, p, own.path, force=False, rescue_work=True, allow=ROLLBACK_ALLOW))
        if not had_ref:
            undo.append(lambda: gitx.run_git(m, p, clone, "update-ref", "-d", name, check=False))
        for step in undo:
            try:
                step()
            except Exception as extra:  # noqa: BLE001 - never mask the original error
                e.add_note(f"rollback step failed: {type(extra).__name__}: {extra}")
        raise
    return TwinResult(facts.name, sha, name, {p: own.path, peer: made["path"]})


def _key(m: Machine, p: Placement, repo, sha: str) -> str:
    """The twin's 12-character id for a full or abbreviated sha."""
    sha = sha.lower()
    if len(sha) >= 12:
        return sha[:12]
    clone = worktrees._own_clone(m, p, repo)
    out = gitx.run_git(m, p, clone, "for-each-ref", "--format=%(refname)", "refs/stile/twin/").out.split()
    hits = [r.rsplit("/", 1)[1] for r in out if r.rsplit("/", 1)[1].startswith(sha)]
    if len(hits) != 1:
        raise Refused(f"{sha} matches {len(hits)} twins here; give at least 12 characters of the sha")
    return hits[0]


def _remove_local(m: Machine, p: Placement, repo, sha: str) -> list[str]:
    clone = worktrees._own_clone(m, p, repo)
    path = _twin_path(m, p, repo, sha)
    removed: list[str] = []
    if any(worktrees._norm(r.path) == worktrees._norm(path) for r in worktrees.registrations(m, p, repo, clone)):
        worktrees.remove_worktree(m, p, path, force=False, rescue_work=True, allow=REMOVE_ALLOW)
        removed.append(path)
    name = twin_ref(sha)
    if worktrees._rev(m, p, clone, name) is not None:
        rec = removal_log.Record(p, "twin-ref", dict(path=name, repo=repo.name, head=worktrees._rev(m, p, clone, name))).begin()
        try:
            gitx.run_git(m, p, clone, "update-ref", "-d", name)
        except BaseException as e:
            rec.finish("failed", error=str(e)[:500])
            raise
        rec.finish("removed")
        removed.append(f"{p}:{name}")
    return removed


def remove_twin(m: Machine, p: Placement, repo: str, sha: str, *, run_other: Callable | None = None,
                local_only: bool = False) -> dict:
    facts = worktrees._facts(m, repo)
    if not _HEX.match(sha):
        raise Refused(f"{sha} is not a sha")
    sha = _key(m, p, facts, sha)
    removed = _remove_local(m, p, facts, sha)
    if not local_only:
        out = _call_other(m, p, run_other, ["twin", "remove", facts.name, sha, "--local", "--json"])
        removed += out.get("removed", [])
    return {"removed": removed}


def _new_args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("repo")
    sub.add_argument("ref")


def _remove_args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("repo")
    sub.add_argument("sha")
    sub.add_argument("--local", action="store_true", help=argparse.SUPPRESS)


def cmd_twin_new(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    res = new_twin(m, p, args.repo, args.ref).to_json()
    if not args.json:
        res["text"] = "".join(f"{k}: {v}\n" for k, v in res["paths"].items())
    return res


def cmd_twin_remove(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    return remove_twin(m, p, args.repo, args.sha, local_only=args.local)


cli.register("twin new", _new_args, cmd_twin_new)
cli.register("twin remove", _remove_args, cmd_twin_remove)
