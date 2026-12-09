"""Append-only JSON-lines logs with size-capped rotation (`x.jsonl`, `x.jsonl.1`, ...): the admit decision log and the
load samples. Writing never raises: a log that cannot be written must not stop an admit or a sampler run."""
from __future__ import annotations

import json
import os
from collections.abc import Iterator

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
