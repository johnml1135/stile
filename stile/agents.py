"""`stile agents`: survey the Claude Code sessions, subagents and leftover processes on this placement (WSL, /proc).

Read-only by default. It joins three sources, each read as plain files:

* session records `<root>/sessions/<pid>.json` (pid, sessionId, procStart): a record is live when /proc/<pid> exists and
  its start time (ticks) equals procStart;
* transcripts `<root>/projects/*/<sessionId>.jsonl` and `<sessionId>/subagents/agent-*.jsonl` with `agent-*.meta.json`
  (`finished`, written at the end of each turn): a subagent that neither handed back (and was not resumed since) nor
  ended its work is lost once its parent is dead and it has been quiet too long; one whose turn ended while it waits for
  a background command is `waiting`, and dropped after `idle_subagent_hours` when its parent lives;
* /proc: CLAUDE_PID in a process's environment names the session that owns it. The owner is dead when that pid is gone or
  now started after the process (pid reuse) or its record's procStart differs. The parent pid is never used: the
  harness re-parents live work to a reaper.

Every field the files may lack is treated as unknown, never as a verdict. Classes: working, quiet, idle-session, idle-subagent (live parent, information only),
lost-subagent, orphan-process, stale-record, pinned-worktree, waiting. The only action is `--reap-orphans`, which signals a pure
wait loop (sleep, until/while with sleep, tail --pid, timeout around those) whose owner is dead and that is older than
`reap_after_minutes`, through reap's protected-process rules. No claude process is ever signalled. Claude's own files are
read only, with one exception: `stile heal` deletes the stale-record files (`<root>/sessions/<pid>.json`, nothing else)
that `stale_record_deletable` passes, and each row says whether heal would.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from . import cli, leads, reap, spawn, worktree_state
from .errors import Refused, StileError, Usage
from .machine import AgentsFacts, Machine, Placement
from .paths import paths_for

CLASSES = ("lost-subagent", "orphan-process", "idle-session", "pinned-worktree", "stale-record", "idle-subagent", "quiet",
           "waiting", "working")
BURN_CPU_PCT = 25.0  # an orphan tree whose lifetime average CPU is at least this is "burning" (doctor D-A1)
UNLED_NAMED, UNLED_CHARS = 3, 400  # how much of the items without a lead a doctor line names
NOTIFY_KEEP_S = 30 * 24 * 3600  # how long a sent item id is remembered (a lost subagent leaves the survey window long before)
TAIL_BYTES = 1 << 20
DEAD_TAIL_BYTES = 64 << 10
HEAD_BYTES = 256 << 10
LAST_CHARS = 200
PROMPT_CHARS = 120
LIVE_STATUS_SHELL = "shell"
# the strict allowlist of command words a pure wait may use (tail, timeout and kill have their own rules below)
WAIT_WORDS = frozenset({"sleep", "true", "false", "test", "[", "pgrep", "pidof", "wait"})
KEYWORDS = frozenset({"until", "while", "do", "done", "then", "else", "fi", "if", "!", "elif"})
_HARNESS = re.compile(r"&& eval '(.*)' < /dev/null && pwd -P", re.S)
_REDIRECTS = re.compile(r"\d*>&\d+|&?\d*>+\s*/dev/null(?![\w./-])|<\s*/dev/null(?![\w./-])")
_SEPARATORS = re.compile(r"&&|\|\||[;|&\n(){}]")
_SUBST = re.compile(r"\$\(([^()]*)\)")
# the only substitutions a pure wait may hold: a pid looked up for `tail --pid=` or `kill -0`
_SUBST_BODY = re.compile(r"^\s*(pgrep\s+-\w+\s+(\"[^\"]*\"|'[^']*'|[\w./-]+)(\s*\|\s*head\s+-n?\s*1)?|cat\s+[\w./-]+)\s*$")
_SUBST_USE = re.compile(r"(--pid[= ]|kill -0 )[\"']?$")
_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=\S*$")


# ---------------------------------------------------------------- /proc

@dataclass(frozen=True, slots=True)
class Proc:
    pid: int
    ppid: int
    start_ticks: int
    start: float  # epoch seconds
    comm: str
    argv: tuple[str, ...]
    cwd: str
    state: str
    cpu_s: float
    rss_kb: int
    env: dict = field(default_factory=dict, compare=False, hash=False)


def scan_procs(env_keys: Iterable[str], root: str = "/proc", uid: int | None = None,
               seen: dict | None = None) -> dict[int, Proc]:
    """Every readable process of one user (default: this one) from a /proc-shaped directory, with only `env_keys` read from
    its environment. `seen` is kept between calls: a process with the same pid, start and command name is not read again."""
    uid = os.getuid() if uid is None and hasattr(os, "getuid") else uid
    wanted = set(env_keys)
    out: dict[int, Proc] = {}
    try:
        with open(os.path.join(root, "stat"), encoding="utf-8") as f:
            btime = next(int(line.split()[1]) for line in f if line.startswith("btime"))
        hz = os.sysconf("SC_CLK_TCK")
        page_kb = os.sysconf("SC_PAGE_SIZE") // 1024
        names = os.listdir(root)
    except (OSError, ValueError, StopIteration, AttributeError):
        return out
    for name in names:
        if not name.isdigit():
            continue
        base = os.path.join(root, name)
        try:
            if uid is not None and os.stat(base).st_uid != uid:
                continue
            with open(os.path.join(base, "stat"), encoding="utf-8", errors="replace") as f:
                stat = f.read()
            rest = stat[stat.rindex(")") + 2:].split()
            state, ppid = rest[0], int(rest[1])
            ticks = int(rest[19])
            cpu = (int(rest[11]) + int(rest[12])) / hz
            rss = int(rest[21]) * page_kb
        except (OSError, ValueError, IndexError):
            continue
        key = (name, ticks, stat[stat.find("(") + 1:stat.rindex(")")])
        if seen is not None and key in seen:
            comm, argv, cwd, env = seen[key]
            out[int(name)] = Proc(int(name), ppid, ticks, btime + ticks / hz, comm, argv, cwd, state, cpu, rss, env)
            continue
        if (basics := worktree_state.proc_basics(root, name)) is None:
            continue
        comm, argv, cwd = basics
        env = {}
        try:
            with open(os.path.join(base, "environ"), "rb") as f:
                for entry in f.read().split(b"\0"):
                    k, _, v = entry.partition(b"=")
                    if v and k.decode("utf-8", "replace") in wanted:
                        env[k.decode("utf-8", "replace")] = v.decode("utf-8", "replace")
        except OSError:
            pass
        out[int(name)] = Proc(int(name), ppid, ticks, btime + ticks / hz, comm, tuple(argv), cwd, state, cpu, rss, env)
        if seen is not None:
            seen[key] = (comm, tuple(argv), cwd, env)
    if seen is not None:
        live = {(str(p.pid), p.start_ticks) for p in out.values()}
        for key in [k for k in seen if k[:2] not in live]:
            del seen[key]
    return out


def children_of(procs: dict[int, Proc]) -> dict[int, list[int]]:
    kids: dict[int, list[int]] = {}
    for pr in procs.values():
        kids.setdefault(pr.ppid, []).append(pr.pid)
    return kids


def tree_pids(root: int, kids: dict[int, list[int]]) -> list[int]:
    """root first, then its descendants breadth first"""
    seen, order = {root}, [root]
    for pid in order:
        for k in kids.get(pid, ()):
            if k not in seen:
                seen.add(k)
                order.append(k)
    return order


# ---------------------------------------------------------------- wait loops

def user_script(argv: Iterable[str]) -> str | None:
    """The command a `bash -c` runs. The agent harness wraps the user's command in a long preamble and puts it in
    `eval '...'`; that inner command is returned. None when there is no -c script or the wrapper is not recognised."""
    words = list(argv)
    for i, w in enumerate(words[:-1]):
        if w.startswith("-") and not w.startswith("--") and "c" in w[1:]:
            script = words[i + 1]
            if "shell-snapshots" in script or "eval '" in script and "pwd -P" in script:
                found = _HARNESS.search(script)
                return found.group(1) if found else None
            return script
    return None


def _words_ok(words: list[str], seen: dict) -> bool:
    while words:
        w = words[0]
        if w in KEYWORDS:
            words.pop(0)
        elif w == "timeout":
            words.pop(0)
            while words and words[0].startswith("-"):
                words.pop(0)
            if words and re.fullmatch(r"\d+[smhd]?", words[0]):
                words.pop(0)
        elif _ASSIGN.match(w):
            words.pop(0)
        else:
            break
    if not words:
        return True
    w, rest = words[0], words[1:]
    if w == "sleep":
        seen["wait"] = True
        return True
    if w == "tail":
        if any(a.startswith("--pid") for a in rest) or rest[-1:] == ["/dev/null"]:
            seen["wait"] = True
            return True
        return False
    if w == "kill":
        return "-0" in rest
    return w in WAIT_WORDS


def pure_wait_script(script: str | None) -> bool:
    """True when the script does nothing but wait: sleep, until/while loops around sleep, tail --pid, timeout around
    those, with only quiet tests as conditions. Anything that writes, substitutes a command or runs another program is
    not pure."""
    if not script or "`" in script:
        return False
    while "$(" in script:  # only `$(pgrep -o ...)` or `$(cat pidfile)`, and only as the pid of tail --pid or kill -0
        inner = _SUBST.search(script)
        if inner is None or not _SUBST_BODY.match(inner.group(1)) or re.search(r"[;&<>$`\n]", inner.group(1)) \
                or not _SUBST_USE.search(script[:inner.start()]):
            return False
        script = script[:inner.start()] + "0" + script[inner.end():]
    s = _REDIRECTS.sub(" ", script).replace("'\"'\"'", "'")
    if ">" in s or "<" in s.replace("-lt", ""):
        return False
    s = s.replace("'", " ").replace('"', " ")
    seen: dict = {}
    for seg in _SEPARATORS.split(s):
        words = seg.split()
        if words and not _words_ok(words, seen):
            return False
    return bool(seen.get("wait"))


def is_wait_proc(pr: Proc) -> bool:
    if pr.comm in ("sleep",):
        return True
    if pr.comm == "tail" or pr.comm == "timeout":
        return pure_wait_script(" ".join(pr.argv))
    if pr.comm in ("bash", "sh", "dash"):
        return pure_wait_script(user_script(pr.argv))
    if pr.comm in ("grep", "pgrep"):
        return pr.comm == "pgrep" or any(a == "-q" or re.fullmatch(r"-[a-zA-Z]*q[a-zA-Z]*", a) for a in pr.argv[1:])
    return False


def pure_wait_tree(pids: list[int], procs: dict[int, Proc]) -> bool:
    return bool(pids) and all(is_wait_proc(procs[p]) for p in pids)


# ---------------------------------------------------------------- records, transcripts

@dataclass
class Record:
    path: str
    root: str
    pid: int | None
    session_id: str | None
    proc_start: int | None
    cwd: str | None
    started: float | None
    updated: float | None
    status: str | None
    kind: str | None
    name: str | None
    alive: bool | None = None  # None: cannot tell


def _num(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def read_records(root: str) -> list[Record]:
    out = []
    folder = os.path.join(root, "sessions")
    try:
        names = sorted(n for n in os.listdir(folder) if n.endswith(".json"))
    except OSError:
        return out
    for n in names:
        path = os.path.join(folder, n)
        try:
            with open(path, encoding="utf-8") as f:
                d = json.load(f)
        except (OSError, ValueError):
            continue
        if not isinstance(d, dict):
            continue
        pid = d.get("pid") if isinstance(d.get("pid"), int) else (int(n[:-5]) if n[:-5].isdigit() else None)
        ps = d.get("procStart")
        started, updated = _num(d.get("startedAt")), _num(d.get("updatedAt"))
        out.append(Record(path, root, pid, d.get("sessionId") if isinstance(d.get("sessionId"), str) else None,
                          int(ps) if isinstance(ps, (str, int)) and str(ps).isdigit() else None,
                          d.get("cwd") if isinstance(d.get("cwd"), str) else None,
                          started / 1000 if started else None, updated / 1000 if updated else None,
                          d.get("status") if isinstance(d.get("status"), str) else None,
                          d.get("kind") if isinstance(d.get("kind"), str) else None,
                          d.get("name") if isinstance(d.get("name"), str) else None))
    return out


def judge_record(rec: Record, procs: dict[int, Proc]) -> bool | None:
    """Live iff the pid exists with the recorded start time; unknown without a pid or a recorded start time."""
    if rec.pid is None:
        return None
    pr = procs.get(rec.pid)
    if pr is None:
        return False
    if rec.proc_start is None:
        return None
    return pr.start_ticks == rec.proc_start


@dataclass(frozen=True, slots=True)
class SubFile:
    root: str
    session_id: str
    agent_id: str
    path: str
    meta_path: str
    mtime: float


def scan_transcripts(root: str, since: float, paths: dict[str, str] | None = None) -> tuple[dict[str, float], list[SubFile]]:
    """({sessionId: transcript mtime}, subagent transcripts touched since `since`); `paths` is filled with each session's
    newest transcript."""
    sessions: dict[str, float] = {}
    subs: list[SubFile] = []
    projects = os.path.join(root, "projects")
    try:
        proj_entries = list(os.scandir(projects))
    except OSError:
        return sessions, subs
    for proj in proj_entries:
        try:
            entries = list(os.scandir(proj.path))
        except OSError:
            continue
        for e in entries:
            try:
                if e.name.endswith(".jsonl") and e.is_file():
                    mtime = e.stat().st_mtime
                    if mtime > sessions.get(e.name[:-6], 0.0):
                        sessions[e.name[:-6]] = mtime
                        if paths is not None:
                            paths[e.name[:-6]] = e.path
                elif e.is_dir():
                    sub = os.path.join(e.path, "subagents")
                    if not os.path.isdir(sub):
                        continue
                    for f in os.scandir(sub):
                        if f.name.startswith("agent-") and f.name.endswith(".jsonl"):
                            mt = f.stat().st_mtime
                            if mt >= since:
                                subs.append(SubFile(root, e.name, f.name[6:-6], f.path, f.path[:-6] + ".meta.json", mt))
            except OSError:
                continue
    return sessions, subs


def _read_json(path: str):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _entries_from(data: bytes, whole: bool) -> list[dict]:
    lines = data.split(b"\n")
    if not whole:
        lines = lines[1:]  # the first line of a mid-file read is cut
    out = []
    for line in lines:
        if line.strip():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if isinstance(e, dict):
                out.append(e)
    return out


def _content(e: dict) -> list[dict]:
    c = (e.get("message") or {}).get("content") if isinstance(e.get("message"), dict) else None
    if isinstance(c, str):
        return [{"type": "text", "text": c}]
    return [x for x in c if isinstance(x, dict)] if isinstance(c, list) else []


def read_tail(path: str, limit: int = TAIL_BYTES) -> list[dict]:
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - limit))
            return _entries_from(f.read(), size <= limit)
    except OSError:
        return []


def read_head(path: str) -> list[dict]:
    try:
        with open(path, "rb") as f:
            data = f.read(HEAD_BYTES)
    except OSError:
        return []
    lines = data.split(b"\n")
    if len(data) == HEAD_BYTES:
        lines = lines[:-1]  # the last line is cut
    return _entries_from(b"\n".join(lines), True)


def _clip(text: str, n: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 1] + "…"


def _text_of(parts: list[dict]) -> str:
    return " ".join(str(p.get("text", "")) for p in parts if p.get("type") == "text")


def _tool_summary(part: dict) -> str:
    inp = part.get("input") if isinstance(part.get("input"), dict) else {}
    arg = inp.get("command") or inp.get("description") or inp.get("file_path") or inp.get("pattern") or ""
    return f"{part.get('name', 'tool')}: {arg}"


def last_state(entries: list[dict]) -> tuple[str, str]:
    """(kind, text) of the newest user or assistant entry: kind is prompt, tool_result, text, tool_use or unknown."""
    for e in reversed(entries):
        if e.get("type") not in ("user", "assistant"):
            continue
        parts = _content(e)
        if not parts:
            continue
        last = parts[-1]
        t = last.get("type")
        if e["type"] == "assistant" and t == "tool_use":
            return "tool_use", _tool_summary(last)
        if e["type"] == "assistant" and t == "text":
            return "text", _text_of(parts)
        if e["type"] == "user" and t == "tool_result":
            return "tool_result", ""
        if e["type"] == "user" and t == "text":
            return "prompt", _text_of(parts)
    return "unknown", ""


def handed_back(entries: list[dict]) -> bool:
    """True when a SubagentHandback has no user message after it: what resumes an agent is one, the call's result is not."""
    for e in reversed(entries):
        if e.get("type") == "user" and any(p.get("type") == "text" for p in _content(e)):
            return False
        if e.get("type") == "assistant" and any(p.get("type") == "tool_use" and p.get("name") == "SubagentHandback"
                                                for p in _content(e)):
            return True
    return False


# how the harness says a command went on in the background, and how it says that one ended
_BACKGROUND = re.compile(r"(?m)^Command (?:running in background with ID: |was moved to the background \(ID: )([\w-]+)")
_NOTIFIED = re.compile(r"<task-id>([\w-]+)</task-id>")


def pending_tasks(entries: list[dict]) -> set[str]:
    """The background commands these entries started and that have no completion notice yet (nor were stopped)."""
    started: set[str] = set()
    ended: set[str] = set()
    for e in entries:
        if e.get("type") == "assistant":
            ended.update(str(p["input"].get("task_id")) for p in _content(e)
                         if p.get("type") == "tool_use" and p.get("name") == "TaskStop" and isinstance(p.get("input"), dict))
        elif e.get("type") in ("user", "attachment"):
            for p in _content(e):
                if p.get("type") == "tool_result":
                    c = p.get("content")
                    text = c if isinstance(c, str) else _text_of([x for x in c or [] if isinstance(x, dict)])
                    started.update(_BACKGROUND.findall(text))
            # a notice is a message, or an attachment when it arrived while the agent was busy
            ended.update(_NOTIFIED.findall(json.dumps(e) if e["type"] == "attachment" else _text_of(_content(e))))
    return started - ended


def turn_ended(entries: list[dict]) -> bool:
    last = next((e for e in reversed(entries) if e.get("type") in ("user", "assistant") and _content(e)), None)
    return bool(last and last["type"] == "assistant" and last["message"].get("stop_reason") == "end_turn")


def last_message(entries: list[dict]) -> str:
    """The last thing the subagent said or did, for the owner who must decide what to do with it."""
    for e in reversed(entries):
        if e.get("type") != "assistant":
            continue
        parts = _content(e)
        text = _text_of(parts).strip()
        if text:
            return _clip(text, LAST_CHARS)
        tools = [p for p in parts if p.get("type") == "tool_use"]
        if tools:
            return _clip("running " + _tool_summary(tools[-1]), LAST_CHARS)
    return ""


def first_prompt_line(entries: list[dict]) -> str:
    for e in entries:
        if e.get("type") == "user":
            text = _text_of(_content(e)).strip()
            if text:
                return _clip(text.splitlines()[0], PROMPT_CHARS)
    return ""


def _stamp(entries: list[dict]) -> float | None:
    for e in entries:
        ts = e.get("timestamp")
        if isinstance(ts, str):
            try:
                import datetime
                return datetime.datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
            except ValueError:
                continue
    return None


def _entry_cwd(entries: list[dict]) -> tuple[str | None, str | None]:
    for e in reversed(entries):
        if isinstance(e.get("cwd"), str):
            return e["cwd"], e.get("gitBranch") if isinstance(e.get("gitBranch"), str) else None
    return None, None


# ---------------------------------------------------------------- what the survey reads from a transcript

_CD = re.compile(r"""(?:^|&&|;|\n)[ \t]*cd[ \t]+("[^"\n]+"|'[^'\n]+'|[^\s;&|]+)""")
EDIT_TOOLS = ("Edit", "Write", "NotebookEdit")


def folders_of(entries: list[dict], limit: int = 8, *, edits_only: bool = False) -> tuple[str, ...]:
    """The absolute folders the agent last edited in or (without `edits_only`) changed to, newest first."""
    out: list[str] = []
    for e in reversed(entries):
        if e.get("type") != "assistant":
            continue
        for part in reversed(_content(e)):
            inp = part.get("input")
            if part.get("type") != "tool_use" or not isinstance(inp, dict):
                continue
            path = None
            if part.get("name") in EDIT_TOOLS and isinstance(inp.get("file_path"), str):
                path = os.path.dirname(inp["file_path"])
            elif not edits_only and part.get("name") == "Bash" and isinstance(inp.get("command"), str) and (found := _CD.search(inp["command"])):
                path = found.group(1).strip("\"'")
            if path and path.startswith("/") and "$" not in path and path not in out:
                out.append(path)
                if len(out) >= limit:
                    return tuple(out)
    return tuple(out)

class Reads:
    """How the survey reads what rarely changes. This one reads every time; `stile view` keeps answers by size and mtime."""
    tail_bytes = TAIL_BYTES

    def file(self, path: str, fn):
        return fn(path)

    def memo(self, key, fn):
        return fn()

    def tail(self, path: str, limit: int = TAIL_BYTES) -> list[dict]:
        """The last `tail_bytes` (at most `limit`) of a transcript, or a full tail when those hold no message with a
        folder."""
        size = min(self.tail_bytes, limit)
        entries = read_tail(path, size)
        if size < TAIL_BYTES and (last_state(entries)[0] == "unknown" or _entry_cwd(entries)[0] is None):
            return read_tail(path)
        return entries


def _sub_facts(reads: Reads, path: str, limit: int = TAIL_BYTES) -> dict:
    tail = reads.tail(path, limit)
    cwd, branch = _entry_cwd(tail)
    last = last_message(tail)
    # where the agent itself worked: its shell's cwd is its parent's, and an edit says more than a `cd` to look around
    edited = folders_of(tail, edits_only=True)
    folders = edited + tuple(x for x in folders_of(tail) if x not in edited)
    return {"folders": list(folders), "handback": handed_back(tail), "kind": last_state(tail)[0], "cwd": cwd, "branch": branch, "last": last,
            "ended": turn_ended(tail), "waits": last.startswith("WAITING") or bool(pending_tasks(tail))}


def _head_facts(path: str) -> dict:
    head = read_head(path)
    return {"started": _stamp(head), "prompt": first_prompt_line(head)}


# ---------------------------------------------------------------- worktree facts

class Trees:
    """cwd -> the linked worktree that holds it, with its landed state, read once per worktree in cheap mode (no work-tree
    scan). A cwd outside every linked worktree answers None."""

    def __init__(self, m: Machine, p: Placement):
        self.m, self.p = m, p
        self._sv = None
        self._paths: list[str] | None = None
        self._cache: dict[str, dict | None] = {}

    def _survey(self):
        if self._sv is None:
            state = paths_for(self.p, os.environ).state
            self._sv = worktree_state.Survey(self.m, self.p, None, merged=True,
                                             cache_path=os.path.join(state, "landed.json"))
            try:
                self._paths = [path for _, path in self._sv.all_paths()]
            except Refused:
                self._paths = []
        return self._sv

    def lookup(self, cwd: str | None) -> dict | None:
        if not cwd:
            return None
        sv = self._survey()
        real = os.path.realpath(cwd)
        best = None
        for path in self._paths or ():
            rp = os.path.realpath(path)
            if (real == rp or real.startswith(rp.rstrip("/") + "/")) and (best is None or len(rp) > len(best[1])):
                best = (path, rp)
        if best is None:
            return None
        if best[0] not in self._cache:
            st = sv.state(best[0], work=False)
            if st.main_checkout or not st.registered:
                self._cache[best[0]] = None
            else:
                v = worktree_state.verdict(st)
                self._cache[best[0]] = {"worktree": best[0], "repo": st.repo, "branch": st.branch, "landed": st.merged,
                                        "may_remove": v.may_remove}
        return self._cache[best[0]]


# ---------------------------------------------------------------- domains

TOOL_SERVERS = ("sccache", "VBCSCompiler", "/nodeReuse:true", "build-server")  # long-lived build helpers meant to outlive a session


def is_tool_server(pr: Proc) -> bool:
    cmd = " ".join(pr.argv)
    return pr.comm in ("sccache", "VBCSCompiler") or any(t in cmd for t in TOOL_SERVERS[2:])


def domain_of(m: Machine, p: Placement, paths: Iterable[str | None], home: str,
              directory: leads.Directory) -> tuple[str | None, leads.Lead | None]:
    """(domain, registered lead) for the first path that falls in a registered path prefix or a configured repo. The
    longest prefix wins; then the repo's lead; what neither covers goes to the default lead. Responsibility follows the
    work's place on disk, never the pane or session that started it."""
    for raw in paths:
        if not raw or not raw.startswith("/"):
            continue
        if (claimed := directory.for_path(raw, home)) is not None:
            return f"path:{claimed[0]}", claimed[1]
        try:
            repo = m.repo_at(os.path.realpath(raw), p)
        except Exception:  # noqa: BLE001 - an unreadable repo table is "no domain", not a crash
            repo = None
        if repo is not None:
            return repo.name, directory.for_issue(repo.name) or directory.default()
    return None, directory.default()


# ---------------------------------------------------------------- the survey

def expand(path: str, home: str) -> str:
    return home + path[1:] if path == "~" or path.startswith("~/") else path


def _label(root: str) -> str:
    return os.path.basename(root.rstrip("/")) or root


def _tree_summary(pids: list[int], procs: dict[int, Proc], now: float) -> dict:
    members = [procs[p] for p in pids if p in procs]
    cpu = sum(x.cpu_s for x in members)
    root = members[0] if members else None
    age = max(now - root.start, 1.0) if root else 1.0
    comms: dict[str, int] = {}
    for x in members:
        comms[x.comm] = comms.get(x.comm, 0) + 1
    return {"processes": len(members), "comms": dict(sorted(comms.items(), key=lambda kv: -kv[1])[:5]),
            "cpu_s": round(cpu, 1), "cpu_pct": round(100 * cpu / age, 1),
            "rss_mb": round(sum(x.rss_kb for x in members) / 1024, 1)}


def stale_record_deletable(rec: Record, now: float, days: float, live_sessions: set[str],
                           transcript_mtime: float | None) -> tuple[bool, str | None]:
    """(True, None) when `stile heal` may delete this dead-pid record file; else (False, why it is kept). Only a file
    `<root>/sessions/<pid>.json` qualifies. It is kept while its session has a live process, while its transcript
    or the record itself was written within `days`, and when its mtime cannot be read."""
    if os.path.basename(os.path.dirname(rec.path)) != "sessions" or not rec.path.endswith(".json"):
        return False, "not a session record file"
    if rec.session_id and rec.session_id in live_sessions:
        return False, "its session has a live process"
    cutoff = now - days * 86400
    try:
        mtime = os.stat(rec.path).st_mtime
    except OSError:
        return False, "record unreadable"
    if mtime > cutoff:
        return False, f"record written within {days:g} days"
    if transcript_mtime is not None and transcript_mtime > cutoff:
        return False, f"transcript written within {days:g} days"
    return True, None


def _owner_dead(env: dict, procs: dict[int, Proc], pr: Proc) -> bool | None:
    """True when the process's CLAUDE_PID owner is gone; None when it names none (not ours to judge). A record never makes
    a live process dead: only a missing pid, or one that started after this process (pid reuse), does."""
    raw = env.get("CLAUDE_PID")
    if not raw or not raw.isdigit():
        return None
    owner = procs.get(int(raw))
    if owner is None:
        return True
    if owner.start_ticks > pr.start_ticks and owner.start > pr.start + 1:
        return True  # pid reuse: the named pid started after this process
    return False


def survey(m: Machine, p: Placement, *, config_dirs: list[str] | None = None, now: float | None = None,
           procs: dict[int, Proc] | None = None, trees=None, home: str | None = None, reads: Reads | None = None,
           directory: leads.Directory | None = None) -> dict:
    """The whole picture as one JSON-ready dict: {"counts", "items", "finished_subagents", ...}. Reads files and /proc,
    changes nothing. `directory` is the registered leads, read here when not given; if they cannot be read, the result says
    so in "leads_error" and no item has a responsible pane. `procs`, `trees` (an object with lookup(cwd)) and `home` are
    for tests."""
    cfg: AgentsFacts = m.agents
    now = time.time() if now is None else now
    home = home or os.environ.get("HOME", "")
    roots = [expand(d, home) for d in (config_dirs if config_dirs else cfg.config_dirs)]
    env_keys = ("CLAUDE_PID", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CONFIG_DIR", *cfg.pane_env)
    procs = scan_procs(env_keys) if procs is None else procs
    kids = children_of(procs)
    trees = trees if trees is not None else Trees(m, p)
    reads = reads or Reads()

    def pane_of(env: dict) -> str | None:
        return next((env[k] for k in cfg.pane_env if env.get(k)), None)

    records: list[Record] = []
    transcripts: dict[str, float] = {}
    subs: list[SubFile] = []
    paths: dict[str, str] = {}
    for root in roots:
        records += read_records(root)
        t, s = scan_transcripts(root, now - cfg.window_hours * 3600, paths)
        for k, v in t.items():
            transcripts[k] = max(transcripts.get(k, 0.0), v)
        subs += s
    for rec in records:
        rec.alive = judge_record(rec, procs)
    live = {r.session_id: r for r in records if r.alive and r.session_id}
    unknown = {r.session_id for r in records if r.alive is None and r.session_id} - set(live)
    sessions_of_pid: dict[int, set[str]] = {}
    for r in records:  # keyed by pid, kept per record: every root's record for that pid names its session
        if r.pid is not None and r.session_id:
            sessions_of_pid.setdefault(r.pid, set()).add(r.session_id)

    pane_of_session: dict[str, str] = {}
    for pr in procs.values():
        sid, pane = pr.env.get("CLAUDE_CODE_SESSION_ID"), pane_of(pr.env)
        if sid and pane:
            pane_of_session.setdefault(sid, pane)
    for r in live.values():
        pane = pane_of(procs[r.pid].env) if r.pid in procs else None
        if pane:
            pane_of_session[r.session_id] = pane

    items: list[dict] = []
    finished = 0

    def add(cls: str, **f) -> dict:
        row = {"class": cls, **f}
        items.append(row)
        return row

    def pin(subject: str, ident: str, cwd: str | None, pane: str | None, extra: dict | None = None) -> dict | None:
        info = trees.lookup(cwd)
        if info and (info["may_remove"] or info["landed"] in worktree_state.LANDED_MERGED):
            add("pinned-worktree", kind=subject, id=ident, pane=pane, cwd=cwd, **info, **(extra or {}))
        return info

    # sessions
    live_sids = {pr.env.get("CLAUDE_CODE_SESSION_ID") for pr in procs.values()} - {None, ""}
    for rec in records:
        label = _label(rec.root)
        if rec.alive is False:
            delete, why = stale_record_deletable(rec, now, cfg.stale_record_days, live_sids | set(live) | unknown,
                                                 transcripts.get(rec.session_id or ""))
            add("stale-record", kind="record", id=str(rec.pid), account=label, session=rec.session_id, name=rec.name,
                cwd=rec.cwd, path=rec.path, last_activity=rec.updated, heal_deletes=delete, heal_keeps=None if delete else why,
                detail="the session file names a pid that is gone or now another process")
            continue
        if rec.alive is None:
            continue
        pr = procs[rec.pid]
        last = max(transcripts.get(rec.session_id or "", 0.0), rec.updated or 0.0)
        pids = tree_pids(pr.pid, kids)
        summary = _tree_summary(pids, procs, now)
        running = summary["processes"] > 1 or rec.status == LIVE_STATUS_SHELL
        idle_s = now - last if last else None
        if rec.kind not in (None, "interactive"):
            cls, why = "working", f"{rec.kind} session"
        elif running or (idle_s is not None and idle_s < cfg.working_minutes * 60):
            cls, why = "working", "a tool is running" if running else "recent write"
        elif idle_s is not None and idle_s >= cfg.idle_hours * 3600:
            cls, why = "idle-session", f"no write for {idle_s / 3600:.1f} h"
        else:
            cls, why = "quiet", "no write for a while"
        pane = pane_of(pr.env)
        info = trees.lookup(rec.cwd)
        add(cls, kind="session", id=rec.session_id, pid=rec.pid, account=label, name=rec.name, status=rec.status,
            age_s=round(now - pr.start), last_activity=last or None, idle_s=round(idle_s) if idle_s else None,
            cwd=rec.cwd, branch=info and info["branch"], landed=info and info["landed"], pane=pane,
            cpu_pct=summary["cpu_pct"], rss_mb=round(pr.rss_kb / 1024, 1), children=summary, detail=why,
            transcript=paths.get(rec.session_id or ""))
        if cls != "working":
            pin("session", rec.session_id, rec.cwd, pane, {"pid": rec.pid})

    # subagents
    for sf in subs:
        meta = reads.file(sf.meta_path, _read_json)
        meta = meta if isinstance(meta, dict) else {}
        parent_live = sf.session_id in live
        parent_unknown = sf.session_id in unknown
        idle_s = now - sf.mtime
        old = idle_s >= cfg.idle_subagent_hours * 3600
        # `finished` is written at the end of every turn, one that waits for a background command too. With a live parent
        # an old wait has expired, so only the others need their transcript read.
        ended = meta.get("finished") is True
        if ended and old and (parent_live or parent_unknown):
            finished += 1
            continue
        # a dead session leaves hundreds of finished agents in the window, so those are read by a short tail; the
        # launch of a command may lie before it, where a last message of WAITING still tells
        limit = DEAD_TAIL_BYTES if ended and not parent_live and not parent_unknown else TAIL_BYTES
        facts = reads.file(sf.path, lambda path: _sub_facts(reads, path, limit))
        waiting = not facts["handback"] and (ended or facts["ended"]) and facts["waits"]
        if facts["handback"] or ended and not waiting or waiting and old and (parent_live or parent_unknown):
            finished += 1
            continue
        kind = facts["kind"]
        # a live or unknown parent may be holding it on purpose, and a recent write means it is not abandoned yet
        lost = not parent_live and not parent_unknown and old
        cwd, branch = facts["cwd"], facts["branch"]
        pane = pane_of_session.get(sf.session_id)
        row = {"kind": "subagent", "id": sf.agent_id, "session": sf.session_id, "account": _label(sf.root),
               "parent_alive": parent_live, "last_activity": sf.mtime, "idle_s": round(idle_s), "cwd": cwd,
               "folders": facts["folders"],
               "pane": pane, "agent_type": meta.get("agentType") if isinstance(meta.get("agentType"), str) else None,
               "description": meta.get("description") if isinstance(meta.get("description"), str) else None,
               "last_entry": kind, "transcript": sf.path}
        if not lost:
            if waiting:
                add("waiting", detail="turn ended, waiting for a background command", **row)
            elif old:
                add("idle-subagent", detail="parent session is " + ("unknown" if parent_unknown else "live")
                    + "; reported for information, never as lost work", **row)
            else:
                add("working", detail="subagent running", **row)
            continue
        head = reads.file(sf.path, _head_facts)
        info = trees.lookup(cwd)
        add("lost-subagent", age_s=round(now - (head["started"] or sf.mtime)), branch=branch or (info and info["branch"]),
            landed=info and info["landed"], prompt=head["prompt"], last=facts["last"],
            detail="no handback; parent session is dead",
            **row)
        pin("subagent", sf.agent_id, cwd, pane, {"session": sf.session_id})

    # orphan trees
    orphan: dict[int, bool] = {}
    for pr in procs.values():
        dead = _owner_dead(pr.env, procs, pr)
        if dead and not is_tool_server(pr):
            orphan[pr.pid] = True
    for pid in sorted(orphan, key=lambda x: procs[x].start):
        pr = procs[pid]
        if pr.ppid in orphan:
            continue  # not a tree root
        pids = tree_pids(pid, kids)
        summary = _tree_summary(pids, procs, now)
        pure = pure_wait_tree(pids, procs)
        age = now - pr.start
        pane = pane_of(pr.env) or pane_of_session.get(pr.env.get("CLAUDE_CODE_SESSION_ID", ""))
        info = trees.lookup(pr.cwd)
        protected = [procs[x].comm for x in pids if reap.protected_name(_reap_proc(procs[x]))]
        owner_sessions = {pr.env.get("CLAUDE_CODE_SESSION_ID", "")} | sessions_of_pid.get(int(pr.env["CLAUDE_PID"]), set())
        session_live = bool(owner_sessions & (set(live) | unknown))  # a resumed session has a new pid: its old work is not orphaned
        reapable = pure and not protected and not session_live and age >= cfg.reap_after_minutes * 60
        what = " ".join(pr.argv)
        if pr.comm in ("bash", "sh", "dash") and (s := user_script(pr.argv)):
            what = s
        add("orphan-process", kind="process", id=str(pid), pid=pid, owner_pid=int(pr.env["CLAUDE_PID"]),
            session=pr.env.get("CLAUDE_CODE_SESSION_ID"), age_s=round(age), cwd=pr.cwd or None,
            branch=info and info["branch"], landed=info and info["landed"], pane=pane,
            cpu_pct=summary["cpu_pct"], rss_mb=summary["rss_mb"], children=summary, command=_clip(what, 160),
            pure_wait_loop=pure, burning=summary["cpu_pct"] >= BURN_CPU_PCT and not session_live, reapable=reapable,
            session_live=session_live,
            pids=pids, starts=[procs[x].start for x in pids],
            detail=("its session is live under a new pid (resumed); never reaped" if session_live else
                    "a pure wait loop whose owner is gone" if pure else "owner session is gone; reported, never killed"))
        pin("process", str(pid), pr.cwd, pane, {"pid": pid})

    leads_error = ""
    if directory is None:
        try:
            directory = leads.Directory(m, p)
        except StileError as e:
            leads_error = str(e)
    domains: dict = {}  # for this pass only: a registration may change between a viewer's passes
    for row in items:
        extra = [a for a in (row.get("command") or "").split() if a.startswith("/")]
        where = (*row.get("folders", ()), row.get("cwd"), row.get("worktree"), *extra)
        if where not in domains:
            domains[where] = domain_of(m, p, where, home, directory) if directory else (None, None)
        row["domain"], lead = domains[where]
        row["responsible"] = lead and lead.pane
        row["lead"] = lead and {"claim": leads.show(lead.claim), "name": lead.name, "problem": lead.problem}

    order = {c: i for i, c in enumerate(CLASSES)}
    items.sort(key=lambda r: (order[r["class"]], -(r.get("idle_s") or r.get("age_s") or 0)))
    counts = {c: sum(1 for r in items if r["class"] == c) for c in CLASSES}
    return {"counts": counts, "items": items, "finished_subagents": finished, "leads_error": leads_error,
            "config_dirs": roots, "now": now, "stale_record_days": cfg.stale_record_days}


def delete_stale_records(result: dict, p: Placement) -> list[dict]:
    """Delete the stale-record files `survey` marked `heal_deletes`, the one place stile removes a Claude file. Each is
    re-checked first (a regular file `<config dir>/sessions/*.json`, still older than the cutoff) and logged in the
    removal log with caller heal. Returns [{"path", "session", "status": deleted|kept|failed, "detail"}]."""
    from . import removal_log
    roots = {os.path.realpath(r) for r in result.get("config_dirs", [])}
    cutoff = result["now"] - result.get("stale_record_days", 7.0) * 86400
    out = []
    for r in result["items"]:
        if r["class"] != "stale-record" or not r.get("heal_deletes"):
            continue
        path = r["path"]
        row = {"path": path, "session": r.get("session")}
        try:
            real = os.path.realpath(path)
            ok = (os.path.dirname(real) in {os.path.join(x, "sessions") for x in roots} and real.endswith(".json")
                  and os.path.isfile(path) and not os.path.islink(path) and os.stat(path).st_mtime <= cutoff)
        except OSError:
            ok = False
        if not ok:
            out.append({**row, "status": "kept", "detail": "no longer qualifies"})
            continue
        rec = removal_log.Record(p, "claude-session-record", dict(path=path, session=r.get("session"), pid=r.get("pid") or r.get("id"),
                                                                  account=r.get("account"), by="heal")).begin()
        try:
            os.remove(path)
        except OSError as e:
            rec.finish("failed", error=str(e))
            out.append({**row, "status": "failed", "detail": str(e)})
            continue
        rec.finish("deleted")
        out.append({**row, "status": "deleted", "detail": ""})
    return out


def _reap_proc(pr: Proc) -> reap.Proc:
    return reap.Proc(pr.pid, pr.ppid, 0, os.getuid(), "", pr.start, pr.cwd, list(pr.argv), pr.comm, pr.state)


# ---------------------------------------------------------------- text

def _age(seconds) -> str:
    if seconds is None:
        return "?"
    s = int(seconds)
    return f"{s // 86400}d{s % 86400 // 3600:02d}h" if s >= 86400 else (f"{s // 3600}h{s % 3600 // 60:02d}m" if s >= 3600 else f"{s // 60}m")


def _responsible(r: dict) -> str:
    lead = r.get("lead")
    if not lead:
        return r.get("responsible") or "no lead"
    where = f"unresolved: {lead['problem']}" if lead["problem"] else f"pane {r['responsible']}"
    return f"{lead['name']} ({where})"


def _where(r: dict) -> str:
    bits = []
    if r.get("cwd"):
        bits.append(f"cwd {r['cwd']}")
    if r.get("branch"):
        bits.append(f"branch {r['branch']}" + (f" (landed: {r['landed']})" if r.get("landed") else ""))
    if r.get("domain") or r.get("lead"):
        bits.append(f"domain {r.get('domain') or '?'} -> {_responsible(r)}")
    if r.get("pane"):
        bits.append(f"started in pane {r['pane']}")
    return "; ".join(bits)


def render(result: dict) -> str:
    c = result["counts"]
    stale_days = result.get("stale_record_days", 7.0)
    head = ", ".join(f"{c[k]} {k}" for k in CLASSES if c[k])
    lines = [f"stile agents: {head or 'nothing found'} ({result['finished_subagents']} finished subagents not listed)"]
    for cls in CLASSES:
        rows = [r for r in result["items"] if r["class"] == cls]
        if not rows or cls == "working":
            continue
        lines.append(f"{cls} ({len(rows)})")
        if cls == "stale-record":
            by: dict[str, int] = {}
            for r in rows:
                by[r["account"]] = by.get(r["account"], 0) + 1
            lines.append("  " + ", ".join(f"{a}: {n}" for a, n in sorted(by.items())) + "  (pids in --json)")
            lines.append(f"  `stile heal` would delete {sum(1 for r in rows if r.get('heal_deletes'))} of them "
                         f"(older than {stale_days:g} days, session not live, transcript quiet)")
            continue
        for r in rows:
            if cls == "lost-subagent":
                lines.append(f"  {r['id'][:12]} [{r['account']}] {r.get('agent_type') or '?'} age {_age(r.get('age_s'))} "
                             f"idle {_age(r.get('idle_s'))}, {r['detail']}; {r.get('description') or ''}")
                lines.append(f"      prompt: {r.get('prompt') or '?'}")
                lines.append(f"      last: {r.get('last') or '?'}")
                if _where(r):
                    lines.append(f"      {_where(r)}")
            elif cls == "waiting":
                lines.append(f"  {r['id'][:12]} [{r['account']}] {r.get('agent_type') or '?'} for {_age(r.get('idle_s'))}, "
                             f"{r['detail']}; {r.get('description') or ''}")
            elif cls == "idle-subagent":
                lines.append(f"  {r['id'][:12]} [{r['account']}] {r.get('agent_type') or '?'} idle {_age(r.get('idle_s'))}, "
                             f"parent session {r['session'][:8]} is live; {r.get('description') or ''}")
            elif cls == "orphan-process":
                t = r["children"]
                flag = " [reapable]" if r["reapable"] else (" [burning cpu]" if r["burning"] else "")
                lines.append(f"  pid {r['pid']}{flag} age {_age(r['age_s'])} cpu {r['cpu_pct']}% rss {r['rss_mb']} MB, "
                             f"{t['processes']} process(es) {t['comms']}: {r['command']}")
                lines.append(f"      owner pid {r['owner_pid']} is gone (session {r.get('session') or '?'}); {_where(r)}")
            elif cls == "pinned-worktree":
                lines.append(f"  {r['kind']} {r['id'][:12]} holds {r['worktree']} ({r['branch']}, landed: {r['landed']}, "
                             f"may remove: {r['may_remove']})")
            else:
                lines.append(f"  pid {r.get('pid')} [{r['account']}] {r.get('name') or ''} idle {_age(r.get('idle_s'))} "
                             f"age {_age(r.get('age_s'))} cpu {r['cpu_pct']}% rss {r['rss_mb']} MB, "
                             f"{r['children']['processes'] - 1} child(ren); {_where(r)}")
    if result.get("leads_error"):
        lines.append(f"error: {result['leads_error']}")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- digest and notify

def state_dir(p: Placement) -> str:
    return os.path.join(paths_for(p, os.environ).state, "agents")


def notable(result: dict) -> list[dict]:
    return [r for r in result["items"] if r["class"] == "lost-subagent"
            or r["class"] == "orphan-process" and not r.get("session_live")]


def one_line(r: dict) -> str:
    if r["class"] == "lost-subagent":
        return (f"lost subagent {r['id'][:12]} ({r.get('description') or r.get('agent_type') or '?'}), idle "
                f"{_age(r.get('idle_s'))}, no handback: {r.get('last') or '?'}")
    return (f"orphan process {r['pid']} (owner session gone), age {_age(r['age_s'])}, cpu {r['cpu_pct']}%: "
            f"{_clip(r['command'], 80)}")


def item_key(r: dict) -> str:
    return f"{r['class']}:{r['session']}/{r['id']}" if r["class"] == "lost-subagent" else \
        f"orphan:{r['pid']}:{int(r['starts'][0])}"


def item_line(r: dict) -> str:
    """One item in a notice: kind, age, id, repo/path."""
    where = r.get("domain") or r.get("cwd") or "?"
    if r["class"] == "lost-subagent":
        return f"lost subagent, idle {_age(r.get('idle_s'))}, id {r['id'][:12]}, {where}"
    return f"orphan process, age {_age(r['age_s'])}, pid {r['pid']}, {where}"


def message_for(rows: list[dict]) -> str:
    """The one short message a pane gets in a run: its new items and the suggested action."""
    lines = [f"stile agents: {len(rows)} item(s) in your domain"] + [f"- {item_line(r)}" for r in rows]
    actions = []
    if any(r["class"] == "lost-subagent" for r in rows):
        actions.append("re-run or drop the lost subagents")
    if any(r["class"] != "lost-subagent" for r in rows):
        actions.append("check the orphans with `stile agents`; wait loops are reaped by `stile heal`")
    return " | ".join(lines) + " | action: " + "; ".join(actions)


def _argv(template: tuple[str, ...], target: str, text: str) -> list[str]:
    return [a.replace("{target}", target).replace("{pane}", target).replace("{text}", text) for a in template]


SEEDED = "_seeded"  # ledger marker: the first run has recorded what already existed


def _write_json_atomic(path: str, data, mode: int | None = None) -> None:
    """Write-temp in the same folder, then os.replace: a reader sees the old file or the new, never a torn one. With
    `mode` the file has exactly that mode from before the first byte, whatever the umask."""
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8", opener=None if mode is None else lambda p, f: os.open(p, f, mode)) as f:
            if mode is not None:
                os.fchmod(f.fileno(), mode)  # a leftover temp file, or a umask, would otherwise decide
            json.dump(data, f)
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _load_ledger(path: str, now: float) -> tuple[dict, str]:
    """(entries, state): state is "missing", "corrupt" or "ok". Expired entries are dropped; "_" markers are kept."""
    if not os.path.exists(path):
        return {}, "missing"
    raw = _read_json(path)
    if not isinstance(raw, dict):
        return {}, "corrupt"
    return {k: v for k, v in raw.items() if isinstance(v, (int, float))
            and (k.startswith("_") or now - v < NOTIFY_KEEP_S)}, "ok"


def notify(result: dict, cfg: AgentsFacts, p: Placement, now: float, *,
           run: Callable[[list[str]], str | None] | None = None) -> dict:
    """Append the digest block for items not yet digested, then send each responsible pane one message listing its
    items not yet sent (when a notify command is configured). An item is sent at most once, whatever the age; one with no
    registered lead is only digested. A send failure, such an item, an unresolved lead or unreadable registrations are recorded in
    <state>/agents/notify-failed.json (doctor D-A2) and never raise; the items stay unsent, so the next run tries again. `run(argv)` returns an error text, or None on success.

    The first run with a notify command (no ledger yet) only seeds: every current item is marked sent and nothing is
    sent, so a new machine is not flooded with old items. A corrupt ledger is treated the same way and warned about in
    notify-failed.json (D-A2); it is never read as empty. The ledger is written by temp file and os.replace, re-read
    before each send and updated right after it, so two concurrent runs can at worst duplicate one message."""
    folder = state_dir(p)
    os.makedirs(folder, exist_ok=True)
    rows = notable(result)
    seen_path = os.path.join(folder, "notified.json")
    seen, state = _load_ledger(seen_path, now)
    failed: dict[str, dict] = {}
    seeded = 0
    if state == "corrupt":
        failed["(ledger)"] = {"at": now, "error": "notified.json was unreadable; reseeded without sending", "items": 0}
    if cfg.notify and result.get("leads_error"):
        failed["(leads)"] = {"at": now, "error": result["leads_error"], "items": len(rows)}
    digested = [r for r in rows if "d:" + item_key(r) not in seen]
    if digested and not (state == "corrupt" and cfg.notify):  # a corrupt ledger only suppresses the digest when it also reseeds
        stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(now))
        with open(os.path.join(folder, "digest.md"), "a", encoding="utf-8") as f:
            f.write(f"## {stamp}\n" + "".join(
                f"- {one_line(r)} (domain {r.get('domain') or '?'}, responsible {_responsible(r)})\n"
                for r in digested) + "\n")
    for r in digested:
        seen["d:" + item_key(r)] = now
    sent: list[str] = []
    skipped: list[str] = []

    def save() -> None:
        try:
            _write_json_atomic(seen_path, seen)
        except OSError:
            pass

    if cfg.notify and (state != "ok" or SEEDED not in seen):
        for r in rows:
            seen[item_key(r)] = now
        seen[SEEDED] = now
        seeded = len(rows)
        skipped = [item_key(r) for r in rows]
    elif cfg.notify:
        runner = run or _run_notify
        by_target: dict[str, list[dict]] = {}
        unled: list[dict] = []
        for r in rows:
            if not r.get("responsible"):
                skipped.append(item_key(r))  # nobody to reach: it stays in the digest; the starter's pane is never it
                lead = r.get("lead")
                if not lead and not result.get("leads_error") and item_key(r) not in seen:
                    unled.append(r)
                if lead and lead["problem"] and item_key(r) not in seen:  # its notices wait, and the owner is told
                    entry = failed.setdefault(f"lead of {lead['claim']}", {"at": now, "error": lead["problem"], "items": 0})
                    entry["items"] += 1
            else:
                by_target.setdefault(r["responsible"], []).append(r)
        if unled:  # said by doctor D-A2, or a forgotten registration would stop every notice without a word
            named = ", ".join(item_line(r) for r in unled[:UNLED_NAMED])
            more = f" and {len(unled) - UNLED_NAMED} more" if len(unled) > UNLED_NAMED else ""
            failed["(no lead)"] = {"at": now, "items": len(unled), "error": _clip(
                f"nobody is registered for {named}{more}; `stile lead register`", UNLED_CHARS)}
        save()
        for target, items in by_target.items():
            fresh, fstate = _load_ledger(seen_path, now)  # another run may have sent some since we started
            if fstate == "ok":
                seen.update(fresh)
            todo = [r for r in items if item_key(r) not in seen]
            skipped += [item_key(r) for r in items if item_key(r) not in {item_key(t) for t in todo}]
            if not todo:
                continue
            err = runner(_argv(cfg.notify, target, message_for(todo)))
            if err is None:
                fresh, fstate = _load_ledger(seen_path, now)
                if fstate == "ok":
                    seen.update(fresh)
                for r in todo:
                    seen[item_key(r)] = now
                    sent.append(item_key(r))
                save()
            else:
                failed[target] = {"at": now, "error": err, "items": len(todo)}
    save()
    try:
        _write_json_atomic(os.path.join(folder, "notify-failed.json"), failed)
    except OSError:
        pass
    return {"digest_items": len(digested), "sent": sent, "skipped": skipped, "failed": failed, "seeded": seeded}


def notify_failures(p: Placement) -> dict:
    """Targets the last notify run could not reach: {target: {at, error, items}}; empty when none."""
    got = _read_json(os.path.join(state_dir(p), "notify-failed.json"))
    return got if isinstance(got, dict) else {}


def _run_notify(argv: list[str]) -> str | None:
    """Run the argv (no shell); None on success, else why it failed."""
    try:
        r = subprocess.run(argv, capture_output=True, timeout=30, stdin=subprocess.DEVNULL, **spawn.kw())
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"{type(e).__name__}: {e}"
    if r.returncode:
        tail = (r.stderr or b"").decode("utf-8", "replace").strip().splitlines()[-1:]
        return f"exit {r.returncode}" + (f": {tail[0][:200]}" if tail else "")
    return None


# ---------------------------------------------------------------- reaping

def reap_orphans(result: dict, p: Placement, dry: bool, *, reader=None, killer=os.kill, grace: float = 5.0) -> list[dict]:
    """Signal each reapable orphan tree (root first). Re-reads every process first and does nothing for a tree whose
    members changed hands since the survey or that reap's protected-process rules refuse."""
    out: list[dict] = []
    reader = reader or reap.read_proc
    for r in result["items"]:
        if r["class"] != "orphan-process" or not r["reapable"]:
            continue
        group = []
        changed = False
        for pid, start in zip(r["pids"], r["starts"]):
            cur = reader(pid)
            if cur is None:
                continue  # gone since the survey
            if abs(cur.start - start) > 0.5:
                changed = True  # the pid now belongs to another process
            group.append(cur)
        if changed or not group:
            out.append({"root": r["pid"], "results": [{"pid": r["pid"], "status": "gone",
                                                       "message": "the tree changed since the survey; not signalled"}]})
            continue
        res = reap.reap_dead_owner(group, dry, signal_name="TERM", reader=reader, killer=killer, grace=grace)
        reap.log_records(p, res, "TERM", dry, {"caller": "agents"})
        out.append({"root": r["pid"], "results": res})
    return out


# ---------------------------------------------------------------- command

def _resolve_roots(args) -> list[str] | None:
    return list(args.config_dir) if getattr(args, "config_dir", None) else None


def cmd_agents(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    if p != "wsl":
        raise Usage("stile agents works on WSL only (it reads /proc)")
    if getattr(args, "action", None) == "adopt":
        if getattr(args, "panes", None):
            raise Usage("stile agents adopt takes no positional pane arguments")
        from . import agentscope
        return agentscope.cmd_adopt(m, p, args)
    if getattr(args, "action", None) == "restart":
        from . import agent_restart
        return agent_restart.cmd_restart(m, p, args)
    now = time.time()
    result = survey(m, p, config_dirs=_resolve_roots(args), now=now)
    payload: dict = {"agents": result}
    notes: list[str] = []
    if args.reap_orphans:
        reaped = reap_orphans(result, p, args.dry_run)
        payload["reaped"] = reaped
        for g in reaped:
            for x in g["results"]:
                notes.append(f"{x['status']} {x['pid']}" + (f": {'; '.join(x['failed'])}" if x.get("failed") else ""))
        if not reaped:
            notes.append("no orphan is a pure wait loop older than the limit with a dead owner; nothing to reap")
    if args.notify:
        payload["notify"] = notify(result, m.agents, p, now)
        n = payload["notify"]
        if not result["leads_error"] and (stuck := leads.keep_current(m, p)):
            notes.append(stuck)
        notes.append(f"digest: {n['digest_items']} item(s) written, {len(n['sent'])} sent"
                     + (f"; seeded {n['seeded']} item(s), only later items are sent" if n["seeded"] else "")
                     + "".join(f"; send to {t} failed: {f['error']}" for t, f in n["failed"].items()))
    payload["text"] = render(result) + "".join(f"{n}\n" for n in notes)
    return payload


def _configure(sub: argparse.ArgumentParser) -> None:
    from . import agent_restart, agentscope
    sub.add_argument("action", nargs="?", choices=["adopt", "restart"],
                     help="adopt: move the herdr server and panes into stile-agents.slice; restart: safely restart bloated agent panes with fresh context")
    agent_restart.configure_restart(sub)
    agentscope.configure_adopt(sub, add_action=False)
    sub.add_argument("--config-dir", action="append", metavar="DIR",
                     help="read this Claude config root instead of the machine file's [agents] config_dirs (repeat for more)")
    sub.add_argument("--reap-orphans", action="store_true",
                     help="signal pure wait-loop orphans (dead owner, older than the limit); report everything else")
    sub.add_argument("--dry-run", action="store_true", help="with --reap-orphans: judge and print, signal nothing")
    sub.add_argument("--notify", action="store_true",
                     help="append a digest to <state>/agents/digest.md and, when [agents] notify is set, send each lead's pane one message about its new items")


cli.register("agents", _configure, cmd_agents, read_only=True,
             help="Survey Claude Code sessions, subagents and leftover processes (WSL only).")
