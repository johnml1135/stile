"""`stile scorecard`: did CPU, disk writes, disk space, worktrees, building or testing get worse (docs/metrics.md).

`collect` reads each declared repo's build and test log, the local metrics store and the worktrees into one SQLite file,
a row per repo and per disk for each complete local day. The report compares a day with its limits. The same input gives
the same output; a number that cannot be had is NULL, prints "no data" and is never green. Limits only warn.
"""
from __future__ import annotations

import argparse
import calendar
import datetime
import hashlib
import json
import os
import sqlite3
import statistics
import subprocess
import time
from collections.abc import Callable

from . import cli, gitx, metrics, worktrees
from .errors import GitError, StileError, Usage
from .machine import LogDecl, Machine, Placement, RepoFacts
from .paths import paths_for

# (promql, evaluation time) -> [(labels, value)]
Query = Callable[[str, float], list]

KEEP_DAYS = 90  # run rows; day rows are kept for ever
BACKFILL = 3  # a plain `collect` redoes these days, so a day the machine slept through is not lost
LOCK_WAIT_S = 120  # how long to wait for another collect's write
BASELINE_DAYS = 3  # how far back to look for the last disk reading before a day (the machine may have been off)
MEDIAN_DAYS, MIN_HISTORY, MEDIAN_FACTOR = 14, 7, 1.5
IDLE_DAYS = 3
LINES, FLAG_LINES, ONCE_LINES = 25, 7, 3
# Absolute limits; [scorecard.limits] in the machine file replaces one. None: the rule only compares with the median.
LIMITS = {"cpu_per_run_s": None, "disk_written_gb": 500, "repo_written_gb": 100, "free_lost_gb": 30, "worktrees": 60,
          "worktrees_idle": 30, "build_gb": 60, "repeats": 200, "whole_suite": None, "recompiles": 100,
          "repeat_failures": 30, "wait_h": 12, "run_written_gb": 50, "other_written_gb": 200}
# The median rule flags nothing under these: a small number is not news however far over its median it is.
FLOORS = {"cpu_per_run_s": 300, "disk_written_gb": 200, "repo_written_gb": 20, "free_lost_gb": 10, "worktrees": 20,
          "worktrees_idle": 10, "build_gb": 20, "repeats": 50, "whole_suite": 3, "recompiles": 30, "repeat_failures": 10,
          "wait_h": 2}
AT_ONCE = {"run_written_gb"}  # fires on one day, and has no median
TOP_WRITERS = 5
# rule -> the day_repo column it reads
REPO_RULES = {"cpu_per_run_s": None, "repo_written_gb": "written_gb", "worktrees": "worktrees",
              "worktrees_idle": "worktrees_idle", "build_gb": "build_gb", "repeats": "repeats", "whole_suite": "whole_suite",
              "recompiles": "recompiled", "repeat_failures": "repeat_failures", "wait_h": "wait_h",
              "run_written_gb": "run_written_gb"}
DISK_RULES = ("disk_written_gb", "free_lost_gb")

RUN_COLUMNS = ("ts", "mode", "target", "worktree", "head", "tree", "filter", "wait_s", "build_s", "test_s", "total_s",
               "exit", "compiled", "written_mb")
SCHEMA = f"""
create table if not exists run (repo text, hash text, {", ".join(RUN_COLUMNS)}, unique (repo, hash));
create index if not exists run_day on run (repo, ts);
create table if not exists source (repo text primary key, covered_since real, last_ts real);
create table if not exists day_repo (day text, repo text, cpu_h real, written_gb real, stile_runs real, runs int, failed int,
  wait_h real, worktrees int, worktrees_new int, worktrees_idle int, build_gb real, merged int, repeats int, whole_suite int,
  recompiled int, repeat_failures int, run_written_gb real, detail text, unique (day, repo));
create table if not exists day_machine (day text, disk text, free_gb real, written_gb real, busy_cores real,
  cpu_wait_pct real, swap_gb real, unique (day, disk));
create table if not exists day_writer (day text, source text, label text, kind text, written_gb real, runs int,
  unique (day, source, label, kind));
create table if not exists flag (day text, subject text, rule text, value real, "limit" real, detail text);
"""


def open_db(path: str) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    con = sqlite3.connect(path, timeout=LOCK_WAIT_S)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    return con


def upsert(con, table: str, row: dict, keys: tuple[str, ...]) -> None:
    """Insert or update one row. A NULL never replaces a value collected earlier: a worktree snapshot cannot be retaken,
    and a log or metric that is gone when a day is collected again must not erase what was read from it."""
    cols = list(row)
    sets = ", ".join(f"{c} = coalesce(excluded.{c}, {c})" for c in cols if c not in keys)
    con.execute(f"insert into {table} ({', '.join(cols)}) values ({', '.join('?' * len(cols))}) "
                f"on conflict ({', '.join(keys)}) do {'update set ' + sets if sets else 'nothing'}", [row[c] for c in cols])


# ---------------------------------------------------------------- days

def add_days(day: str, n: int) -> str:
    return (datetime.date.fromisoformat(day) + datetime.timedelta(days=n)).isoformat()


def day_bounds(day: str) -> tuple[float, float]:
    """The local calendar day as [start, end) in epoch seconds; 23 or 25 hours when the clocks change."""
    def midnight(d: str) -> float:
        return time.mktime(datetime.date.fromisoformat(d).timetuple())
    return midnight(day), midnight(add_days(day, 1))


def _yesterday(now: float) -> str:
    return add_days(time.strftime("%Y-%m-%d", time.localtime(now)), -1)


def days_to_collect(day: str | None, backfill: int | None, now: float) -> list[str]:
    last = _yesterday(now)
    if day:
        try:
            datetime.date.fromisoformat(day)
        except ValueError:
            raise Usage(f"--day wants YYYY-MM-DD; got {day!r}") from None
        if day > last:
            raise Usage(f"{day} is not over yet; only complete days are collected")
    n = backfill if backfill is not None else 1 if day else BACKFILL
    if n < 1:
        raise Usage("--backfill wants at least 1")
    return [add_days(day or last, -i) for i in range(n - 1, -1, -1)]


# ---------------------------------------------------------------- the logs

def _field(entry: dict, path: str | None):
    for key in path.split(".") if path else ():
        entry = entry.get(key) if isinstance(entry, dict) else None
    return entry if path and not isinstance(entry, (dict, list)) else None


def _epoch(value) -> float:
    """A UTC time as logs write it (`2026-01-02T03:04:05[.fraction]Z`)."""
    return calendar.timegm(time.strptime(str(value)[:19], "%Y-%m-%dT%H:%M:%S"))


def _row(entry: dict, decl: LogDecl) -> dict:
    got = {name: _field(entry, decl.fields.get(name)) for name in (*RUN_COLUMNS[:-1], "written_bytes")}
    got["ts"] = _epoch(got["ts"])
    written = got.pop("written_bytes")
    got["written_mb"] = None if written is None else written / 1e6
    if got["compiled"] is not None:
        got["compiled"] = int(got["compiled"] > 0)
    return got


def covered_since(con, repo: str) -> float | None:
    r = con.execute("select covered_since from source where repo = ?", (repo,)).fetchone()
    return r[0] if r else None


def import_runs(con, repo: str, path: str, decl: LogDecl, now: float) -> dict:
    """Add the log's new lines. A last line with no newline is still being written. A log that its writer trimmed past the
    newest line read before has lost lines: coverage then starts again at its oldest line. `ok` says the log is there and
    has lines; without it no day gets run counts, whatever was imported before."""
    stats = {"new": 0, "bad": 0, "ok": False}
    try:
        with open(path, "rb") as f:
            data = f.read()
    except FileNotFoundError:
        return {**stats, "note": "no log"}
    rows = []
    for raw in data.split(b"\n")[:-1]:
        try:
            rows.append((hashlib.sha1(raw).hexdigest(), _row(json.loads(raw), decl)))
        except (ValueError, TypeError, AttributeError):
            stats["bad"] += 1
    if not rows:
        return stats
    stats["ok"] = True
    first, last = min(r["ts"] for _, r in rows), max(r["ts"] for _, r in rows)
    keep = now - KEEP_DAYS * 86400
    if not con.in_transaction:
        con.execute("begin immediate")  # read and write coverage as one step
    seen = con.execute("select covered_since, last_ts from source where repo = ?", (repo,)).fetchone()
    since = first if seen is None or first > seen["last_ts"] else min(seen["covered_since"], first)
    upsert(con, "source", {"repo": repo, "covered_since": max(since, keep),  # older rows are pruned below
                           "last_ts": max(last, seen["last_ts"] if seen else last)}, ("repo",))
    before = con.total_changes
    con.executemany(f"insert or ignore into run values ({', '.join('?' * (len(RUN_COLUMNS) + 2))})",
                    [(repo, h, *(r[c] for c in RUN_COLUMNS)) for h, r in rows if r["ts"] >= keep])
    stats["new"] = con.total_changes - before
    con.execute("delete from run where repo = ? and ts < ?", (repo, keep))
    con.commit()
    return stats


def _name(worktree: str | None) -> str:
    return os.path.basename((worktree or "?").rstrip("/\\"))


def _worst(names: list):
    """The most frequent; the smallest of equals."""
    return max(sorted(set(names)), key=names.count) if names else ""


def run_values(con, repo: str, day: str, decl: LogDecl, big_gb: float = LIMITS["run_written_gb"],
               log_ok: bool = True) -> dict:
    """The day's numbers from the run table. None when the log is gone or empty (`log_ok`), does not reach back to the
    day's start, or has no line in the day or after it (nobody can tell a quiet day from a log that stopped being
    written). A single write over `big_gb` is reported even so: it is a fact however much of the day is missing."""
    start, end = day_bounds(day)
    seen = con.execute("select covered_since, last_ts from source where repo = ?", (repo,)).fetchone()
    passed, failed_keys, compiled_keys = set(), set(), set()
    today, repeats, repeat_failures, recompiled, at_most = [], [], [], [], {"repeats": False, "failures": False, "compiled": False}
    exits = []
    for r in con.execute("select * from run where repo = ? and ts < ? order by ts, rowid", (repo, end)):
        base = (r["worktree"], r["mode"], r["target"])
        version = r["tree"] or r["head"]
        same = (*base, r["filter"], version)
        built = (*base, r["head"], r["tree"])
        failed = r["exit"] is not None and r["exit"] != 0
        if r["ts"] >= start:
            today.append(r)
            if version and same in passed:
                repeats.append(_name(r["worktree"]))
                at_most["repeats"] |= r["tree"] is None or r["filter"] is None
            if failed and r["tree"] and same in failed_keys:
                repeat_failures.append(_name(r["worktree"]))
                exits.append(r["exit"])
                at_most["failures"] |= r["filter"] is None
            if r["compiled"] and built in compiled_keys:
                recompiled.append(_name(r["worktree"]))
                at_most["compiled"] |= r["tree"] is None
        if r["exit"] == 0:
            passed.add(same)
            compiled_keys.add(built)
        elif failed:
            failed_keys.add(same)

    covered = bool(log_ok and seen and seen["covered_since"] <= start and (today or seen["last_ts"] >= end))

    def known(field: str) -> bool:
        return covered and any(r[field] is not None for r in today)

    whole = [r for r in today if r["filter"] == "" and r["target"] == decl.everything and r["mode"] not in decl.release_modes]
    waits = [r["wait_s"] for r in today if r["wait_s"] is not None]
    sizes = [r for r in today if r["written_mb"] is not None]
    biggest = max(sizes, key=lambda r: r["written_mb"], default=None)
    gb = None if biggest is None else biggest["written_mb"] / 1000
    detail = {"repeats": {"worst": _worst(repeats), "at_most": at_most["repeats"]},
              "recompiles": {"worst": _worst(recompiled), "at_most": at_most["compiled"]},
              "repeat_failures": {"worst": _worst(repeat_failures) + (f" (exit {_worst(exits)})" if exits else ""),
                                  "at_most": at_most["failures"]},
              "whole_suite": {"worst": _worst([_name(r["worktree"]) for r in whole])},
              "wait_h": {"worst": _name(max(today, key=lambda r: r["wait_s"] or 0)["worktree"]) if waits else ""},
              "run_written_gb": {"worst": f"{biggest['mode']} in {_name(biggest['worktree'])}" if biggest else ""},
              "cpu_per_run_s": {"worst": _worst([_name(r["worktree"]) for r in today])},
              "repo_written_gb": {"worst": _name(biggest["worktree"]) if biggest else _worst([_name(r["worktree"]) for r in today])}}
    return {"runs": len(today) if covered else None,
            "failed": sum(r["exit"] not in (0, None) for r in today) if covered else None,
            "wait_h": sum(waits) / 3600 if covered and waits else None,
            "repeats": len(repeats) if covered and (not today or any(r["tree"] or r["head"] for r in today)) else None,
            "whole_suite": len(whole) if known("filter") and decl.everything is not None else None,
            "recompiled": len(recompiled) if known("compiled") else None,
            "repeat_failures": len(repeat_failures) if known("tree") else None,
            "run_written_gb": gb if gb is not None and (covered or gb > big_gb) else None,
            "detail": detail}


# ---------------------------------------------------------------- the store

def counter(q: Query, metric: str, selector: str, start: float, end: float, *labels: str) -> dict | None:
    """What a counter grew by in [start, end), summed by the labels (the key is a tuple when there are several). None when the metric did not exist before the day.
    `increase` handles resets but ignores the first value of a series that is new (each new `kind` of run is one), so a
    series that did not exist before the day is read with `increase_pure`, which counts from zero."""
    if not q(f"count(last_over_time({metric}[3d]))", start):
        return None

    def key(labels: dict) -> tuple:
        return tuple(sorted((k, v) for k, v in labels.items() if k != "__name__"))

    window = f"[{int(end - start)}s]"
    existed = {key(l) for l, _ in q(f"last_over_time({metric}{selector}[30d])", start)}
    old = {key(l): v for l, v in q(f"increase({metric}{selector}{window})", end)}
    new = {key(l): v for l, v in q(f"increase_pure({metric}{selector}{window})", end)}
    out: dict = {}
    for k in sorted(set(old) | set(new)):
        v = (old if k in existed else new).get(k)
        if v is not None:
            name = tuple(dict(k).get(x, "") for x in labels)
            name = name[0] if len(labels) == 1 else name
            out[name] = out.get(name, 0.0) + v
    return out


def _scaled(value: float | None, by: float) -> float | None:
    return None if value is None else value / by


def repo_store_values(q: Query, repo: str, day: str) -> dict:
    start, end = day_bounds(day)

    def grown(metric: str) -> float | None:
        got = counter(q, metric, f'{{repo="{repo}"}}', start, end, "repo")
        return None if got is None else got.get(repo)

    written, cancelled = grown("stile_cwd_write_bytes_total"), grown("stile_cwd_cancelled_write_bytes_total")
    return {"cpu_h": _scaled(grown("stile_cwd_cpu_seconds_total"), 3600),
            "written_gb": None if written is None else max(written - (cancelled or 0), 0) / 1e9,
            "stile_runs": grown("stile_run_total")}


def writer_values(q: Query, day: str) -> list[dict]:
    """Who wrote that day, two ways that overlap: `cwd`, every process by the folder it ran in (net of cancelled writes), and
    `run`, the `stile run` jobs by repo label and kind, counted on the day a job ends. Kept: the largest five of each and all
    over 1 GB."""
    start, end = day_bounds(day)

    def grown(metric: str, *labels: str) -> dict:
        return counter(q, metric, "", start, end, *labels) or {}

    cancelled = grown("stile_cwd_cancelled_write_bytes_total", "repo")
    folders = {(k, ""): (v - cancelled.get(k, 0), None) for k, v in grown("stile_cwd_write_bytes_total", "repo").items()}
    runs = grown("stile_run_total", "repo", "kind")
    jobs = {k: (v, round(runs.get(k, 0))) for k, v in grown("stile_run_write_bytes_total", "repo", "kind").items()}
    rows = []
    for source, found in (("cwd", folders), ("run", jobs)):
        ranked = sorted(found.items(), key=lambda kv: (-kv[1][0], kv[0]))
        rows += [{"day": day, "source": source, "label": label, "kind": kind, "written_gb": v / 1e9, "runs": n}
                 for i, ((label, kind), (v, n)) in enumerate(ranked) if v > 0 and (i < TOP_WRITERS or v >= 1e9)]
    return rows


def _writers(con, day: str, source: str) -> list:
    return con.execute("select * from day_writer where day = ? and source = ? order by written_gb desc, label, kind",
                       (day, source)).fetchall()


def machine_values(q: Query, disks, day: str) -> list[dict]:
    start, end = day_bounds(day)
    w = f"{int(end - start)}s"

    def one(promql: str) -> float | None:
        got = q(promql, end)
        return got[0][1] if got else None

    window = f"[{int(end - start) + BASELINE_DAYS * 86400}s]"
    writes: dict[str, dict] = {}
    for labels, samples in q(f"node_disk_written_bytes_total{window}", end):
        writes.setdefault(labels.get("device", ""), {}).update(samples)
    rows = [{"day": day, "disk": "all",
             "busy_cores": one(f'avg_over_time(sum(rate(node_cpu_seconds_total{{mode!="idle"}}[1m]))[{w}:1m])'),
             "cpu_wait_pct": one(f"100 * avg_over_time(rate(node_pressure_cpu_waiting_seconds_total[5m])[{w}:1m])"),
             "swap_gb": _scaled(one(f"max_over_time((node_memory_SwapTotal_bytes - node_memory_SwapFree_bytes)[{w}:1m])"), 1e9)}]
    for d in disks:
        found = q(f'node_filesystem_avail_bytes{{mountpoint="{d.path}"}}{window}', end)
        mounted = {at: (os.path.basename(labels.get("device", "")), v) for labels, samples in found
                   if labels.get("mountpoint") == d.path for at, v in samples}
        free, written = disk_values(mounted, writes, start, end)
        rows.append({"day": day, "disk": d.name, "free_gb": free, "written_gb": written})
    return rows


def disk_values(mounted: dict, writes: dict, start: float, end: float) -> tuple[float | None, float | None]:
    """(free GB at the day's last reading, GB written in [start, end)) for one mount point. Device names are given out at
    boot, so each disk reading is matched to the device the mount point was on in that same scrape ({time: (device,
    free)}), and each step is added up. A counter that went down, or a mount point on another device, means a restart:
    the new counter counts from zero. A reading that cannot be matched, or none before the day, is no data."""
    free = [v for at, (_, v) in sorted(mounted.items()) if start <= at < end]
    total, before, known, read = 0.0, None, True, False
    for at in sorted({at for samples in writes.values() for at in samples if at < end}):
        device = mounted.get(at, ("",))[0]
        count = writes.get(device, {}).get(at)
        if at >= start:
            read = True
            known &= count is not None and before is not None
        if count is None:
            continue
        if at >= start and before is not None:
            total += count - before[1] if before[0] == device and count >= before[1] else count
        before = (device, count)
    return (free[-1] / 1e9 if free else None), (total / 1e9 if read and known else None)


# ---------------------------------------------------------------- git and the worktrees

def _git(m: Machine, p: Placement, cwd: str, *args: str) -> str | None:
    try:
        r = gitx.run_git(m, p, cwd, *args, timeout_s=60, check=False)
    except (GitError, OSError, subprocess.TimeoutExpired):
        return None
    return None if r.code != 0 or r.timed_out else r.out.strip()


def log_path(m: Machine, p: Placement, repo: RepoFacts, decl: LogDecl, env) -> str | None:
    path = decl.log
    if "{git_common}" in path:
        common = _git(m, p, repo.clone(m, p), "rev-parse", "--path-format=absolute", "--git-common-dir")
        if not common:
            return None
        path = path.replace("{git_common}", common)
    home = env.get("HOME") or env.get("USERPROFILE") or ""
    return path.replace("{cache}", env.get("XDG_CACHE_HOME") or os.path.join(home, ".cache")).replace("{home}", home)


def merged(m: Machine, p: Placement, repo: RepoFacts, day: str) -> int | None:
    """Commits that landed on the base branch that day, by commit time."""
    clone = repo.clone(m, p)
    start, end = day_bounds(day)
    for ref in (f"refs/remotes/origin/{repo.main}", f"refs/heads/{repo.main}"):
        out = _git(m, p, clone, "log", "--first-parent", "--format=%ct", f"--since=@{int(start) - 7 * 86400}", ref, "--")
        if out is not None:
            return sum(start <= int(t) < end for t in out.split())
    return None


def _size(path: str, seen: set) -> int:
    total, stack = 0, [path]
    while stack:
        try:
            with os.scandir(stack.pop()) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                            continue
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if st.st_nlink > 1:
                        if (st.st_dev, st.st_ino) in seen:
                            continue
                        seen.add((st.st_dev, st.st_ino))
                    total += getattr(st, "st_blocks", 0) * 512 or st.st_size
        except OSError:
            pass
    return total


def build_bytes(tree: str, names: tuple[str, ...], skip: set, seen: set) -> int:
    """Allocated bytes of the build folders in one worktree. Links are not followed and hard links count once."""
    total, stack = 0, [tree]
    while stack:
        try:
            with os.scandir(stack.pop()) as it:
                for e in it:
                    if e.name == ".git" or not e.is_dir(follow_symlinks=False) or os.path.normpath(e.path) in skip:
                        continue
                    if e.name in names:
                        total += _size(e.path, seen)
                    else:
                        stack.append(e.path)
        except OSError:
            pass
    return total


def _admin(path: str) -> str:
    with open(os.path.join(path, ".git"), encoding="utf-8", errors="replace") as f:
        return f.readline().strip().removeprefix("gitdir:").strip()


def _last_activity(path: str) -> float | None:
    """The newest of the folder, HEAD and index times and the last reflog entry's own time. Not the reflog file's time:
    `git gc` rewrites every worktree's logs/HEAD at once, which would make every idle worktree look active."""
    times: list[float] = []
    try:
        admin = _admin(path)
    except OSError:
        return None
    for name in (path, os.path.join(admin, "HEAD"), os.path.join(admin, "index")):
        try:
            times.append(os.stat(name).st_mtime)
        except OSError:
            pass
    try:
        with open(os.path.join(admin, "logs", "HEAD"), "rb") as f:
            f.seek(max(f.seek(0, os.SEEK_END) - 4096, 0))
            times.append(int(f.read().splitlines()[-1].split(b"\t")[0].split()[-2]))
    except (OSError, ValueError, IndexError):
        pass
    return max(times, default=None)


def _created(path: str) -> float | None:
    """When the worktree was added: git writes its `commondir` file once."""
    try:
        return os.stat(os.path.join(_admin(path), "commondir")).st_mtime
    except OSError:
        return None


def snapshot(m: Machine, p: Placement, repo: RepoFacts, decl: LogDecl, day: str, now: float) -> tuple[dict, dict]:
    """The worktrees as they are now. Only reads directory entries and file times, so an idle worktree stays idle."""
    clone = repo.clone(m, p)
    try:
        rows = worktrees.registrations(m, p, repo, clone)
    except (StileError, OSError, subprocess.TimeoutExpired):
        return {}, {}
    main = os.path.realpath(clone)
    trees = [r.path for r in rows if os.path.isdir(r.path) and os.path.realpath(r.path) != main]
    start, end = day_bounds(day)
    last = {t: _last_activity(t) for t in trees}
    idle = [t for t in trees if last[t] is not None and last[t] < now - IDLE_DAYS * 86400]
    created = [_created(t) for t in trees]
    values = {"worktrees": len(trees), "worktrees_idle": len(idle), "build_gb": None,
              "worktrees_new": None if None in created else sum(start <= c < end for c in created)}
    detail = {"worktrees_idle": {"worst": _name(min(idle, key=last.get)) if idle else ""},
              "worktrees": {"worst": _name(min(idle, key=last.get)) if idle else ""}}
    if decl.build_dirs:
        every = [clone, *trees]
        roots = {os.path.normpath(t) for t in every}
        seen: set = set()
        sizes = {t: build_bytes(t, decl.build_dirs, roots - {os.path.normpath(t)}, seen) for t in every}
        values["build_gb"] = sum(sizes.values()) / 1e9
        detail["build_gb"] = {"worst": _name(max(sizes, key=sizes.get))}
    return values, detail


# ---------------------------------------------------------------- collect

def declarations(m: Machine, p: Placement) -> list[tuple[RepoFacts, LogDecl]]:
    return [(r, m.scorecard.repos[r.name]) for r in m.repos if r.name in m.scorecard.repos and p in r.placements]


def collect(con, m: Machine, p: Placement, q: Query, days: list[str], now: float, env) -> dict:
    errors: list[str] = []
    notes: list[str] = []
    repos = declarations(m, p)
    limits = {**LIMITS, **m.scorecard.limits}

    def attempt(what: str, fn, default):
        try:
            return fn()
        except (StileError, OSError, sqlite3.Error) as e:
            errors.append(f"{what}: {e}")
            return default

    log_ok = {}
    for repo, decl in repos:
        path = log_path(m, p, repo, decl, env)
        got = attempt(f"{repo.name} log", lambda: import_runs(con, repo.name, path, decl, now), {}) if path else {"note": "no log"}
        log_ok[repo.name] = got.get("ok", False)
        notes.append(f"{repo.name}: {got.get('new', 0)} new runs" + (f", {got['bad']} unreadable lines" if got.get("bad") else "")
                     + (f", {got['note']}" if got.get("note") else ""))
    for day in days:
        # Gather everything first, then write in one short transaction, so another collect never waits long.
        gathered = []
        for repo, decl in repos:
            row = {"day": day, "repo": repo.name, "merged": merged(m, p, repo, day)}
            values = run_values(con, repo.name, day, decl, limits["run_written_gb"], log_ok[repo.name])
            detail = values.pop("detail")
            row.update(values)
            row.update(attempt("metrics store", lambda: repo_store_values(q, repo.name, day), {}))
            if day == _yesterday(now):
                snap, more = snapshot(m, p, repo, decl, day, now)
                row.update(snap)
                detail.update(more)
            gathered.append((row, detail))
        disks = attempt("metrics store", lambda: machine_values(q, m.placements[p].disks, day), [])
        writers = attempt("metrics store", lambda: writer_values(q, day), [])
        with con:
            con.execute("begin immediate")
            for row, detail in gathered:
                old = con.execute("select detail from day_repo where day = ? and repo = ?", (day, row["repo"])).fetchone()
                kept = json.loads(old[0]) if old and old[0] else {}
                row["detail"] = json.dumps({**kept, **{k: v for k, v in detail.items() if v.get("worst")}}, sort_keys=True)
                upsert(con, "day_repo", row, ("day", "repo"))
            for row in disks:
                upsert(con, "day_machine", row, ("day", "disk"))
            for row in writers:
                upsert(con, "day_writer", row, ("day", "source", "label", "kind"))
            con.execute("delete from flag where day = ?", (day,))
            for x in evaluate(con, day, m.scorecard.limits, [r.name for r, _ in repos]):
                if x["state"] == "fired":
                    con.execute("insert into flag values (?, ?, ?, ?, ?, ?)",
                                (day, x["subject"], x["rule"], x["value"], x["limit"], x["detail"]))
    return {"errors": list(dict.fromkeys(errors)), "notes": notes, "days": days}


# ---------------------------------------------------------------- the rules

def evaluate(con, day: str, limits, repos: list[str]) -> list[dict]:
    """Each rule for each repo and disk: fired (over two days running), over (today only), ok, "no data" or "no history"."""
    limits = {**LIMITS, **limits}
    since = add_days(day, -MEDIAN_DAYS - 2)
    by_repo = {(r["repo"], r["day"]): r for r in con.execute("select * from day_repo where day between ? and ?", (since, day))}
    by_disk = {(r["disk"], r["day"]): r for r in con.execute("select * from day_machine where day between ? and ?", (since, day))}

    def value(rule: str, subject: str, d: str) -> float | None:
        if rule in DISK_RULES:
            row = by_disk.get((subject, d))
            if rule == "disk_written_gb":
                return row and row["written_gb"]
            before = by_disk.get((subject, add_days(d, -1)))
            if not row or not before or row["free_gb"] is None or before["free_gb"] is None:
                return None
            return before["free_gb"] - row["free_gb"]
        row = by_repo.get((subject, d))
        if not row:
            return None
        if rule == "cpu_per_run_s":
            return row["cpu_h"] * 3600 / row["stile_runs"] if row["cpu_h"] is not None and row["stile_runs"] else None
        return row[REPO_RULES[rule]]

    def over(rule: str, subject: str, d: str) -> tuple[bool | None, float | None]:
        """(is it over, the limit it was compared with); None when that cannot be said."""
        v, absolute = value(rule, subject, d), limits[rule]
        if v is None:
            return None, absolute
        if absolute is not None and v > absolute:
            return True, absolute
        if rule not in AT_ONCE:
            history = [h for i in range(1, MEDIAN_DAYS + 1) if (h := value(rule, subject, add_days(d, -i))) is not None]
            if len(history) >= MIN_HISTORY:
                relative = max(MEDIAN_FACTOR * statistics.median(history), FLOORS[rule])
                return v > relative, relative if v > relative or absolute is None else absolute
        return (None if absolute is None else False), absolute

    disks = sorted({d for d, _ in by_disk if d != "all"})
    folders = _writers(con, day, "cwd")
    top = f"{folders[0]['label']} ({_n(folders[0]['written_gb'], ' GB')})" if folders else ""
    out = []
    for subject, rules in [*((r, REPO_RULES) for r in repos), *((d, DISK_RULES) for d in disks)]:
        for rule in rules:
            v = value(rule, subject, day)
            today, limit = over(rule, subject, day)
            if v is None:
                state = "no data"
            elif today is None:
                state = "no history"
            elif today:
                state = "fired" if rule in AT_ONCE or over(rule, subject, add_days(day, -1))[0] else "over"
            else:
                state = "ok"
            row = by_repo.get((subject, day)) if rule not in DISK_RULES else None
            note = json.loads(row["detail"] or "{}").get(rule, {}) if row else {}
            worst = note.get("worst", "")
            if rule in DISK_RULES:  # who wrote most that day, whatever disk
                worst = top
            out.append({"subject": subject if rule not in DISK_RULES else f"disk {subject}", "rule": rule, "value": v,
                        "limit": limit, "state": state, "detail": worst, "at_most": bool(note.get("at_most"))})
    return out + _writer_results(con, day, limits, repos)


def _writer_results(con, day: str, limits: dict, repos: list[str]) -> list[dict]:
    """Every run kind, and every folder label that is not a declared repo, over its limit: flagged at once."""
    out = []
    for source, rule, subject in (("run", "run_written_gb", "runs"), ("cwd", "other_written_gb", "writers")):
        rows = _writers(con, day, source)

        def result(name: str, state: str, value=None, detail: str = "") -> dict:
            return {"subject": name, "rule": rule, "value": value, "limit": limits[rule], "state": state, "detail": detail,
                    "at_most": False}

        if not rows:
            out.append(result(subject, "no data"))
        for r in rows:
            if r["written_gb"] > limits[rule] and (source == "run" or r["label"] not in repos):
                name = f"run {r['label']}/{r['kind']}" if source == "run" else f"writer {r['label']}"
                out.append(result(name, "fired", r["written_gb"], f"{r['runs']} run(s)" if source == "run" else ""))
    return out


# ---------------------------------------------------------------- the report

def _n(v: float | None, unit: str = "") -> str:
    if v is None:
        return "no data"
    return f"{v:.0f}{unit}" if abs(v) >= 10 or v == int(v) else f"{v:.1f}{unit}"


def render(con, day: str, results: list[dict], repos: list[str]) -> str:
    fired = [x for x in results if x["state"] == "fired"]
    once = [x for x in results if x["state"] == "over"]
    head = [f"scorecard {day}: {len(fired)} flag(s)"]

    def flag(x: dict) -> str:
        worst = f", {x['detail']}" if x["subject"].startswith("run ") else f", worst {x['detail']}" if x["detail"] else ""
        return (f"{x['subject']} {x['rule']}: {'at most ' if x['at_most'] else ''}{_n(x['value'])} (limit {_n(x['limit'])})"
                + worst)

    head += [f"FLAG {flag(x)}" for x in fired[:FLAG_LINES]]
    if len(fired) > FLAG_LINES:
        head.append(f"FLAG +{len(fired) - FLAG_LINES} more (--json)")
    if once:
        head.append("OVER TODAY ONLY (a flag if over again tomorrow):")
        head += [f"  {flag(x)}" for x in once[:ONCE_LINES]]
        if len(once) > ONCE_LINES:
            head.append(f"  +{len(once) - ONCE_LINES} more (--json)")
    body = []
    for repo in repos:
        r = con.execute("select * from day_repo where day = ? and repo = ?", (day, repo)).fetchone()
        if not r:
            body.append(f"{repo}: no data")
            continue
        notes = json.loads(r["detail"] or "{}")

        def n(col: str, rule: str = "") -> str:
            v = r[col]
            return ("at most " if v and notes.get(rule, {}).get("at_most") else "") + _n(v)

        per_run = next((x["value"] for x in results if x["subject"] == repo and x["rule"] == "cpu_per_run_s"), None)
        body.append(f"{repo}: whole-suite runs {n('whole_suite') if r['whole_suite'] is not None else 'not known'} | "
                    f"CPU {_n(r['cpu_h'], ' h')}, merged {n('merged')}, per run {_n(per_run, ' s')} | "
                    f"written {_n(r['written_gb'], ' GB')}")
        body.append(f"  runs {n('runs')}, failed {n('failed')}, slot wait {_n(r['wait_h'], ' h')} | worktrees {n('worktrees')} "
                    f"(new {n('worktrees_new')}, idle {n('worktrees_idle')}), build {_n(r['build_gb'], ' GB')}")
        body.append(f"  repeats {n('repeats', 'repeats')}, recompiled {n('recompiled', 'recompiles')}, "
                    f"same failure again {n('repeat_failures', 'repeat_failures')}, "
                    f"largest write {_n(r['run_written_gb'], ' GB')}")
    disks = {r["disk"]: r for r in con.execute("select * from day_machine where day = ? order by disk", (day,))}
    lost = {x["subject"]: x["value"] for x in results if x["rule"] == "free_lost_gb"}
    parts = [f"{name}: free {_n(r['free_gb'], ' GB')} (lost {_n(lost.get(f'disk {name}'), ' GB')}), "
             f"written {_n(r['written_gb'], ' GB')}" for name, r in disks.items() if name != "all"]
    body.append("disks: " + ("; ".join(parts) or "no data"))
    m = disks.get("all")
    body.append("machine: " + (f"busy cores {_n(m['busy_cores'])}, CPU wait {_n(m['cpu_wait_pct'], '%')}, "
                               f"peak swap {_n(m['swap_gb'], ' GB')}" if m else "no data"))
    folders = [f"{r['label']} {_n(r['written_gb'], ' GB')}" for r in _writers(con, day, "cwd")[:TOP_WRITERS]]
    kinds = [f"{r['label']}/{r['kind']} {_n(r['written_gb'], ' GB')} in {r['runs']}"
             for r in _writers(con, day, "run")[:TOP_WRITERS]]
    body.append("top writers by folder: " + (", ".join(folders) or "no data"))
    body.append("top run kinds (overlaps folders): " + (", ".join(kinds) or "no data"))
    for state, label in (("no data", "no data"), ("no history", "no history yet (not judged)")):
        rows: dict[str, list[str]] = {}
        for x in results:
            if x["state"] == state:
                rows.setdefault(x["subject"], []).append(x["rule"])
        if rows:
            body.append(f"{label}: " + "; ".join(f"{s}: {', '.join(v)}" for s, v in rows.items()))
    return "\n".join((head + body)[:LINES]) + "\n"


# ---------------------------------------------------------------- the command

def _args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("action", nargs="?", choices=("collect",), help="collect days; default: the report")
    sub.add_argument("--day", help="a complete local day, YYYY-MM-DD (default: the last one)")
    sub.add_argument("--backfill", type=int, help=f"with collect: how many days ending there (default {BACKFILL}, or 1 with --day)")
    sub.add_argument("--repo", help="report one repo only")
    sub.add_argument("--db", help="the database file (default: scorecard.sqlite in the state dir)")


def cmd_scorecard(m: Machine, p: Placement, args: argparse.Namespace, get=None) -> dict:
    path = args.db or os.path.join(paths_for(p, os.environ).state, "scorecard.sqlite")
    now = time.time()
    names = [r.name for r, _ in declarations(m, p)]
    if args.repo and args.repo not in names:
        raise Usage(f"{args.repo!r} declares no scorecard log")
    con = None
    try:
        con = open_db(path)
        if args.action == "collect":
            days = days_to_collect(args.day, args.backfill, now)
            f = metrics._need_facts(m, p)

            def q(promql: str, at: float) -> list:
                out = []
                for r in metrics.run_query(f, promql, str(int(at)), get or metrics.http_json)["result"]:
                    if "values" in r:  # a range selector: every sample
                        out.append((r.get("metric", {}), [(t, float(v)) for t, v in r["values"] if v != "NaN"]))
                    elif r["value"][1] != "NaN":
                        out.append((r.get("metric", {}), float(r["value"][1])))
                return out

            got = collect(con, m, p, q, days, now, os.environ)
            text = f"collected {days[0]} to {days[-1]}; " + ("; ".join(got["notes"]) or "no repo declares a log")
            text += "".join(f"\nFAILED {e}" for e in got["errors"])
            return {**got, "ok": not got["errors"], "text": text + "\n",
                    **({"_exit": StileError.exit_code} if got["errors"] else {})}
        if args.day:
            day = days_to_collect(args.day, 1, now)[0]
        else:
            day = _yesterday(now)
        shown = [args.repo] if args.repo else names
        results = evaluate(con, day, m.scorecard.limits, names)
        results = [x for x in results if x["subject"] not in set(names) - set(shown)]  # disks and writers are shared
        rows = [dict(r) for r in con.execute("select * from day_repo where day = ?", (day,)) if r["repo"] in shown]
        disks = [dict(r) for r in con.execute("select * from day_machine where day = ?", (day,))]
        return {"day": day, "flags": [x for x in results if x["state"] == "fired"], "rules": results, "repos": rows,
                "machine": disks, "text": render(con, day, results, shown)}
    except sqlite3.Error as e:
        raise StileError(f"{path}: {e}") from e
    finally:
        if con is not None:
            con.close()


cli.register("scorecard", _args, cmd_scorecard,
             help="Daily per-repo CPU, disk, worktree, build and test numbers, with limits that only warn.")
