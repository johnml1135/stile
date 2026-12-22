"""stile wait-main and stile follow-main: keep a warm build at the tip of a repo's default branch.

wait-main polls the GitHub tip with `gh api` conditional requests (a 304 does not count against the primary rate
limit). follow-main runs one round per process (a systemd user unit restarts it): wait for the tip to move, update local
main exactly as `stile worktree new` does, create or fast-forward the opted-in worktree, protect it from a lane runner's
cleanup, wait for admission, run the repo's build command and record the outcome in a status file.
A repo opts in with a `[seed]` table in its `.stile/manifest.toml` (docs/adr/0007), read from origin/main; WSL only.
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from typing import IO

from . import admit, builds, clones, cli, gitx, manifest, notice, pathglob, seedcheck, spawn, worktrees
from .errors import Refused, StileError, Usage
from .machine import FollowMain, Machine, Placement, RepoFacts
from .paths import Paths, paths_for

TIMEOUT_EXIT = 124
BACKOFF_CAP_S = 600.0
LAG_RECHECK_S = 60.0
LAG_MAX_S = 600.0
# stile's own admission is asked this often, as `stile run` asks (runclass.POLL_S): an ask is a few /proc reads, and a
# ticket not renewed loses its place (admit.HEAD_FRESH_S) and then its arrival time (ticket.TICKET_TTL_S)
ADMIT_POLL_S = 5.0
GRANT_FRESH_S = 30.0  # a grant older than this when the build is about to start is asked for again
TIP_RECHECK_S = 60.0  # during an admission wait, how often the tip is looked at again
PRODUCER_BACKOFF_S = 30.0  # first retry after a producer's own admission said wait; doubles up to BACKOFF_CAP_S
DEFER_MAX_S = 6 * 3600.0
PRODUCER_ADMIT_DEFERRED = 30  # the producer's own admit-timeout exit code: still told to wait after its own admission timeout
SEED_SKIP_MAX_COMMITS = 40  # restore looks back 50 commits (a typical seed-producing build); never skip once the seed is this far behind
ALERT_PREFIX = "follow-main"
ALERT_FOR_S = 86400
_SHA = re.compile(r"^[0-9a-f]{40}$")
_STATUS_LINE = re.compile(r"^HTTP/\S+\s+(\d{3})")

Run = Callable[[list[str], float], "subprocess.CompletedProcess[str]"]


class AuthError(Refused):
    """gh cannot authenticate: nothing a retry fixes."""


def _run(argv: list[str], timeout_s: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout_s, stdin=subprocess.DEVNULL, check=False,
                          **spawn.kw())


def _log(msg: str) -> None:
    print(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} follow-main: {msg}", file=sys.stderr, flush=True)


def slug_of(repo: RepoFacts) -> str:
    m = re.match(r"^https://github\.com/([^/]+)/([^/]+?)(?:\.git)?/?$", repo.origin)
    if not m:
        raise Refused(f"{repo.name}: cannot read owner/repo from origin {repo.origin}")
    return f"{m.group(1)}/{m.group(2)}"


# ---- wait-main ----

@dataclasses.dataclass(frozen=True, slots=True)
class Probe:
    status: int  # 200 or 304
    sha: str | None
    etag: str | None


AUTH_HINT = "run `gh auth login` (or `gh auth status` to see why) as the user that runs stile, then retry"


def probe_tip(run: Run, gh: str, slug: str, branch: str, etag: str | None, timeout_s: float = 60.0) -> Probe:
    """One conditional request. Raises AuthError for a gh that is not signed in, Refused for a missing repo or
    branch, OSError/RuntimeError for anything transient (the caller backs off)."""
    argv = [gh, "api", "-i", f"repos/{slug}/commits/{branch}", "-H", "Accept: application/vnd.github.sha"]
    if etag:
        argv += ["-H", f"If-None-Match: {etag}"]
    try:
        proc = run(argv, timeout_s)
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(f"gh timed out after {timeout_s:g} s") from e
    text = (proc.stdout or "").replace("\r", "")
    head, _, body = text.partition("\n\n")
    first = head.split("\n", 1)[0] if head else ""
    m = _STATUS_LINE.match(first)
    err = ((proc.stderr or "") + " " + body).strip()[:300]
    if not m:
        if re.search(r"gh auth login|not logged in|authentication|GH_TOKEN", err, re.I):
            raise AuthError(f"gh is not authenticated ({err}); {AUTH_HINT}")
        raise RuntimeError(f"gh api failed (exit {proc.returncode}): {err or 'no output'}")
    code = int(m.group(1))
    headers = {}
    for line in head.split("\n")[1:]:
        k, _, v = line.partition(":")
        headers[k.strip().lower()] = v.strip()
    if code == 304:
        return Probe(304, None, etag)
    if code == 200:
        sha = body.strip()
        if not _SHA.match(sha):
            raise RuntimeError(f"gh api answered 200 with no sha: {sha[:80]!r}")
        return Probe(200, sha, headers.get("etag") or None)
    if code == 401:
        raise AuthError(f"GitHub rejected the credentials (HTTP 401); {AUTH_HINT}")
    if code == 404:
        raise Refused(f"GitHub has no {slug} branch {branch} (HTTP 404), or gh's account cannot see the repo")
    raise RuntimeError(f"HTTP {code} from GitHub: {err[:200]}")  # 403 rate limit, 5xx: transient


def check_gh_auth(run: Run, gh: str) -> None:
    try:
        r = run([gh, "auth", "status"], 30.0)
    except FileNotFoundError as e:
        raise Refused(f"{gh} is not installed; install the GitHub CLI and `gh auth login`") from e
    except subprocess.TimeoutExpired:
        return  # a network stall, not an auth verdict; the probe loop backs off
    if r.returncode != 0 and re.search(r"not logged|gh auth login|no .*accounts|token", (r.stdout + r.stderr), re.I):
        raise AuthError(f"gh is not authenticated; {AUTH_HINT}")


def wait_for_move(run: Run, gh: str, slug: str, branch: str, *, since: str | None, timeout_s: float, interval_s: float,
                  sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
                  log: Callable[[str], None] = _log) -> str | None:
    """Poll until the tip differs from `since` (the first answer when `since` is None). Returns the new sha, or None on
    timeout. Transient failures back off (interval x 2^n, capped) and are logged; auth and missing-repo errors raise."""
    check_gh_auth(run, gh)
    deadline = clock() + timeout_s
    etag: str | None = None
    baseline = since
    failures = 0
    while True:
        try:
            pr = probe_tip(run, gh, slug, branch, etag)
            if failures:
                log(f"github reachable again after {failures} failure(s)")
            failures = 0
            if pr.status == 200:
                etag = pr.etag
                if baseline is None:
                    baseline = pr.sha
                    log(f"watching {slug}@{branch} from {pr.sha[:12]}")
                elif pr.sha != baseline:
                    return pr.sha
        except (AuthError, Refused):
            raise
        except (RuntimeError, OSError) as e:
            failures += 1
            log(f"transient failure {failures} polling {slug}: {e}")
        wait = min(interval_s * (2 ** failures if failures else 1), BACKOFF_CAP_S) if failures else interval_s
        if clock() + wait > deadline:
            return None
        sleep(wait)


def _wait_args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("repo")
    sub.add_argument("--timeout", default="1h", help="give up after this long (s, m, h or d); exit 124")
    sub.add_argument("--interval", default="30s", help="poll interval; failures back off from it")
    sub.add_argument("--since", metavar="SHA", help="return as soon as the tip differs from SHA (default: the first tip seen)")


def cmd_wait_main(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    repo = m.repo(args.repo)
    sha = wait_for_move(_run, m.placements[p].gh, slug_of(repo), repo.main, since=args.since,
                        timeout_s=notice.parse_duration(args.timeout), interval_s=notice.parse_duration(args.interval))
    if sha is None:
        return {"ok": True, "moved": False, "text": f"timeout: {repo.name} {repo.main} did not move within {args.timeout}\n",
                "_exit": TIMEOUT_EXIT}
    return {"moved": True, "sha": sha, "text": sha + "\n"}


# ---- status ----

def state_dir(paths: Paths) -> str:
    return os.path.join(paths.state, "follow-main")


def status_file(paths: Paths, repo: str) -> str:
    return os.path.join(state_dir(paths), f"{repo}.json")


def read_status(paths: Paths, repo: str) -> dict:
    try:
        with open(status_file(paths, repo), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_status(paths: Paths, repo: str, status: dict) -> None:
    os.makedirs(state_dir(paths), exist_ok=True)
    status["updated"] = time.time()
    tmp = status_file(paths, repo) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(status, f, indent=2, sort_keys=True)
    os.replace(tmp, status_file(paths, repo))


def render_status(st: dict, now: float) -> str:
    if not st:
        return "(no status yet)\n"
    ago = f"{int(now - st['updated'])}s ago" if "updated" in st else "?"
    rows = [("repo", st.get("repo")), ("state", f"{st.get('state')} (updated {ago})"),
            ("last result", st.get("last_result")), ("last seeded sha", st.get("last_seeded_sha")),
            ("last tip seen", st.get("last_tip")), ("worktree", st.get("worktree")),
            ("main lag", st.get("lag")), ("hook", st.get("hook")), ("last error", st.get("last_error")),
            ("timings (s)", json.dumps(st.get("timings"), sort_keys=True) if st.get("timings") else None),
            ("command", " ".join(st["command"]) if st.get("command") else None)]
    return "".join(f"{k:16} {v}\n" for k, v in rows if v)


# ---- scheduling: ignore_paths and debounce ----

def all_ignored(files: list[str], patterns: tuple[str, ...]) -> bool:
    """True when there are changed files and every one matches an ignore pattern. No patterns, or no files, never skips."""
    if not patterns or not files:
        return False
    rx = [pathglob.glob_re(x) for x in patterns]
    return all(any(r.match(f) for r in rx) for f in files)


def ignorable_bump(m: Machine, p: Placement, repo: RepoFacts, cfg: FollowMain, last: str | None, sha: str) -> int | None:
    """The number of changed files when the move last..sha touches only ignore_paths, else None (build). A last sha that
    is unknown, not an ancestor of sha, or a diff that cannot be read builds: a doubt never skips."""
    if not cfg.ignore_paths or not last or last == sha:
        return None
    clone = repo.clone(m, p)
    if _git(m, p, clone, "merge-base", "--is-ancestor", last, sha, check=False).code != 0:
        return None
    n = _git(m, p, clone, "rev-list", "--count", f"{last}..{sha}", check=False)
    if n.code != 0 or not n.out.strip().isdigit() or int(n.out.strip()) > SEED_SKIP_MAX_COMMITS:
        return None  # the seed would drift toward the restore window's edge: build
    r = _git(m, p, clone, "diff", "--name-only", "-z", "--no-renames", last, sha, check=False)
    if r.code != 0:
        return None
    files = [f for f in r.out.split("\0") if f]
    return len(files) if all_ignored(files, cfg.ignore_paths) else None


def debounce(probe: Callable[[], str | None], tip: str, *, quiet_s: float, max_stale_s: float, first_at: float,
             sleep: Callable[[float], None], clock: Callable[[], float], poll_s: float = 15.0,
             log: Callable[[str], None] = _log) -> str:
    """After the tip moved to `tip`, wait until it has been still for quiet_s, but never past first_at + max_stale_s
    (`first_at` is the clock reading when the first unseeded tip was seen). Always returns the latest tip seen.
    `probe` returns the current tip, or None on a transient failure (the wait goes on)."""
    if quiet_s <= 0:
        return tip
    cap = first_at + (max_stale_s or 4 * quiet_s)
    still_since = clock()
    while True:
        now = clock()
        if now - still_since >= quiet_s:
            return tip
        if now >= cap:
            log(f"tip {tip[:12]} still moving after {int(now - first_at)} s; building it (max_stale reached)")
            return tip
        sleep(max(0.0, min(poll_s, still_since + quiet_s - now, cap - now)))
        newer = probe()
        if newer and newer != tip:
            log(f"main moved to {newer[:12]} during the quiet wait")
            tip, still_since = newer, clock()


# ---- one round ----

class Lock:
    """A non-blocking flock; the kernel drops it when the process dies, so a crash never wedges the repo."""

    def __init__(self, path: str) -> None:
        self.path, self.fh = path, None

    def acquire(self) -> bool:
        import fcntl  # POSIX only; imported here so the module imports on Windows
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        fh: IO[str] = open(self.path, "w")
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        fh.write(str(os.getpid()))
        fh.flush()
        self.fh = fh
        return True

    def release(self) -> None:
        if self.fh:
            self.fh.close()
            self.fh = None


@dataclasses.dataclass
class Deps:
    run: Run = _run
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    wall: Callable[[], float] = time.time
    log: Callable[[str], None] = _log
    admit_verdict: Callable[[Machine, Placement], tuple[bool, str]] | None = None
    build: Callable[[list[str], str, dict], int] | None = None
    alert: Callable[[Paths, str], None] | None = None
    winrun: Callable[[list[str], str], "subprocess.CompletedProcess[str]"] | None = None  # (argv, windows cwd) -> result
    check_build: seedcheck.Build | None = None  # (argv, cwd, env, timeout) -> (exit code, output file) for the no-op check's build
    refresh: Callable[[Machine, Placement, RepoFacts, str], RepoFacts] | None = None  # (m, p, repo, state) -> repo with origin/main's manifest


def build_environment(m: Machine, p: Placement, base: dict, home: str) -> dict:
    """The environment the build runs in, the same as `stile build-env` plus the PATH a systemd unit lacks: ~/.dotnet (dotnet),
    ~/.cargo/bin (cargo, rustc), ~/.local/bin (gh, sccache), /usr/bin (pwsh). CI is removed because a seed is not saved when it is set."""
    from . import buildenv
    env = {k: v for k, v in base.items() if k != "CI"}
    env.update(buildenv.build_env(m, p)["env"])
    env.setdefault("DOTNET_ROOT", os.path.join(home, ".dotnet"))
    front = [os.path.join(home, ".dotnet"), os.path.join(home, ".dotnet", "tools"), os.path.join(home, ".cargo", "bin"),
             os.path.join(home, ".local", "bin"),
             "/usr/local/bin", "/usr/bin", "/bin"]
    rest = [x for x in env.get("PATH", "").split(os.pathsep) if x and x not in front]
    env["PATH"] = os.pathsep.join(front + rest)
    env["HOME"] = home
    return env


def _admit_verdict(m: Machine, p: Placement) -> tuple[bool, str]:
    """The same queued gate as `stile run --class normal` (pressure, memory, disk), asked once per look."""
    r = admit.request(m, p, key=f"pid{os.getpid()}", pid=os.getpid(), argv0="follow-main", cmd="follow-main")
    return bool(r.get("start")), str(r.get("reason", ""))


def _build(argv: list[str], cwd: str, env: dict) -> int:
    return subprocess.run(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, check=False, **spawn.kw()).returncode


def alert(paths: Paths, text: str, wall: Callable[[], float] = time.time) -> None:
    """The alert surface stile already has: a profile notice, shown to agents on session start until it expires. It
    never replaces someone else's notice."""
    now = wall()
    current = notice.read(paths, now)
    if current is None or current.text.startswith(ALERT_PREFIX):
        notice.write(paths, f"{ALERT_PREFIX}: {text}", now + ALERT_FOR_S)


def _git(m, p, cwd, *a, **kw):
    return gitx.run_git(m, p, cwd, *a, **kw)


def _fetch_origin(m: Machine, p: Placement, clone: str, branch: str) -> None:
    """build.ps1 saves a seed only when HEAD is on origin/<main>, so the clone's origin ref must know the tip."""
    _git(m, p, clone, "fetch", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}", timeout_s=300)


WIN_FF_TIMEOUT_S = 120
BRIDGE_RECHECK_S = 10.0
BRIDGE_MAX_S = 60.0


def _winrun(m: Machine, argv: list[str], cwd: str) -> "subprocess.CompletedProcess[str]":
    from . import run as run_mod
    return run_mod.run_on(m, "wsl", "windows", argv, cwd=cwd, timeout=WIN_FF_TIMEOUT_S)


def windows_ff(m: Machine, repo: RepoFacts, d: Deps) -> str | None:
    """Fast-forward the Windows clone's main to origin's through `stile run --placement windows`: `git fetch origin main:main`
    there. Git moves a branch that is not checked out only by fast-forward and refuses otherwise, and it never touches a
    working tree. Returns None on success, else why it was refused."""
    clone = repo.clone(m, "windows")
    argv = ["git", "fetch", "origin", f"{repo.main}:{repo.main}"]
    try:
        r = d.winrun(argv, clone) if d.winrun else _winrun(m, argv, clone)
    except (OSError, subprocess.TimeoutExpired, StileError) as e:
        return f"stile run could not reach the windows placement ({type(e).__name__}: {e})"
    if r.returncode == 0:
        return None
    tail = " | ".join(((r.stdout or "") + (r.stderr or "")).strip().splitlines()[-4:])[:300]
    return f"git fetch origin {repo.main}:{repo.main} on the windows clone {clone} exited {r.returncode}: {tail}"


def reach_tip(m: Machine, p: Placement, repo: RepoFacts, tip: str, d: Deps, *, recheck_s: float = LAG_RECHECK_S,
              max_s: float = LAG_MAX_S) -> tuple[str, str | None]:
    """sync_main as `stile worktree new` does it, rechecked every 60 s for up to 10 min until local main holds `tip`.
    Returns (local main sha, lag note); the note is set when main never reached the tip."""
    clone = repo.clone(m, p)
    start = d.clock()
    while True:
        main_sha, note = clones.sync_main_report(m, p, repo)
        if main_sha == tip or _git(m, p, clone, "merge-base", "--is-ancestor", tip, main_sha, check=False).code == 0:
            return main_sha, None
        waited = d.clock() - start
        if waited + recheck_s > max_s:
            lag = f"local main {main_sha[:12]} still lags the tip {tip[:12]} after {int(waited)} s" + (f" ({note})" if note else "")
            d.log(lag + "; seeding local main")
            return main_sha, lag
        d.log(f"local main {main_sha[:12]} lags the tip {tip[:12]}; rechecking in {int(recheck_s)} s")
        d.sleep(recheck_s)


def ensure_worktree(m: Machine, p: Placement, repo: RepoFacts, cfg: FollowMain, sha: str) -> tuple[str, str | None, bool]:
    """Create the detached worktree at `sha`, or fast-forward a clean existing one. Returns (path, hook note, created)."""
    from . import worktree_state  # lazy: cli loads follow while worktree_state is still importing
    path = os.path.join(worktrees._worktree_root(m, p, repo), cfg.worktree)
    clone = repo.clone(m, p)
    regs = worktrees.registrations(m, p, repo, clone)
    mine = next((r for r in regs if worktrees._norm(r.path) == worktrees._norm(path)), None)
    if mine is None:
        res = worktrees.new_worktree(m, p, repo, None, start=None, path=path, detach=sha)
        return res.path, (res.hook if res.hook_failed else None), True
    if mine.branch is not None:
        raise Refused(f"{path} is on branch {mine.branch}; follow-main keeps a detached worktree there. Remove it with `stile worktree remove {path}`")
    dirty = worktree_state.work_dirty(m, p, path)
    if dirty is None:
        raise Refused(f"{path}: cannot read its status; refusing to move it")
    if dirty:
        raise Refused(f"{path} has {dirty} uncommitted change(s); follow-main refuses to touch it. Commit nothing there: "
                      f"clean it with `git -C {path} status` and `git -C {path} restore .`, or remove it with `stile worktree remove {path}`")
    if mine.head != sha:
        _git(m, p, path, "checkout", "--detach", sha)
    return path, None, False


def protect(m: Machine, p: Placement, repo: RepoFacts, path: str) -> None:
    """The keep markers (`.stile-keep` and the machine file's `[lanes] keep_markers`) at the worktree root keep it, and its
    build dirs, from cleanup. Each marker is git-ignored through the clone's info/exclude so the tree stays clean (a seed is
    saved only from a clean tree)."""
    for name in m.lanes.markers:
        open(os.path.join(path, name), "a").close()
    ignore_markers(m, p, repo)


def ignore_markers(m: Machine, p: Placement, repo: RepoFacts) -> None:
    """Git-ignore every keep marker through the clone's info/exclude (only names not already listed are appended)."""
    clone = repo.clone(m, p)
    rel = _git(m, p, clone, "rev-parse", "--git-path", "info/exclude").out.strip()
    exclude = rel if os.path.isabs(rel) else os.path.join(clone, rel)
    os.makedirs(os.path.dirname(exclude), exist_ok=True)
    try:
        with open(exclude, encoding="utf-8") as f:
            have = f.read().split("\n")
    except OSError:
        have = []
    for name in m.lanes.markers:
        if name not in have:
            with open(exclude, "a", encoding="utf-8") as f:
                f.write(("" if not have or have[-1] == "" else "\n") + name + "\n")
            have.append(name)
            have.append("")


def niced(m: Machine, p: Placement, argv: list[str]) -> list[str]:
    b = m.placements[p].build
    for tool in ("nice", "ionice"):
        if shutil.which(tool) is None:
            raise Refused(f"{tool} is not installed; follow-main will not run a build without it (apt install util-linux coreutils)")
    return ["nice", "-n", str(b.nice if b.nice is not None else 10), "ionice", "-c", str(b.ionice_class or 3), *argv]


def _noop_check(m: Machine, p: Placement, repo: RepoFacts, cfg: FollowMain, paths: Paths, sha: str, d: Deps) -> dict | None:
    """The no-op check of the seed just built (stile/seedcheck.py). It never raises and never alerts: the result goes to the
    one check log, and a failing seed is held back there. A producer that admits its own steps gets the check's build
    unadmitted too (its script admits); any other build is admitted like the producer's."""
    admit_fn = None
    if not cfg.producer_admits:
        def admit_fn() -> tuple[bool, str]:
            return (d.admit_verdict or _admit_verdict)(m, p)

    try:
        return seedcheck.noop_check(m, p, repo, cfg, paths, sha, admit=admit_fn, build=d.check_build or seedcheck.run_build,
                                    sleep=d.sleep, clock=d.clock, wall=d.wall, log=d.log)
    except (StileError, OSError) as e:  # a broken check must not fail the round: say so in the log, judge nothing
        d.log(f"no-op check could not run: {e}")
        return builds.record(paths.state, repo=repo.name, seed=sha, check=seedcheck.CHECK, result="error", work=None, duration=0.0,
                             reason=f"the check could not run: {e}", now=d.wall())


def await_admission(ask: Callable[[], tuple[bool, str]], reason: str, tip: str, deadline: float, d: Deps, *,
                    probe: Callable[[], str | None], note: Callable[..., None]) -> tuple[bool, str, str]:
    """Ask stile's admission every ADMIT_POLL_S until it says start or `deadline` (on d.clock) passes. Only the ask runs
    on each poll; the tip is re-read every TIP_RECHECK_S (less often while that fails). `note` records the wait in the
    status. Returns (admitted, the last refusal's reason, the newest tip seen). An admitted ask is a grant: the caller
    builds without asking again unless it takes over GRANT_FRESH_S to get there."""
    d.log(f"admit says wait ({reason}); asking every {int(ADMIT_POLL_S)} s, then building the newest tip")
    note(state="deferred", last_result=f"deferred: {reason}")
    looked, failures = d.clock(), 0
    while d.clock() <= deadline:
        d.sleep(ADMIT_POLL_S)
        ok, why = ask()
        if ok:
            d.log("admitted; building the newest tip")
            return True, reason, tip
        reason = why
        if d.clock() - looked >= min(TIP_RECHECK_S * 2 ** failures, BACKOFF_CAP_S):
            try:
                newer = probe()
                failures = 0
                if newer and newer != tip:
                    d.log(f"main moved to {newer[:12]} while deferred; collapsing to it")
                    tip = newer
                    note(last_tip=tip, pending_tip=tip)
            except (RuntimeError, OSError) as e:
                failures += 1
                d.log(f"transient failure re-reading the tip while deferred: {e}")
            looked = d.clock()
            note(state="deferred", last_result=f"deferred: {reason}")  # also keeps `updated` recent for doctor D-F3
    return False, reason, tip


def run_round(m: Machine, p: Placement, repo: RepoFacts, paths: Paths, *, command: list[str] | None = None,
              now: bool = False, timeout_s: float = 3600.0, interval_s: float = 30.0, d: Deps | None = None) -> dict:
    """One round. Returns {ok, result, ...}; a refusal raises after it is logged, alerted and written to the status file."""
    d = d or Deps()
    if p != "wsl":
        raise Refused("follow-main runs on the wsl placement only (build seeds are Linux-only)")
    from . import followunits
    if os.path.lexists(followunits.pause_file(paths.state, repo.name)):  # second guard: Restart=always then only retries every RestartSec
        return {"ok": True, "result": "paused"}
    repo = (d.refresh or manifest.refresh)(m, p, repo, paths.state)  # origin/main's manifest, before any checkout exists
    cfg = repo.follow_main
    if cfg is None:
        st = read_status(paths, repo.name)
        if st.get("pending_tip") and not repo.manifest_error:  # nothing left to seed; a manifest that cannot be read keeps it
            write_status(paths, repo.name, {**st, "pending_tip": None})
        raise Refused(f"{repo.name} declares no [seed] in its .stile/manifest.toml at origin/main"
                      + (f" ({repo.manifest_error})" if repo.manifest_error else "") + ", so follow-main does nothing for it")
    argv = list(command) if command else list(cfg.command)
    st = read_status(paths, repo.name)
    st.update(repo=repo.name, command=argv, pid=os.getpid())
    gh, slug = m.placements[p].gh, slug_of(repo)

    def put(**kw):
        st.update(kw)
        write_status(paths, repo.name, st)

    try:
        put(state="waiting")
        pending = st.get("pending_tip")
        if now or pending:  # a deferred tip is retried at once, at the newest tip
            check_gh_auth(d.run, gh)
            tip = probe_tip(d.run, gh, slug, repo.main, None).sha
        else:
            # Compare with what this machine already handled, never with the first tip seen: with nothing attempted or
            # seeded (a first start) any tip differs, so the round seeds at once; after a failure or a seed the tip
            # that was attempted is the baseline, so it waits for the next move instead of retrying.
            since = st.get("last_tip") or st.get("last_seeded_sha") or ""
            tip = wait_for_move(d.run, gh, slug, repo.main, since=since, timeout_s=timeout_s,
                                interval_s=interval_s, sleep=d.sleep, clock=d.clock, log=d.log)
            if tip is None:
                put(state="idle", last_result="idle: the tip did not move before the wait timed out")
                return {"ok": True, "result": "idle"}
        if not (now or pending) and cfg.quiet_seconds > 0:
            try:  # the debounce timings are the new tip's own: fetch and re-read the manifest first (the lock-held sync below repeats the fetch)
                _fetch_origin(m, p, repo.clone(m, p), repo.main)
            except StileError as e:
                d.log(f"could not fetch before the quiet wait ({e}); using the cached manifest")
            repo = (d.refresh or manifest.refresh)(m, p, repo, paths.state)
            if repo.follow_main is None:
                put(state="idle", pending_tip=None, last_result="skipped: the manifest at origin/main no longer declares a seed")
                return {"ok": True, "result": "no-seed"}
            cfg = repo.follow_main
            if not command:
                put(command=list(cfg.command))

            def probe_now() -> str | None:
                try:
                    return probe_tip(d.run, gh, slug, repo.main, None).sha
                except (RuntimeError, OSError) as e:
                    d.log(f"transient failure re-reading the tip during the quiet wait: {e}")
                    return None
            put(state="quiet", pending_tip=tip, quiet_started=d.wall())  # last_tip stays: a restart retries pending_tip at once
            tip = debounce(probe_now, tip, quiet_s=cfg.quiet_seconds, max_stale_s=cfg.max_stale_seconds, first_at=d.clock(),
                           sleep=d.sleep, clock=d.clock, log=d.log)
        # last_tip makes a failure wait for the next move instead of retrying this one. pending_tip makes a restart take
        # the tip up again, so every exit that settles it clears it.
        put(state="syncing", last_tip=tip, pending_tip=tip)
        started = d.clock()
        deferrals, granted_at = 0, None

        def ask() -> tuple[bool, str]:
            return (d.admit_verdict or _admit_verdict)(m, p)

        def probe() -> str | None:
            return probe_tip(d.run, gh, slug, repo.main, None).sha
        while True:
            lock = Lock(os.path.join(state_dir(paths), f"{repo.name}.lock"))
            if not lock.acquire():
                d.log(f"a follow-main run for {repo.name} is already active; skipping")
                put(state="idle", last_result="skipped: another run is active")
                return {"ok": True, "result": "skipped"}
            try:
                st["last_seeded_sha"] = read_status(paths, repo.name).get("last_seeded_sha")  # another instance may have finished
                t0 = d.clock()
                clone = repo.clone(m, p)
                _fetch_origin(m, p, clone, repo.main)
                repo = (d.refresh or manifest.refresh)(m, p, repo, paths.state)  # the fetched tip's own rules
                if repo.follow_main is None:
                    put(state="idle", pending_tip=None, last_result="skipped: the manifest at origin/main no longer declares a seed")
                    return {"ok": True, "result": "no-seed"}
                cfg = repo.follow_main
                if not command:
                    argv = list(cfg.command)
                    put(command=argv)
                windows_route = repo.merge == "windows"
                if windows_route:
                    why = windows_ff(m, repo, d)
                    if why is None:
                        put(windows_ff="ok")
                    else:
                        msg = f"Windows main did not fast-forward to origin; seeding Windows main as it is. {why}"
                        d.log(msg)
                        put(windows_ff="refused: " + why)
                        try:
                            (d.alert or alert)(paths, msg[:240])
                        except OSError as oe:
                            d.log(f"could not write the alert notice: {oe}")
                if windows_route and st.get("windows_ff") != "ok":
                    sha, lag = reach_tip(m, p, repo, tip, d, recheck_s=0, max_s=-1)  # one sync, no wait: never chase the GitHub tip
                elif windows_route:
                    sha, lag = reach_tip(m, p, repo, tip, d, recheck_s=BRIDGE_RECHECK_S, max_s=BRIDGE_MAX_S)
                else:
                    sha, lag = reach_tip(m, p, repo, tip, d)
                t_sync = d.clock() - t0
                seed_path = os.path.join(worktrees._worktree_root(m, p, repo), cfg.worktree)
                if os.path.isdir(seed_path):  # every round, before any early return: a seed that exists keeps its markers
                    try:
                        protect(m, p, repo, seed_path)
                    except (OSError, StileError) as e:
                        d.log(f"could not write the keep markers in {seed_path}: {e}")
                if sha == st.get("last_seeded_sha") and not now:
                    put(state="idle", pending_tip=None, lag=lag, last_result=f"skipped: {sha[:12]} is already seeded")
                    return {"ok": True, "result": "already-seeded", "sha": sha}
                if not now:
                    skipped = ignorable_bump(m, p, repo, cfg, st.get("last_seeded_sha"), sha)
                    if skipped is not None:
                        msg = f"skipped: no build input changed ({skipped} files)"
                        d.log(f"{msg}; {sha[:12]} not seeded, last seeded sha stays {st['last_seeded_sha'][:12]}")
                        put(state="idle", pending_tip=None, lag=lag, last_result=msg, skipped_sha=sha, skipped_base=st.get("last_seeded_sha"))
                        return {"ok": True, "result": "skipped-ignored", "sha": sha, "files": skipped}
                path, hook_fail, created = ensure_worktree(m, p, repo, cfg, sha)
                protect(m, p, repo, path)
                put(state="admitting", worktree=path, lag=lag, hook=hook_fail or ("created" if created else "fast-forwarded"))
                if hook_fail:
                    d.log(f".stile/on-worktree-new failed ({hook_fail}); building cold")
                if cfg.producer_admits or (granted_at is not None and d.clock() - granted_at <= GRANT_FRESH_S):
                    ok, reason = True, ""  # the producer admits each heavy step itself, or the wait below just did
                else:
                    ok, reason = ask()
                if ok:
                    t1 = d.clock()
                    put(state="building")
                    env = build_environment(m, p, dict(os.environ), paths.home)
                    env["STILE_SEED_PRODUCER"] = "1"  # the producer contract: repo scripts enter their lean seed mode
                    env["STILE_SEED_PREV_SHA"] = st.get("last_seeded_sha") or ""
                    code = (d.build or _build)(niced(m, p, argv), path, env)
                    t_build = d.clock() - t1
                    if cfg.producer_admits and code == PRODUCER_ADMIT_DEFERRED:
                        ok, reason = False, f"the producer's own admission said wait (exit {code})"
                    else:
                        timings = {"sync": round(t_sync, 1), "admit_deferred": round(t0 - started, 1), "build": round(t_build, 1)}
                        if code != 0:
                            raise Refused(f"build exited {code} at {sha[:12]} in {path} ({' '.join(argv)}); not retrying until main moves")
                        put(state="idle", pending_tip=None, last_seeded_sha=sha, last_result=f"ok: seeded {sha[:12]}", last_error=None,
                            timings=timings)
                        publish = {"ok": True, "result": "seeded", "sha": sha, "path": path, "timings": timings}
                        break  # published: the lock is released and the check runs after it
            finally:
                lock.release()
            # admission said wait. The repo lock is free while waiting.
            deadline = started + DEFER_MAX_S
            if cfg.producer_admits:  # its own admission timed out: back off, then run it again at the newest tip
                deferrals += 1
                if d.clock() <= deadline:
                    delay = min(PRODUCER_BACKOFF_S * 2 ** (deferrals - 1), BACKOFF_CAP_S)
                    d.log(f"admit says wait ({reason}); skipping this attempt, retrying in {int(delay)} s at the newest tip")
                    put(state="deferred", last_result=f"deferred: {reason}")
                    d.sleep(delay)
                    try:
                        newer = probe()
                        if newer and newer != tip:
                            d.log(f"main moved to {newer[:12]} while deferred; collapsing to it")
                            tip = newer
                            put(last_tip=tip, pending_tip=tip)
                    except (RuntimeError, OSError) as e:
                        d.log(f"transient failure re-reading the tip while deferred: {e}")
                    continue
            else:
                granted, reason, tip = await_admission(ask, reason, tip, deadline, d, probe=probe, note=put)
                if granted:
                    granted_at = d.clock()
                    continue  # prepare again: the worktree moves to the newest tip before the build
            put(state="idle", last_tip=tip, pending_tip=tip, last_result=f"deferred: admit said wait for {int(DEFER_MAX_S)} s ({reason})")
            return {"ok": True, "result": "deferred"}
        # The seed is published and the repo lock is free: judge it now, so a long check never delays the next seed or counts
        # against one round's time (doctor D-F3). Its failure never fails the round and never alerts.
        put(state="checking")
        check = _noop_check(m, p, repo, cfg, paths, sha, d)
        verdict = {"result": check["result"], "pass": check["pass"], "work": check["work"], "reason": check["reason"],
                   "hold": check.get("hold")} if check is not None else None
        held = bool(check and check["result"] == "fail")
        put(state="idle", seed_check=verdict,
            last_result=f"seeded {sha[:12]}; check failed, {builds.hold_words(check)}: {check['reason']}" if held else f"ok: seeded {sha[:12]}")
        return {**publish, **({"check": verdict} if verdict else {})}
    except Refused as e:
        d.log(f"FAILED: {e}")
        if not isinstance(e, AuthError):  # signing in again settles nothing: the tip is still to be seeded
            st["pending_tip"] = None
        put(state="failed", last_result=f"failed: {e}", last_error=str(e))
        if st.get("alerted") != str(e):  # one alert per distinct message, never a storm
            try:
                (d.alert or alert)(paths, str(e)[:240])
            except OSError as oe:
                d.log(f"could not write the alert notice: {oe}")
            put(alerted=str(e))
        raise


def _fm_args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("repo", help="a repo name, `status`, `pause` or `resume`")
    sub.add_argument("name", nargs="?", help="with `status`: one repo; with `pause` or `resume`: the repo")
    sub.add_argument("--reason", default="", help="with `pause`: why (doctor shows it)")
    sub.add_argument("--now", action="store_true", help="do not wait for the tip to move; seed the current tip (dry runs)")
    sub.add_argument("--command", help="run this command line instead of the configured one (dry runs)")
    sub.add_argument("--timeout", default="1h", help="how long one round waits for the tip to move")
    sub.add_argument("--interval", default="30s")


def _pause_resume(m: Machine, p: Placement, paths: Paths, args: argparse.Namespace) -> dict:
    """pause: record it and stop the unit, so install and heal leave it stopped. resume: clear it and start the unit."""
    from . import followunits
    if not args.name:
        raise Usage(f"follow-main {args.repo} needs a repo name")
    repo = m.repo(args.name)
    if repo.follow_main is None or p != "wsl":
        raise Refused(f"{repo.name} has no follow_main on this placement; nothing to {args.repo}")
    unit, marker = followunits.unit_name(repo.name), followunits.pause_file(paths.state, repo.name)
    installed = os.path.exists(os.path.join(followunits.unit_dir(paths.home), followunits.TEMPLATE))

    def systemctl(*a: str) -> None:
        r = _run(["systemctl", "--user", *a], 60.0)
        if r.returncode != 0:
            raise Refused(f"systemctl --user {' '.join(a)} failed: {(r.stderr or r.stdout).strip()[:200]}")

    if args.repo == "pause":
        os.makedirs(os.path.dirname(marker), exist_ok=True)
        with open(marker, "w", encoding="utf-8") as f:
            json.dump({"reason": args.reason, "at": time.time()}, f)
        if installed:  # disabled, so a reboot or user-manager restart does not start it again
            systemctl("disable", "--now", unit)
        return {"paused": repo.name, "text": f"paused {repo.name}: " + (f"{unit} disabled and stopped" if installed else "the unit is not installed")
                                              + f"; install and heal leave it alone. Resume: {followunits.resume_hint(repo.name)}\n"}
    if not installed:
        _remove(marker)
        return {"resumed": repo.name, "text": f"resumed {repo.name}: the unit is not installed; stile install --user will enable it\n"}
    systemctl("enable", "--now", unit)  # the marker stays if this fails
    _remove(marker)
    return {"resumed": repo.name, "text": f"resumed {repo.name}: {unit} enabled and started\n"}


def followunits_hint(repo: str) -> str:
    from . import followunits
    return f"nothing to do; {followunits.resume_hint(repo)} to resume"


def _remove(path: str) -> None:
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def cmd_follow_main(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    paths = paths_for(p, os.environ)
    if args.repo == "status":
        names = [args.name] if args.name else [r.name for r in m.repos if r.follow_main]
        if not names:
            return {"repos": {}, "text": "no repo opts in to follow_main\n"}
        data = {n: read_status(paths, n) for n in names}
        return {"repos": data, "text": "\n".join(render_status(v, time.time()) for v in data.values())}
    if args.repo in ("pause", "resume"):
        return _pause_resume(m, p, paths, args)
    if args.name:
        raise Usage("a second name is only for `follow-main status`, `pause` and `resume`")
    import shlex
    res = run_round(m, p, m.repo(args.repo), paths, command=shlex.split(args.command) if args.command else None,
                    now=args.now, timeout_s=notice.parse_duration(args.timeout),
                    interval_s=notice.parse_duration(args.interval))
    if res.get("result") == "paused":
        res["text"] = f"paused: {followunits_hint(args.repo)}\n"
        return res
    res["text"] = f"{res['result']}" + (f": {res['sha']}" if res.get("sha") else "") + "\n"
    return res


cli.register("wait-main", _wait_args, cmd_wait_main)
cli.register("follow-main", _fm_args, cmd_follow_main)
