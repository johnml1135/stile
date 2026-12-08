"""stile fetch-other: the only code path that writes refs/remotes/<other>/* (spec 4.4.9 and 4.11)."""
from __future__ import annotations

import argparse
import re
from dataclasses import dataclass, field

from . import cli, clones, gitx, placement
from .errors import GitError, Refused, Unreachable, Usage
from .machine import Machine, Placement, RepoFacts

_UNREACHABLE = re.compile(r"could not read from remote repository|unable to connect|connection (refused|timed out)"
                          r"|does not appear to be a git repository|could not resolve host|connect to .* failed",
                          re.I)
_KEEP_NAME = ("refs/stile/",)


@dataclass(frozen=True, slots=True)
class FetchResult:
    refs: dict[str, str] = field(default_factory=dict)
    main: str | None = None
    note: str | None = None


def _is_pattern(ref: str) -> bool:
    return ref.endswith("/*")


def _check_shape(ref: str) -> None:
    if not ref.startswith("refs/"):
        raise Usage(f"--ref must be a full ref or a pattern with one trailing /*: {ref}")
    body = ref[:-2] if _is_pattern(ref) else ref
    if "*" in body or not body.split("/", 1)[1:] or body.endswith("/"):
        raise Usage(f"--ref allows one trailing /* and no other wildcard: {ref}")


def _default_dest(other: str, ref: str) -> str:
    if ref.startswith("refs/heads/"):
        return f"refs/remotes/{other}/{ref[len('refs/heads/'):]}"
    if ref.startswith(_KEEP_NAME):
        return ref
    raise Usage(f"--ref {ref} has no default destination; give --dest")


def _check_dest(other: str, dest: str) -> None:
    """A destination must lie inside a namespace stile owns for fetched refs (spec 4.4.9, 4.11); prune then
    cannot reach local branches, tags or anything else."""
    pattern = _is_pattern(dest)
    body = dest[:-2] if pattern else dest
    if (not dest.startswith("refs/") or "*" in body or not body.split("/", 1)[1:] or body.endswith("/")
            or "//" in body or ".." in body):
        raise Usage(f"bad --dest: {dest}")
    allowed = (f"refs/remotes/{other}/", "refs/stile/")
    inside = any((body + "/").startswith(a) if pattern else (body.startswith(a) and len(body) > len(a))
                 for a in allowed)
    if not inside:
        raise Refused(f"--dest {dest} is outside refs/remotes/{other}/ and refs/stile/")


def _pairs(other: str, refs: list[str], dests: list[str] | None) -> list[tuple[str, str]]:
    if not refs:
        if dests:
            raise Usage("--dest needs --ref")
        return [("refs/heads/*", f"refs/remotes/{other}/*")]
    if dests is not None and len(dests) != len(refs):
        raise Usage("give one --dest for each --ref")
    pairs = []
    for i, ref in enumerate(refs):
        _check_shape(ref)
        dest = dests[i] if dests else _default_dest(other, ref)
        _check_dest(other, dest)
        if _is_pattern(dest) != _is_pattern(ref):
            raise Usage(f"--dest must be a pattern exactly when --ref is: {ref} -> {dest}")
        pairs.append((ref, dest))
    return pairs


def _check_remote(m: Machine, p: Placement, repo: RepoFacts, clone: str, other: str) -> None:
    want = repo.bridge_url(m, other)
    for flag, expected in ((None, want), ("--push", clones.NO_PUSH)):
        args = ("remote", "get-url", *((flag,) if flag else ()), other)
        r = gitx.run_git(m, p, clone, *args, check=False)
        got = r.out.strip()
        if r.code != 0 or got != expected:
            what = "pushurl" if flag else "url"
            raise Refused(f"{repo.name}: remote {other} {what} is {got or 'missing'}, machine.toml derives "
                          f"{expected}; run stile clone-configure {repo.name}")


def fetch_other(m: Machine, p: Placement, repo: RepoFacts, refs: list[str], main: bool,
                dests: list[str] | None = None) -> FetchResult:
    other = placement.other(p)
    clone = repo.clone(m, p)
    pairs = _pairs(other, list(refs), dests)
    _check_remote(m, p, repo, clone, other)
    for ref, dest in pairs:
        r = gitx.run_git(m, p, clone, "fetch", "--prune", "--no-tags", other, f"+{ref}:{dest}", check=False)
        if r.code != 0 or r.timed_out:
            if r.timed_out or _UNREACHABLE.search(r.err):
                raise Unreachable(f"{repo.name}: cannot reach {other} at {repo.bridge_url(m, other)}: "
                                  f"{r.err.strip()[:300]}")
            raise GitError(r)
    out: dict[str, str] = {}
    for _, dest in pairs:
        prefix = dest[:-1] if _is_pattern(dest) else dest
        listing = gitx.run_git(m, p, clone, "for-each-ref", "--format=%(refname) %(objectname)", prefix).out
        for line in listing.splitlines():
            name, _, sha = line.partition(" ")
            if name:
                out[name] = sha
    sha = note = None
    if main and repo.merge == other:
        sha, note = clones.sync_main_report(m, p, repo)
    return FetchResult(out, sha, note)


def _args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("repo")
    sub.add_argument("--ref", action="append", default=[], help="full ref or pattern with one trailing /*")
    sub.add_argument("--dest", action="append", default=None, help="destination, a pattern exactly when --ref is")
    sub.add_argument("--main", action="store_true", help="also fast-forward local main when the other is the merge placement")


def cmd_fetch_other(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    res = fetch_other(m, p, m.repo(args.repo), args.ref, args.main, args.dest)
    payload: dict = {"repo": args.repo, "refs": res.refs}
    if res.main is not None:
        payload["main"] = res.main
    if res.note:
        payload["note"] = res.note
    return payload


cli.register("fetch-other", _args, cmd_fetch_other)
