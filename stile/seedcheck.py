"""The no-op check: after follow-main produces a seed, restore it into a fresh scratch worktree the way an agent gets it,
run the repo's declared build, and measure the work it did. A seed passes when the build did none (docs/build-seeds.md).

Work is counted one of three ways (the manifest's `[build.incremental] counter`):
- `files` (default): build-output files, under the repo's `[build] outputs` and the built-in output directories, whose
  mtime or size changed, or that appeared or vanished, between the restore and the end of the build;
- `msbuild-corecompile`: executions of the CoreCompile target in a detailed MSBuild log (or a .binlog replayed to one);
- `cargo-fresh`: `compiler-artifact` messages with `"fresh": false` in `cargo --message-format=json` output.
The parsers read text and run nothing, so each is tested on fixture output.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterable

from . import builds, spawn
from .errors import Refused, StileError
from .machine import FollowMain, Incremental, Machine, Placement, RepoFacts
from .paths import Paths

CHECK = "noop"
ADMIT_WAIT_MAX_S = 2 * 3600.0
PRUNE = {".git", "node_modules", ".venv"}
BUILTIN_OUTPUT_DIRS = frozenset({"bin", "obj", "target", "dist", "build", ".gradle"})
_MSBUILD_NODE = re.compile(r"^\s*(?:(\d+)>)?\s*(.*)$")
_CORECOMPILE = re.compile(r'^Target "CoreCompile" in (?:file ".*?" from )?project "(.+?)"')


def count_msbuild_corecompile(lines: Iterable[str]) -> int:
    """Executions of the CoreCompile target in a detailed (or diagnostic) MSBuild text log. A `Target "CoreCompile" in ...
    from project "P"` line starts one; `Skipping target "CoreCompile"` or a false condition ends it as skipped, and
    `Building target "CoreCompile" completely|partially` as executed. Node prefixes (`3>`) keep parallel builds apart."""
    pending: dict[str, bool] = {}
    ran = 0
    for raw in lines:
        node, text = _MSBUILD_NODE.match(raw.rstrip("\r\n")).groups()  # type: ignore[union-attr]
        node = node or ""
        if _CORECOMPILE.match(text):
            pending[node] = True
        elif pending.get(node):
            if text.startswith('Building target "CoreCompile"'):
                ran += 1
                pending[node] = False
            elif text.startswith('Skipping target "CoreCompile"') or text.startswith('Target "CoreCompile" skipped'):
                pending[node] = False
    return ran


def count_cargo_fresh(lines: Iterable[str]) -> int:
    """`compiler-artifact` messages with fresh=false in `cargo --message-format=json` output; other lines are ignored."""
    n = 0
    for line in lines:
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if isinstance(d, dict) and d.get("reason") == "compiler-artifact" and d.get("fresh") is False:
            n += 1
    return n


def output_dirs(manifest_outputs: Iterable[str]) -> frozenset[str]:
    return BUILTIN_OUTPUT_DIRS | frozenset(manifest_outputs)


def snapshot(root: str, dirs: frozenset[str]) -> dict[str, tuple[int, int]]:
    """(mtime_ns, size) of every file below a directory named in `dirs` (at any depth) under `root`."""
    out: dict[str, tuple[int, int]] = {}
    for top, names, files in os.walk(root):
        names[:] = [n for n in names if n not in PRUNE]
        rel = os.path.relpath(top, root).split(os.sep)
        if not any(part in dirs for part in rel):
            continue
        for f in files:
            path = os.path.join(top, f)
            try:
                st = os.lstat(path)
            except OSError:
                continue
            out[path] = (st.st_mtime_ns, st.st_size)
    return out


def changed_files(before: dict, after: dict) -> int:
    return sum(1 for k in before.keys() | after.keys() if before.get(k) != after.get(k))


Build = Callable[[list[str], str, dict, float], tuple[int, str]]  # (argv, cwd, env, timeout) -> (exit code, path of the output file)


def run_build(argv: list[str], cwd: str, env: dict, timeout_s: float) -> tuple[int, str]:
    """The real build: stdout and stderr go to a temp file (a detailed log is large); the caller reads and deletes it."""
    fd, out = tempfile.mkstemp(prefix="stile-check-", suffix=".log")
    try:
        with os.fdopen(fd, "wb") as f:
            try:
                code = subprocess.run(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT,
                                      timeout=timeout_s, check=False, **spawn.kw()).returncode
            except subprocess.TimeoutExpired:
                code = 124
    except BaseException:
        os.unlink(out)
        raise
    return code, out


def _lines(path: str) -> Iterable[str]:
    with open(path, encoding="utf-8", errors="replace") as f:
        yield from f


def replay_binlog(binlog: str, cwd: str, env: dict) -> str:
    """Replay a .binlog to a detailed text log with `dotnet msbuild`; returns the log's path (the caller deletes it)."""
    fd, out = tempfile.mkstemp(prefix="stile-binlog-", suffix=".log")
    os.close(fd)
    proc = subprocess.run(["dotnet", "msbuild", binlog, "-noconlog", f"-flp:logfile={out};verbosity=detailed"], cwd=cwd, env=env,
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=1800, check=False, **spawn.kw())
    if proc.returncode != 0:
        os.unlink(out)
        raise Refused(f"cannot replay {binlog} (exit {proc.returncode}): {(proc.stdout + proc.stderr).strip()[-200:]}")
    return out


def measure(inc: Incremental, root: str, output: str, before: dict, after: dict, env: dict,
            replay: Callable[[str, str, dict], str] = replay_binlog) -> tuple[int, str]:
    """(work, what it counted) for one finished build."""
    if inc.counter == "files":
        return changed_files(before, after), "output files changed"
    if inc.counter == "cargo-fresh":
        return count_cargo_fresh(_lines(output)), "cargo units not fresh"
    source, temp = output, None
    if inc.log:
        source = os.path.join(root, inc.log)
        if not os.path.exists(source):
            raise Refused(f"the build wrote no {inc.log}, which [build.incremental] log names")
        if source.endswith(".binlog"):
            source = temp = replay(source, root, env)
    try:
        return count_msbuild_corecompile(_lines(source)), "CoreCompile targets run"
    finally:
        if temp:
            os.unlink(temp)


def build_command(repo: RepoFacts) -> Incremental | None:
    """What the check runs: `[build.incremental]`, else the manifest's `build` mode with the file counter, else nothing."""
    mf = repo.manifest
    if mf is None:
        return None
    if mf.incremental is not None:
        return mf.incremental
    if "build" in mf.modes:
        return Incremental(command=mf.modes["build"])
    return None


def check_path(m: Machine, p: Placement, repo: RepoFacts, sha: str) -> str:
    from . import worktrees
    return os.path.join(worktrees._worktree_root(m, p, repo), f"seed-check-{sha[:12]}")


def noop_check(m: Machine, p: Placement, repo: RepoFacts, cfg: FollowMain, paths: Paths, sha: str, *,
               admit: Callable[[], tuple[bool, str]] | None, release: Callable[[], None] = lambda: None,
               build: Build = run_build, sleep: Callable[[float], None] = time.sleep,
               clock: Callable[[], float] = time.monotonic, wall: Callable[[], float] = time.time,
               env: dict | None = None, log: Callable[[str], None] = lambda s: None) -> dict | None:
    """Run and record the no-op check for the seed of `sha`. Returns the logged entry, or None when the repo declares no build
    command to check with (nothing is logged). A failing seed is added to the held list; a passing one is released from it."""
    from . import follow, worktrees
    inc = build_command(repo)
    if inc is None:
        return None
    state = paths.state
    started = clock()
    builds.release(state, repo.name, sha)  # judged afresh, so a re-check of a held sha can pass

    def done(passed: bool | None, work: int | None, reason: str) -> dict:
        if passed is False:
            builds.hold(state, repo.name, sha)
        return builds.record(state, repo=repo.name, seed=sha, check=CHECK, passed=passed, work=work,
                             duration=clock() - started, reason=reason, now=wall())

    waited, delay = 0.0, follow.ADMIT_POLL_S
    while admit is not None:
        ok, why = admit()
        if ok:
            break
        if waited >= ADMIT_WAIT_MAX_S:
            return done(None, None, f"not run: stile admit said wait for {int(waited)} s ({why})")
        log(f"check: admit says wait ({why}); retrying in {int(delay)} s")
        sleep(delay)
        waited += delay
        delay = min(delay * 2, follow.BACKOFF_CAP_S)
    path = check_path(m, p, repo, sha)
    made = False
    output = None
    try:
        if os.path.exists(path):  # a leftover of an earlier check of this sha whose removal was refused
            try:
                worktrees.remove_worktree(m, p, path, force=True)
            except StileError as e:
                return done(False, None, f"an earlier scratch worktree {path} is still there and cannot be removed: {e}")
        try:
            res = worktrees.new_worktree(m, p, repo, None, start=None, path=path, detach=sha)
        except StileError as e:
            return done(False, None, f"could not create the scratch worktree: {e}")
        made = True
        restore = res.hook or "no on-worktree-new hook"
        before = snapshot(path, output_dirs(repo.manifest.build_outputs if repo.manifest else ()))
        argv = follow.niced(m, p, list(inc.command))
        benv = dict(env) if env is not None else follow.build_environment(m, p, dict(os.environ), paths.home)
        code, output = build(argv, path, benv, float(inc.timeout_seconds))
        if code != 0:
            return done(False, None, f"the build exited {code} in the scratch worktree ({' '.join(inc.command)})")
        after = snapshot(path, output_dirs(repo.manifest.build_outputs if repo.manifest else ()))
        try:
            work, what = measure(inc, path, output, before, after, benv)
        except (Refused, OSError) as e:
            return done(False, None, f"could not count work: {e}")
        if work:
            return done(False, work, f"{work} {what} in a second build after the restore ({restore})")
        return done(True, 0, f"no work: 0 {what} ({restore})")
    finally:
        release()
        if output and os.path.exists(output):
            os.unlink(output)
        if made:
            try:
                worktrees.remove_worktree(m, p, path, force=True)
            except StileError as e:
                log(f"check: could not remove the scratch worktree {path}: {e}")
