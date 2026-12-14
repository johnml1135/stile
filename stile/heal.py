"""`stile heal`: apply every repair that cannot lose work, so agents are not stopped by machine drift.

Each repair is lossless: a moved ref is first kept on a backup branch, a removed lock file is empty bookkeeping
left by a dead git, and config changes restore what stile configured. What heal cannot fix safely it reports.
Runs on a timer (installed by `stile install`); each run appends to <state>/heal/heal.jsonl, and `stile heal
--digest` lists the last day's repairs and problems for the owner.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import shutil
import subprocess
import time
from collections.abc import Callable

from . import cli, clones, confine, disk_reclaim, gitx, manifest, placement, spawn, worktree_state, worktrees
from .errors import Refused, StileError
from .machine import PLACEMENTS, Machine, Placement, RepoFacts
from .paths import paths_for

STALE_LOCK_S = 30 * 60
DIGEST_S = 24 * 3600


def git_running(p: Placement) -> bool:
    """True when any git process runs on this placement (a lock file may then be live)."""
    if p == "windows":
        r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq git.exe", "/NH"], capture_output=True, text=True,
                           timeout=30, stdin=subprocess.DEVNULL, **spawn.kw())
        return "git.exe" in r.stdout.lower()
    return worktree_state.ProcSnapshot().git_running()


def boot_time(p: Placement) -> float | None:
    """When this placement last booted; a lock file older than that belongs to a dead git."""
    try:
        if p == "windows":
            import ctypes
            return time.time() - ctypes.windll.kernel32.GetTickCount64() / 1000  # type: ignore[attr-defined]
        with open("/proc/stat", encoding="ascii") as f:
            for line in f:
                if line.startswith("btime "):
                    return float(line.split()[1])
    except (OSError, AttributeError, ValueError):
        pass
    return None


def _act(repo: str, kind: str, status: str, detail: str) -> dict:
    return {"repo": repo, "kind": kind, "status": status, "detail": detail}


def heal_bridge_remote(m: Machine, p: Placement, repo: RepoFacts, clone: str, dry: bool) -> list[dict]:
    """Wire a clone the way `stile clone-configure` does when its bridge remote is missing or wrong (D-R4)."""
    try:
        problems = clones.bridge_remote_problems(m, p, repo)
    except clones.ConfigReadError as e:  # a broken config is not an unset remote: leave the clone alone and say why
        return [_act(repo.name, "bridge-remote", "failed", f"{e}; clone left as it is")]
    if not problems:
        return []
    peer = placement.other(p)
    detail = "; ".join(problems)
    detail += (f". Overwrites remote.{peer}.url/pushurl/fetch; also sets remote.{peer}.tagOpt=--no-tags, pull.ff=only,"
               " worktree.useRelativePaths=false and unsets gc.worktreePruneExpire")
    if not dry:
        clones.configure(m, p, repo)
    return [_act(repo.name, "bridge-remote", "would" if dry else "fixed", detail)]


def heal_config(m: Machine, p: Placement, repo: RepoFacts, clone: str, dry: bool) -> list[dict]:
    out = []
    ff = gitx.run_git(m, p, clone, "config", "--get", "pull.ff", check=False).out.strip()
    if ff != "only":
        if not dry:
            gitx.run_git(m, p, clone, "config", "pull.ff", "only")
        out.append(_act(repo.name, "config", "would" if dry else "fixed", f"pull.ff {ff or 'unset'} -> only"))
    expire = gitx.run_git(m, p, clone, "config", "--get-all", "gc.worktreePruneExpire", check=False).out.strip()
    if expire:
        if not dry:
            gitx.run_git(m, p, clone, "config", "--unset-all", "gc.worktreePruneExpire", check=False)
        out.append(_act(repo.name, "config", "would" if dry else "fixed", f"unset gc.worktreePruneExpire={expire}"))
    return out


def heal_locks(m: Machine, p: Placement, repo: RepoFacts, clone: str, dry: bool) -> list[dict]:
    """Lift worktree locks whose reason is a placement name: the pre-switch side markers, which stile no longer uses."""
    out = []
    listing = gitx.run_git(m, p, clone, "worktree", "list", "--porcelain").out
    for block in listing.split("\n\n"):
        lines = block.splitlines()
        path = next((ln[len("worktree "):] for ln in lines if ln.startswith("worktree ")), None)
        reason = next((ln[len("locked"):].strip() for ln in lines if ln.startswith("locked")), None)
        if path is None or reason not in PLACEMENTS:
            continue
        if not os.path.isdir(path):  # its folder is missing: the lock is all that keeps its registration
            out.append(_act(repo.name, "unlock", "skipped", f"{path}: folder missing, lock kept"))
            continue
        if not dry:
            r = gitx.run_git(m, p, clone, "worktree", "unlock", path, check=False)
            if r.code != 0:
                out.append(_act(repo.name, "unlock", "failed", f"{path}: {r.err.strip()[:200]}"))
                continue
        out.append(_act(repo.name, "unlock", "would" if dry else "fixed", path))
    return out


def heal_lock_files(m: Machine, p: Placement, repo: RepoFacts, clone: str, dry: bool, *,
                    busy: Callable[[Placement], bool] | None = None, now: float | None = None,
                    booted: float | None = None) -> list[dict]:
    """Remove index.lock / HEAD.lock files left by a dead git: older than this placement's boot, or older than
    STALE_LOCK_S while no git runs on this placement."""
    common = gitx.run_git(m, p, clone, "rev-parse", "--path-format=absolute", "--git-common-dir").out.strip()
    now = time.time() if now is None else now
    booted = boot_time(p) if booted is None else booted
    found, dead = [], []
    for d in [common, *glob.glob(os.path.join(common, "worktrees", "*"))]:
        for f in worktree_state.git_locks([d]):
            try:
                mtime = os.path.getmtime(f)
            except OSError:
                continue
            if booted is not None and mtime < booted:
                dead.append(f)
            elif now - mtime >= STALE_LOCK_S:
                found.append(f)
    out = []
    if found and (busy or git_running)(p):
        out.append(_act(repo.name, "lock-file", "skipped", f"{len(found)} old lock file(s); git is running, next run"))
        found = []
    for f in dead + found:
        if not dry:
            try:
                os.remove(f)
            except OSError as e:
                out.append(_act(repo.name, "lock-file", "failed", f"{f}: {e}"))
                continue
        out.append(_act(repo.name, "lock-file", "would" if dry else "fixed", f))
    return out


def heal_inherited_config(m: Machine, p: Placement, repo: RepoFacts, clone: str, dry: bool) -> list[dict]:
    """A worktree made by `git worktree add` inside an adopted worktree carries that worktree's config.worktree
    (doctor D-X8). Its parity keys stay as they are, so the checkout's status does not change; heal gives the
    worktree its own copy of the excludes file and its own stile.parityFor, so removing the other worktree
    cannot take them away."""
    from . import adopt
    out = []
    for row in adopt.inherited_configs(clone):
        admin = os.path.join(clone, ".git", "worktrees", row["admin_id"])
        cw = os.path.join(admin, "config.worktree")
        what = []
        src = row.get("excludes_file")
        if src:
            own = os.path.join(admin, adopt.EXCLUDE_FILE)
            what.append(f"core.excludesFile -> {own}")
            if not dry:
                try:
                    with open(src, "rb") as f:
                        data = f.read()
                except OSError:
                    data = b""
                with open(own, "wb") as f:
                    f.write(data)
                gitx.run_git(m, p, clone, "config", "--file", cw, "core.excludesFile", own.replace(os.sep, "/"))
        if row.get("parity_for"):
            what.append(f"stile.parityFor {row['parity_for']} -> {row['admin_id']}")
            if not dry:
                gitx.run_git(m, p, clone, "config", "--file", cw, adopt.PARITY_MARK, row["admin_id"])
        out.append(_act(repo.name, "worktree-config", "would" if dry else "fixed",
                        f"{row['admin_id']}: " + "; ".join(what)))
    return out


def heal_main(m: Machine, p: Placement, repo: RepoFacts, dry: bool) -> list[dict]:
    """Bring local main up to its source: fast-forward, or (where main only follows the source) resync with a backup."""
    if dry:
        return []
    try:
        old = gitx.run_git(m, p, repo.clone(m, p), "rev-parse", "--verify", "--quiet", "refs/heads/" + repo.main,
                           check=False).out.strip()
        sha, note = clones.sync_main_report(m, p, repo)
    except StileError as e:
        return [_act(repo.name, "main", "failed", str(e))]
    if note == clones.DIRECT_DIVERGED_NOTE:
        return [_act(repo.name, "main", "failed", note)]
    if note and note not in (clones.BEHIND_NOTE, clones.AHEAD_NOTE):
        return [_act(repo.name, "main", "fixed", note)]
    if old and sha != old:
        return [_act(repo.name, "main", "fixed", f"fast-forwarded {old[:9]} -> {sha[:9]}")]
    return []


def heal_audit(p: Placement, dry: bool, *, audit_script: str | None = None,
               run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> list[dict]:
    """The deployment audit the machine file names (`placements.wsl.audit_script`), on WSL: `bash <script>` reports drift and
    `bash <script> --fix` repairs it. Its stdout lines are `FIXED <what>`, `DRIFT <what>` or `MISSING <what>`; exit 0 or 1 is a
    normal answer. None named means no audit; a named script that does not exist is a fault, not a skip."""
    if p != "wsl" or not audit_script:
        return []
    if not os.path.isfile(audit_script):
        return [_act("audit", "deployment", "failed",
                     f"placements.wsl.audit_script is {audit_script} but it does not exist; fix audit_script in the machine file or remove it")]
    try:
        r = run(["bash", audit_script, *([] if dry else ["--fix"])], capture_output=True, text=True, timeout=120,
                stdin=subprocess.DEVNULL, **spawn.kw())
    except (OSError, subprocess.TimeoutExpired) as e:
        return [_act("audit", "deployment", "failed", str(e))]
    out = []
    for line in r.stdout.splitlines():
        word, _, rest = line.partition(" ")
        if word == "FIXED":
            out.append(_act("audit", "deployment", "fixed", rest))
        elif word in ("DRIFT", "MISSING"):
            out.append(_act("audit", "deployment", "would", f"{rest} ({word.lower()})"))
    if not dry and r.returncode not in (0, 1):
        out.append(_act("audit", "deployment", "failed", (r.stderr or r.stdout).strip()[:200]))
    return out


def dotnet_tool_cache_dir(env: dict | None = None) -> str:
    env = os.environ if env is None else env
    home = env.get("DOTNET_CLI_HOME") or os.path.expanduser("~")
    return os.path.join(home, ".dotnet", "toolResolverCache")


def heal_dotnet_tool_cache(dry: bool, *, cache_dir: str | None = None) -> list[dict]:
    """Drop dotnet's local-tool lookups that point at a file that is gone (NUGET_PACKAGES moved, or the
    worktree they were restored in was removed). `dotnet tool restore` keeps such an entry, so the tool fails
    with "Run dotnet tool restore" forever; without it, the next restore writes a correct one."""
    cache_dir = cache_dir or dotnet_tool_cache_dir()
    out = []
    for f in sorted(glob.glob(os.path.join(cache_dir, "*", "*"))):
        try:
            with open(f, encoding="utf-8-sig") as fh:
                entries = json.load(fh)
        except (OSError, ValueError):
            continue
        if not isinstance(entries, list):
            continue
        keep = [e for e in entries if not isinstance(e, dict) or os.path.isfile(str(e.get("PathToExecutable", "")))]
        gone = len(entries) - len(keep)
        if not gone:
            continue
        if not dry:
            try:
                if keep:
                    with open(f, "w", encoding="utf-8") as fh:
                        json.dump(keep, fh, separators=(",", ":"))
                else:
                    os.remove(f)
            except OSError as e:
                out.append(_act("dotnet", "tool-cache", "failed", f"{f}: {e}"))
                continue
        out.append(_act("dotnet", "tool-cache", "would" if dry else "fixed",
                        f"{os.path.basename(f)}: {gone} lookup(s) to missing files"))
    return out


STRAY_DEPTH = 4


def _gitdir_of(path: str) -> str | None:
    try:
        with open(os.path.join(path, ".git"), encoding="utf-8", errors="replace") as f:
            line = f.readline().strip()
    except OSError:
        return None
    return line[len("gitdir: "):] if line.startswith("gitdir: ") else None


def find_strays(root: str, depth: int = STRAY_DEPTH) -> list[str]:
    """WSL worktrees under `root` whose .git file still points into a Windows clone (/mnt/...)."""
    out, todo = [], [(root, 0)]
    while todo:
        d, level = todo.pop()
        try:
            entries = list(os.scandir(d))
        except OSError:
            continue
        for e in entries:
            if not e.is_dir(follow_symlinks=False) or e.name.startswith(".") or e.name == "node_modules":
                continue
            if os.path.lexists(os.path.join(e.path, ".git")):  # a checkout: never descend into it
                g = _gitdir_of(e.path)
                if g and g.startswith("/mnt/"):
                    out.append(e.path)
            elif level + 1 < depth:
                todo.append((e.path, level + 1))
    return sorted(out)


def heal_strays(m: Machine, p: Placement, dry: bool, only: set[str] | None = None) -> list[dict]:
    """Adopt WSL worktrees that a raw `git worktree add` attached to a Windows clone (stile worktree adopt)."""
    if p != "wsl":
        return []
    from . import adopt as adopt_mod
    plans = []
    for path in find_strays(m.placements[p].repos_root):
        facts = adopt_mod._repo_of_path(m, p, path)
        if facts is None or (only and facts.name not in only):
            continue
        plans.append(adopt_mod.plan(m, p, path, source=adopt_mod._default_source(m, p, facts), repo=facts.name))
    if not plans:
        return []
    res = adopt_mod.adopt(m, p, plans, dry_run=dry, busy_retry=0)
    repo_of = {pl.worktree: pl.repo for pl in plans}

    def act(entry: dict, status: str, detail: str) -> dict:
        return _act(repo_of.get(entry.get("worktree", ""), "?"), "adopt", status, detail)

    acts = [act(a, "fixed", a["worktree"]) for a in res["adopted"]]
    acts += [act(a, "would", a["worktree"]) for a in res.get("planned", [])]
    acts += [act(a, "skipped", f"{a['worktree']}: {a['reason']}") for a in res["skipped"]]
    acts += [act(a, "failed", f"{a['worktree']}: {a.get('error', '')}") for a in res["failed"] + res[adopt_mod.STUCK]]
    return acts


def sccache_builds(p: Placement, run) -> list[str] | None:
    """Compile processes on this placement: cargo, rustc and sccache clients (an sccache with arguments; the bare
    server is not one). None when the process list cannot be read."""
    if p == "windows":
        argv = ["powershell.exe", "-NoProfile", "-Command",
                "Get-CimInstance Win32_Process | Where-Object { $_.Name -match '^(cargo|rustc|sccache)(\\.exe)?$' } | "
                "ForEach-Object { $_.Name + '|' + $_.CommandLine }"]
    else:
        argv = ["ps", "-eo", "comm=,args="]
    r = run(argv, 60.0)
    if r.code != 0:
        return None
    found = []
    for line in r.out.splitlines():
        if p == "windows":
            name, _, cmd = line.partition("|")
            cmd = cmd.strip()
            rest = cmd.split('"', 2)[2] if cmd.startswith('"') and cmd.count('"') >= 2 else cmd.partition(" ")[2]
            args = len(rest.split())
        else:
            parts = line.split(None, 1)
            if not parts:
                continue
            name, cmd = parts[0], parts[1] if len(parts) > 1 else ""
            args = len(cmd.split()) - 1
        stem = name.lower().removesuffix(".exe")
        if stem in ("cargo", "rustc") or (stem == "sccache" and args > 0):
            found.append(stem)
    return found


def heal_sccache(m: Machine, p: Placement, dry: bool, *, run=None, env=None) -> list[dict]:
    """A broken sccache server fails every compile that goes through it (doctor D-W12 / D-L12), and so does one that
    caches in the wrong directory. Only then: stop the server, start it with this placement's port and cache dir, check
    `--show-stats` again. A healthy server is never restarted, since that would kill the compiles in flight, and neither
    is one while cargo, rustc or an sccache client runs on this placement ("deferred: builds running"). A server of the
    other placement on this port is reported, never stopped. A timeout is confirmed once more before acting, as a busy
    server is slow."""
    from . import doctor, doctor_hosts as dh
    run, env = run or doctor._run, os.environ if env is None else env
    state, detail, exe = dh.sccache_probe(m, p, run, env)
    if state == "broken" and "timed out" in detail:
        state, detail, exe = dh.sccache_probe(m, p, run, env)
    if state == "wrong-placement":
        return [_act("sccache", "server", "failed", f"{detail}; not stopped, set a distinct build.sccache_port per placement")]
    if state not in ("broken", "wrong-dir", "wrong-size"):
        return []
    busy = sccache_builds(p, run)
    if busy is None:
        return [_act("sccache", "server", "skipped", f"deferred: cannot tell whether builds are running ({detail})")]
    if busy:
        return [_act("sccache", "server", "skipped", f"deferred: builds running ({len(busy)} compile processes) ({detail})")]
    if dry:
        return [_act("sccache", "server", "would", f"restart: {detail}")]
    cenv = dh.sccache_client_env(m, p)
    run([exe, "--stop-server"], 60.0, env=cenv)
    started = run([exe, "--start-server"], 60.0, env=cenv)
    state, after, _ = dh.sccache_probe(m, p, run, env)
    if state == "ok":
        return [_act("sccache", "server", "fixed", f"restarted ({detail}); --show-stats answers again")]
    return [_act("sccache", "server", "failed",
                 f"restart did not help ({after}; --start-server exit {started.code})")]


def heal_disk_reclaim(m: Machine, p: Placement, dry: bool, *, free_of=None, env=None, run=None, now: float | None = None,
                      root: str | None = None, holders=None, windows_lines=None, remover=None, detail_dir: str | None = None,
                      load1: float | None = None) -> list[dict]:
    """Free space on a disk that is below its `warn_gb` (ADR 0010); a disk at or above it is left alone. Only items on a low
    disk are touched, in this order, and a disk that the earlier steps lifted above its warn line is not touched further
    (cache caps are enforced by `heal_caches` on every run, low disk or not):
      1. temp folders and files that nothing changed for `disk_reclaim.temp_age_hours` and no live process holds, that are
         this user's alone (see disk_reclaim.stale_temp);
      2. clean, landed worktrees idle for `disk_reclaim.worktree_idle_hours`, through the worktree remover and its verdict,
         never forced.
    The worktree survey (2) is deferred, with the reason in the result, while load1 is above the admit load limit.
    Every deletion is logged with its size, and the last line says how much was freed. stile never compacts a disk image."""
    from . import doctor, doctor_hosts as dh
    facts = m.placements[p]
    free_of = free_of or disk_reclaim.free_gb
    env = dict(os.environ if env is None else env)
    now = time.time() if now is None else now
    low = disk_reclaim.low_disks(facts.disks, free_of)
    if not low:
        return []
    free0 = {d.name: f for d, f in low}
    freed: dict[str, int] = {}
    acts: list[dict] = []
    verb = "would delete" if dry else "deleted"

    def wanted(path: str) -> str | None:
        """The name of the low disk `path` sits on, while that disk is still below warn after what is freed so far."""
        d = disk_reclaim.disk_of(p, path, facts.disks)
        if d is None or d.name not in free0 or free0[d.name] + freed.get(d.name, 0) / disk_reclaim.GIB >= d.warn_gb:
            return None
        return d.name

    def took(disk: str, n: int) -> None:
        freed[disk] = freed.get(disk, 0) + n

    # 1. temp
    tmp = root or disk_reclaim.temp_root(env)
    windows = os.name == "nt"
    if windows and not root and not tmp:
        acts.append(_act("temp", "disk-reclaim", "skipped", "temp folder is not inside the current user's own profile (shared or "
                         "unknown): not touched"))
    elif tmp and os.path.isdir(tmp) and wanted(tmp):
        acts += _reclaim_temp(m, p, dry, tmp, wanted, took, free0, freed, now, holders, windows_lines, windows, env, detail_dir)


    # 2. worktrees: clean, landed and idle, on the verdict
    if any(wanted(d.path) for d, _ in low):
        from . import admit
        later = admit.scan_deferral(m, p, load1=load1)
        if later:  # the survey is the heavy part; temp cleanup above already ran, and the next heal run tries again
            acts.append(_act("*", "disk-reclaim", "skipped", f"worktree survey deferred to a later run: {later}"))
        else:
            acts += _reclaim_worktrees(m, p, dry, wanted, took, now, remover)

    total = sum(freed.values())
    names = ", ".join(f"{d.name} {f:.1f} GB free (warn {d.warn_gb:g})" for d, f in low)
    if total:
        acts.append(_act("*", "disk-reclaim", "would" if dry else "fixed",
                         f"{'would free' if dry else 'freed'} {disk_reclaim.gb(total)} on {names}"))
    else:
        acts.append(_act("*", "disk-reclaim", "skipped", f"below warn: {names}; nothing could be {'reclaimed' if not dry else 'found to reclaim'}"))
    return acts


def heal_caches(m: Machine, p: Placement, dry: bool, *, run=None, env=None, now: float | None = None,
                detail_dir: str | None = None) -> list[dict]:
    """Enforce every cache cap of `build.caches` on every run, whatever the disks hold (ADR 0010): a cache over its cap loses
    its least recently used units (stile/cache_cap.py), whole units only. The tool's own pruning goes first where one
    exists (`uv cache prune`; sccache evicts by itself on write, but only then, so an idle over-cap sccache is trimmed here
    with its server stopped). A path that is not the kind's cache (home, a repo root, the wrong layout) is refused with a failed
    action and nothing is deleted. Nothing runs while an admit lease is held or a tool that uses the cache is running, and
    that is checked again before every batch of deletions. On Windows eviction is report-only until it has been live-tested."""
    from . import cache_cap, doctor
    run = run or doctor._run
    env = dict(os.environ if env is None else env)
    now = time.time() if now is None else now
    acts: list[dict] = []
    for c in m.placements[p].build.caches:
        if (why := cache_cap.refusal(m, p, c)):
            acts.append(_act(c.name, "cache-cap", "failed", f"refused, nothing deleted: {why}"))
            continue
        if not os.path.isdir(c.path):
            continue
        total = cache_cap.tree_size(c.path)
        if total <= c.cap_bytes:
            continue
        acts += _enforce_cache(m, p, dry or p == "windows", run, env, c, total, now, detail_dir)
    return acts


def _enforce_cache(m, p, dry, run, env, c, total, now, detail_dir) -> list[dict]:
    from . import admit, cache_cap, doctor_hosts as dh
    over = f"{c.path} is {disk_reclaim.gb(total)}, over its {c.cap} cap"

    def skip(why: str) -> list[dict]:
        return [_act(c.name, "cache-cap", "skipped", f"deferred: {why} ({over})")]

    def active() -> str | None:
        if admit.read_leases(admit._admit_dir(p), prune=False)[0]:
            return "an admit lease is held (a build was admitted)"
        busy = cache_cap.running(c.kind, p, run)
        if busy is None:
            return "cannot tell whether builds are running"
        return f"{c.kind} tools running ({len(busy)} processes)" if busy else None
    if (why := active()):
        return skip(why)
    if c.kind == "uv":
        return _prune_uv(p, dry, run, env, c, total, over)
    size, fixed, drop = cache_cap.plan(c.kind, c.path, c.cap_bytes)
    if not drop:
        if fixed >= c.cap_bytes:
            return [_act(c.name, "cache-cap", "failed", f"{over}, but {disk_reclaim.gb(fixed)} of it is not evictable units "
                         f"(index, metadata, other folders), so the cap can never be met by eviction: nothing deleted; raise the cap or empty it by hand")]
        return [_act(c.name, "cache-cap", "skipped", f"{over}, and it holds no unit stile may evict")]
    if (why := active()):  # planning walked the whole cache; whatever started meanwhile gets the cache back
        return skip(why)
    freed = sum(u.size for u in drop)
    what = f"{len(drop)} {c.kind} unit{'' if len(drop) == 1 else 's'} ({disk_reclaim.gb(freed)}), {disk_reclaim.gb(size)} down to the {c.cap} cap"
    if dry:
        return _cache_log(c, what + (" (report-only on Windows until live-tested)" if p == "windows" else ""), drop, "would", "would delete",
                          detail_dir, p, now, True, env, [])
    exe = cenv = None
    if c.kind == "sccache":
        _, _, exe = dh.sccache_probe(m, p, run, env)
        if not exe:
            return skip("sccache is not found, so its server cannot be stopped before entries are deleted")
        cenv = dh.sccache_client_env(m, p)
        run([exe, "--stop-server"], 60.0, env=cenv)
        if (why := active()):  # something started while the server was stopping: give it its server back, evict nothing
            out = skip(f"{why} appeared after the server was stopped; it was started again, nothing deleted")
            out += _start_server(run, exe, cenv, c)
            return out
    n, errors, done, stopped = cache_cap.evict(drop, c.path, active)
    out = _cache_log(c, what.replace(disk_reclaim.gb(freed), disk_reclaim.gb(n)), done, "failed" if errors else "fixed", "deleted",
                     detail_dir, p, now, False, env, errors)
    if stopped:
        out.append(_act(c.name, "cache-cap", "skipped", f"stopped after {len(done)} of {len(drop)} units: {stopped}"))
    if exe:
        out += _start_server(run, exe, cenv, c)
    return out


def _start_server(run, exe, cenv, c) -> list[dict]:
    started = run([exe, "--start-server"], 60.0, env=cenv)
    if started.code == 0 or run([exe, "--show-stats"], 60.0, env=cenv).code == 0:  # a client already started one: that is fine
        return []
    return [_act(c.name, "cache-cap", "failed",
                 f"--start-server exits {started.code}, so compiles have no cache server: {(started.err or started.out).strip()[:160]}")]


def _prune_uv(p, dry, run, env, c, total, over) -> list[dict]:
    exe = shutil.which("uv", path=env.get("PATH"))
    if not exe:
        return [_act(c.name, "cache-cap", "skipped", f"uv is not found, so its cache cannot be pruned ({over})")]
    if dry:
        return [_act(c.name, "cache-cap", "would", f"would run `uv cache prune` ({over})")]
    r = run([exe, "cache", "prune"], 600.0, env={"UV_CACHE_DIR": c.path})
    after = cache_cap_tree(c.path)
    if r.code != 0:
        return [_act(c.name, "cache-cap", "failed", f"`uv cache prune` exits {r.code}: {(r.err or r.out).strip()[:160]}")]
    tail = "" if after <= c.cap_bytes else f"; still {disk_reclaim.gb(after)}, over the {c.cap} cap: uv has no size-based eviction, so stile evicts nothing more"
    return [_act(c.name, "cache-cap", "fixed" if after <= c.cap_bytes else "skipped",
                 f"ran `uv cache prune`: {disk_reclaim.gb(total)} to {disk_reclaim.gb(after)}{tail}")]


def cache_cap_tree(path: str) -> int:
    from . import cache_cap
    return cache_cap.tree_size(path)


def _cache_log(c, what, units, status, verb, detail_dir, p, now, dry, env, errors) -> list[dict]:
    acts = []
    detail = [f"{verb} {c.kind} unit {u.label} ({disk_reclaim.gb(u.size)}, last used {time.strftime('%Y-%m-%d', time.gmtime(u.last_use))})"
              for u in units] + [f"FAILED {e}" for e in errors]
    for u in units:
        if u.size >= disk_reclaim.LOUD:
            acts.append(_act(c.name, "cache-cap", "would" if dry else "fixed", f"{verb} {c.kind} unit {u.label} ({disk_reclaim.gb(u.size)})"))
    path = disk_reclaim.write_detail(detail_dir or paths_for(p, env).state, detail, now, dry, prefix=f"cache-{c.name}")
    acts.append(_act(c.name, "cache-cap", status, f"{verb} {what}; every unit is listed in {path}"
                     + (f"; {len(errors)} unit(s) not deleted ({errors[0]})" if errors else "")))
    return acts


def _reclaim_temp(m, p, dry, tmp, wanted, took, free0, freed, now, holders, windows_lines, windows, env, detail_dir) -> list[dict]:
    """Delete stale temp entries, largest first, while the disk is below warn. Entries under SMALL go only when the disk can
    still reach warn_gb by deleting everything stale (else they are not worth the churn). One line per entry at or above
    LOUD, one summary line, and every entry in a detail file. On Windows nothing is deleted yet: the step reports only,
    until it has been run on a real machine (ADR 0010)."""
    facts = m.placements[p]
    dry = dry or windows
    uid = os.getuid() if hasattr(os, "getuid") else None
    lines = windows_lines if windows_lines is not None else (disk_reclaim.windows_cmdlines() if windows else None)
    stale, kept = disk_reclaim.stale_temp(tmp, facts.disk_reclaim.temp_age_hours, now, uid=uid, holders=holders,
                                          windows_lines=lines, windows=windows)
    by_disk: dict[str, int] = {}
    for s in stale:
        d = disk_reclaim.disk_of(p, s.path, facts.disks)
        if d:
            by_disk[d.name] = by_disk.get(d.name, 0) + s.size
    reach = {d.name: free0.get(d.name, 0) + (freed.get(d.name, 0) + by_disk.get(d.name, 0)) / disk_reclaim.GIB >= d.warn_gb
             for d in facts.disks}
    acts, detail, n_small, bytes_small = [], [], 0, 0
    verb = "would delete" if dry else "deleted"
    for item in sorted(stale, key=lambda s: -s.size):
        disk = wanted(item.path)
        if disk is None:
            continue
        if item.size < disk_reclaim.SMALL and not reach.get(disk):
            continue
        line = f"{item.path} ({disk_reclaim.gb(item.size)}, untouched {item.age_h:.0f} h)"
        if not dry:
            why = disk_reclaim.delete_entry(item.path, windows=windows)
            if why:
                acts.append(_act("temp", "disk-reclaim", "failed", f"could not delete {line}: {why}"))
                detail.append(f"FAILED {line}: {why}")
                continue
        took(disk, item.size)
        detail.append(f"{verb} {line}")
        if item.size >= disk_reclaim.LOUD:
            acts.append(_act("temp", "disk-reclaim", "would" if dry else "fixed", f"{verb} {line}"))
        else:
            n_small += 1
            bytes_small += item.size
    if detail:
        state = paths_for(p, env).state
        path = disk_reclaim.write_detail(detail_dir or state, detail, now, dry)
        acts.append(_act("temp", "disk-reclaim", "would" if dry else "fixed",
                         f"{verb} {len(detail)} temp entr{'y' if len(detail) == 1 else 'ies'} in {tmp}"
                         f" ({n_small} smaller than {disk_reclaim.LOUD // 1024 ** 2} MB, {disk_reclaim.gb(bytes_small)}); every one is listed in {path}"
                         + ("; Windows temp is report-only until it has been run on a real machine" if windows else "")))
    if kept:
        acts.append(_act("temp", "disk-reclaim", "info", "kept in " + tmp + ": " + ", ".join(f"{n} {w}" for w, n in sorted(kept.items()))))
    return acts


def _reclaim_worktrees(m: Machine, p: Placement, dry: bool, wanted, took, now: float, remover) -> list[dict]:
    from . import removal_log
    idle_s = m.placements[p].disk_reclaim.worktree_idle_hours * 3600
    remover = remover or worktrees.remove_worktree
    procs = worktree_state.ProcSnapshot(once=True) if p == "wsl" else None
    sv = worktree_state.Survey(m, p, procs, landing=True, merged=True, now=now,
                               cache_path=os.path.join(paths_for(p, os.environ).state, "landed.json"))
    try:
        paths = sv.all_paths()
    except Refused as e:
        return [_act("*", "disk-reclaim", "failed", f"worktrees not looked at: {e}")]
    acts = []
    for repo, path in sorted(paths):
        disk = wanted(path)
        if disk is None:
            continue
        try:
            st = sv.state(path, work=False)
            if (st.main_checkout or not st.exists or not st.own_placement or st.landing not in disk_reclaim.LANDED
                    or st.last_activity is None or now - st.last_activity < idle_s):
                continue
            v = worktree_state.verdict(sv.state(path, work=True), "remove")
        except StileError as e:
            acts.append(_act(repo, "disk-reclaim", "failed", f"{path}: {e}"))
            continue
        if not v.may_remove:
            continue  # dirty, held, kept or locked: the verdict says no, so it stays
        size = removal_log.tree_bytes(path)
        line = f"worktree {path} ({disk_reclaim.gb(size)}, landed as {st.landing}, idle {(now - st.last_activity) / 3600:.0f} h)"
        if dry:
            acts.append(_act(repo, "disk-reclaim", "would", f"would remove {line}"))
            took(disk, size)
            continue
        try:
            remover(m, p, path, force=False)
        except Refused as e:  # RemovalRefused is one: it was removable a moment ago and no longer is
            acts.append(_act(repo, "disk-reclaim", "skipped", f"kept {line}: {e}"))
            continue
        except StileError as e:
            acts.append(_act(repo, "disk-reclaim", "failed", f"could not remove {line}: {e}"))
            continue
        took(disk, size)
        acts.append(_act(repo, "disk-reclaim", "fixed", f"removed {line}"))
    return acts


def user_env(env: dict) -> dict:
    """The environment for `systemctl --user`: the heal timer is a system unit, so the user manager's bus is found from the uid."""
    out = dict(env)
    runtime = f"/run/user/{os.getuid()}" if hasattr(os, "getuid") else ""
    if "XDG_RUNTIME_DIR" not in out and runtime and os.path.isdir(runtime):
        out["XDG_RUNTIME_DIR"] = runtime
    return out


def heal_units(m: Machine, p: Placement, dry: bool, *, run: Callable[..., subprocess.CompletedProcess] | None = None,
               env: dict | None = None, root: str = "/") -> list[dict]:
    """Repair drift from the declared list (ADR 0008): a unit whose file is missing or differs from its template, that is
    not enabled or not running as its probe expects, or a task that is not registered, is converged by the same step
    `stile install` runs; a unit the list no longer declares is retired. A root-owned unit (wsl-system) is reported, since
    the heal timer does not run as root. A task's failing last run is doctor's to report (D-U1): running it again would
    only repeat the failure."""
    from . import install, units
    run = run or subprocess.run
    env = os.environ if env is None else env
    paths = paths_for(p, env, root)
    try:
        declared, problems = install.declared_state(m, p, paths)
    except units.UnitError as e:
        return [_act("*", "units", "failed", str(e))]
    uenv = user_env(dict(env))
    base_run = run

    def run(argv, **kw):  # noqa: F811 - every systemctl --user call shares the user manager's environment
        return base_run(argv, env=uenv, **kw)

    acts: list[dict] = [_act("*", "units", "failed", f"{why}; the readable entries are converged, nothing is retired")
                        for why in problems]
    todo: list[tuple[units.Unit, str]] = []
    for u in declared:
        why = install.unit_drift(u, paths, run)
        if why is None:
            continue
        if u.scope == "system":
            acts.append(_act(u.name, "unit", "failed", f"{u.owner}: {why}; it is root-owned: run `stile install --system` as root"))
        else:
            todo.append((u, why))
    held = [] if problems else install.retired_units(p, "user", declared, paths)
    if not todo and not held:
        return acts
    if dry:
        acts += [_act(u.name, "unit", "would", f"{u.owner}: {why}; would converge it") for u, why in todo]
        acts += [_act(n, "unit", "would", f"{owner}: no longer declared; would disable and remove it") for n, owner in held]
        return acts
    try:
        install.step_units_user(m, p, False, paths, run)
    except StileError as e:
        return acts + [_act(u.name, "unit", "failed", f"{u.owner}: {why}; converging it failed: {e}") for u, why in todo] + (
            [_act(n, "unit", "failed", f"{owner}: retiring it failed: {e}") for n, owner in held])
    for u, why in todo:
        left = install.unit_drift(u, paths, run)
        acts.append(_act(u.name, "unit", "fixed" if left is None else "failed",
                         f"{u.owner}: {why}; converged" if left is None else f"{u.owner}: {why}; still {left} after converging"))
    left = {n for n, _ in install.retired_units(p, "user", declared, paths)}
    acts += [_act(n, "unit", "failed", f"{owner}: no longer declared; it would not disable, so its files stay and the next run retries")
             if n in left else _act(n, "unit", "fixed", f"{owner}: no longer declared; disabled and removed") for n, owner in held]
    return acts


def heal_metrics(m: Machine, p: Placement, dry: bool, **kw) -> list[dict]:
    from . import metrics
    return metrics.heal_metrics(m, p, dry, **kw)


def heal_follow_main(m: Machine, p: Placement, dry: bool, *, run: Callable[..., subprocess.CompletedProcess] | None = None,
                     env: dict | None = None) -> list[dict]:
    """Bring each follow_main repo's systemd user unit back: re-enable one that is missing or disabled (stile install's step),
    restart one that is inactive or failed, and let follow-main recreate a missing seed worktree by clearing its wait for the
    next move and restarting it. One attempt per unit per run, recorded as an act; a seed worktree is never deleted."""
    from . import follow, followunits, install, worktrees
    run = run or subprocess.run
    env = os.environ if env is None else env
    wanted = followunits.wanted(m, p)
    if not wanted:
        return []
    paths = paths_for(p, env)
    acts: list[dict] = []
    uenv = dict(env)
    runtime = f"/run/user/{os.getuid()}"
    if "XDG_RUNTIME_DIR" not in uenv and os.path.isdir(runtime):
        uenv["XDG_RUNTIME_DIR"] = runtime  # the heal timer is a system unit; the user manager's bus lives here
    base_run = run

    def run(argv, **kw):  # noqa: F811 - every systemctl --user call, and install's step, share this environment
        return base_run(argv, env=uenv, **kw)

    def sc(*args: str) -> subprocess.CompletedProcess:
        return run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL,
                   **spawn.kw())

    template = os.path.join(followunits.unit_dir(paths.home), followunits.TEMPLATE)
    reinstall = not os.path.exists(template)
    for repo in wanted:
        unit = followunits.unit_name(repo.name)
        if os.path.lexists(followunits.pause_file(paths.state, repo.name)):
            continue  # paused on purpose (or a marker we cannot read: fail safe): never re-enable, restart or reseed it
        enabled = sc("is-enabled", unit).returncode == 0
        state = (sc("is-active", unit).stdout or "").strip()
        restarted = False
        if reinstall or not enabled:
            why = "its template unit is missing" if reinstall else "it is not enabled"
            if dry:
                acts.append(_act(repo.name, "follow-main", "would", f"install and enable {unit}: {why}"))
            else:
                if reinstall:
                    install.step_units_user(m, p, False, paths, run)  # the declared list owns the template unit
                step = install.step_follow_main(m, p, False, paths, run)
                reinstall = False  # the step converged every repo's instance
                acts.append(_act(repo.name, "follow-main", "fixed", f"enabled and started {unit}: {why}; {step['detail']}"))
            restarted = True
        elif state not in ("active", "activating"):
            if dry:
                acts.append(_act(repo.name, "follow-main", "would", f"restart {unit} (it is {state or 'unknown'})"))
            else:
                sc("reset-failed", unit)
                r = sc("restart", unit)
                after = (sc("is-active", unit).stdout or "").strip()
                if r.returncode == 0 and after in ("active", "activating"):
                    acts.append(_act(repo.name, "follow-main", "fixed", f"restarted {unit} (it was {state or 'unknown'}, now {after})"))
                else:
                    acts.append(_act(repo.name, "follow-main", "failed", f"restarting {unit} did not help (was {state or 'unknown'}, "
                                     f"now {after or 'unknown'}): {(r.stderr or '').strip()[:200]}; journalctl --user -u {unit}"))
            restarted = True
        path = os.path.join(worktrees._worktree_root(m, p, repo), repo.follow_main.worktree)
        if os.path.exists(path):
            continue
        st = follow.read_status(paths, repo.name)
        if st.get("state") in ("syncing", "admitting", "building"):
            continue  # a round is on its way to creating it
        if dry:
            acts.append(_act(repo.name, "follow-main", "would", f"recreate {path}: restart {unit} to seed at once"))
            continue
        st["pending_tip"] = st.get("last_tip") or "heal"  # a pending tip skips the wait for main to move
        follow.write_status(paths, repo.name, st)
        if restarted:
            acts.append(_act(repo.name, "follow-main", "fixed", f"{path} is missing: the next round recreates it"))
            continue
        r = sc("restart", unit)
        acts.append(_act(repo.name, "follow-main", "fixed" if r.returncode == 0 else "failed",
                         f"{path} is missing: restarted {unit} so follow-main recreates it"
                         + ("" if r.returncode == 0 else f" ({(r.stderr or '').strip()[:200]})")))
    return acts


def heal_seed_markers(m: Machine, p: Placement, dry: bool) -> list[dict]:
    """Add every keep marker (`[lanes] markers`) an existing seed worktree lacks, so a seed made before the list changed is
    protected from cleanup (D-F5). The seed is the manifest's `[seed]` worktree, or the default folder when the manifest
    could not be confirmed. Only missing marker files are created, one act each; nothing is deleted or touched otherwise.
    A missing seed worktree is heal_follow_main's job."""
    from . import follow
    acts: list[dict] = []
    for repo in m.repos:
        seed = worktree_state.seed_worktree(m, p, repo)
        if seed is None or not os.path.isdir(seed[0]):
            continue
        path = seed[0]
        added = False
        for name in m.lanes.markers:
            target = os.path.join(path, name)
            if os.path.lexists(target):
                continue
            if dry:
                acts.append(_act(repo.name, "seed-marker", "would", f"add {target}"))
                continue
            try:
                open(target, "a").close()
            except OSError as e:
                acts.append(_act(repo.name, "seed-marker", "failed", f"could not add {target}: {e}"))
                continue
            added = True
            acts.append(_act(repo.name, "seed-marker", "fixed", f"added {target}: the seed worktree is kept from cleanup"))
        if added:
            try:
                follow.ignore_markers(m, p, repo)  # keep the seed's tree clean
            except (OSError, StileError) as e:
                acts.append(_act(repo.name, "seed-marker", "failed", f"could not git-ignore the markers: {e}"))
    return acts


WSL_EXE = "/mnt/c/Windows/System32/wsl.exe"
WORK_UNIT_FILE = "/etc/systemd/system/work-attach.service"
ATTACH_WAIT_S = 30.0


def heal_work_disk(m: Machine, p: Placement, dry: bool, *, run: Callable[..., subprocess.CompletedProcess] | None = None,
                   is_mounted: Callable[[str], bool] = os.path.ismount,
                   exists: Callable[[str], bool] = os.path.exists, unit_file: str = WORK_UNIT_FILE,
                   euid: int | None = None, wait_s: float = ATTACH_WAIT_S,
                   sleep: Callable[[float], None] = time.sleep) -> list[dict]:
    """WSL only: when the declared work volume (machine.toml work_vhdx, mounted at work_mount) is not mounted,
    attach the VHDX and mount it. Attach through work-attach.service when it is installed, else the same
    `wsl.exe --mount --vhd <work_vhdx> --bare` the service runs; then `mount <work_mount>` (fstab names the device).
    Mounts nothing that machine.toml does not declare. Fails closed: with no root and no passwordless sudo, or if
    the volume still is not mounted, it says so and the caller stops, so nothing is written into the empty folder."""
    wsl = m.placements.get("wsl")
    if p != "wsl" or wsl is None or not wsl.work_vhdx or not wsl.work_mount:
        return []
    mount, label = wsl.work_mount, wsl.work_label or "work"
    if is_mounted(mount):
        return []
    if dry:
        return [_act("work-disk", "mount", "would", f"{mount} is not mounted; attach {wsl.work_vhdx} and mount it")]
    run = run or subprocess.run
    root = (os.geteuid() == 0 if hasattr(os, "geteuid") else False) if euid is None else euid == 0
    sudo = [] if root else ["sudo", "-n"]
    device = f"/dev/disk/by-label/{label}"

    def fail(why: str) -> list[dict]:
        return [_act("work-disk", "mount", "failed",
                     f"{mount} is not mounted and stile could not mount it: {why}. Nothing was written there; "
                     f"attach it by hand (wsl.exe --mount --vhd {wsl.work_vhdx} --bare, then sudo mount {mount})")]

    def do(argv: list[str]) -> subprocess.CompletedProcess | str:
        try:
            return run(argv, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL, **spawn.kw())
        except (OSError, subprocess.TimeoutExpired) as e:
            return f"{argv[0]}: {e}"

    def said(r) -> str:
        return r if isinstance(r, str) else (r.stderr or r.stdout or f"exit {r.returncode}").strip()[:200]

    if not exists(device):
        if exists(unit_file):
            r = do([*sudo, "systemctl", "restart", "work-attach.service"])
        else:
            r = do([WSL_EXE, "--mount", "--vhd", wsl.work_vhdx, "--bare"])
        # a failed attach is not decisive (wsl.exe also fails when the disk is already attached): the device is
        # what counts, so wait for it.
        waited = 0.0
        while not exists(device) and waited < wait_s:
            sleep(0.5)
            waited += 0.5
        if not exists(device):
            return fail(f"{device} did not appear after attaching ({said(r)})")
    r = do([*sudo, "mount", mount])
    if isinstance(r, str) or r.returncode != 0 or not is_mounted(mount):
        return fail(said(r) if isinstance(r, str) or r.returncode != 0 else "mount ran but the folder is still not a mount point")
    return [_act("work-disk", "mount", "fixed", f"attached {wsl.work_vhdx} and mounted {mount}")]


def bridge_pause_file(state: str) -> str:
    return os.path.join(state, "bridge.paused")


def heal_bridge(m: Machine, p: Placement, dry: bool, *, probe=None, run=None, state: str | None = None) -> list[dict]:
    """The git bridges (doctor D-W1 / D-L1 / D-L2): one that does not accept connections from here is restarted. The
    Windows bridge is the \\stile\\bridge scheduled task (ended, then run, since a hung task ignores a second run);
    the WSL bridge is stile-bridge.service. A bridge that answers is never touched."""
    import socket

    def tcp(host: str, port: int) -> bool:
        try:
            with socket.create_connection((host, port), timeout=3):
                return True
        except OSError:
            return False

    probe = probe or tcp
    run = run or subprocess.run
    acts: list[dict] = []
    if os.path.lexists(bridge_pause_file(state or paths_for(p, os.environ).state)):
        return acts  # stopped on purpose (touch the marker; see the README)
    for served in ("windows", "wsl"):
        port = m.placements[served].bridge_port
        if probe("127.0.0.1", port):
            continue
        what = f"bridge {served} 127.0.0.1:{port}"
        if dry:
            acts.append(_act("*", "bridge", "would", f"would restart the {what}"))
            continue
        if served == "wsl":
            argv = [["systemctl", "restart", "stile-bridge.service"]] if p == "wsl" else None
        else:
            exe = "/mnt/c/Windows/System32/schtasks.exe" if p == "wsl" else "schtasks.exe"
            argv = [[exe, "/End", "/TN", "\\stile\\bridge"], [exe, "/Run", "/TN", "\\stile\\bridge"]]
        if argv is None:
            continue  # the other placement's own heal restarts its own service
        try:
            codes = [run(a, capture_output=True, text=True, timeout=60, **spawn.kw()).returncode for a in argv]
        except (OSError, subprocess.TimeoutExpired) as e:
            acts.append(_act("*", "bridge", "failed", f"could not restart the {what}: {e}"))
            continue
        ok = codes[-1] == 0
        if ok:
            time.sleep(2)
            ok = probe("127.0.0.1", port)
        acts.append(_act("*", "bridge", "fixed" if ok else "failed",
                         f"restarted the {what}" if ok else f"restarted the {what} but it still does not accept"))
    return acts


def stopped_file(p: Placement) -> str:
    return os.path.join(paths_for(p, os.environ).state, "heal", "stopped.json")


def _load_stopped(path: str) -> dict[str, float]:
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return {str(k): float(v) for k, v in d.items()}
    except (OSError, ValueError, AttributeError, TypeError):
        return {}


def idle_file(p: Placement) -> str:
    return os.path.join(paths_for(p, os.environ).state, "heal", "idle.json")


def _load_idle(path: str) -> dict[str, list[float]]:
    try:
        with open(path, encoding="utf-8") as f:
            return {str(k): [float(v[0]), float(v[1]), float(v[2])] for k, v in json.load(f).items()}
    except (OSError, ValueError, AttributeError, TypeError, IndexError):
        return {}


def heal_admit_leases(p: Placement, dry: bool, *, state_dir: str | None = None, stopped_path: str | None = None,
                      idle_path: str | None = None, activity_of: Callable[[int], tuple[int, int, int] | None] | None = None,
                      now: Callable[[], float] = time.time) -> list[dict]:
    """Admit leases whose holder exited (or whose pid was reused) are removed; they no longer count against max_jobs.

    A zombie holder's lease is released at once. A stopped (T) holder may be a person's Ctrl-Z that `fg` resumes, so its
    lease is released only on a heal run at least admit.STOPPED_RELEASE_S after the holder was first seen stopped
    (recorded per pid and start time in <state>/heal/stopped.json; cleared when it runs again). A ptrace stop (t) is
    left alone.

    A lease past its own ttl (admit.LEASE_TTL_S from the grant) whose holder is alive and running is released only when
    the holder has no live child process and its tree's CPU ticks and read+write bytes (/proc/<pid>/io) are unchanged
    between heal runs admit.IDLE_RELEASE_S apart (the fingerprint is kept per holder in <state>/heal/idle.json; the clock
    runs from the first sighting past the ttl and restarts on any change, so it is not continuous idleness). Unreadable
    counters count as not idle. Blind spot: work done wholly outside the holder's tree by something that is not a live child
    of it (a reparented daemon, a systemd unit, Windows work behind WSL interop) looks idle."""
    from . import admit

    d = state_dir or admit._admit_dir(p)
    sp = stopped_path or stopped_file(p)
    live, dead = admit.read_leases(d, prune=not dry)
    acts = [_act("*", "admit-lease", "would" if dry else "fixed", f"{'would remove' if dry else 'removed'} dead lease {os.path.basename(x)}")
            for x in dead]
    t = now()
    seen = _load_stopped(sp)
    kept: dict[str, float] = {}
    ip = idle_path or idle_file(p)
    idle_seen = _load_idle(ip)
    idle_kept: dict[str, list[float]] = {}
    for lease in live:
        state = admit.process_state(lease.pid) or ""
        key = admit.stopped_key(lease)
        if state == "T":
            kept[key] = seen.get(key, t)
            if t - kept[key] < admit.STOPPED_RELEASE_S:
                continue
            why = f"stopped for {int((t - kept[key]) // 60)} min"
        elif state == "Z":
            why = "a zombie"
        elif state == "t" or t - lease.time <= lease.ttl:
            continue  # ptrace stop is deliberate; a lease inside its ttl is not looked at
        else:
            act = (activity_of or admit.tree_activity)(lease.pid)
            if act is None or act[2] > 0:
                continue  # cannot tell, or the holder waits on a live child: never release
            prev = idle_seen.get(key)
            same = prev is not None and prev[0] == act[0] and prev[1] == act[1]
            idle_kept[key] = [act[0], act[1], prev[2] if same else t]
            if t - idle_kept[key][2] < admit.IDLE_RELEASE_S:
                continue
            why = (f"idle: past its {int(lease.ttl // 60)} min ttl and no CPU or I/O used by it or its children "
                   f"for {int((t - idle_kept[key][2]) // 60)} min")
        path = admit._lease_path(d, lease.pid)
        if not dry:
            try:
                os.remove(path)
            except OSError:
                continue
        kept.pop(key, None)
        idle_kept.pop(key, None)
        acts.append(_act("*", "admit-lease", "would" if dry else "fixed",
                         f"{'would release' if dry else 'released'} lease {os.path.basename(path)}: holder pid {lease.pid} is {why}"))
    if not dry:
        for path, new, old in ((sp, kept, seen), (ip, idle_kept, idle_seen)):
            if new == old:
                continue
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(new, f)
            except OSError:
                pass
    return acts


def _holder_here(claim: dict) -> bool:
    """The claim's holder still runs: its pid exists with the start identity recorded in the claim (a reused pid has
    another). A claim without one (made before it was recorded) is kept: it cannot be told from a live holder."""
    from . import admit

    if claim.get("pid_start") is None:
        return True
    return admit.process_start(int(claim["pid"])) == claim["pid_start"]


def heal_release_leases(p: Placement, dry: bool, *, state_dir: str | None = None,
                        alive: Callable[[dict], bool] | None = None, now: Callable[[], float] = time.time) -> list[dict]:
    """Release-blocker and seed-priority lease files (`<kind>.<repo>.lease`) whose holder pid is gone, or runs with another
    start identity than the claim recorded (a reused pid), are removed, one logged action each; a claim with no recorded
    identity (an old one) is kept. A holder that still runs is never touched
    here, however old the file: a claim past its 2 h is taken over by the next claim, and a live caller's own work is
    judged by the idle rule of heal_admit_leases. A file that cannot be read is removed only once a minute old (a claim
    writes it just after creating it)."""
    from . import admit

    d = state_dir or admit._admit_dir(p)
    is_here = alive or _holder_here
    try:
        names = sorted(n for n in os.listdir(d) if n.endswith(".lease") and n.startswith((admit.SEED_LEASE_KIND + ".", "release-blocker.")))
    except OSError:
        return []
    t = now()
    acts = []
    for n in names:
        path = os.path.join(d, n)
        try:
            with open(path, encoding="utf-8") as f:
                cur = json.load(f)
            pid, began = int(cur["pid"]), float(cur["start"])
            if is_here(cur):
                continue
            why = f"holder pid {pid} is gone (held {int((t - began) // 60)} min, reason: {cur.get('reason', '')})"
        except (ValueError, KeyError, TypeError):
            try:
                if t - os.path.getmtime(path) < 60:
                    continue
            except OSError:
                continue
            why = "unreadable"
        except OSError:
            continue
        if not dry:
            try:
                os.remove(path)
            except OSError:
                continue
        acts.append(_act("*", "release-lease", "would" if dry else "fixed",
                         f"{'would remove' if dry else 'removed'} {n}: {why}"))
    return acts


def heal_agents(m: Machine, p: Placement, dry: bool, *, survey=None, reaper=None, deleter=None) -> list[dict]:
    """Reap pure wait-loop orphans whose owning session is dead (the one safe class of `stile agents`), and say in one
    line when subagents were lost. Builds, tests and batches are never touched. It also deletes Claude's stale session
    record files (`<root>/sessions/<pid>.json` only) older than `[agents] stale_record_days`; see agents.stale_record_deletable."""
    if p != "wsl":
        return []
    from . import agents
    acts: list[dict] = []
    try:
        result = (survey or agents.survey)(m, p)
        if not dry:
            for g in (reaper or agents.reap_orphans)(result, p, False):
                for r in g["results"]:
                    if r["status"] in ("reaped", "survived", "refused"):
                        acts.append(_act("*", "agents-orphan", "fixed" if r["status"] == "reaped" else "failed",
                                         f"wait-loop orphan pid {r['pid']} with a dead owner: {r['status']}"))
        stale = [r for r in result["items"] if r["class"] == "stale-record" and r.get("heal_deletes")]
        if stale and dry:
            acts.append(_act("*", "agents-stale-records", "would", f"would delete {len(stale)} stale Claude session record(s)"))
        elif stale:
            res = (deleter or agents.delete_stale_records)(result, p)
            for st in ("deleted", "failed"):
                n = sum(1 for x in res if x["status"] == st)
                if n:
                    detail = f"{st} {n} stale Claude session record(s) (removal log, caller heal)"
                    if st == "failed":
                        detail += ": " + "; ".join(x["detail"] for x in res if x["status"] == "failed")[:200]
                    acts.append(_act("*", "agents-stale-records", "fixed" if st == "deleted" else "failed", detail))
        if not dry and m.agents.notify:
            n = agents.notify(result, m.agents, p, time.time())
            if n["sent"]:
                acts.append(_act("*", "agents-notify", "fixed", f"sent {len(n['sent'])} item(s) to the responsible pane(s)"))
            for t, f in n["failed"].items():
                acts.append(_act("*", "agents-notify", "failed", f"send to {t} failed: {f['error']} (stile doctor D-A2)"))
        lost = result["counts"].get("lost-subagent", 0)
        if lost:
            acts.append(_act("*", "agents-lost", "skipped",
                             f"{lost} subagent(s) never handed back; see `stile agents`"))
    except Exception as e:  # noqa: BLE001 - the survey parses foreign files; it must never stop the rest of heal
        acts.append(_act("*", "agents", "failed", f"{type(e).__name__}: {e}"))
    return acts


def heal(m: Machine, p: Placement, *, dry: bool, only: set[str] | None = None) -> list[dict]:
    acts: list[dict] = heal_work_disk(m, p, dry)
    if any(a["status"] == "failed" for a in acts):
        return acts  # fail closed: the work volume is the base of every other repair
    if not dry:  # read each repo's manifest from origin/main (both placements) before anything uses its seed rules
        m, _ = manifest.refresh_machine(m, p, paths_for(p, os.environ).state)  # an unread repo keeps its cached copy; doctor D-M1 reports a bad one
    try:
        acts += heal_strays(m, p, dry, only)
    except StileError as e:
        acts.append(_act("*", "adopt", "failed", str(e)))
    if not only:
        acts += heal_audit(p, dry, audit_script=m.placements["wsl"].audit_script if p == "wsl" else None)
        acts += heal_dotnet_tool_cache(dry)
        acts += heal_sccache(m, p, dry)
        acts += heal_bridge(m, p, dry)
        acts += heal_units(m, p, dry)
        acts += heal_metrics(m, p, dry)
        acts += heal_admit_leases(p, dry)
        acts += heal_release_leases(p, dry)
        acts += heal_agents(m, p, dry)
        try:
            acts += heal_follow_main(m, p, dry)
        except StileError as e:
            acts.append(_act("*", "follow-main", "failed", str(e)))
        acts += heal_seed_markers(m, p, dry)
        acts += heal_caches(m, p, dry)
        acts += heal_disk_reclaim(m, p, dry)
    for repo in m.repos:
        if p not in repo.placements or (only and repo.name not in only):
            continue
        clone = repo.clone(m, p)
        if not os.path.isdir(clone) or not placement.own_fs(clone, p):
            continue
        for step in (heal_bridge_remote, heal_config, heal_locks, heal_lock_files, heal_inherited_config):
            try:
                acts += step(m, p, repo, clone, dry)
            except StileError as e:
                acts.append(_act(repo.name, step.__name__[5:], "failed", str(e)))
        acts += heal_main(m, p, repo, dry)
    return acts


# ---------------------------------------------------------------- the record and the digest

def _log(p: Placement) -> str:
    return os.path.join(paths_for(p, os.environ).state, "heal", "heal.jsonl")


def record(p: Placement, acts: list[dict], now: float) -> None:
    if not acts:
        return
    path = _log(p)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps({"at": now, "placement": p, "actions": acts}) + "\n")


def digest(p: Placement, now: float, window_s: float = DIGEST_S) -> dict:
    fixed: list[dict] = []
    problems: dict[tuple[str, str, str], dict] = {}
    try:
        with open(_log(p), encoding="utf-8") as f:
            lines = f.readlines()
    except OSError:
        lines = []
    for line in lines:
        try:
            run = json.loads(line)
        except ValueError:
            continue
        if run.get("at", 0) < now - window_s:
            continue
        for a in run.get("actions", []):
            if a.get("status") == "fixed":
                fixed.append(dict(a, at=run["at"]))
            elif a.get("status") in ("failed", "skipped"):
                problems[(a["repo"], a["kind"], a["detail"])] = dict(a, at=run["at"])  # latest wins, no repeats
    return {"placement": p, "since": now - window_s, "fixed": fixed, "problems": list(problems.values())}


def _args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("--dry-run", action="store_true", dest="dry_run")
    sub.add_argument("--repo", action="append", default=[], help="only these repos")
    sub.add_argument("--digest", action="store_true", help="report the last day's repairs and problems; repair nothing")


def _lines(acts: list[dict]) -> list[str]:
    return [f"- {a['repo']} {a['kind']}: {a['status']} {a['detail']}" for a in acts]


def cmd_heal(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    now = time.time()
    if args.digest:
        d = digest(p, now)
        text = [f"stile heal on {p}, last 24 h: {len(d['fixed'])} repair(s), {len(d['problems'])} problem(s)"]
        if d["problems"]:
            text += ["Needs a look:", *_lines(d["problems"])]
        if d["fixed"]:
            text += ["Repaired:", *_lines(d["fixed"])]
        return dict(d, text="\n".join(text))
    why = confine.confined(p, lane_env=m.lanes.env)
    if why:
        return {"placement": p, "confined": why, "actions": [],
                "text": f"stile heal does not run here ({why}): {confine.HINT}."}
    acts = heal(m, p, dry=args.dry_run, only=set(args.repo) or None)
    if not args.dry_run:
        record(p, acts, now)
    text = _lines(acts) or ["nothing to repair"]
    return {"placement": p, "dry_run": args.dry_run, "actions": acts, "text": "\n".join(text)}


cli.register("heal", _args, cmd_heal)
