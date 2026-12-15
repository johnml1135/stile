"""The metrics stile publishes through node_exporter's textfile collector (issue 101, ADR 0012, docs/metrics.md).

Two files in `<state>/metrics/textfile/`, each written by the code that produces the data and replaced atomically
(`stile/textfile.py`):

- `stile_admit.prom`: written by every admit answer. Counters live in `<state>/admit/metrics-counters.json` (updated under
  its own lock), so a counter survives between runs.
- `stile_builds.prom`: written when a no-op/incrementality check result is recorded (`stile/builds.py`).

When the textfile folder does not exist (the stack is not installed) every function here does nothing. None raises.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from collections.abc import Callable, Mapping, Sequence

from . import textfile

COUNTERS_FILE = "metrics-counters.json"
COUNTERS_LOCK = "metrics.lock"
WAIT_BUCKETS = (1.0, 5.0, 15.0, 60.0, 300.0, 900.0, 3600.0)

# refusal text prefix -> bounded label value; anything else is "other"
_REASONS = (("the working directory is read-only", "readonly"), ("disk ", "disk"), ("memory ", "memory"),
            ("cpu pressure", "cpu_pressure"), ("a run was admitted", "grant_interval"),
            ("another admission holds", "lock_busy"))


def reason_class(reason: str, start: bool) -> str:
    if start:
        return "none"
    r = reason.strip()
    return next((v for k, v in _REASONS if r.startswith(k)), "other")


WAIT_IDLE_S = 600.0  # a waiting ask not seen for this long gave up (the queue's ticket TTL)


def _empty_hist() -> dict:
    return {"buckets": [0] * len(WAIT_BUCKETS), "sum": 0.0, "count": 0}


def _read_counters(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and isinstance(d.get("counts"), dict):
            d.setdefault("waiting", {})
            d.setdefault("waits", {})
            d.setdefault("wait_max", 0.0)
            return d
    except (OSError, ValueError):
        pass
    return {"counts": {}, "wait": _empty_hist(), "waiting": {}, "waits": {}, "wait_max": 0.0}


def _observe(h: dict, seconds: float) -> None:
    h["sum"] = round(h["sum"] + seconds, 3)
    h["count"] += 1
    for i, le in enumerate(WAIT_BUCKETS):
        if seconds <= le:
            h["buckets"][i] += 1
            break


def _hist_lines(name: str, h: Mapping, labels: Mapping[str, object]) -> list[str]:
    out = []
    cum = 0
    for le, n in zip(WAIT_BUCKETS, h["buckets"]):
        cum += n
        out.append(textfile.sample(f"{name}_bucket", cum, {**labels, "le": f"{le:g}"}))
    out.append(textfile.sample(f"{name}_bucket", h["count"], {**labels, "le": "+Inf"}))
    out.append(textfile.sample(f"{name}_sum", h["sum"], labels))
    out.append(textfile.sample(f"{name}_count", h["count"], labels))
    return out


def render_admit(data: Mapping) -> list[str]:
    rows = []
    for key, n in sorted(data["counts"].items()):
        kind, result, reason = key.split("|")
        rows.append(({"kind": kind, "result": result, "reason": reason}, n))
    by_reason: dict[str, int] = {}
    for w in data.get("waiting", {}).values():
        by_reason[w["reason"]] = by_reason.get(w["reason"], 0) + 1
    hist = _hist_lines("stile_admit_queue_wait_seconds", data["wait"], {})
    per_ticket: list[str] = []
    for outcome, h in sorted(data.get("waits", {}).items()):
        per_ticket += _hist_lines("stile_admit_wait_seconds", h, {"outcome": outcome})
    out = [*textfile.family("stile_admit_decisions_total", "counter",
                            "Admit asks by kind, result (granted, refused or gave_up) and reason: a waiting ask counts once at its first "
                            "refusal and once at its outcome, not once per poll.", rows),
           "# HELP stile_admit_queue_wait_seconds Seconds a granted admit waited in the queue.",
           "# TYPE stile_admit_queue_wait_seconds histogram", *hist,
           *textfile.family("stile_admit_waiting", "gauge", "Asks waiting now, by their current refusal reason.",
                            [({"reason": r}, n) for r, n in sorted(by_reason.items())])]
    if per_ticket:
        out += ["# HELP stile_admit_wait_seconds Seconds an ask waited from its first refusal to its outcome (start or gave_up).",
                "# TYPE stile_admit_wait_seconds histogram", *per_ticket,
                "# HELP stile_admit_wait_max_seconds The longest wait of any finished ask.",
                "# TYPE stile_admit_wait_max_seconds gauge", textfile.sample("stile_admit_wait_max_seconds", data["wait_max"])]
    return out


def _finish_wait(data: dict, asker: str, outcome: str, end: float) -> None:
    w = data["waiting"].pop(asker, None)
    if w is None:
        return
    seconds = max(0.0, end - w["first"])
    _observe(data["waits"].setdefault(outcome, _empty_hist()), seconds)
    data["wait_max"] = max(data["wait_max"], round(seconds, 3))
    if outcome == "gave_up":
        key = "|".join((w["kind"], "gave_up", w["reason"]))
        data["counts"][key] = data["counts"].get(key, 0) + 1


def _sweep(data: dict, now: float) -> None:
    for k, w in list(data["waiting"].items()):  # asks that stopped polling gave up
        if now - w["seen"] > WAIT_IDLE_S:
            _finish_wait(data, k, "gave_up", w["seen"])


def _count_ask(data: dict, entry: Mapping, asker: str, base: str | None, start: bool, reason: str) -> None:
    """Count by ask, not by poll: a refusal counts at the ask's first refusal only; the outcome (start) counts once."""
    now = float(entry.get("time") or time.time())
    _sweep(data, now)
    kind = str(entry.get("kind", "plain"))
    cur = data["waiting"].get(asker)
    if start:
        key = "|".join((kind, "granted", "none"))
        data["counts"][key] = data["counts"].get(key, 0) + 1
        _finish_wait(data, asker, "start", now)
        for k, w in list(data["waiting"].items()):  # refused as another kind, granted as this one: same ask
            if base is not None and w.get("base") == base:
                _finish_wait(data, k, "start", now)
        return
    if cur is None:
        key = "|".join((kind, "refused", reason))
        data["counts"][key] = data["counts"].get(key, 0) + 1
        data["waiting"][asker] = {"first": now, "seen": now, "reason": reason, "kind": kind, "base": base}
    else:
        cur["seen"] = now
        cur["reason"] = reason


def record_admit(admit_dir: str, entry: Mapping, *, lock: Callable | None = None) -> None:
    """Count one admit answer (a decision-log entry) per ask and rewrite stile_admit.prom. Never raises."""
    try:
        state = os.path.dirname(admit_dir)
        tdir = textfile.dir_for(state)
        if not os.path.isdir(tdir):
            return
        if lock is None:
            from . import admit
            lock = admit._flock
        path = os.path.join(admit_dir, COUNTERS_FILE)
        def digest(keys):
            return hashlib.sha1("\0".join(str(entry.get(k, "")) for k in keys).encode("utf-8", "replace")).hexdigest()[:16]
        asker = digest(("kind", "cwd", "caller_cmd"))
        base = digest(("cwd", "caller_cmd")) if entry.get("cwd") and entry.get("caller_cmd") else None
        with lock(admit_dir, COUNTERS_LOCK):
            data = _read_counters(path)
            start = bool(entry.get("start"))
            _count_ask(data, entry, asker, base, start, reason_class(str(entry.get("reason", "")), start))
            waited = entry.get("waited_s")
            if start and isinstance(waited, (int, float)) and not isinstance(waited, bool):
                _observe(data["wait"], float(waited))
            tmp = f"{path}.{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f)
            os.replace(tmp, path)
            textfile.write_metrics("stile_admit", stamped("stile_admit", render_admit(data)), directory=tdir)
    except Exception:  # noqa: BLE001 - a metric is never a reason to fail an admit
        pass


def sweep_admit(state: str, now: float | None = None, *, lock: Callable | None = None) -> None:
    """Drop waiting asks idle past WAIT_IDLE_S and rewrite stile_admit.prom, so the waiting gauge never outlives its waiters
    when nobody asks again (called by the 60 s sampler). Does nothing when nothing is waiting. Never raises."""
    try:
        tdir = textfile.dir_for(state)
        admit_dir = os.path.join(state, "admit")
        path = os.path.join(admit_dir, COUNTERS_FILE)
        if not os.path.isdir(tdir) or not os.path.exists(path):
            return
        if lock is None:
            from . import admit
            lock = admit._flock
        with lock(admit_dir, COUNTERS_LOCK):
            data = _read_counters(path)
            if not data["waiting"]:
                return
            before = len(data["waiting"])
            _sweep(data, time.time() if now is None else now)
            if len(data["waiting"]) == before:
                return
            tmp = f"{path}.{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f)
            os.replace(tmp, path)
            textfile.write_metrics("stile_admit", stamped("stile_admit", render_admit(data)), directory=tdir)
    except Exception:  # noqa: BLE001
        pass


def stamped(file: str, lines: Sequence[str], now: float | None = None) -> list[str]:
    """`lines` plus the time this file was written, so a dead writer shows as a stale timestamp."""
    return [*lines, *textfile.family("stile_textfile_last_write_timestamp_seconds", "gauge",
                                     "Unix time stile last wrote this textfile.",
                                     [({"file": file}, time.time() if now is None else now)])]


# ---- build checks ----

def render_builds(rows: Sequence[Mapping]) -> list[str]:
    """Last check result per repo from the check log entries (oldest first)."""
    last: dict[str, Mapping] = {}
    for e in rows:
        last[e["repo"]] = e
    items = [(r, last[r]) for r in sorted(last)]

    def lab(r, e):
        return {"repo": r, "check": e.get("check", "")}
    return [*textfile.family("stile_build_check_result", "gauge",
                             "Last no-op check result per repo (the series carries result=pass, fail, error or not_run).",
                             [({**lab(r, e), "result": e.get("result", "")}, 1) for r, e in items]),
            *textfile.family("stile_build_check_last_duration_seconds", "gauge", "Duration of the last no-op check.",
                             [(lab(r, e), e["duration"]) for r, e in items if isinstance(e.get("duration"), (int, float))]),
            *textfile.family("stile_build_check_last_work", "gauge",
                             "Work count the last no-op check saw (0 means nothing was rebuilt).",
                             [(lab(r, e), e["work"]) for r, e in items if isinstance(e.get("work"), (int, float))]),
            *textfile.family("stile_build_check_last_timestamp_seconds", "gauge", "Unix time of the last no-op check.",
                             [(lab(r, e), e["time"]) for r, e in items if isinstance(e.get("time"), (int, float))])]


def write_builds(state: str, rows: Sequence[Mapping]) -> bool:
    try:
        return textfile.write_metrics("stile_builds", stamped("stile_builds", render_builds(rows)),
                                      directory=textfile.dir_for(state))
    except Exception:  # noqa: BLE001
        return False
