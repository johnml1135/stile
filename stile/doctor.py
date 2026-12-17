"""stile doctor: the machine and repo checks (spec 4.8, D-X1..D-X7 and D-R2..D-R8).

A check is `def check_<id>(m, p, ctx) -> CheckResult | list[CheckResult] | None` and is registered in CHECKS with a
scope: "machine" (one answer about the PC), "each" (one answer per running placement, reported under it), "repo"
(one answer per repo and placement), or a placement name (a Task 12 check that runs only there). Every read goes
through the DoctorCtx, so tests inject fakes and no check touches a real repo or disk.
"""
from __future__ import annotations

import argparse
import json
import ntpath
import os
import posixpath
import re
import shutil
import subprocess
import queue
import threading
import time
from concurrent.futures import Future
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any, NamedTuple

from . import __version__, cli, clones, confine, gitx, placement, spawn
from .errors import StileError, Usage
from . import paths as paths_mod
from .guard import state as guard_state
from .machine import PLACEMENTS, Machine, Placement, RepoFacts, digest_of

STATUSES = ("ok", "warn", "fail", "unknown")
TWIN_MAX_AGE_S = 3 * 86400
ROOT_BEHIND_MAX_COMMITS = 50
NO_PUSH = "NO_PUSH"
_SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "target", "obj"}
_MAX_DEPTH = 5
_GH_HELPER = re.compile(r"(^|[\s!/\\])gh(\.exe)?(?=[\s'\"]|$)")


@dataclass(frozen=True, slots=True)
class CheckResult:
    id: str
    placement: str  # Placement | "machine"
    status: str  # ok | warn | fail | unknown
    summary: str
    detail: Mapping[str, object] = field(default_factory=dict)
    fix: str | None = None

    def to_json(self) -> dict:
        return {"id": self.id, "placement": self.placement, "status": self.status, "summary": self.summary,
                "detail": dict(self.detail), "fix": self.fix}


class Proc(NamedTuple):
    code: int
    out: str
    err: str


@dataclass(frozen=True, slots=True)
class DoctorCtx:
    run: Callable[..., Proc]  # (argv, timeout_s=60) -> Proc; never raises
    read_file: Callable[[str], bytes | None]
    now: Callable[[], float]
    other_doctor: Callable[[], dict] | None  # the other placement's `doctor --json`; None when run with --local
    env: Mapping[str, str]
    listdir: Callable[[str], list[str]]
    find_clones: Callable[[str, str], list[str]]  # (repos_root, placement) -> clone paths, nested included
    mtime: Callable[[str], float | None]
    exists: Callable[[str], bool]
    guard_status: Callable[[], dict | None] = lambda: None
    agents_notify_failures: Callable[[], dict] = lambda: {}  # targets the last agents notice could not reach
    agents_survey: Callable[[], dict | None] = lambda: None  # `stile agents` result; None = not asked (tests) or unreadable
    repo_machine_path: str | None = None  # the tracked copy named by placements.windows.machine_source (read on W)
    # Host-check fakes (doctor_hosts.py). See that module's docstring for each contract.
    registry: Callable[[str], dict | None] = lambda key: None
    systemctl: Callable[[list[str]], str] = lambda args: ""
    probe: Callable[[str, int], bool] = lambda host, port: False
    powershell: Callable[[str], str] = lambda cmd: ""
    which: Callable[[str], str | None] = lambda name: None  # an executable on PATH (D-M2)
    proc_reader: Any = None  # a ProcReader (agentscope.py); None = D-S2 is not asked (tests)
    late: frozenset = frozenset()  # check ids that wait on a background prefetch: run after the others, reported in place
    # One run's shared git reads: (kind, clone) -> Future of a Proc. Filled by the first reader or the prefetch pool.
    git_facts: dict = field(default_factory=dict)
    git_lock: Any = field(default_factory=threading.Lock)


# ---- helpers -------------------------------------------------------------------------------------------------

def _mod(p: str):
    return ntpath if p == "windows" else posixpath


def _res(id: str, where: str, status: str, summary: str, fix: str | None = None, **detail) -> CheckResult:
    return CheckResult(id, where, status, summary, detail, fix)


def _git(ctx: DoctorCtx, m: Machine, p: Placement, clone: str, *args: str) -> Proc:
    return ctx.run([gitx.real_git(m, p), "-C", clone, *args], 60.0)


_FACT_ARGS = {"config": ("config", "--list", "-z", "--includes"),
              "refs": ("for-each-ref", "--format=%(objectname) %(refname)", "refs/heads", "refs/remotes"),
              "worktrees": ("worktree", "list", "--porcelain")}
# which shared git read each repo check needs, so run_checks can start them together before the checks need them
_FACTS_NEEDED = {"D-R2": ("config",), "D-R4": ("config",), "D-R5": ("config", "refs"),
                 "D-R6": ("config", "worktrees"), "D-R7": ("worktrees",), "D-R8": ("refs",),
                 "D-R10": ("refs", "worktrees")}
_GIT_POOL = {"windows": 8, "wsl": 4}  # process start dominates on Windows; WSL honours the load


def _fact(ctx: DoctorCtx, m: Machine, p: Placement, clone: str, kind: str) -> Proc:
    """One local git read of a clone (config list, branch refs or worktree list), run once per doctor run.

    Whoever asks first runs it; the others wait for that answer. Never touches the network."""
    key = (kind, clone)
    with ctx.git_lock:
        fut = ctx.git_facts.get(key)
        mine = fut is None
        if mine:
            fut = ctx.git_facts[key] = Future()
    if mine:
        try:
            fut.set_result(_git(ctx, m, p, clone, *_FACT_ARGS[kind]))
        except BaseException as e:  # noqa: BLE001 - re-raised to every reader of this fact
            fut.set_exception(e)
    return fut.result()


def _start_facts(ctx: DoctorCtx, m: Machine, p: Placement, ids: set[str]) -> None:
    """Start the shared git reads of every clone that the selected repo checks need, on a few daemon threads.

    git on Windows is bound by process start, so the reads of different repos and kinds overlap. The threads are
    daemons, so a hung git cannot hold the interpreter at exit; a check that needs a fact still waits for it."""
    wanted = sorted({(k, r.clone(m, p)) for i in ids for k in _FACTS_NEEDED.get(i, ()) for r in _repos_here(m, p)
                     if ctx.exists(r.clone(m, p))})
    if not wanted:
        return
    todo: queue.SimpleQueue = queue.SimpleQueue()
    for item in wanted:
        todo.put(item)

    def work() -> None:
        while True:
            try:
                kind, clone = todo.get_nowait()
            except queue.Empty:
                return
            try:
                _fact(ctx, m, p, clone, kind)
            except Exception:  # noqa: BLE001 - stored in the fact's Future for its readers
                pass

    for n in range(min(_GIT_POOL[p], len(wanted))):
        threading.Thread(target=work, name=f"doctor-git-{n}", daemon=True).start()


def _config_map(ctx: DoctorCtx, m: Machine, p: Placement, clone: str) -> tuple[Proc, list[tuple[str, str]]]:
    r = _fact(ctx, m, p, clone, "config")
    entries = []
    if r.code == 0:
        for item in r.out.split("\0"):
            if not item:
                continue
            k, _, v = item.partition("\n")
            entries.append((_config_key(k), v))
    return r, entries


def _config_key(key: str) -> str:
    """git's list spelling of a key: section and variable lowercased, subsection as written."""
    head, dot, tail = key.partition(".")
    if "." in tail:
        sub, _, var = tail.rpartition(".")
        return f"{head.lower()}.{sub}.{var.lower()}"
    return f"{head.lower()}{dot}{tail.lower()}"


def _config_get(ctx: DoctorCtx, m: Machine, p: Placement, clone: str, key: str, all_: bool) -> Proc:
    """What `git -C clone config --get[-all] key` answers, read from the shared config list."""
    r, entries = _config_map(ctx, m, p, clone)
    if r.code != 0:
        return Proc(r.code, "", r.err)
    values = [v for k, v in entries if k == _config_key(key)]
    if not values:
        return Proc(1, "", "")
    return Proc(0, "".join(v + "\n" for v in (values if all_ else values[-1:])), "")


def _config(ctx: DoctorCtx, m: Machine, p: Placement, clone: str, key: str, *, all_: bool = False) -> list[str] | None:
    r = _config_get(ctx, m, p, clone, key, all_)
    return [ln.strip() for ln in r.out.splitlines() if ln.strip()] if r.code == 0 else None


def _refs(ctx: DoctorCtx, m: Machine, p: Placement, clone: str) -> dict[str, str]:
    """{full refname: commit} for the local branches and remote-tracking branches of a clone."""
    out = {}
    for line in _fact(ctx, m, p, clone, "refs").out.splitlines():
        sha, _, name = line.partition(" ")
        if name:
            out[name] = sha
    return out


def _worktree_listing(ctx: DoctorCtx, m: Machine, p: Placement, clone: str) -> str:
    return _fact(ctx, m, p, clone, "worktrees").out


def _repos_here(m: Machine, p: Placement) -> list[RepoFacts]:
    return [r for r in m.repos if p in r.placements]


def _wt_admin(m: Machine, p: Placement, clone: str) -> str:
    return _mod(p).join(clone, ".git", "worktrees")


def bad_gitdir(path: str, p: Placement) -> bool:
    """True when a worktree registration's gitdir is not spelled for placement p's own filesystem (D-R3)."""
    s = path.strip().replace("\\", "/")
    if p == "windows":
        if re.match(r"^[A-Za-z]:/", s):
            return False
        if s.startswith("//"):
            return bool(re.match(r"^//wsl(\.localhost|\$)/", s, re.IGNORECASE))
        return s.startswith("/") or bool(re.search(r"(^|/)(home|mnt)/", s))
    return bool(re.match(r"^/mnt(/|$)", s) or re.match(r"^[A-Za-z]:/", s) or s.startswith("//"))


def foreign_registrations(ctx: DoctorCtx, m: Machine, p: Placement, clone: str) -> list[dict]:
    """The worktree registrations of `clone` that point off placement p's filesystem."""
    base = _wt_admin(m, p, clone)
    bad = []
    for name in ctx.listdir(base):
        raw = ctx.read_file(_mod(p).join(base, name, "gitdir"))
        if raw is None:
            continue
        text = raw.decode("utf-8", "replace").strip()
        if bad_gitdir(text, p):
            bad.append({"worktree": name, "gitdir": text})
    return bad


# ---- machine checks ------------------------------------------------------------------------------------------

def _peer(ctx: DoctorCtx) -> tuple[dict | None, str]:
    """The other placement's doctor answer, or (None, why not)."""
    if ctx.other_doctor is None:
        return None, "run with --local, so the other placement was not asked"
    try:
        payload = ctx.other_doctor()
    except StileError as e:
        return None, str(e)
    if not isinstance(payload, dict):
        return None, "the other placement gave no JSON object"
    return payload, ""


def check_dx1(m: Machine, p: Placement, ctx: DoctorCtx) -> CheckResult:
    name = ctx.env.get("COMPUTERNAME")
    if not name:
        proc = ctx.run(["hostname"], 10.0)
        name = proc.out.strip() if proc.code == 0 else ""
    if not name:
        return _res("D-X1", "machine", "unknown", "cannot read this computer's name")
    if name.casefold() == m.machine.casefold():
        return _res("D-X1", "machine", "ok", f"machine {m.machine} is this computer", computer=name)
    return _res("D-X1", "machine", "fail", f"machine.toml is for {m.machine} but this computer is {name}",
                "install the machine.toml written for this computer", machine=m.machine, computer=name)


def check_dx2(m: Machine, p: Placement, ctx: DoctorCtx) -> CheckResult:
    digests = {p: m.digest}
    peer, why = _peer(ctx)
    if peer is None:
        return _res("D-X2", "machine", "unknown", f"the other placement's machine.toml digest is unavailable: {why}")
    theirs = peer.get("machine_digest")
    if not isinstance(theirs, str):
        return _res("D-X2", "machine", "unknown", "the other placement did not report its machine.toml digest")
    digests[placement.other(p)] = theirs
    if ctx.repo_machine_path:
        raw = ctx.read_file(ctx.repo_machine_path)
        if raw is None:
            return _res("D-X2", "machine", "fail", f"the repo copy {ctx.repo_machine_path} cannot be read",
                        digests=digests)
        digests["repo"] = digest_of(raw)
    if len(set(digests.values())) == 1:
        return _res("D-X2", "machine", "ok", "the installed machine.toml copies are identical", digests=digests)
    return _res("D-X2", "machine", "fail", "the machine.toml copies differ: " + ", ".join(
        f"{k} {v[:12]}" for k, v in digests.items()), "run stile install --user on both placements", digests=digests)


def check_dx3(m: Machine, p: Placement, ctx: DoctorCtx) -> CheckResult:
    peer, why = _peer(ctx)
    if peer is None:
        if ctx.other_doctor is None:
            return _res("D-X3", "machine", "unknown", why)
        return _res("D-X3", "machine", "fail", f"the other placement did not answer stile doctor --json: {why}",
                    f"check that stile is installed on the other placement (stile install --user); if it was only slow, run "
                    f"stile doctor --placement {placement.other(p)} directly")
    if peer.get("ok") is False:
        msg = (peer.get("error") or {}).get("message", "")
        return _res("D-X3", "machine", "fail", f"the other placement's stile doctor failed: {msg}")
    return _res("D-X3", "machine", "ok", "the other placement answered stile doctor --json")


def check_dx4(m: Machine, p: Placement, ctx: DoctorCtx) -> CheckResult:
    peer, why = _peer(ctx)
    theirs = peer.get("stile") if peer else None
    if not isinstance(theirs, str):
        return _res("D-X4", "machine", "unknown", f"the other placement's stile version is unavailable: {why}"
                    if why else "the other placement did not report its stile version")
    versions = {p: __version__, placement.other(p): theirs}
    if theirs == __version__:
        return _res("D-X4", "machine", "ok", f"both placements run stile {theirs}", versions=versions)
    return _res("D-X4", "machine", "warn", f"stile versions differ: {versions}", "run stile install --user on both",
                versions=versions)


def check_dx5(m: Machine, p: Placement, ctx: DoctorCtx) -> CheckResult:
    g = ctx.guard_status()
    if g is None:
        return _res("D-X5", "machine", "unknown", "guard state is not available")
    problems = []
    if g.get("unhonoured_7d", 0):
        problems.append(f"{g['unhonoured_7d']} agent attempt(s) at STILE_ALLOW in the last 7 days")
    if g.get("review_due") and g.get("mode") != "block":  # once blocking, the review has been done
        problems.append("a guard review is due")
    if problems:
        return _res("D-X5", "machine", "warn", "; ".join(problems), "stile guard review", guard=g)
    return _res("D-X5", "machine", "ok", f"guard {g.get('mode', '?')}: no attempts, no review due", guard=g)


def check_dx6(m: Machine, p: Placement, ctx: DoctorCtx) -> CheckResult:
    root = m.placements[p].repos_root
    clones = ctx.find_clones(root, p)
    bad = []
    for clone in clones:
        for reg in foreign_registrations(ctx, m, p, clone):
            bad.append({"clone": clone, **reg})
    if bad:
        return _res("D-X6", p, "fail", f"{len(bad)} registration(s) in {len({b['clone'] for b in bad})} clone(s) "
                    f"under {root} are not on the {p} filesystem",
                    "stile worktree adopt --repo <name> --all (it also finishes interrupted adoptions from its "
                    "journal); for a stuck one, resolve it by hand, then stile worktree adopt --clear-stuck <admin-id>",
                    bad=bad, clones=len(clones))
    return _res("D-X6", p, "ok", f"{len(clones)} clone(s) under {root}, no foreign registrations", clones=len(clones))


INHERITED_CONFIG_FIX = "created from inside an adopted worktree; run stile heal to give it its own config.worktree"


def check_dx8(m: Machine, p: Placement, ctx: DoctorCtx) -> CheckResult:
    """A worktree whose config.worktree was copied from an adopted worktree by `git worktree add` (Task 8 N1)."""
    from .adopt import inherited_configs  # lazily: adopt is a command module

    root = m.placements[p].repos_root
    clones = ctx.find_clones(root, p)
    bad = []
    for clone in clones:
        bad += inherited_configs(clone, listdir=ctx.listdir, read=ctx.read_file, join=_mod(p).join)
    if bad:
        return _res("D-X8", p, "fail", f"{len(bad)} worktree(s) under {root} carry another worktree's "
                    "config.worktree", INHERITED_CONFIG_FIX, bad=bad, clones=len(clones))
    return _res("D-X8", p, "ok", f"{len(clones)} clone(s) under {root}, no copied config.worktree",
                clones=len(clones))


def check_dx7(m: Machine, p: Placement, ctx: DoctorCtx) -> CheckResult:
    held = [r.name for r in _repos_here(m, p) if r.merge == "pr" and ctx.exists(r.clone(m, p))]
    if not held:
        return _res("D-X7", p, "ok", "no pr repo is cloned here, so gh is not needed")
    facts = m.placements[p]
    problems = []
    if ctx.run([facts.gh, "--version"], 30.0).code != 0:
        problems.append(f"{facts.gh} does not run")
    elif ctx.run([facts.gh, "auth", "status"], 30.0).code != 0:
        problems.append("gh auth status fails")
    helper = ctx.run([gitx.real_git(m, p), "config", "--get-all", "credential.https://github.com.helper"], 30.0)
    if helper.code != 0 or not any(_GH_HELPER.search(ln) for ln in helper.out.splitlines()):
        problems.append("git's github.com credential helper is not gh")
    if problems:
        return _res("D-X7", p, "fail", "; ".join(problems), "gh auth login; gh auth setup-git", repos=held)
    return _res("D-X7", p, "ok", "gh runs, is authenticated and is git's credential helper", repos=held)


# ---- repo checks ---------------------------------------------------------------------------------------------

def check_dr2(m: Machine, p: Placement, ctx: DoctorCtx) -> list[CheckResult]:
    out = []
    for repo in _repos_here(m, p):
        clone = repo.clone(m, p)
        base = {"repo": repo.name, "clone": clone}
        if not ctx.exists(clone):
            out.append(_res("D-R2", p, "fail", f"{repo.name}: no clone at {clone}", "git clone it", **base))
            continue
        url = _config(ctx, m, p, clone, "remote.origin.url")
        if url is None or url[0] != repo.origin:
            out.append(_res("D-R2", p, "fail", f"{repo.name}: origin is {url[0] if url else 'unset'}, "
                            f"machine.toml says {repo.origin}", f"git -C {clone} remote set-url origin {repo.origin}",
                            **base))
        else:
            out.append(_res("D-R2", p, "ok", f"{repo.name}: clone and origin are right", **base))
    return out


def check_dr3(m: Machine, p: Placement, ctx: DoctorCtx) -> list[CheckResult]:
    out = []
    for repo in _repos_here(m, p):
        clone = repo.clone(m, p)
        bad = foreign_registrations(ctx, m, p, clone)
        if bad:
            out.append(_res("D-R3", p, "fail", f"{repo.name}: {len(bad)} worktree registration(s) are not on the "
                            f"{p} filesystem", "stile worktree adopt --repo " + repo.name + " --all",
                            repo=repo.name, bad=bad))
        else:
            out.append(_res("D-R3", p, "ok", f"{repo.name}: every registration is on the {p} filesystem",
                            repo=repo.name))
    return out


def check_dr4(m: Machine, p: Placement, ctx: DoctorCtx) -> list[CheckResult]:
    peer = placement.other(p)
    out = []
    for repo in _repos_here(m, p):
        if len(repo.placements) != 2:
            continue
        clone = repo.clone(m, p)

        def run(*args: str, clone=clone) -> tuple[int, str, str]:
            if len(args) == 3 and args[0] == "config" and args[1] in ("--get", "--get-all"):
                r = _config_get(ctx, m, p, clone, args[2], args[1] == "--get-all")
            else:
                r = _git(ctx, m, p, clone, *args)
            return r.code, r.out, r.err

        try:
            problems = clones.bridge_remote_problems(m, p, repo, run)  # the same test heal acts on
        except clones.ConfigReadError as e:
            out.append(_res("D-R4", p, "fail", str(e), repo=repo.name))
            continue
        if problems:
            out.append(_res("D-R4", p, "fail", f"{repo.name}: remote {peer}: " + "; ".join(problems),
                            f"stile clone-configure {repo.name}", repo=repo.name))
        else:
            out.append(_res("D-R4", p, "ok", f"{repo.name}: remote {peer} is read-only and right", repo=repo.name))
    return out


def _rev(ctx: DoctorCtx, m: Machine, p: Placement, clone: str, ref: str) -> str | None:
    r = _git(ctx, m, p, clone, "rev-parse", "--verify", "--quiet", ref + "^{commit}")
    return r.out.strip() if r.code == 0 and r.out.strip() else None


def check_dr5(m: Machine, p: Placement, ctx: DoctorCtx) -> list[CheckResult]:
    out = []
    for repo in _repos_here(m, p):
        clone, main, source = repo.clone(m, p), repo.main, repo.main_source(p)
        base = {"repo": repo.name, "source": source}
        ff = _config(ctx, m, p, clone, "pull.ff")
        refs = _refs(ctx, m, p, clone)
        local = refs.get(f"refs/heads/{main}")
        remote = refs.get(f"refs/remotes/{source}/{main}")
        if ff is None or ff[0] != "only":
            out.append(_res("D-R5", p, "fail", f"{repo.name}: pull.ff is {ff[0] if ff else 'unset'}, want only",
                            f"git -C {clone} config pull.ff only", **base))
        elif local is None:
            out.append(_res("D-R5", p, "fail", f"{repo.name}: no local {main}", **base))
        elif remote is None:
            out.append(_res("D-R5", p, "warn", f"{repo.name}: {source}/{main} has not been fetched", **base))
        elif local == remote or _git(ctx, m, p, clone, "merge-base", "--is-ancestor", local, remote).code == 0:
            out.append(_res("D-R5", p, "ok", f"{repo.name}: {main} is at or behind {source}/{main}", **base))
        elif repo.merge == p and _git(ctx, m, p, clone, "merge-base", "--is-ancestor", remote, local).code == 0:
            # the merge placement lands locally, so its main may be ahead of origin (spec 4.10.1)
            out.append(_res("D-R5", p, "ok", f"{repo.name}: {main} is ahead of {source}/{main} by landing", **base))
        elif source == "origin" and _git(ctx, m, p, clone, "merge-base", "--is-ancestor", remote, local).code == 0:
            # heal leaves an ahead main alone (it may follow upstream while origin is a stale fork); nothing is lost
            out.append(_res("D-R5", p, "warn", f"{repo.name}: {main} is ahead of {source}/{main}",
                            f"sync {source} (for a fork: gh repo sync) if {main} should match it", **base))
        else:
            out.append(_res("D-R5", p, "fail", f"{repo.name}: {main} has diverged from {source}/{main}",
                            "stile fetch-other --main, then reconcile by hand", **base))
    return out


def check_dr6(m: Machine, p: Placement, ctx: DoctorCtx) -> list[CheckResult]:
    out = []
    for repo in _repos_here(m, p):
        clone = repo.clone(m, p)
        base = _wt_admin(m, p, clone)
        from .worktree_state import LOCK_REASON
        locked = []
        interrupted = []  # locked by an interrupted `stile worktree remove`
        for name in ctx.listdir(base):
            raw = ctx.read_file(_mod(p).join(base, name, "locked"))
            if raw is not None and raw.decode("utf-8", "replace").strip() in PLACEMENTS:
                locked.append(name)
            elif raw is not None and raw.decode("utf-8", "replace").strip() == LOCK_REASON:
                interrupted.append(name)
        leftovers = []  # <worktree>.stile-removing-<pid>: the tree an interrupted removal moved aside
        for line in _worktree_listing(ctx, m, p, clone).splitlines():
            if line.startswith("worktree "):
                wt = line[len("worktree "):]
                parent, leaf = _mod(p).split(wt)
                leftovers += [_mod(p).join(parent, n) for n in ctx.listdir(parent) if n.startswith(leaf + ".stile-removing-")]
        expire = _config(ctx, m, p, clone, "gc.worktreePruneExpire")
        problems = []
        if locked:
            problems.append(f"worktree(s) {', '.join(locked)} locked by a placement name")
        if expire is not None:
            problems.append(f"gc.worktreePruneExpire is set to {expire[0]}")
        if problems:
            out.append(_res("D-R6", p, "fail", f"{repo.name}: " + "; ".join(problems),
                            "git worktree unlock <path>; git config --unset gc.worktreePruneExpire",
                            repo=repo.name, locked=locked))
        elif interrupted or leftovers:
            what = []
            if interrupted:
                what.append(f"worktree(s) {', '.join(interrupted)} still locked by an interrupted removal")
            if leftovers:
                what.append(f"leftover tree(s) {', '.join(leftovers)}")
            out.append(_res("D-R6", p, "warn", f"{repo.name}: " + "; ".join(what),
                            "if the leftover tree is whole, move it back to the worktree path; else delete it; then "
                            "git worktree unlock <path> and stile worktree remove <path> (docs/worktree-removal.md)",
                            repo=repo.name, interrupted=interrupted, leftovers=leftovers))
        else:
            out.append(_res("D-R6", p, "ok", f"{repo.name}: no placement locks, prune expiry unset", repo=repo.name))
    return out


def check_dr7(m: Machine, p: Placement, ctx: DoctorCtx) -> list[CheckResult]:
    out = []
    for repo in _repos_here(m, p):
        listing = _worktree_listing(ctx, m, p, repo.clone(m, p))
        old = []
        for line in listing.splitlines():
            if not line.startswith("worktree "):
                continue
            path = line[len("worktree "):]
            if not re.split(r"[\\/]", path)[-1].startswith("twin-"):
                continue
            stamp = ctx.mtime(path)
            if stamp is not None and ctx.now() - stamp > TWIN_MAX_AGE_S:
                old.append(path)
        if old:
            out.append(_res("D-R7", p, "warn", f"{repo.name}: {len(old)} twin worktree(s) older than 3 days",
                            "stile twin remove " + repo.name + " <sha>", repo=repo.name, old=old))
        else:
            out.append(_res("D-R7", p, "ok", f"{repo.name}: no stale twin worktrees", repo=repo.name))
    return out


def check_dr8(m: Machine, p: Placement, ctx: DoctorCtx) -> list[CheckResult]:
    if p != "windows":
        return []
    out = []
    for repo in _repos_here(m, p):
        if len(repo.placements) != 2:
            continue
        clone = repo.clone(m, p)
        refs = _refs(ctx, m, p, clone)
        heads = {n[len("refs/heads/"):] for n in refs if n.startswith("refs/heads/")}
        theirs = {n[len("refs/remotes/wsl/"):] for n in refs
                  if n.startswith("refs/remotes/wsl/") and n != "refs/remotes/wsl/HEAD"}
        overlap = sorted(heads & theirs - {repo.main})
        if overlap:
            out.append(_res("D-R8", p, "warn", f"{repo.name}: branch(es) {', '.join(overlap)} exist on both "
                            "placements (ownership overlap)", repo=repo.name, branches=overlap))
        else:
            out.append(_res("D-R8", p, "ok", f"{repo.name}: no branch is owned by both placements", repo=repo.name))
    return out


_SCCACHE_PATHSPECS = ("*.ps1", "*.psm1", "*.sh", "Makefile", "*/Makefile", "*.toml", ".cargo/config*", "*/.cargo/config*")
_SCCACHE_ASSIGN = re.compile(r"\b(SCCACHE_SERVER_PORT|SCCACHE_DIR)\b[\"']?\s*(\?=|:=|=)(?!=)\s*(.*)$")
_SCCACHE_GUARD = re.compile(r"(?i)\bif\b|\s-not\b|\s-z\s|\|\||\?\?")
_SCCACHE_LITERAL = re.compile(r"""^["']?([^"'$%`\s{}]+)["']?\s*[;}\s]*(#.*)?$""")


def sccache_script_findings(lines: list[str], want: dict[str, str]) -> list[str]:
    """Findings in `git grep -n -B1` output: an assignment of SCCACHE_SERVER_PORT or SCCACHE_DIR whose literal value
    differs from this placement's (`want`), or that is unconditional (neither guarded by an if nor defaulting to the
    environment), since it overrides what `stile build-env` exports. Each is 'file:line: text -> why'."""
    from .doctor_hosts import _norm_dir
    out, prev = [], ""
    for raw in lines:
        m = re.match(r"^(.*?)([:-])(\d+)([:-])(.*)$", raw)
        if raw == "--" or not m or m.group(2) != m.group(4):
            prev = ""
            continue
        path, sep, no, text = m.group(1), m.group(2), m.group(3), m.group(5)
        if sep == "-":  # the context line before a match
            prev = text
            continue
        before, prev = prev, ""
        if text.lstrip().startswith(("#", "//", "REM ", "::")):
            continue
        a = _SCCACHE_ASSIGN.search(text)
        if not a or a.group(1) not in want:
            continue
        name, op, rhs = a.groups()
        guarded = op == "?=" or ("${" + name) in text or bool(_SCCACHE_GUARD.search(text) or _SCCACHE_GUARD.search(before))
        guarded = guarded or name in rhs
        lit = _SCCACHE_LITERAL.match(rhs.strip())
        value = lit.group(1) if lit else None
        expected = want[name]
        differs = value is not None and (_norm_dir(value) != _norm_dir(expected) if name == "SCCACHE_DIR" else value != expected)
        where = f"{path}:{no}: {text.strip()[:80]}"
        if differs:
            out.append(f"{where} -> sets {value}, expected {expected}")
        elif not guarded and value is None:  # a literal equal to the expected value is harmless
            out.append(f"{where} -> sets it unconditionally; default to the environment (expected {expected})")
    return out


def check_dr9(m: Machine, p: Placement, ctx: DoctorCtx) -> list[CheckResult]:
    """Tracked build scripts must not pin SCCACHE_SERVER_PORT / SCCACHE_DIR to another value than build.sccache_port and
    the expected dir: a wrapper that sets them itself silently brings back the port collision between placements."""
    from .doctor_hosts import sccache_client_env
    want = sccache_client_env(m, p)
    out = []
    for repo in _repos_here(m, p):
        clone = repo.clone(m, p)
        if not ctx.exists(clone):
            continue
        r = _git(ctx, m, p, clone, "grep", "-n", "-B1", "-E", r"SCCACHE_(SERVER_PORT|DIR)\b", "--", *_SCCACHE_PATHSPECS)
        if r.code not in (0, 1):
            out.append(_res("D-R9", p, "warn", f"{repo.name}: git grep for SCCACHE settings failed (exit {r.code})", repo=repo.name))
            continue
        found = sccache_script_findings(r.out.splitlines(), want)
        if found:
            out.append(_res("D-R9", p, "warn", f"{repo.name}: build script(s) set sccache variables themselves: " + "; ".join(found),
                            "remove the assignment or default it to the environment (stile build-env exports "
                            + ", ".join(f"{k}={v}" for k, v in want.items()) + ")", repo=repo.name, findings=found))
        else:
            out.append(_res("D-R9", p, "ok", f"{repo.name}: no build script overrides the sccache port or dir", repo=repo.name))
    return out


def _root_worktree(listing: str) -> tuple[str | None, str | None, bool]:
    """(head_sha, short_branch_or_None, is_bare) for the clone's main worktree (first stanza of `worktree list --porcelain`)."""
    head = branch = None
    bare = seen = False
    for line in listing.splitlines():
        if not line:
            if seen:
                break
            continue
        if line.startswith("worktree "):
            if seen:
                break
            seen = True
        elif line.startswith("HEAD "):
            head = line[len("HEAD "):].strip()
        elif line.startswith("branch refs/heads/"):
            branch = line[len("branch refs/heads/"):].strip()
        elif line == "bare":
            bare = True
    return head, branch, bare


def _linked_branch_holder(listing: str, branch: str) -> str | None:
    """Path of the first linked worktree (after the root stanza) holding refs/heads/<branch>, or None."""
    want = f"branch refs/heads/{branch}"
    stanza = 0
    cur = None
    for line in listing.splitlines():
        if line.startswith("worktree "):
            stanza += 1
            cur = line[len("worktree "):]
        elif stanza >= 2 and line == want and cur is not None:
            return cur
    return None


def check_dr10(m: Machine, p: Placement, ctx: DoctorCtx) -> list[CheckResult]:
    """Warn when a clone's clean root checkout is off main and far behind the remote's main branch. Report only."""
    out = []
    for repo in _repos_here(m, p):
        clone, main, source = repo.clone(m, p), repo.main, repo.main_source(p)
        if not ctx.exists(clone):
            continue
        wt = _fact(ctx, m, p, clone, "worktrees")
        if wt.code != 0:
            continue
        head, branch, bare = _root_worktree(wt.out)
        if bare:
            continue
        base = {"repo": repo.name, "clone": clone, "source": source}
        if branch == main:
            out.append(_res("D-R10", p, "ok", f"{repo.name}: root checkout is on {main}", branch=branch, **base))
            continue
        if not head or set(head) == {"0"}:
            continue
        remote = _refs(ctx, m, p, clone).get(f"refs/remotes/{source}/{main}")
        if remote is None:
            continue
        if head == remote:
            behind = 0
        else:
            cnt = _git(ctx, m, p, clone, "rev-list", "--count", f"{head}..{remote}")
            if cnt.code != 0 or not cnt.out.strip().isdigit():
                continue
            behind = int(cnt.out.strip())
        where = f"branch {branch}" if branch else "detached HEAD"
        if behind <= ROOT_BEHIND_MAX_COMMITS:
            out.append(_res("D-R10", p, "ok",
                            f"{repo.name}: root checkout is on {where}, {behind} commit(s) behind {source}/{main}",
                            branch=branch, behind=behind, **base))
            continue
        st = _git(ctx, m, p, clone, "--no-optional-locks", "status", "--porcelain", "--untracked-files=normal")
        if st.code != 0:
            continue
        if st.out.strip():
            out.append(_res("D-R10", p, "ok",
                            f"{repo.name}: root checkout is on {where} ({behind} commit(s) behind {source}/{main}) with local changes",
                            branch=branch, behind=behind, dirty=True, **base))
            continue
        holder = _linked_branch_holder(wt.out, main)
        if holder:
            fix = f"{main} is checked out in {holder}; detach or switch it first, then run git -C {clone} switch {main}"
        else:
            fix = f"git -C {clone} switch {main}"
        out.append(_res("D-R10", p, "warn",
                        f"{repo.name}: clean root checkout is on {where}, {behind} commits behind {source}/{main}",
                        fix, branch=branch, behind=behind, threshold=ROOT_BEHIND_MAX_COMMITS, **base))
    return out


def check_dx9(m: Machine, p: Placement, ctx: DoctorCtx) -> CheckResult:
    """sccache is installed on WSL and runs (a Rust-build cache): builds that set RUSTC_WRAPPER use it."""
    from .install import SCCACHE_VERSION

    home = ctx.env.get("HOME", "")
    fix = "stile install --placement wsl --user"
    for exe in ("sccache", posixpath.join(home, ".local", "bin", "sccache")):
        r = ctx.run([exe, "--version"], 30.0)
        if r.code == 0:
            ver = r.out.strip()
            if ver != f"sccache {SCCACHE_VERSION}":
                return _res("D-X9", p, "warn", f"{ver or 'sccache'} runs, but stile installs {SCCACHE_VERSION}", fix)
            return _res("D-X9", p, "ok", f"{ver} runs")
    return _res("D-X9", p, "fail", "sccache is missing or `sccache --version` fails", fix)


def check_dx10(m: Machine, p: Placement, ctx: DoctorCtx) -> CheckResult:
    """bwrap runs on WSL: a build script may run tests in a bwrap namespace so worktrees share sccache entries, and fall back without it."""
    r = ctx.run(["bwrap", "--dev-bind", "/", "/", "true"], 30.0)
    if r.code == 0:
        return _res("D-X10", p, "ok", "bwrap runs; user namespaces work")
    if r.code == 127:
        return _res("D-X10", p, "warn", "bwrap is not installed (the example-app builds without a namespace)",
                    "sudo apt install bubblewrap")
    first = (r.err.strip() or r.out.strip() or f"exit {r.code}").splitlines()[0]
    return _res("D-X10", p, "warn", f"bwrap fails: {first}",
                "enable unprivileged user namespaces: sudo sysctl kernel.unprivileged_userns_clone=1 "
                "(and, on Ubuntu with AppArmor, kernel.apparmor_restrict_unprivileged_userns=0)")


def check_dx11(m: Machine, p: Placement, ctx: DoctorCtx) -> CheckResult:
    """Admission on WSL gates on CPU pressure (PSI); without /proc/pressure it has no CPU signal, so this fails."""
    missing = [n for n in ("cpu", "memory") if not ctx.read_file(f"/proc/pressure/{n}")]
    if not missing:
        return _res("D-X11", p, "ok", "pressure stall information (PSI) is readable")
    return _res("D-X11", p, "fail", f"/proc/pressure/{' and /proc/pressure/'.join(missing)} unreadable: admission has no CPU signal",
                "use a WSL kernel built with CONFIG_PSI (wsl --update) and not booted with psi=0")


def check_dx12(m: Machine, p: Placement, ctx: DoctorCtx) -> CheckResult:
    """The skills stile ships are installed and current in each Claude skills folder (a skill of the owner's own is left alone)."""
    from . import skills

    shipped = skills.shipped()
    if not shipped:
        return _res("D-X12", p, "unknown", f"no shipped skills found at {skills.source_dir()}")
    j = _mod(p).join
    bad, foreign = [], []
    pp = paths_mod.paths_for(p, ctx.env)
    roots = (*pp.claude_skills, *((pp.agy_skills,) if pp.agy_skills else ()))
    for root in roots:
        for name, files in shipped.items():
            base = j(root, name)
            st = skills.state(files, lambda rel, base=base: ctx.read_file(j(base, *rel.split("/"))),
                              ctx.exists(base) or ctx.read_file(j(base, "SKILL.md")) is not None)
            if st in ("missing", "outdated"):
                bad.append(f"{base} is {st}")
            elif st == "foreign":
                foreign.append(base)
    if bad:
        return _res("D-X12", p, "warn", "; ".join(bad), "stile install --user", missing_or_outdated=bad, foreign=foreign)
    note = f" ({len(foreign)} of the owner's own skills left alone)" if foreign else ""
    return _res("D-X12", p, "ok", f"{len(shipped)} stile skill(s) installed and current{note}", foreign=foreign)


# ---- follow-main (D-F1..D-F5): one result per repo with follow_main on this placement -------------------------

FOLLOW_STALE_S = 30 * 60
FOLLOW_IDLE_STALE_S = 6 * 3600  # idle, stale and no main-move time: the status is all there is to go on
FOLLOW_ROUND_MAX_S = 2 * 3600  # one round (admission waits, Windows fast-forward, bridge wait, build) in flight longer than this is stuck
FOLLOW_IN_FLIGHT = ("quiet", "syncing", "admitting", "building", "checking", "deferred")


def _follow_status(m: Machine, p: Placement, ctx: DoctorCtx, repo: str) -> dict | None:
    from . import follow
    raw = ctx.read_file(follow.status_file(paths_mod.paths_for(p, ctx.env), repo))
    if raw is None:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _follow_paused(m: Machine, p: Placement, ctx: DoctorCtx, repo) -> CheckResult | None:
    """A paused repo is one WARN (its D-F1 result) and no other D-F check: pausing is the owner's choice, not a fault."""
    from . import followunits
    marker = followunits.pause_file(paths_mod.paths_for(p, ctx.env).state, repo.name)
    pause = followunits.parse_pause(ctx.read_file(marker))
    if pause is None and ctx.exists(marker):
        pause = {"reason": f"the pause marker {marker} exists but cannot be read; treated as paused"}
    if pause is None:
        return None
    why = pause.get("reason") or "no reason given"
    return _res("D-F1", p, "warn", f"{repo.name}: follow-main is paused ({why}); the seed is not kept at main",
                followunits.resume_hint(repo.name), repo=repo.name, paused=True, reason=why)


def _follow_wanted(m: Machine, p: Placement, ctx: DoctorCtx, id: str, out: list) -> list:
    """The follow_main repos this check should look at; a paused repo reports once, under D-F1."""
    from . import followunits
    live = []
    for repo in followunits.wanted(m, p):
        paused = _follow_paused(m, p, ctx, repo)
        if paused is None:
            live.append(repo)
        elif id == "D-F1":
            out.append(paused)
    return live


def check_df1(m: Machine, p: Placement, ctx: DoctorCtx) -> list[CheckResult]:
    """The follow-main unit is enabled and active: without it the seed silently stops following main."""
    from . import followunits
    out = []
    for repo in _follow_wanted(m, p, ctx, "D-F1", out):
        unit = followunits.unit_name(repo.name)
        fix = "stile install --placement wsl --user  (or stile heal)"
        enabled = ctx.run(["systemctl", "--user", "is-enabled", unit], 30.0)
        state = ctx.run(["systemctl", "--user", "is-active", unit], 30.0).out.strip() or "unknown"
        base = {"repo": repo.name, "unit": unit, "active": state}
        sub = result = ""
        if state == "activating":
            props = ctx.run(["systemctl", "--user", "show", unit, "-p", "SubState", "-p", "Result"], 30.0).out
            kv = dict(line.split("=", 1) for line in props.splitlines() if "=" in line)
            sub, result = kv.get("SubState", ""), kv.get("Result", "")
        if enabled.code != 0:
            out.append(_res("D-F1", p, "fail", f"{repo.name}: {unit} is not enabled ({enabled.out.strip() or enabled.err.strip() or 'disabled'}), so the seed is not kept at main", fix, **base))
        elif state == "active":
            out.append(_res("D-F1", p, "ok", f"{repo.name}: {unit} is enabled and active", **base))
        elif state == "activating" and sub == "auto-restart" and result == "success":
            out.append(_res("D-F1", p, "ok", f"{repo.name}: {unit} is enabled, between rounds (waiting to restart after a successful round)", **base))
        elif state == "activating":
            out.append(_res("D-F1", p, "warn", f"{repo.name}: {unit} is restarting after an exit",
                            f"journalctl --user -u {unit} -n 50", **base))
        else:
            out.append(_res("D-F1", p, "fail", f"{repo.name}: {unit} is {state}", f"{fix}; journalctl --user -u {unit} -n 50", **base))
    return out


def check_df2(m: Machine, p: Placement, ctx: DoctorCtx) -> list[CheckResult]:
    """The last follow-main round did not fail."""
    from . import followunits
    out = []
    for repo in _follow_wanted(m, p, ctx, "D-F2", out):
        st = _follow_status(m, p, ctx, repo.name)
        base = {"repo": repo.name}
        fix = f"stile follow-main status {repo.name}; fix the cause, then stile heal"
        if st is None:
            out.append(_res("D-F2", p, "warn", f"{repo.name}: follow-main has not recorded a round yet", fix, **base))
            continue
        last = str(st.get("last_result") or "")
        if st.get("state") == "failed" or last.startswith("failed"):
            out.append(_res("D-F2", p, "fail", f"{repo.name}: the last follow-main round failed: {st.get('last_error') or last}",
                            fix, **base))
        elif last.startswith("deferred") or st.get("state") == "deferred":
            out.append(_res("D-F2", p, "warn", f"{repo.name}: follow-main is deferred: {last}", fix, **base))
        else:
            out.append(_res("D-F2", p, "ok", f"{repo.name}: the last follow-main round is ok ({last or 'no result yet'})", **base))
    return out


def check_df3(m: Machine, p: Placement, ctx: DoctorCtx) -> list[CheckResult]:
    """The seeded commit is current main; a main that moved under 30 minutes ago only warns (a build takes time)."""
    from . import followunits
    out = []
    for repo in _follow_wanted(m, p, ctx, "D-F3", out):
        clone = repo.clone(m, p)
        main = _rev(ctx, m, p, clone, f"refs/heads/{repo.main}")
        st = _follow_status(m, p, ctx, repo.name) or {}
        seeded = st.get("last_seeded_sha")
        base = {"repo": repo.name, "main": main, "seeded": seeded}
        fix = f"stile follow-main status {repo.name}; stile heal restarts the unit"
        if main is None:
            out.append(_res("D-F3", p, "unknown", f"{repo.name}: no local {repo.main} to compare the seed with", **base))
        elif seeded == main:
            out.append(_res("D-F3", p, "ok", f"{repo.name}: the seed is at {repo.main} ({main[:12]})", **base))
        elif st.get("skipped_sha") == main and st.get("skipped_base") == seeded:
            out.append(_res("D-F3", p, "ok", f"{repo.name}: {repo.main} {main[:12]} changed no build input; the seed stays at {(seeded or '')[:12]}", **base))
        else:
            r = _git(ctx, m, p, clone, "log", "-g", "-1", "--format=%ct", f"refs/heads/{repo.main}")
            moved = int(r.out.strip()) if r.code == 0 and r.out.strip().isdigit() else None
            age = None if moved is None else ctx.now() - moved
            what = f"seeded {seeded[:12]}" if seeded else "never seeded"
            state = st.get("state")
            if state in FOLLOW_IN_FLIGHT:
                since = ctx.now() - st["updated"] if isinstance(st.get("updated"), (int, float)) else None
                for_ = "an unknown time" if since is None else f"{int(since // 60)} min"
                if since is not None and since > FOLLOW_ROUND_MAX_S:
                    out.append(_res("D-F3", p, "fail", f"{repo.name}: one follow-main round has been {state} for {for_} (over {int(FOLLOW_ROUND_MAX_S // 3600)} h); {what}",
                                    fix, state=state, **base))
                else:
                    out.append(_res("D-F3", p, "warn", f"{repo.name}: {repo.main} {main[:12]} is not seeded yet; a round is {state} ({for_} in this state); {what}",
                                    f"wait, or: stile follow-main status {repo.name}", state=state, **base))
            elif age is None:
                upd = st.get("updated")
                idle = None if not isinstance(upd, (int, float)) else ctx.now() - upd
                if idle is not None and idle > FOLLOW_IDLE_STALE_S:
                    out.append(_res("D-F3", p, "fail", f"{repo.name}: {repo.main} {main[:12]} is not seeded, nothing has run for {int(idle // 3600)} h and its move time is unknown; {what}", fix, **base))
                else:
                    out.append(_res("D-F3", p, "warn", f"{repo.name}: {repo.main} {main[:12]} is not seeded and its move time is unknown; {what}", fix, **base))
            elif age < FOLLOW_STALE_S:
                out.append(_res("D-F3", p, "warn", f"{repo.name}: {repo.main} {main[:12]} moved {int(age // 60)} min ago; {what}", fix, **base))
            else:
                out.append(_res("D-F3", p, "fail", f"{repo.name}: {repo.main} {main[:12]} moved {int(age // 60)} min ago, nothing is in flight and the seed is not there ({what})", fix, **base))
    return out


def check_df4(m: Machine, p: Placement, ctx: DoctorCtx) -> list[CheckResult]:
    """`gh auth status` works: wait-main polls GitHub with it."""
    from . import followunits
    out = []
    for repo in _follow_wanted(m, p, ctx, "D-F4", out):
        gh = m.placements[p].gh
        r = ctx.run([gh, "auth", "status"], 30.0)
        base = {"repo": repo.name, "gh": gh}
        if r.code == 0:
            out.append(_res("D-F4", p, "ok", f"{repo.name}: {gh} auth status works", **base))
        else:
            first = ((r.err or r.out).strip().splitlines() or [f"exit {r.code}"])[0]
            out.append(_res("D-F4", p, "fail", f"{repo.name}: {gh} auth status fails ({first}); follow-main cannot see main move",
                            "gh auth login  (as the user that runs the unit)", **base))
    return out


def check_df5(m: Machine, p: Placement, ctx: DoctorCtx) -> list[CheckResult]:
    """The seed worktree exists and carries the keep marker that protects it from cleanup."""
    from . import follow, followunits, worktrees
    out = []
    for repo in _follow_wanted(m, p, ctx, "D-F5", out):
        path = posixpath.join(worktrees._worktree_root(m, p, repo), repo.follow_main.worktree)
        absent = [n for n in m.lanes.markers if not ctx.exists(posixpath.join(path, n))]
        marker = posixpath.join(path, absent[0]) if absent else ""
        base = {"repo": repo.name, "path": path}
        if not ctx.exists(path):
            out.append(_res("D-F5", p, "fail", f"{repo.name}: the seed worktree {path} does not exist",
                            "stile heal (follow-main recreates it); never copy another worktree there", **base))
        elif absent:
            out.append(_res("D-F5", p, "fail", f"{repo.name}: {path} has no {', '.join(absent)}, so cleanup may delete the seed",
                            f"stile heal, or touch {marker}", **base))
        else:
            out.append(_res("D-F5", p, "ok", f"{repo.name}: the seed worktree {path} exists with its keep marker", **base))
    return out


def check_df6(m: Machine, p: Placement, ctx: DoctorCtx) -> list[CheckResult]:
    """The latest no-op check of each follow-main repo's seed passed (docs/build-seeds.md). A failed seed gets a hold request (a
    hold only works where the repo's restore honours it); this line says a repo's builds are not incremental. Read `stile builds`."""
    from . import builds
    out = []
    raw = ctx.read_file(builds.log_file(paths_mod.paths_for(p, ctx.env).state))
    rows = builds.parse_lines(raw.decode("utf-8", "replace")) if raw else []
    for repo in _follow_wanted(m, p, ctx, "D-F6", out):
        judged = [e for e in rows if e["repo"] == repo.name and e.get("result") != "not_run"]
        if not judged:
            continue  # no check yet (or the repo declares no build command): nothing to say
        last = judged[-1]
        base = {"repo": repo.name, "seed": last.get("seed"), "work": last.get("work")}
        if last.get("result") == "error":
            out.append(_res("D-F6", p, "warn", f"{repo.name}: the latest no-op check could not judge seed {str(last.get('seed'))[:12]} (error, no hold): {last.get('reason')}",
                            "stile builds", **base))
        elif last["pass"]:
            out.append(_res("D-F6", p, "ok", f"{repo.name}: the latest no-op check passed ({str(last.get('seed'))[:12]})", **base))
        else:
            out.append(_res("D-F6", p, "warn", f"{repo.name}: the latest no-op check failed for seed {str(last.get('seed'))[:12]}, {builds.hold_words(last)}: {last.get('reason')}",
                            "stile builds  (the repo's lead fixes its restore or build; a hold is only requested until the manifest says honours_hold)", **base))
    return out


# ---- repo manifests (D-M1, D-M2): generic; every rule comes from the repo's .stile/manifest.toml ---------------

def check_da1(m: Machine, p: Placement, ctx: DoctorCtx) -> CheckResult | None:
    """D-A1: subagents that never handed back, or orphans burning CPU after their owning session died."""
    got = ctx.agents_survey()
    if got is None:
        return None
    lost = got["counts"].get("lost-subagent", 0)
    burning = [r for r in got["items"] if r["class"] == "orphan-process" and r.get("burning")]
    if lost or burning:
        bits = ([f"{lost} subagent(s) never handed back"] if lost else []) + \
               ([f"{len(burning)} orphan process tree(s) burn CPU with no live owner"] if burning else [])
        return _res("D-A1", p, "warn", "; ".join(bits), "stile agents  (then message the responsible lead)",
                    lost=lost, burning=[r["pid"] for r in burning])
    return _res("D-A1", p, "ok", "no lost subagents and no CPU-burning orphans")


def check_da2(m: Machine, p: Placement, ctx: DoctorCtx) -> CheckResult | None:
    """D-A2: the last `stile agents --notify` (or heal) could not deliver a notice to a responsible pane."""
    if not m.agents.notify:
        return None
    bad = ctx.agents_notify_failures()
    if bad:
        return _res("D-A2", p, "warn", "; ".join(f"notice to {t} failed: {f.get('error')}" for t, f in sorted(bad.items())),
                    "fix the [agents] notify command or the target pane; the next run resends", targets=sorted(bad))
    return _res("D-A2", p, "ok", "the last agents notices were delivered")


def check_dm1(m: Machine, p: Placement, ctx: DoctorCtx) -> list[CheckResult]:
    """A repo's cached manifest, when it has one, is valid. No manifest is not a finding."""
    out = []
    for repo in _repos_here(m, p):
        base = {"repo": repo.name}
        if repo.manifest_error:
            out.append(_res("D-M1", p, "fail", f"{repo.name}: {repo.manifest_error}",
                            f"fix .stile/manifest.toml in {repo.name} on main, then: stile manifest refresh {repo.name}", **base))
        elif repo.manifest is None:
            continue  # a manifest is optional; only a repo that wants a seed or tool checks has one
        else:
            out.append(_res("D-M1", p, "ok", f"{repo.name}: manifest ok ({"seed" if repo.follow_main else "no seed"}, {len(repo.manifest.tools)} tools)", **base))
    return out


def check_dm2(m: Machine, p: Placement, ctx: DoctorCtx) -> list[CheckResult]:
    """Every tool a repo's manifest declares is on PATH. Which tools is the repo's business, never doctor's."""
    out = []
    for repo in _repos_here(m, p):
        for tool in (repo.manifest.tools if repo.manifest else ()):
            if p not in tool.placements:
                continue
            found = ctx.which(tool.name)
            base = {"repo": repo.name, "tool": tool.name}
            why = f" ({tool.why})" if tool.why else ""
            if found:
                out.append(_res("D-M2", p, "ok", f"{repo.name}: {tool.name} is on PATH{why}", path=found, **base))
            else:
                out.append(_res("D-M2", p, "fail", f"{repo.name}: {tool.name} is not on PATH{why}", tool.fix or f"install {tool.name}", **base))
    gh = m.placements[p].gh
    pr_repos = [r.name for r in _repos_here(m, p) if r.merge == "pr"]
    if pr_repos and p == "wsl" and not (os.path.isfile(gh) and os.access(gh, os.X_OK)):  # sweep and the landing check run exactly this gh
        out.append(_res("D-M2", p, "warn", f"gh is not an executable file at {gh!r} (placements.{p}.gh in machine.toml), but {', '.join(pr_repos)} "
                        "merge by pull request: worktree sweep cannot tell what was merged, and a pull-request landing reads as unmerged",
                        f"set placements.{p}.gh in machine.toml to the real gh path", tool="gh"))
    return out


CHECKS: list[tuple[str, str, Callable]] = [
    ("D-X1", "machine", check_dx1), ("D-X2", "machine", check_dx2), ("D-X3", "machine", check_dx3),
    ("D-X4", "machine", check_dx4), ("D-X5", "machine", check_dx5), ("D-X6", "each", check_dx6),
    ("D-X7", "each", check_dx7), ("D-X8", "each", check_dx8), ("D-X9", "wsl", check_dx9),
    ("D-X10", "wsl", check_dx10), ("D-X11", "wsl", check_dx11), ("D-X12", "each", check_dx12), ("D-F1", "wsl", check_df1), ("D-F2", "wsl", check_df2), ("D-F3", "wsl", check_df3),
    ("D-F4", "wsl", check_df4), ("D-F5", "wsl", check_df5), ("D-F6", "wsl", check_df6),
    ("D-R2", "repo", check_dr2), ("D-R3", "repo", check_dr3),
    ("D-R4", "repo", check_dr4), ("D-R5", "repo", check_dr5), ("D-R6", "repo", check_dr6),
    ("D-R7", "repo", check_dr7), ("D-R8", "repo", check_dr8), ("D-R9", "repo", check_dr9),
    ("D-R10", "repo", check_dr10),
    ("D-A1", "wsl", check_da1), ("D-A2", "wsl", check_da2), ("D-M1", "each", check_dm1), ("D-M2", "each", check_dm2),
]

from . import doctor_hosts  # noqa: E402 - registered after CHECKS exists; doctor_hosts imports doctor lazily

CHECKS.extend(doctor_hosts.CHECKS)
from . import agentscope, slices  # noqa: E402
CHECKS.extend(slices.CHECKS + agentscope.CHECKS)


def run_checks(m: Machine, p: Placement, ctx: DoctorCtx, only: set[str] | None = None,
               repo: str | None = None, timings: list[tuple[str, float]] | None = None) -> list[CheckResult]:
    repo_machine = replace(m, repos=(m.repo(repo),)) if repo else m
    todo = [(id, scope, fn) for id, scope, fn in CHECKS
            if (only is None or id in only) and not (scope in PLACEMENTS and scope != p)]
    done: dict[int, list[CheckResult]] = {}
    with ctx.git_lock:
        ctx.git_facts.clear()  # the shared git reads belong to this run
    _start_facts(ctx, repo_machine, p, {id for id, _, _ in todo})
    for late in (False, True):
        for i, (id, scope, fn) in enumerate(todo):
            if (id in ctx.late) is not late:
                continue
            started = time.monotonic()
            try:
                got = fn(repo_machine if scope == "repo" else m, p, ctx)
            except Exception as e:  # noqa: BLE001 - one broken check must not hide the others
                where = "machine" if scope == "machine" else p
                done[i] = [_res(id, where, "unknown", f"the check could not run ({type(e).__name__}: {e})")]
                continue
            finally:
                if timings is not None:
                    timings.append((id, time.monotonic() - started))
            if got is not None:
                done[i] = got if isinstance(got, list) else [got]
    return [r for i in sorted(done) for r in done[i]]


# ---- the real context ----------------------------------------------------------------------------------------

def _run(argv: list[str], timeout_s: float = 60.0, env: dict | None = None) -> Proc:
    """env adds variables to this process's environment for the child (sccache needs its port)."""
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=timeout_s, stdin=subprocess.DEVNULL, **spawn.kw(),
                              **({"env": {**os.environ, **env}} if env else {}))
    except subprocess.TimeoutExpired:
        return Proc(-1, "", "timed out")
    except OSError as e:
        return Proc(127, "", str(e))
    return Proc(proc.returncode, proc.stdout, proc.stderr)


def _read_file(path: str) -> bytes | None:
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return None


def _listdir(path: str) -> list[str]:
    try:
        return sorted(os.listdir(path))
    except OSError:
        return []


def _mtime(path: str) -> float | None:
    try:
        return os.path.getmtime(path)
    except OSError:
        return None


def _find_clones(root: str, p: str) -> list[str]:
    """Every git clone under root, nested ones included. A linked worktree (its .git is a file) is not a clone."""
    found = []
    base_depth = root.rstrip("\\/").count(os.sep)
    for dirpath, dirnames, filenames in os.walk(root):
        if dirpath.count(os.sep) - base_depth >= _MAX_DEPTH:
            dirnames[:] = []
        if ".git" in filenames:
            dirnames[:] = []
            continue
        if ".git" in dirnames:
            found.append(dirpath)
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
    return sorted(found)


def _registry(key: str) -> dict | None:
    """The children of HKCU\\<key> as {subkey: {value: data}}; None when the key is absent or this is not Windows."""
    try:
        import winreg
        out = {}
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
            for i in range(winreg.QueryInfoKey(k)[0]):
                name = winreg.EnumKey(k, i)
                with winreg.OpenKey(k, name) as sub:
                    vals = {}
                    for j in range(winreg.QueryInfoKey(sub)[1]):
                        n, v, _ = winreg.EnumValue(sub, j)
                        vals[n] = v
                out[name] = vals
        return out
    except PermissionError:
        raise
    except (ImportError, OSError):
        return None


def _systemctl(args: list[str]) -> str:
    return _run(["systemctl", *args], 30.0).out


def _probe(host: str, port: int) -> bool:
    import socket
    try:
        with socket.create_connection((host, port), timeout=2):
            return True
    except OSError:
        return False


def _powershell(cmd: str) -> str:
    r = _run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", cmd], 60.0)
    if r.code != 0 and re.search(r"administrator|access (is )?denied", r.err, re.I):
        raise PermissionError(r.err.strip()[:200])
    return r.out


def _ps_fetch(cmds: list[str]) -> dict | None:
    """All of cmds in one powershell.exe: {cmd: (stdout, stderr)}, or None when it failed (each then runs alone)."""
    from . import doctor_hosts
    r = _run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", doctor_hosts.ps_batch_script(cmds)], 120.0)
    return doctor_hosts.parse_ps_batch(cmds, r.out) if r.code == 0 else None


def default_ctx(m: Machine, p: Placement, *, only: str | None = None, local: bool = False,
                repo: str | None = None) -> DoctorCtx:
    only_ids = {s.strip().upper() for s in only.split(",") if s.strip()} if only else None
    cache: list[Any] = []

    def other_doctor() -> dict:
        if not cache:
            argv = ["doctor", "--json", "--local"] + (["--only", only] if only else []) + (["--repo", repo] if repo else [])
            try:
                cache.append(cli.run_other(placement.other_placement_argv(m, p, argv)))
            except StileError as e:
                cache.append(e)
        if isinstance(cache[0], StileError):
            raise cache[0]
        return cache[0]

    repo_path = m.placements["windows"].machine_source if p == "windows" else None  # optional: the tracked copy you install from

    def guard_status() -> dict | None:
        # This placement's state; review_due also holds once its own agent-hours reach warn_hours. The total across
        # both placements is `stile guard status`, which persists review_due on both.
        try:
            return guard_state.status(paths_mod.paths_for(p, os.environ), m.guardrails.warn_hours, time.time())
        except Exception:  # noqa: BLE001 - unknown, not a doctor crash
            return None

    from . import doctor_hosts
    late = frozenset() if p != "windows" else frozenset(
        i for i in ("D-W1", "D-W3", "D-W5", "D-W6", "D-W9", "D-W11", "D-U1") if only_ids is None or i in only_ids)
    powershell = doctor_hosts.PsBatch(lambda: doctor_hosts.windows_queries(m, p, os.environ, only_ids), _ps_fetch,
                                      _powershell)
    return DoctorCtx(run=_run, read_file=_read_file, now=time.time,
                     other_doctor=None if local else other_doctor, env=os.environ, listdir=_listdir,
                     find_clones=_find_clones, mtime=_mtime, exists=os.path.exists, guard_status=guard_status,
                     repo_machine_path=repo_path, registry=_registry, systemctl=_systemctl, probe=_probe,
                     powershell=powershell, which=shutil.which, late=late,
                     agents_survey=lambda: _agents_survey(m, p), proc_reader=_proc_reader(p), agents_notify_failures=lambda: _agents_failures(p))


def _agents_failures(p: Placement) -> dict:
    try:
        from . import agents
        return agents.notify_failures(p)
    except Exception:  # noqa: BLE001
        return {}


def _proc_reader(p):
    from .agentscope import ProcReader
    return ProcReader() if p == "wsl" else None


def _agents_survey(m: Machine, p: Placement) -> dict | None:
    if p != "wsl":
        return None
    try:
        from . import agents
        return agents.survey(m, p)
    except Exception:  # noqa: BLE001 - unknown, not a doctor crash
        return None


# ---- the command ---------------------------------------------------------------------------------------------

def _counts(checks: list[dict]) -> dict:
    return {s: sum(1 for c in checks if c["status"] == s) for s in STATUSES}


def cmd_doctor(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    why = confine.confined(p, lane_env=m.lanes.env)
    if why:  # the jail hides the bridge, systemd, gh and stile's state: every machine check would report the jail
        return {"checks": [], "counts": {"ok": 0, "warn": 0, "fail": 0, "unknown": 0}, "confined": why,
                "text": f"stile doctor does not run here ({why}): the jail hides the machine's services, so its "
                        "checks would describe the jail. Ask your lead to run it outside the jail."}
    repo = getattr(args, "repo", None)
    only = None
    if args.only:
        only = {s.strip().upper() for s in args.only.split(",") if s.strip()}
        known = {c[0] for c in CHECKS}
        unknown = sorted(only - known)
        if unknown:
            raise Usage(f"unknown check id(s) {', '.join(unknown)}")
    options = {"only": args.only, "local": bool(args.local)}
    if repo:
        options["repo"] = repo
    ctx = default_ctx(m, p, **options)
    if ctx.late:
        ctx.powershell.start()  # the one powershell.exe runs while the git checks do
    began, spent = time.monotonic(), []
    checks = [r.to_json() for r in run_checks(m, p, ctx, only, repo, spent)]
    if args.placement == "both" and ctx.other_doctor is not None:
        try:
            theirs = ctx.other_doctor()
        except StileError as e:
            if not any(c["id"] == "D-X3" for c in checks):
                checks.append(_res("D-X3", "machine", "fail", f"the other placement did not answer stile doctor "
                                   f"--json: {e}").to_json())
        else:
            checks += [c for c in theirs.get("checks", []) if isinstance(c, dict) and c.get("placement") != "machine"]
    counts = _counts(checks)
    slowest = sorted(spent, key=lambda t: -t[1])[:3]  # this placement's checks; the other placement reports its own
    timing = {"total_s": round(time.monotonic() - began, 2),  # this placement's checks only
              "misses": len(getattr(ctx.powershell, "misses", [])),  # queries that ran alone: timed out or not in the batch
              "slowest": [{"id": id, "seconds": round(sec, 2)} for id, sec in slowest]}
    payload = {"checks": checks, "counts": counts, "timing": timing, "machine_digest": m.digest,
               "scope": {"placement": args.placement, "local": bool(args.local), "only": args.only, "repo": repo},
               "repositories": {r.name: list(r.placements) for r in m.repos}}
    if counts["fail"]:
        payload["_exit"] = 1
    return payload


def _configure(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("--placement", choices=(*PLACEMENTS, "both"), default="both", help="run on this placement, or on both and merge")
    sub.add_argument("--only", help="comma-separated check ids, for example D-R2,D-R4")
    sub.add_argument("--repo", help="limit repository checks to this configured repo")
    sub.add_argument("--local", action="store_true", help=argparse.SUPPRESS)  # do not ask the other placement


cli.register("doctor", _configure, cmd_doctor, read_only=True)
