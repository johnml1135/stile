"""`stile worktree trim`: delete the regenerable caches a repo declares (`trim` in machine.toml) from idle worktrees.

Safety is the point (docs/worktree-trim.md). A path goes only when all of these hold:

- it matches a glob declared for the repo, expanded folder by folder from the worktree root without following a symlink
  (a symlinked folder is refused and reported, never entered), it is a real folder, and it holds only cache: no tracked file,
  no untracked file git does not ignore, no `.git` below it;
- the worktree is a registered linked worktree: not the repo's root clone, not on `adopt_keep`, and
  without a keep marker (`.stile-keep`, a `.keep` in a build folder);
- the worktree is idle: not locked, no process has its cwd, an open file or a mapped file under it, and nothing under it was modified or changed (mtime or ctime)
  within `--idle-for` (at least 1h); locks, keep markers and idleness are read again before the first delete.

Without `--apply` nothing is deleted. Each deletion is logged twice (intent, result) in `<state>/worktree/removals.jsonl` as kind
`trim`, and its bytes are added to `stile_trim_bytes_total{repo,kind}` (a node_exporter textfile). The delete itself renames the
folder aside first and removes the renamed folder, after a second busy check.
"""
from __future__ import annotations

import argparse
import json
import ntpath
import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable

from . import admit, cli, gitx, pathglob, removal_log, spawn, textfile, worktree_state, worktrees
from .errors import Refused, StileError, Usage
from .machine import DiskFact, Machine, Placement, RepoFacts
from .paths import paths_for

DEFAULT_IDLE_S = 6 * 3600
MIN_IDLE_S = 3600
AUTO_IDLE_S = 48 * 3600  # `--auto`: a worktree this idle is trimmed whatever the disk says
AUTO_LOW_DISK_IDLE_S = MIN_IDLE_S  # `--auto` on a repos-root disk under its warn level: the shortest idle trim allows
ASIDE = ".stile-trim-"  # a folder renamed aside for deleting is `<name>.stile-trim-<digits>`
_ASIDE_RX = re.compile(r"\.stile-trim-\d+\Z")
GIT_ENV = {"GIT_LITERAL_PATHSPECS": "1"}  # a folder name is never pathspec magic
_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
BTRFS_TIMEOUT_S = 300
COUNTERS_FILE = "trim-counters.json"
METRIC = "stile_trim_bytes_total"

Measure = Callable[[str], "tuple[int, str]"]


def parse_idle(text: str) -> float:
    t = text.strip().lower()
    if len(t) < 2 or t[-1] not in _UNITS or not t[:-1].isdigit():
        raise Usage(f"--idle-for wants a number and a unit s, m, h or d (e.g. 6h); got {text!r}")
    seconds = int(t[:-1]) * _UNITS[t[-1]]
    if seconds < MIN_IDLE_S:
        raise Usage(f"--idle-for must be at least 1h (got {text}): a shorter wait trusts /proc alone, and /proc cannot see another user's "
                    "processes, a container's or a Windows process's")
    return seconds


def kind_of(pattern: str) -> str:
    """The metric label of a glob: its last folder name, reduced to letters, digits, `_` and `-`."""
    last = pattern.rstrip("/").rsplit("/", 1)[-1]
    return re.sub(r"[^A-Za-z0-9_-]", "", last.lstrip(".")) or "other"


def _inside(path: str, base: str) -> bool:
    return path == base or path.startswith(base.rstrip(os.sep) + os.sep)


# ---------------------------------------------------------------- what a glob names

def resolve(wt: str, patterns: tuple[str, ...]) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """(targets, refusals): each target is (absolute path, glob) of a real folder under `wt` that a glob names; each refusal is
    (relative path, why). Expanded one component at a time with scandir; a symlink at any level is refused, `.git` is never
    listed, and the final path must resolve to itself inside the worktree."""
    root = os.path.realpath(wt)
    targets: dict[str, str] = {}
    refused: list[tuple[str, str]] = []
    for pat in patterns:
        parts = pat.rstrip("/").split("/")
        level = [root]
        for i, part in enumerate(parts):
            nxt: list[str] = []
            rx = None if not re.search(r"[*?]", part) else pathglob.glob_re(part)
            for base in level:
                if rx is None:
                    names = [part] if os.path.lexists(os.path.join(base, part)) else []
                    if i == len(parts) - 1:  # what an earlier half-failed delete left beside it, finished or reported now
                        try:
                            names += sorted(e.name for e in os.scandir(base)
                                            if e.name.startswith(part + ASIDE) and _ASIDE_RX.fullmatch(e.name[len(part):]))
                        except OSError:
                            pass
                else:
                    try:
                        names = sorted(e.name for e in os.scandir(base) if rx.match(e.name))
                    except OSError:
                        names = []
                for name in names:
                    if name == ".git":
                        continue
                    full = os.path.join(base, name)
                    rel = os.path.relpath(full, root).replace(os.sep, "/")
                    try:
                        is_link, is_dir = os.path.islink(full), os.path.isdir(full)
                    except OSError:
                        continue
                    if is_link:
                        refused.append((rel, "is a symlink"))
                    elif not is_dir:
                        if i == len(parts) - 1:
                            refused.append((rel, "is not a folder"))
                    elif os.path.realpath(full) != full or not _inside(os.path.realpath(full), root):
                        refused.append((rel, "resolves outside the worktree"))
                    else:
                        nxt.append(full)
            level = nxt
        for full in level:
            targets.setdefault(full, pat)
    kept: list[tuple[str, str]] = []
    for full, pat in sorted(targets.items()):  # a match inside another match is counted and deleted once, with the outer one
        if not any(_inside(full, k) for k, _ in kept):
            kept.append((full, pat))
    return kept, refused


def content_refusal(m: Machine, p: Placement, wt: str, rel: str) -> str | None:
    """Why the folder `rel` may not be deleted (it holds more than a regenerable cache), or None: a git-tracked file, an
    untracked file git does not ignore, or a `.git` (a nested clone or worktree) anywhere below it. A git that cannot answer
    refuses. Paths are literal, never pathspec magic."""
    r = gitx.run_git(m, p, wt, "ls-files", "-z", "--", rel, check=False, timeout_s=60, env=GIT_ENV)
    if r.code != 0 or r.timed_out:
        return "git could not say it holds no tracked file"
    if (n := len([x for x in r.out.split("\0") if x])):
        return f"holds {n} git-tracked file(s)"
    r = gitx.run_git(m, p, wt, "ls-files", "-z", "--others", "--exclude-standard", "--", rel, check=False, timeout_s=60, env=GIT_ENV)
    if r.code != 0 or r.timed_out:
        return "git could not say it holds no untracked file"
    found = [x for x in r.out.split("\0") if x]
    declared = _ASIDE_RX.sub("", rel)
    if found and declared != rel:
        # A leftover of an earlier failed delete is judged by the name it had: `.vscode-test/` in the ignore rules does not
        # match `.vscode-test.stile-trim-5`, so each file is asked about at its declared path (git treats the parent as a folder).
        mapped = {"./" + declared + x[len(rel):]: x for x in found}  # "./": a folder named like `:(top)` is not read as pathspec magic
        c = gitx.run_git(m, p, wt, "check-ignore", "-z", "--no-index", "--stdin", check=False, timeout_s=60,
                         env={"GIT_LITERAL_PATHSPECS": "0"},  # check-ignore refuses literal pathspecs; its input is not a pathspec
                         stdin="\0".join(mapped).encode("utf-8", "surrogateescape") + b"\0")
        if c.code not in (0, 1) or c.timed_out:
            return "git could not say which of its files are ignored"
        ignored = {x for x in c.out.split("\0") if x}
        found = [orig for want, orig in mapped.items() if want not in ignored]
    if found:
        return f"holds {len(found)} untracked file(s) git does not ignore (first: {found[0]})"
    stack = [os.path.join(wt, rel)]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    if e.name == ".git":
                        return f"holds a nested git repository ({os.path.relpath(e.path, wt)})"
                    if e.is_dir(follow_symlinks=False):
                        stack.append(e.path)
        except OSError:
            return "could not be listed to check for a nested git repository"
    return None


# ---------------------------------------------------------------- is the worktree idle

def busy_reason(wt: str, *, proc_root: str) -> str | None:
    """Why the worktree is in use (cwd, executable, mapped file, open file), or None."""
    held = worktree_state.ProcSnapshot(proc_root).holders(wt)
    for kind, text in (("cwd", "has its cwd inside it"), ("exe", "runs an executable from it"), ("map", "maps a file from it"),
                       ("fd", "has a file open under it")):
        if (pids := [h.pid for h in held if h.kind == kind]):
            return f"process {', '.join(pids[:5])} {text}"
    return None


def recent_write(wt: str, since: float) -> str | None:
    """The first path under `wt` (not following links) modified at or after `since`, or None. Stops at the first one."""
    stack = [wt]
    while stack:
        d = stack.pop()
        try:
            st = os.lstat(d)
            if max(st.st_mtime, st.st_ctime) >= since:  # ctime too: `cp -a` and `tar x` can set mtime back, nothing sets ctime back
                return d
            with os.scandir(d) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                        elif max((st := e.stat(follow_symlinks=False)).st_mtime, st.st_ctime) >= since:
                            return e.path
                    except OSError:
                        continue
        except OSError:
            continue
    return None


# ---------------------------------------------------------------- how much it would free

def _apparent(path: str) -> int:
    total, stack = 0, [path]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                        else:
                            total += e.stat(follow_symlinks=False).st_size
                    except OSError:
                        pass
        except OSError:
            pass
    return total


def measure(path: str) -> tuple[int, str]:
    """(bytes, "exclusive" | "apparent"): btrfs's exclusive bytes (what deleting really frees; shared extents stay) when
    `btrfs filesystem du` answers, else the apparent size."""
    exe = shutil.which("btrfs")
    if exe:
        try:
            r = subprocess.run([exe, "filesystem", "du", "-s", "--raw", path], capture_output=True, text=True,
                               timeout=BTRFS_TIMEOUT_S, stdin=subprocess.DEVNULL, check=False, **spawn.kw())
            rows = [ln.split() for ln in r.stdout.splitlines() if ln.strip()]
            if r.returncode == 0 and len(rows) >= 2 and rows[-1][1].isdigit() and rows[0][:2] == ["Total", "Exclusive"]:
                return int(rows[-1][1]), "exclusive"
        except (OSError, subprocess.TimeoutExpired, ValueError):
            pass
    return _apparent(path), "apparent"


# ---------------------------------------------------------------- one worktree

def _judge(m: Machine, p: Placement, repo: RepoFacts, wt: str, *, idle_s: float, proc_root: str, admit_dir: str,
           now: float, sizer: Measure, locked: str | None = None) -> dict:
    row: dict = {"repo": repo.name, "path": wt, "targets": [], "refused": [], "bytes": 0, "idle_s": idle_s}

    def skip(why: str) -> dict:
        row["status"], row["reason"] = "skipped", why
        return row
    if not os.path.isdir(wt):
        return skip("the folder does not exist")
    if locked is not None:
        return skip(f"locked by git ({locked})")
    if (keep := worktree_state.keep_reason(m, p, repo, wt)) is not None:
        return skip(f"kept: {keep}")
    if (why := busy_reason(wt, proc_root=proc_root)) is not None:
        return skip(f"busy: {why}")
    targets, refused = resolve(wt, repo.trim)
    row["refused"] = [{"path": r, "why": w} for r, w in refused]
    if not targets:
        return skip("nothing declared is present")
    if (hit := recent_write(wt, now - idle_s)) is not None:
        return skip(f"not idle: {os.path.relpath(hit, wt)} changed within {idle_s / 3600:g} h")
    for path, pat in targets:
        rel = os.path.relpath(path, os.path.realpath(wt)).replace(os.sep, "/")
        if (why := content_refusal(m, p, wt, rel)) is not None:
            row["refused"].append({"path": rel, "why": why})
            continue
        size, how = sizer(path)
        row["targets"].append({"path": path, "rel": rel, "glob": pat, "kind": kind_of(pat), "bytes": size, "measured": how})
    if not row["targets"]:
        return skip("every match was refused")
    row["status"] = "trim"
    row["bytes"] = sum(t["bytes"] for t in row["targets"])
    return row


# ---------------------------------------------------------------- deleting and recording

def _counters_path(state: str) -> str:
    return os.path.join(state, removal_log.SUBDIR, COUNTERS_FILE)


def record_bytes(state: str, repo: str, kind: str, size: int) -> None:
    """Add `size` to stile_trim_bytes_total{repo,kind} (kept in <state>/worktree/trim-counters.json) and rewrite the textfile."""
    d = os.path.join(state, removal_log.SUBDIR)
    try:
        os.makedirs(d, exist_ok=True)
        with admit._flock(d, "trim.lock", 10):
            try:
                with open(_counters_path(state), encoding="utf-8") as f:
                    counts = json.load(f)
            except (OSError, ValueError):
                counts = {}
            key = json.dumps([repo, kind])
            counts[key] = counts.get(key, 0) + size
            tmp = f"{_counters_path(state)}.{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(counts, f)
            os.replace(tmp, _counters_path(state))
            rows = [({"repo": json.loads(k)[0], "kind": json.loads(k)[1]}, v) for k, v in sorted(counts.items())]
            textfile.write_metrics("stile_trim", textfile.family(
                METRIC, "counter", "Bytes freed by stile worktree trim, by repo and cache kind.", rows),
                directory=textfile.dir_for(state))
    except Exception:  # a metric is never a reason to fail a trim that already deleted
        pass


def _recheck_worktree(m: Machine, p: Placement, row: dict, *, idle_s: float, now: float) -> str | None:
    """Why the worktree must not be trimmed now, from facts that can change while a plan measures the other worktrees: it was
    locked, got a keep marker, or something under it was written. Read once per worktree before its first delete (a delete
    itself moves the mtime of the folders around it)."""
    repo = m.repo(row["repo"])
    wt = row["path"]
    try:
        for reg in worktrees.registrations(m, p, repo):
            if worktrees._norm(reg.path) == worktrees._norm(wt) and reg.locked is not None:
                return f"locked by git ({reg.locked})"
    except StileError as e:  # a git that fails here skips this worktree; the run goes on with the others
        return f"could not read its registration: {e}"
    if (keep := worktree_state.keep_reason(m, p, repo, wt)) is not None:
        return f"kept: {keep}"
    if (hit := recent_write(wt, now - idle_s)) is not None:
        return f"not idle: {os.path.relpath(hit, wt)} changed within {idle_s / 3600:g} h"
    return None


def _delete_target(m: Machine, p: Placement, wt: str, target: dict, *, proc_root: str, admit_dir: str) -> tuple[str, str] | None:
    """Delete one target; None on success, else (outcome, why not): "refused" when nothing was removed, "partial" when it was
    renamed aside and only some of it went. Re-checks the folder and the busy state right before: the folder is still a real
    folder inside the worktree, nothing holds the worktree now, and it holds nothing but cache. It is renamed aside first,
    then removed; a `<name>.stile-trim-<n>` left by a failed removal is found by the next run and finished then."""
    path, root = target["path"], os.path.realpath(wt)
    if os.path.islink(path) or not os.path.isdir(path) or os.path.realpath(path) != path or not _inside(path, root):
        return "refused", "no longer a plain folder inside the worktree"
    if (why := busy_reason(wt, proc_root=proc_root)) is not None:
        return "refused", f"busy: {why}"
    if (why := content_refusal(m, p, wt, target["rel"])) is not None:
        return "refused", why
    aside = f"{_ASIDE_RX.sub('', path)}{ASIDE}{time.time_ns()}"
    try:
        os.rename(path, aside)
    except OSError as e:
        return "refused", f"could not rename it aside: {e}"
    try:
        shutil.rmtree(aside)
    except OSError as e:
        return "partial", f"removed only part of it ({aside} remains; the next trim run finishes it): {e}"
    return None


def trim_worktree(m: Machine, p: Placement, row: dict, *, apply: bool, state: str, proc_root: str, admit_dir: str,
                  idle_s: float = DEFAULT_IDLE_S, now: float | None = None) -> dict:
    if not apply or row["status"] != "trim":
        return row
    wt, freed, done = row["path"], 0, []
    idle_s = row.get("idle_s", idle_s)  # `--auto` judged this worktree at its own idle limit
    if (why := _recheck_worktree(m, p, row, idle_s=idle_s, now=time.time() if now is None else now)) is not None:
        row["refused"] += [{"path": t["rel"], "why": why} for t in row["targets"]]
        row["trimmed"], row["bytes_freed"] = [], 0
        return row
    for t in row["targets"]:
        rec = removal_log.Record(p, "trim", {"path": t["path"], "repo": row["repo"], "glob": t["glob"], "bytes": t["bytes"],
                                              "measured": t["measured"]}, state=state).begin()
        got = _delete_target(m, p, wt, t, proc_root=proc_root, admit_dir=admit_dir)
        if got is None:
            rec.finish("trimmed", bytes_freed=t["bytes"])
            record_bytes(state, row["repo"], t["kind"], t["bytes"])
            freed += t["bytes"]
            done.append(t["path"])
        else:
            outcome, why = got
            rec.finish(outcome, reason=why)
            row["refused"].append({"path": t["rel"], "why": why})
    row["trimmed"], row["bytes_freed"] = done, freed
    return row


# ---------------------------------------------------------------- the command

def disk_of(p: Placement, path: str, disks: tuple[DiskFact, ...]) -> DiskFact | None:
    """The `[disks]` entry that holds `path`: the longest matching root on WSL, the same drive on Windows."""
    if p == "windows":
        drive = ntpath.splitdrive(path)[0].lower()
        best = next((d for d in disks if drive and ntpath.splitdrive(d.path)[0].lower() == drive), None)
    else:
        best = None
        for d in disks:
            root = d.path.rstrip("/")
            if (path == d.path or path == root or path.startswith(root + "/")) and (best is None or len(d.path) > len(best.path)):
                best = d
    if best is None:
        return None
    try:
        want = os.stat(path).st_dev
    except OSError:
        return best  # a path that is not there (a pure-logic question): the root decides
    try:
        got = os.stat(best.path).st_dev
    except OSError:
        return None
    return best if got == want else None  # another mount (tmpfs, a drive mapped in) than the listed disk: not that disk's space


def free_gb(path: str) -> float | None:
    try:
        return shutil.disk_usage(path).free / 1024 ** 3
    except OSError:
        return None


def auto_idle_s(m: Machine, p: Placement, free_of: Callable[[str], float | None] | None = None) -> float:
    """The idle limit of `trim --auto`: 48 h, or 1 h while the repos-root disk is below its `warn_gb` (the level doctor and heal
    already use). A disk that cannot be read or is not listed in `[disks]` is not low: the longer limit holds."""
    facts = m.placements[p]
    root = facts.repos_root
    d = disk_of(p, root, facts.disks)
    free = (free_of or free_gb)(root) if d is not None else None
    return AUTO_LOW_DISK_IDLE_S if d is not None and free is not None and free < d.warn_gb else AUTO_IDLE_S


def plan(m: Machine, p: Placement, *, paths: list[str], repo: str | None, idle_s: float, proc_root: str = "/proc",
         state: str | None = None, now: float | None = None, sizer: Measure = measure) -> list[dict]:
    if p != "wsl":
        raise Refused("worktree trim runs on the wsl placement only (it reads /proc)")
    state = state or paths_for(p, os.environ).state
    admit_dir = os.path.join(state, "admit")
    now = time.time() if now is None else now
    if repo and repo not in {r.name for r in m.repos}:
        raise Usage(f"unknown repo {repo!r}")
    rows: list[dict] = []
    for r in m.repos:
        if (repo and r.name != repo) or p not in r.placements or not r.trim:
            continue
        try:
            regs = worktrees.registrations(m, p, r)
        except Refused:
            continue
        clone = worktrees._norm(r.clone(m, p))
        linked = [x for x in regs if worktrees._norm(x.path) != clone]
        if paths:
            wanted = {worktrees._norm(x) for x in paths}
            linked = [x for x in linked if worktrees._norm(x.path) in wanted]
        rows.extend(_judge(m, p, r, x.path, idle_s=idle_s, proc_root=proc_root, admit_dir=admit_dir, now=now, sizer=sizer,
                           locked=x.locked) for x in linked)
    if paths:
        known = {worktrees._norm(x["path"]) for x in rows}
        for x in paths:
            if worktrees._norm(x) not in known:
                raise Refused(f"{x} is not a linked worktree of a repo that declares `trim` (the root clone is never trimmed)")
    return rows


def _args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("paths", nargs="*", metavar="path", help="only these worktrees (default: every worktree of the repos that declare `trim`)")
    sub.add_argument("--repo", help="only this repo's worktrees")
    sub.add_argument("--idle-for", default="6h", dest="idle_for", metavar="AGE",
                     help="a worktree is idle when nothing under it was modified or changed for this long: a number and s, m, h or d, at least 1h (default 6h)")
    sub.add_argument("--apply", action="store_true", help="delete (the default is a dry run that deletes nothing)")
    sub.add_argument("--auto", action="store_true",
                     help="the six-hourly timer's mode: only worktrees idle for 48 h, or for 1 h while the repos-root disk is below its "
                          "warn level; each deletion and the last success are recorded (docs/worktrees.md, Automatic cleanup)")


def _human(n: int) -> str:
    x = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if x < 1024 or unit == "TiB":
            return f"{x:.1f} {unit}" if unit != "B" else f"{int(x)} B"
        x /= 1024
    return f"{n} B"


def cmd_trim(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    if args.auto and (args.paths or args.idle_for != "6h"):
        raise Usage("--auto sets the idle limit itself and takes no paths and no --idle-for")
    idle_s = auto_idle_s(m, p) if args.auto else parse_idle(args.idle_for)
    state = paths_for(p, os.environ).state
    rows = plan(m, p, paths=[worktrees_path(p, x) for x in args.paths], repo=args.repo, idle_s=idle_s, state=state)
    if args.apply:
        rows = [trim_worktree(m, p, r, apply=True, state=state, proc_root="/proc", admit_dir=os.path.join(state, "admit"),
                              idle_s=idle_s) for r in rows]
    total = sum(r.get("bytes_freed", 0) if args.apply else r["bytes"] for r in rows if r["status"] == "trim")
    payload: dict = {"schema": 1, "apply": bool(args.apply), "idle_for_s": idle_s, "worktrees": rows, "bytes": total}
    lines = []
    for r in rows:
        if r["status"] != "trim":
            lines.append(f"{r['path']}\tskipped\t{r['reason']}")
            continue
        verb = "trimmed" if args.apply else "would trim"
        got = sorted({t["measured"] for t in r["targets"]})
        lines.append(f"{r['path']}\t{verb}\t{_human(r.get('bytes_freed', r['bytes']) if args.apply else r['bytes'])} ({'/'.join(got)})")
        lines += [f"\t{t['rel']}\t{_human(t['bytes'])}\t{t['measured']}" for t in r["targets"]]
        lines += [f"\t{x['path']}\trefused: {x['why']}" for x in r["refused"]]
    lines.append(f"{'freed' if args.apply else 'reclaimable'}: {_human(total)}" + ("" if args.apply else " (dry run; --apply deletes)"))
    payload["text"] = "\n".join(lines) + "\n"
    if args.auto:
        from . import autoclean
        autoclean.record_trim(m, p, rows, state=state, apply=bool(args.apply))
    return payload


def worktrees_path(p: Placement, path: str) -> str:
    return worktrees.resolve_user_path(p, path)


cli.register("worktree trim", _args, cmd_trim)
