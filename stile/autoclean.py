"""What the six-hourly cleanup (`stile worktree sweep --apply`, then `stile worktree trim --auto --apply`) leaves behind: one
record per removal or trim in `<state>/worktree/auto-cleanup.jsonl`, running totals and the time of each step's last
success in `<state>/worktree/auto-cleanup.json`, and three metrics in `stile_worktree_auto.prom`
(`stile_worktree_swept_total`, `stile_worktree_trimmed_bytes_total`, `stile_worktree_auto_last_success_timestamp_seconds`).
Doctor D-L20 reads the state file. Recording never raises: a log is never a reason to fail a cleanup that already deleted.
"""
from __future__ import annotations

import json
import os
import time

from . import admit, jsonlog, removal_log, textfile
from .machine import Machine, Placement

STATE_FILE = "auto-cleanup.json"
LOG_FILE = "auto-cleanup.jsonl"
METRICS = "stile_worktree_auto"
SERVICE = "stile-worktree-cleanup.service"
TIMER = "stile-worktree-cleanup.timer"
STEPS = ("sweep", "trim")
WARN_AGE_S = 13 * 3600


def _dir(state: str) -> str:
    return os.path.join(state, removal_log.SUBDIR)


def state_path(state: str) -> str:
    return os.path.join(_dir(state), STATE_FILE)


def _load(state: str) -> dict:
    try:
        with open(os.path.join(_dir(state), STATE_FILE), encoding="utf-8") as f:
            doc = json.load(f)
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        return {}


def _metric_lines(doc: dict) -> list[str]:
    rows = lambda key: [({"repo": r}, v) for r, v in sorted((doc.get(key) or {}).items())]  # noqa: E731
    return [*textfile.family("stile_worktree_swept_total", "counter",
                             "Worktrees (and their merged branches) removed by stile worktree sweep, by repo.", rows("swept")),
            *textfile.family("stile_worktree_trimmed_bytes_total", "counter",
                             "Bytes freed by stile worktree trim --auto, by repo.", rows("trimmed_bytes")),
            *textfile.family("stile_worktree_auto_last_success_timestamp_seconds", "gauge",
                             "Unix time of the last successful six-hourly cleanup step (sweep, trim).",
                             [({"step": s}, int(t)) for s, t in sorted((doc.get("last_success") or {}).items())])]


def log_entry(state: str, step: str, entry: dict, *, now: float | None = None) -> None:
    """Append one record to the log now and flush it to disk, so a crash later in the run cannot lose the record of a deletion."""
    now = time.time() if now is None else now
    try:
        d = _dir(state)
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, LOG_FILE)
        if jsonlog.append(path, {"time": int(now), "step": step, **entry}):
            fd = os.open(path, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    except Exception:  # noqa: BLE001
        pass


def record(state: str, step: str, entries: list[dict], *, now: float | None = None, stamp: bool = True, logged: bool = False) -> None:
    """One successful run of `step`: log each entry (kind, repo, path, branch, pr, bytes), add it to the totals, stamp the success (unless `stamp` is False: the run found a repo it could not look at)."""
    now = time.time() if now is None else now
    try:
        d = _dir(state)
        os.makedirs(d, exist_ok=True)
        for e in entries:
            if not logged:  # a sweep logged each removal as it happened (log_entry)
                jsonlog.append(os.path.join(d, LOG_FILE), {"time": int(now), "step": step, **e})
        with admit._flock(d, "auto-cleanup.lock", 10):
            doc = _load(state)
            for e in entries:
                if step == "sweep":
                    doc.setdefault("swept", {})[e["repo"]] = doc.get("swept", {}).get(e["repo"], 0) + 1
                else:
                    doc.setdefault("trimmed_bytes", {})[e["repo"]] = doc.get("trimmed_bytes", {}).get(e["repo"], 0) + int(e.get("bytes") or 0)
            if stamp:
                doc.setdefault("last_success", {})[step] = int(now)
            path = os.path.join(d, STATE_FILE)
            tmp = f"{path}.{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(doc, f)
            os.replace(tmp, path)
            textfile.write_metrics(METRICS, _metric_lines(doc), directory=textfile.dir_for(state))
    except Exception:  # noqa: BLE001
        pass


def record_trim(m: Machine, p: Placement, rows: list[dict], *, state: str, apply: bool, now: float | None = None) -> None:
    """The `trim --auto --apply` run that just finished: one entry per folder it deleted."""
    if not apply:
        return
    entries = []
    for r in rows:
        done = set(r.get("trimmed") or ())
        entries += [{"kind": "trim", "repo": r["repo"], "path": t["path"], "branch": None, "pr": None, "bytes": t["bytes"]}
                    for t in r.get("targets", ()) if t["path"] in done]
    record(state, "trim", entries, now=now)


def staleness(state_text: str | None, now: float) -> tuple[str, str]:
    """(status, summary) for doctor D-L20 from the text of the state file: ok when both steps succeeded within 13 h, warn when a
    step is older or has never succeeded."""
    try:
        last = json.loads(state_text).get("last_success", {}) if state_text else {}
    except (ValueError, AttributeError):
        last = {}
    if not isinstance(last, dict):
        last = {}
    problems = []
    for step in STEPS:
        t = last.get(step)
        if not isinstance(t, (int, float)):
            problems.append(f"{step} has never succeeded")
        elif now - t > WARN_AGE_S:
            problems.append(f"{step} last succeeded {(now - t) / 3600:.1f} h ago")
    if problems:
        return "warn", "the six-hourly worktree cleanup: " + "; ".join(problems)
    ages = ", ".join(f"{s} {(now - last[s]) / 60:.0f} min ago" for s in STEPS)
    return "ok", f"the six-hourly worktree cleanup last succeeded: {ages}"
