"""Atomic writer for node_exporter textfile metrics (docs/metrics.md, issue 101).

`write_metrics(name, lines)` writes `<textfile dir>/<name>.prom` by writing a temp file in that folder and renaming it over
the target, so node_exporter never reads half a file. The folder is `<state>/metrics/textfile`; a producer calls
`dir_for(state)` and passes it. When the folder does not exist (the stack is not installed) nothing is written: this module
never creates it, and never raises, because a metric is never a reason to fail the caller.

Format helpers: `escape` (label values), `sample` (one line), `family` (HELP and TYPE then the samples).
"""
from __future__ import annotations

import os
import posixpath
from collections.abc import Iterable, Mapping

DIR_PARTS = ("metrics", "textfile")  # under the state folder, as stile.metrics.layout places it


def dir_for(state: str) -> str:
    return posixpath.join(state, *DIR_PARTS)


def escape(value: object) -> str:
    """A label value: backslash, double quote and newline escaped as the exposition format wants."""
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _num(v: float | int) -> str:
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, int):
        return str(v)
    if v != v:
        return "NaN"
    f = round(float(v), 6)
    return str(int(f)) if f == int(f) and abs(f) < 1e15 else repr(f)


def sample(name: str, value: float | int, labels: Mapping[str, object] | None = None) -> str:
    body = ",".join(f'{k}="{escape(v)}"' for k, v in sorted((labels or {}).items()))
    return f"{name}{{{body}}} {_num(value)}" if body else f"{name} {_num(value)}"


def family(name: str, kind: str, help_: str, rows: Iterable[tuple[Mapping[str, object] | None, float | int]]) -> list[str]:
    """HELP, TYPE and one sample per (labels, value); nothing at all when there are no rows."""
    out = [sample(name, v, lab) for lab, v in rows]
    return [f"# HELP {name} {help_}", f"# TYPE {name} {kind}", *out] if out else []


def write_metrics(name: str, lines: Iterable[str], *, directory: str) -> bool:
    """Write `<directory>/<name>.prom` atomically; True when written. False (and no file) when the folder is missing or
    the write fails."""
    if not os.path.isdir(directory):
        return False
    path = os.path.join(directory, f"{name}.prom")
    tmp = os.path.join(directory, f".{name}.{os.getpid()}.tmp")  # not *.prom, so a reader never picks it up
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write("".join(line + "\n" for line in lines))
        os.replace(tmp, path)
        return True
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False
