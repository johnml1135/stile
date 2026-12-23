"""The removal audit log: `<state>/worktree/removals.jsonl`. Every deletion stile performs is appended twice, an
`intent` record before the delete starts and a `result` record after it ends, so a worktree that vanished can be traced
to the process that asked. Writing never raises and never stops a removal; an intent that cannot be written is said on
stderr. `stile worktree removals` lists it. Size-capped rotation is `jsonlog`'s."""
from __future__ import annotations

import argparse
import os
import re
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
ENV_MARKERS = ("CLAUDE_CODE_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID", "HERDR_PANE_ID", "HERDR_LANE_NAME", "INVOCATION_ID")


_SECRET_KEY = r"[\w.-]*(?:token|secret|pass(?:w(?:or)?d)?|pwd|key|auth|bearer|credential)[\w.-]*"
_VAL = r"(?:'[^']*'|\"[^\"]*\"|[^\s\"']+)"  # a quoted value (spaces kept) or a bare word
_REDACTIONS = (
    (re.compile(r"([a-z][a-z0-9+.-]*://)[^/\s@]*@", re.I), r"\1***@"),  # scheme://user:pass@host
    (re.compile(r"(\bBearer\s+)" + _VAL, re.I), r"\1***"),
    (re.compile(r"(\b" + _SECRET_KEY + r"\s*:\s*)(?!//)[^\"'\r\n]+", re.I), r"\1***"),  # Authorization: Basic x, token: x
    (re.compile(r"(--?" + _SECRET_KEY + r")(?:=|\s+)(?!-)" + _VAL, re.I), r"\1=***"),  # --password x, --token=x
    (re.compile(r"(?<![\w-])(-p)(?:\s+(?!-)|(?=[^\s=-]))" + _VAL), r"\1 ***"),  # -p x, -px
    (re.compile(r"(\b" + _SECRET_KEY + r")=" + _VAL, re.I), r"\1=***"),  # TOKEN=abc
)


def _redact(text: str) -> str:
    """`text` with secret-looking values masked: secret flags, secret-named key=value, Bearer tokens, URL credentials."""
    for rx, repl in _REDACTIONS:
        text = rx.sub(repl, text)
    return text


def _redacted(v):
    if isinstance(v, str):
        return _redact(v)
    if isinstance(v, dict):
        return {k: _redacted(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_redacted(x) for x in v]
    return v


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


def _windows_procs() -> dict[int, tuple[int, str]] | None:
    """{pid: (ppid, exe name)} from a Toolhelp32 snapshot; None off Windows or when the snapshot fails. No arguments are
    available this way, so Windows chain entries have an empty `args`."""
    try:
        import ctypes
        from ctypes import wintypes

        class ENTRY(ctypes.Structure):
            _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                        ("th32DefaultHeapID", ctypes.c_void_p), ("th32ModuleID", wintypes.DWORD),
                        ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                        ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
                        ("szExeFile", ctypes.c_wchar * 260)]
        k32 = ctypes.windll.kernel32
        k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        snap = k32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
        if snap in (None, -1, ctypes.c_void_p(-1).value):
            return None
        try:
            e = ENTRY()
            e.dwSize = ctypes.sizeof(ENTRY)
            out: dict[int, tuple[int, str]] = {}
            ok = k32.Process32FirstW(snap, ctypes.byref(e))
            while ok:
                out[e.th32ProcessID] = (e.th32ParentProcessID, e.szExeFile)
                ok = k32.Process32NextW(snap, ctypes.byref(e))
            return out
        finally:
            k32.CloseHandle(snap)
    except Exception:
        return None


def _chain_windows(procs: dict[int, tuple[int, str]], start: int) -> list[dict]:
    chain: list[dict] = []
    pid, seen = start, set()
    while pid in procs and pid not in seen and len(chain) < CHAIN_LEVELS:
        seen.add(pid)
        ppid, exe = procs[pid]
        chain.append({"pid": pid, "comm": exe, "args": ""})
        pid = ppid
    return chain


def caller(env=None, root: str = "/proc", windows_procs=None) -> dict:
    """Who is asking: this process, its parent chain (comm and args, four levels), the cwd and the env markers."""
    env = os.environ if env is None else env
    chain: list[dict] = []
    pid = os.getppid()
    if windows_procs is None and os.name == "nt":
        windows_procs = _windows_procs()
    if windows_procs is not None:
        chain = _chain_windows(windows_procs, pid)
        pid = 0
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


def _append_private(path: str, entry: dict) -> bool:
    """jsonlog.append, then the live file is set to mode 0600 on POSIX (a fresh file after rotation included)."""
    ok = jsonlog.append(path, entry)
    if ok and os.name == "posix":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    return ok


class Record:
    """One deletion's two lines. `begin` writes the intent, `finish` the result; neither raises."""

    def __init__(self, p: Placement, kind: str, fields: dict, env=None, state: str | None = None):
        self.p, self.kind, self.fields, self.done = p, kind, dict(fields), False
        self.path = os.path.join(state, SUBDIR, FILE) if state else log_path(p, env)  # `state`: a caller that already knows the state folder
        self.id = f"{os.getpid()}-{time.time_ns()}"
        self.caller = caller(env)

    def _write(self, phase: str, extra: dict) -> bool:
        if self.path is None:
            return False
        entry = {"schema": SCHEMA, "phase": phase, "id": self.id, "time": time.time(), "placement": self.p,
                 "kind": self.kind, **self.fields, **extra, "caller": self.caller}
        return _append_private(self.path, _redacted(entry))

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
    from .jsonlog import parse_since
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
