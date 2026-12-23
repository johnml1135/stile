"""Append-only JSON-lines logs with size-capped rotation (`x.jsonl`, `x.jsonl.1`, ...): the admit decision log and the
removal log. Writing never raises: a log that cannot be written must not stop an admit or a removal."""
from __future__ import annotations

import json
import os
from collections.abc import Iterator

from .errors import Usage

MAX_BYTES = 5 * 1024 * 1024
KEEP = 3  # files kept in all: the live one and KEEP-1 rotated


def append(path: str, entry: dict, *, max_bytes: int = MAX_BYTES, keep: int = KEEP) -> bool:
    """Append `entry` as one line; when the file is at `max_bytes`, rotate first. True when written."""
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        try:
            full = os.path.getsize(path) >= max_bytes
        except OSError:
            full = False
        if full:
            for i in range(keep - 1, 0, -1):
                src = path if i == 1 else f"{path}.{i - 1}"
                if os.path.exists(src):
                    os.replace(src, f"{path}.{i}")
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, separators=(",", ":")) + "\n")
        return True
    except (OSError, TypeError, ValueError):
        return False


def read(path: str, *, keep: int = KEEP) -> Iterator[dict]:
    """Every readable entry, oldest file first; torn or foreign lines are skipped."""
    for p in [f"{path}.{i}" for i in range(keep - 1, 0, -1)] + [path]:
        try:
            with open(p, encoding="utf-8") as f:
                lines = f.readlines()
        except OSError:
            continue
        for line in lines:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if isinstance(d, dict):
                yield d


def truncated_before(path: str, since: float, *, keep: int = KEEP) -> float | None:
    """When rotation has dropped entries older than `since`: the time of the oldest entry still held (the window the
    log really covers starts there). None when nothing was dropped or the log reaches back far enough."""
    if not os.path.exists(f"{path}.1"):
        return None  # never rotated: it holds everything ever written
    first = min((d["time"] for d in read(path, keep=keep) if isinstance(d.get("time"), (int, float))), default=None)
    return first if first is not None and first > since else None


_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_since(text: str) -> float:
    """Seconds in `24h`, `90m`, `2d` or `30s`."""
    t = text.strip().lower()
    if len(t) < 2 or t[-1] not in _UNITS or not t[:-1].isdigit() or int(t[:-1]) == 0:
        raise Usage(f"--since wants a number and a unit s, m, h or d (e.g. 24h); got {text!r}")
    return int(t[:-1]) * _UNITS[t[-1]]
