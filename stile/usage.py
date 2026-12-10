"""`stile usage`: the latest known Claude rate-limit state per account, read from transcripts (read-only, no API call).

Each account is one config root from the machine file's `[agents] config_dirs`. The tails of its few newest
transcripts (`<root>/projects/*/<sessionId>.jsonl`) are scanned for two shapes, the newest entry timestamp winning:

* `rate_limits.limits[]` (at an entry's top level or inside one nested object such as `usageReport`):
  `{kind, percent, severity, resets_at}`, one row per limit kind (`session`, `weekly_all`, `weekly_scoped`, ...);
* `apiError: "usage_limit_reached"` with `apiErrorParams.rate_limit_info` (or `quotaLimits`):
  `{rateLimitType, resetsAt (epoch)}`, a limit hit.

A reading older than one hour is marked stale; a reading whose reset time has passed is marked reset_passed (its
percent describes the window before the reset). `hit` is set only while the newest hit's reset time is still ahead; `last_hit` is always the newest. Anything the
files lack is left null, never guessed. Claude's files are only read, and the work is bounded by a file count, a tail
size and a deadline.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import time
from datetime import datetime

from . import cli
from .machine import Machine, Placement

TAIL_BYTES = 1 << 20
NEWEST_FILES = 4
STALE_S = 3600.0
DEADLINE_S = 5.0


def expand(path: str, home: str) -> str:
    return home + path[1:] if path == "~" or path.startswith("~/") else path


def _epoch(v) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v) / 1000 if v > 1e11 else float(v)
    if isinstance(v, str):
        try:
            return datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def _tail_lines(path: str) -> list[str]:
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - TAIL_BYTES))
            data = f.read()
    except OSError:
        return []
    lines = data.split(b"\n")
    if size > TAIL_BYTES:
        lines = lines[1:]  # the first line of a mid-file read is cut
    return [x.decode("utf-8", "replace") for x in lines if b"rate_limit" in x or b"quotaLimits" in x]


def _rate_limits(e: dict) -> list:
    rl = e.get("rate_limits")
    if not isinstance(rl, dict):
        for v in e.values():
            if isinstance(v, dict) and isinstance(v.get("rate_limits"), dict):
                rl = v["rate_limits"]
                break
    lim = rl.get("limits") if isinstance(rl, dict) else None
    return [x for x in lim if isinstance(x, dict)] if isinstance(lim, list) else []


def scan_file(path: str, limits: dict, hits: list) -> None:
    """Fold one transcript tail into `limits` (kind -> newest reading) and `hits` (usage_limit_reached records)."""
    for line in _tail_lines(path):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if not isinstance(e, dict):
            continue
        at = _epoch(e.get("timestamp"))
        for x in _rate_limits(e):
            kind = x.get("kind")
            if not isinstance(kind, str):
                continue
            pct = x.get("percent")
            row = {"kind": kind, "percent": pct if isinstance(pct, (int, float)) and not isinstance(pct, bool) else None,
                   "severity": x.get("severity") if isinstance(x.get("severity"), str) else None,
                   "resets_at": _epoch(x.get("resets_at")), "observed_at": at}
            old = limits.get(kind)
            if old is None or (at or 0) >= (old["observed_at"] or 0):
                limits[kind] = row
        if e.get("apiError") == "usage_limit_reached":
            params = e.get("apiErrorParams")
            info = params.get("rate_limit_info") if isinstance(params, dict) else None
            if not isinstance(info, dict):
                info = e.get("quotaLimits") if isinstance(e.get("quotaLimits"), dict) else {}
            t = info.get("rateLimitType")
            hits.append({"type": t if isinstance(t, str) else None, "resets_at": _epoch(info.get("resetsAt")), "observed_at": at})


def newest_transcripts(root: str, n: int = NEWEST_FILES) -> list[str]:
    found = []
    for p in glob.glob(os.path.join(root, "projects", "*", "*.jsonl")):
        try:
            found.append((os.stat(p).st_mtime, p))
        except OSError:
            continue
    return [p for _, p in sorted(found, reverse=True)[:n]]


def read_account(root: str, now: float, *, stale_s: float = STALE_S, deadline: float | None = None) -> dict:
    out: dict = {"config_dir": root, "found": os.path.isdir(root), "limits": [], "hit": None, "last_hit": None, "newest_observed_at": None,
                 "stale": None, "files_read": 0, "truncated": False}
    if not out["found"]:
        return out
    limits: dict = {}
    hits: list = []
    for path in newest_transcripts(root):
        if deadline is not None and time.monotonic() > deadline:
            out["truncated"] = True
            break
        scan_file(path, limits, hits)
        out["files_read"] += 1
    rows = []
    for row in sorted(limits.values(), key=lambda r: r["kind"]):
        row["stale"] = row["observed_at"] is None or now - row["observed_at"] > stale_s
        row["reset_passed"] = row["resets_at"] is not None and row["resets_at"] <= now
        rows.append(row)
    out["limits"] = rows
    if hits:
        h = max(hits, key=lambda h: h["observed_at"] or 0)
        h = {**h, "stale": h["observed_at"] is None or now - h["observed_at"] > stale_s,
             "reset_passed": h["resets_at"] is None or h["resets_at"] <= now}
        out["last_hit"] = h
        out["hit"] = None if h["reset_passed"] else h  # a hit counts only while its reset is still ahead
    seen = [x for x in [*(r["observed_at"] for r in rows), *(h["observed_at"] for h in hits)] if x is not None]
    if seen:
        out["newest_observed_at"] = max(seen)
        out["stale"] = now - max(seen) > stale_s
    return out


def survey(m: Machine, *, config_dirs: list[str] | None = None, now: float | None = None, home: str | None = None,
           stale_s: float = STALE_S, budget_s: float = DEADLINE_S) -> dict:
    now = time.time() if now is None else now
    home = home or os.environ.get("HOME", "")
    deadline = time.monotonic() + budget_s
    accounts = []
    for d in (config_dirs if config_dirs else m.agents.config_dirs):
        root = expand(d, home)
        a = read_account(root, now, stale_s=stale_s, deadline=deadline)
        accounts.append({"account": os.path.basename(root.rstrip("/\\")).lstrip(".") or root, **a})
    return {"now": now, "stale_after_s": stale_s, "accounts": accounts}


def _ago(now: float, t: float | None) -> str:
    if t is None:
        return "unknown time"
    s = max(0, int(now - t))
    return f"{s // 86400}d ago" if s >= 86400 else f"{s // 3600}h ago" if s >= 3600 else f"{s // 60}m ago"


def _when(t: float | None) -> str:
    return "?" if t is None else datetime.fromtimestamp(t).astimezone().strftime("%b %d %H:%M")


def one_line(a: dict, now: float) -> str:
    if not a["found"]:
        return f"{a['account']}: no config dir {a['config_dir']}"
    if not a["limits"] and not a["last_hit"]:
        return f"{a['account']}: no rate-limit data in the newest {a['files_read']} transcript(s)"
    parts = []
    for r in a["limits"]:
        pct = "?" if r["percent"] is None else f"{r['percent']:g}%"
        note = " reset passed" if r["reset_passed"] else f" resets {_when(r['resets_at'])}"
        parts.append(f"{r['kind']} {pct} {r['severity'] or '?'}{note}")
    if a["hit"]:
        h = a["hit"]
        parts.append(f"LIMIT HIT {h['type'] or '?'} resets {_when(h['resets_at'])}")
    elif a["last_hit"]:
        h = a["last_hit"]
        parts.append(f"last hit {h['type'] or '?'} {_ago(now, h['observed_at'])}, reset passed")
    tail = f"seen {_ago(now, a['newest_observed_at'])}" + (" STALE" if a["stale"] else "")
    return f"{a['account']}: " + "; ".join(parts) + f" ({tail})"


def render(result: dict) -> str:
    return "".join(one_line(a, result["now"]) + "\n" for a in result["accounts"])


def cmd_usage(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    result = survey(m, config_dirs=list(args.config_dir) if args.config_dir else None)
    return {"usage": result, "text": render(result)}


def _configure(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("--config-dir", action="append", metavar="DIR",
                     help="read this Claude config root instead of the machine file's [agents] config_dirs (repeat for more)")


cli.register("usage", _configure, cmd_usage, read_only=True)
