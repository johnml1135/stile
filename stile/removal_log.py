"""The removal audit log: `<state>/worktree/removals.jsonl`. Every deletion stile performs is appended twice, an
`intent` record before the delete starts and a `result` record after it ends, so a worktree that vanished can be traced
to the process that asked. Writing never raises and never stops a removal; an intent that cannot be written is said on
stderr. `stile worktree removals` lists it. Size-capped rotation is `jsonlog`'s."""
from __future__ import annotations

import argparse
import os
import sys
import time
from typing import Any

from . import cli, jsonlog
from .machine import Machine, Placement
from .paths import paths_for

SUBDIR = "worktree"
FILE = "removals.jsonl"
SCHEMA = 1
CHAIN_LEVELS = 4
ARGS_MAX = 200
ENV_MARKERS = ("CLAUDE_CODE_SESSION_ID", "HERDR_PANE_ID", "HERDR_LANE_NAME", "INVOCATION_ID")


def log_path(p: Placement, env=None) -> str | None:
    try:
        return os.path.join(paths_for(p, os.environ if env is None else env).state, SUBDIR, FILE)
    except Exception:  # a machine without HOME or LOCALAPPDATA: no log, never a failed removal
        return None


def _proc(pid: int, root: str = "/proc") -> tuple[int, str, str] | None:
    """(ppid, comm, args) of one process, or None where /proc does not exist or the process is gone."""
    try:
        with open(os.path.join(root, str(pid), "stat"), encoding="utf-8", errors="replace") as f:
            stat = f.read()
        ppid = int(stat[stat.rindex(")") + 2:].split()[1])
        with open(os.path.join(root, str(pid), "cmdline"), "rb") as f:
            args = b" ".join(f.read().split(b"\0")).decode("utf-8", "replace").strip()
        comm = stat[stat.index("(") + 1:stat.rindex(")")]
    except (OSError, ValueError, IndexError):
        return None
    return ppid, comm, args[:ARGS_MAX]


def caller(env=None, root: str = "/proc") -> dict:
    """Who is asking: this process, its parent chain (comm and args, four levels), the cwd and the env markers."""
    env = os.environ if env is None else env
    chain: list[dict] = []
    pid = os.getppid()
    while pid > 1 and len(chain) < CHAIN_LEVELS:
        got = _proc(pid, root)
        if got is None:
            break
        ppid, comm, args = got
        chain.append({"pid": pid, "comm": comm, "args": args})
        pid = ppid
    try:
        cwd = os.getcwd()
    except OSError:
        cwd = "?"
    out: dict[str, Any] = {"pid": os.getpid(), "ppid": os.getppid(), "chain": chain, "cwd": cwd}
    out["env"] = {k: env[k] for k in ENV_MARKERS if env.get(k)}
    return out


def tree_bytes(path: str) -> int:
    """Bytes held under `path` (links not followed); what a failed stat hides is not counted."""
    total = 0
    stack = [path]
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


class Record:
    """One deletion's two lines. `begin` writes the intent, `finish` the result; neither raises."""

    def __init__(self, p: Placement, kind: str, fields: dict, env=None):
        self.p, self.kind, self.fields, self.done = p, kind, dict(fields), False
        self.path = log_path(p, env)
        self.id = f"{os.getpid()}-{time.time_ns()}"
        self.caller = caller(env)

    def _write(self, phase: str, extra: dict) -> bool:
        if self.path is None:
            return False
        entry = {"schema": SCHEMA, "phase": phase, "id": self.id, "time": time.time(), "placement": self.p,
                 "kind": self.kind, **self.fields, **extra, "caller": self.caller}
        return jsonlog.append(self.path, entry)

    def begin(self) -> "Record":
        if not self._write("intent", {}):
            print(f"stile: warning: could not write the removal log intent for {self.fields.get('path')}; "
                  "removing anyway", file=sys.stderr)
        return self

    def update(self, **fields) -> None:
        self.fields.update(fields)

    def finish(self, outcome: str, **extra) -> None:
        if self.done:
            return
        self.done = True
        self._write("result", {"outcome": outcome, **extra})


# ---- stile worktree removals ----

def _since_args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("--since", default="24h", help="the window, a number and s, m, h or d (default 24h)")
    sub.add_argument("--path", metavar="SUBSTR", help="only records whose path contains this text")


def _line(r: dict) -> str:
    c = r.get("caller") or {}
    who = " < ".join(x.get("comm", "?") for x in c.get("chain", [])[:3]) or f"pid {c.get('pid', '?')}"
    marks = ",".join(f"{k}={v}" for k, v in (c.get("env") or {}).items())
    extra = r.get("outcome", "")
    if r.get("bytes_freed") is not None:
        extra += f" {r['bytes_freed']}B"
    when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r.get("time", 0)))
    return f"{when}\t{r.get('phase')}\t{r.get('kind')}\t{r.get('path')}\t{extra.strip()}\t{who}\t{marks}\n"


def cmd_removals(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    from .load import parse_since
    t0 = time.time() - parse_since(args.since)
    path = log_path(p)
    rows = [r for r in (jsonlog.read(path) if path else ())
            if r.get("time", 0) >= t0 and (not args.path or args.path in str(r.get("path", "")))]
    payload: dict = {"schema": SCHEMA, "removals": rows}
    if path and (cut := jsonlog.truncated_before(path, t0)) is not None:
        payload["truncated"] = cut
    if not args.json:
        payload["text"] = "".join(_line(r) for r in rows)
    return payload


cli.register("worktree removals", _since_args, cmd_removals, read_only=True)
