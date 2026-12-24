"""The facts behind `stile view`: the rows (from `stile agents`' survey and the lane's tabs), an agent's transcript and
its diff. Reads files, /proc and git; writes nothing."""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass

from . import agents, gitx, spawn
from .errors import StileError
from .machine import Machine, Placement
from .viewtext import clean, one_line, wrap

TAIL_BYTES = 128 << 10  # what the list and the tail view read of a transcript that changed
QUESTION_TOOLS = ("AskUserQuestion", "ExitPlanMode")  # a session whose last step is one of these waits for a person
NO_REPO = "(no repo)"
DIFF_LINES = 20000
TOOL_LINES = 6  # lines of a result or message the tail view keeps


@dataclass(frozen=True, slots=True)
class Agent:
    """One row's subject. `kind` is lead (a session, or a tab running another program) or agent (a subagent); a queue row
    will be one more kind with the same fields."""
    key: str
    kind: str
    name: str
    state: str  # needs you, working, quiet, idle, lost or unknown
    step: str = ""  # what it is doing now, one line
    title: str = ""  # an agent's task, a lead's session name
    idle_s: float | None = None
    repo: str = ""
    cwd: str | None = None
    transcript: str | None = None
    parent: str | None = None  # the lead's key
    folders: tuple[str, ...] = ()  # where its latest edits and `cd`s went, newest first (the shell starts over each call)


@dataclass(frozen=True, slots=True)
class Snapshot:
    agents: tuple[Agent, ...] = ()
    note: str = ""  # something that failed, for the last line


class NoTrees:
    """The viewer shows no worktree state, so the survey asks git nothing."""

    def lookup(self, cwd):
        return None


class CachedReads(agents.Reads):
    """Remembers what was derived from a file until its size or mtime changes."""
    tail_bytes = TAIL_BYTES

    def __init__(self):
        self._files: dict = {}
        self._memo: dict = {}
        self._used: set = set()

    def file(self, path: str, fn):
        key = (path, fn.__name__)
        self._used.add(key)
        try:
            st = os.stat(path)
        except OSError:
            return fn(path)
        stamp = (st.st_mtime_ns, st.st_size)
        hit = self._files.get(key)
        if hit is None or hit[0] != stamp:
            hit = self._files[key] = (stamp, fn(path))
        return hit[1]

    def memo(self, key, fn):
        if key not in self._memo:
            self._memo[key] = fn()
        return self._memo[key]

    def sweep(self) -> None:
        """Forget files not asked for since the last sweep."""
        for key in [k for k in self._files if k not in self._used]:
            del self._files[key]
        self._used = set()


class Procs:
    """`agents.scan_procs` for a refresh every few seconds: a process already seen (same pid, start and command name)
    keeps its arguments, folder and environment instead of being read again."""

    def __init__(self, env_keys, root: str = "/proc"):
        self.env_keys, self.root = tuple(env_keys), root
        self._seen: dict = {}

    def __call__(self) -> dict:
        return agents.scan_procs(self.env_keys, self.root, seen=self._seen)


def without_descendants(procs: dict, me: int) -> dict:
    """`procs` without what this process started (the summariser is a Claude session of its own)."""
    kids = agents.children_of(procs)
    mine = set(agents.tree_pids(me, kids)) - {me}
    return {pid: pr for pid, pr in procs.items() if pid not in mine}


# ---------------------------------------------------------------- tabs

def parse_tabs(text: str) -> list[dict]:
    """The tabs command's answer: a JSON list of {"tab", "name", "pane"?, "session"?, "program"?, "status"?}. Entries
    without a tab and a name are dropped; anything else is a ValueError."""
    data = json.loads(text)
    if not isinstance(data, list):
        raise ValueError("expected a JSON list of tabs")
    out = []
    for e in data:
        if not isinstance(e, dict):
            raise ValueError("expected every tab to be a JSON object")
        row = {k: one_line(e[k], 120) for k in ("tab", "name", "pane", "session", "program", "status")
               if isinstance(e.get(k), str) and e[k]}
        if "tab" in row and "name" in row:
            out.append(row)
    return out


def run_tabs(argv: tuple[str, ...]) -> tuple[list[dict], str]:
    """(tabs, "") or ([], why not)."""
    try:
        r = subprocess.run(list(argv), capture_output=True, timeout=10, stdin=subprocess.DEVNULL, **spawn.kw())
        if r.returncode:
            return [], f"tabs command: exit {r.returncode}"
        return parse_tabs(r.stdout.decode("utf-8", "replace")), ""
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        return [], f"tabs command: {one_line(e, 120)}"


# ---------------------------------------------------------------- rows

def repo_of(m: Machine, p: Placement, cwd: str | None) -> str:
    if cwd and cwd.startswith("/"):
        try:
            repo = m.repo_at(os.path.realpath(cwd), p)
        except StileError:
            repo = None
        if repo is not None:
            return repo.name
    return NO_REPO


def step_of(entries: list[dict]) -> str:
    kind, text = agents.last_state(entries)
    # a result says nothing by itself, and a prompt that starts with a tag is the harness's own notice: show what the
    # agent last said or called instead
    if kind == "tool_result" or kind == "prompt" and text.lstrip().startswith("<"):
        return one_line(agents.last_message(entries), 200)
    if kind == "prompt":
        return one_line("asked: " + text, 200)
    return one_line(text, 200)


_CD = re.compile(r"""(?:^|&&|;|\n)[ \t]*cd[ \t]+("[^"\n]+"|'[^'\n]+'|[^\s;&|]+)""")
EDIT_TOOLS = ("Edit", "Write", "NotebookEdit")


def folders_of(entries: list[dict], limit: int = 8) -> tuple[str, ...]:
    """The absolute folders the agent last edited in or changed to, newest first."""
    out: list[str] = []
    for e in reversed(entries):
        if e.get("type") != "assistant":
            continue
        for part in reversed(agents._content(e)):
            inp = part.get("input")
            if part.get("type") != "tool_use" or not isinstance(inp, dict):
                continue
            path = None
            if part.get("name") in EDIT_TOOLS and isinstance(inp.get("file_path"), str):
                path = os.path.dirname(inp["file_path"])
            elif part.get("name") == "Bash" and isinstance(inp.get("command"), str) and (found := _CD.search(inp["command"])):
                path = found.group(1).strip("\"'")
            if path and path.startswith("/") and "$" not in path and path not in out:
                out.append(path)
                if len(out) >= limit:
                    return tuple(out)
    return tuple(out)


def _asks(entries: list[dict]) -> bool:
    kind, text = agents.last_state(entries)
    return kind == "tool_use" and text.partition(":")[0] in QUESTION_TOOLS


def _session_state(row: dict, tab: dict, asks: bool) -> str:
    status = row.get("status")
    if asks or status == "waiting" or tab.get("status") == "blocked":
        return "needs you"
    if status in ("busy", "shell"):
        return "working"
    if row["class"] == "idle-session":
        return "idle"
    if status == "idle":
        return "quiet"
    return "working" if row["class"] == "working" else "quiet"


_TAB_STATES = {"blocked": "needs you", "working": "working", "idle": "idle", "done": "quiet"}


def build_snapshot(result: dict, tabs: list[dict], repo: Callable[[str | None], str], reads: agents.Reads,
                   note: str = "") -> Snapshot:
    """The rows of one survey: every live session as a lead, its running subagents, and the lost ones."""
    by_session = {t["session"]: t for t in tabs if "session" in t}
    by_pane = {t["pane"]: t for t in tabs if "pane" in t}
    used: set[str] = set()
    out: list[Agent] = []
    leads: set[str] = set()

    def tail_facts(path):
        entries = reads.tail(path)
        return step_of(entries), _asks(entries), folders_of(entries)

    def worked_in(folders, cwd) -> str:
        for folder in folders:
            if (name := repo(folder)) != NO_REPO:
                return name
        return repo(cwd)

    now = result["now"]
    for r in result["items"]:
        if r.get("kind") != "session" or r["class"] not in ("working", "quiet", "idle-session"):
            continue
        sid = r.get("id") or str(r.get("pid"))
        tab = by_session.get(sid) or by_pane.get(r.get("pane")) or {}
        if tab:
            used.add(tab["tab"])
        step, asks, folders = reads.file(r["transcript"], tail_facts) if r.get("transcript") else ("", False, ())
        name = tab.get("name") or (f"pane {r['pane']}" if r.get("pane") else f"session {sid[:8]}")
        key = f"s:{sid}"
        if key in leads:  # the same session recorded under two config dirs
            continue
        leads.add(key)
        last = r.get("last_activity")
        out.append(Agent(key, "lead", one_line(name, 60), _session_state(r, tab, asks), step, one_line(r.get("name") or "", 80),
                         max(now - last, 0) if last else None, worked_in(folders, r.get("cwd")), r.get("cwd"),
                         r.get("transcript"), folders=folders))
    for t in tabs:
        if t["tab"] not in used and "program" in t and t.get("session") not in {k[2:] for k in leads}:
            out.append(Agent(f"t:{t['tab']}", "lead", t["name"], _TAB_STATES.get(t.get("status", ""), "unknown"),
                             f"{t['program']}: no Claude session here", repo=repo(None)))
    for r in result["items"]:
        if r.get("kind") != "subagent" or r["class"] not in ("working", "idle-subagent", "lost-subagent"):
            continue
        state = {"working": "working", "idle-subagent": "quiet", "lost-subagent": "lost"}[r["class"]]
        path = r.get("transcript")
        step, _, folders = reads.file(path, tail_facts) if path else ("", False, ())
        if state == "lost":
            step = r.get("last") or ""
        parent = f"s:{r['session']}"
        out.append(Agent(f"a:{r['id']}", "agent", one_line(r.get("agent_type") or "agent", 40), state, one_line(step, 200),
                         one_line(r.get("description") or r.get("prompt") or "", 80), r.get("idle_s"),
                         worked_in(folders, r.get("cwd")), r.get("cwd"), path, parent if parent in leads else None, folders))
    return Snapshot(tuple(out), note)


class Collector:
    """One snapshot after another, re-reading only what changed."""
    TABS_EVERY_S = 30.0

    def __init__(self, m: Machine, p: Placement, *, config_dirs: list[str] | None = None):
        self.m, self.p, self.config_dirs = m, p, config_dirs
        self.reads = CachedReads()
        self.procs = Procs(("CLAUDE_PID", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CONFIG_DIR", *m.agents.pane_env))
        self._tabs: list[dict] = []
        self._tabs_note = ""
        self._tabs_at = -self.TABS_EVERY_S

    def __call__(self) -> Snapshot:
        if self.m.agents.tabs and time.monotonic() - self._tabs_at >= self.TABS_EVERY_S:
            self._tabs, self._tabs_note = run_tabs(self.m.agents.tabs)
            self._tabs_at = time.monotonic()
        result = agents.survey(self.m, self.p, config_dirs=self.config_dirs, trees=NoTrees(), reads=self.reads,
                               procs=without_descendants(self.procs(), os.getpid()))
        snap = build_snapshot(result, self._tabs, lambda cwd: self.reads.memo(("repo", cwd), lambda: repo_of(self.m, self.p, cwd)),
                              self.reads, self._tabs_note)
        self.reads.sweep()
        return snap


# ---------------------------------------------------------------- transcript text

def _result_text(part: dict) -> str:
    c = part.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "\n".join(str(x.get("text", f"[{x.get('type')}]")) for x in c if isinstance(x, dict))
    return ""


def _value(v) -> str:
    return v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)


def parts_of(e: dict) -> list[tuple[str, str]]:
    """What one transcript entry put in front of the agent or had it say, as (heading, text)."""
    kind = e.get("type")
    if kind == "attachment":
        a = e.get("attachment") if isinstance(e.get("attachment"), dict) else {}
        if a.get("type") == "prompt_snapshot":
            blocks = a.get("systemPrompt")
            return [("system prompt", "\n".join(map(str, blocks)) if isinstance(blocks, list) else str(blocks or ""))]
        rendered = e.get("rendered")
        if not isinstance(rendered, list):
            return []
        texts = []
        for r in rendered:
            c = r.get("content") if isinstance(r, dict) else None
            if isinstance(c, str):
                texts.append(c)
            elif isinstance(c, list):
                texts += [str(x.get("text", "")) for x in c if isinstance(x, dict)]
        text = "\n".join(t for t in texts if t)
        return [(f"context: {a.get('type')}", text)] if text else []
    if kind not in ("user", "assistant"):
        return []
    out = []
    for part in agents._content(e):
        t = part.get("type")
        if t in ("text", "thinking"):  # thinking is often stored without its words: nothing to show then
            if str(part.get(t, "")).strip():
                out.append(("injected" if e.get("isMeta") and t == "text" else kind if t == "text" else t, str(part[t])))
        elif t == "tool_use":
            inp = part.get("input") if isinstance(part.get("input"), dict) else {}
            out.append((f"call {part.get('name', 'tool')}", "\n".join(f"{k}: {_value(v)}" for k, v in inp.items())))
        elif t == "tool_result":
            out.append(("error" if part.get("is_error") else "result", _result_text(part)))
        elif t:
            out.append((str(t), ""))
    return out


def tail_lines(entries: list[dict]) -> list[str]:
    """The last few steps, each cut to a few lines."""
    out: list[str] = []
    for e in entries:
        if e.get("type") == "attachment":
            continue
        for head, text in parts_of(e):
            lines = [ln for ln in clean(text).split("\n") if ln.strip()]
            out.append(f"--- {head}")
            out += ["  " + ln for ln in lines[:TOOL_LINES]]
            if len(lines) > TOOL_LINES:
                out.append(f"  ... {len(lines) - TOOL_LINES} more lines (v shows all)")
    return out


def first_text(entries: list[dict]) -> str:
    """The brief: the first thing a person or the lead wrote."""
    for e in entries:
        if e.get("type") == "user" and not e.get("isMeta"):
            text = agents._text_of(agents._content(e)).strip()
            if text:
                return text
    return ""


class ListPager:
    """Scrolls a list of lines, wrapped to the screen; `follow` keeps the end in view. `source` may return new lines."""

    def __init__(self, source: Callable[[], list[str]], follow: bool = False):
        self.source, self.follow = source, follow
        self.top = 0
        self._of: tuple = (None, 0, 0)  # the list, its length and the width `_wrapped` was made from
        self._wrapped: list[str] = []
        self._height = 1

    def _lines(self, width: int) -> list[str]:
        lines = self.source()
        if lines is not self._of[0] or (len(lines), width) != self._of[1:]:
            self._of = (lines, len(lines), width)
            self._wrapped = [w for ln in lines for w in wrap(ln, width)]
        return self._wrapped

    def window(self, width: int, height: int) -> list[str]:
        lines = self._lines(width)
        self._height = height
        last = max(len(lines) - height, 0)
        self.top = last if self.follow else min(self.top, last)
        return lines[self.top:self.top + height]

    def scroll(self, n: int) -> None:
        last = max(len(self._wrapped) - self._height, 0)
        new = min(max((last if self.follow else self.top) + n, 0), last)
        if n < 0:
            self.follow = False
        elif new >= last:
            self.follow = True
        self.top = new

    def home(self) -> None:
        self.top, self.follow = 0, False

    def end(self) -> None:
        self.follow = True


class TailSource:
    """The tail view's lines, read again only when the transcript changed."""

    def __init__(self, path: str):
        self.path = path
        self.reads = CachedReads()

    def __call__(self) -> list[str]:
        def lines(path):
            entries = agents.read_tail(path, TAIL_BYTES) or []
            return tail_lines(entries) or tail_lines(agents.read_tail(path)) or ["(nothing to show yet)"]
        return self.reads.file(self.path, lines)


class LogPager:
    """The whole transcript, read from disk a line at a time around what is on screen. The position is (byte offset of an
    entry, line within it); following means the last lines of the file."""
    CHUNK = 1 << 16
    KEEP = 256  # formatted entries remembered

    def __init__(self, path: str):
        self.path = path
        self.follow = True
        self.offset, self.line = 0, 0
        self._height, self._width = 1, 80
        self._cache: dict = {}
        self._shown: tuple = (None, [])  # what the last window was made from, and its lines
        self.system_at, self._system_text = self._find_system()

    # -- the file
    def _size(self) -> int:
        try:
            return os.path.getsize(self.path)
        except OSError:
            return 0

    def _find_system(self) -> tuple[int | None, str]:
        """(offset of the first system prompt record, its text); (None, "") when the transcript has none."""
        try:
            with open(self.path, "rb") as f:
                at = 0
                for line in f:
                    if b'"prompt_snapshot"' in line:
                        parts = parts_of(_entry(line))
                        if parts and parts[0][0] == "system prompt":
                            return at, parts[0][1]
                    at += len(line)
        except OSError:
            pass
        return None, ""

    def _next(self, offset: int) -> int | None:
        """The offset after the entry at `offset`; None when no complete line starts there."""
        try:
            with open(self.path, "rb") as f:
                f.seek(offset)
                line = f.readline()
        except OSError:
            return None
        return offset + len(line) if line.endswith(b"\n") else None

    def _previous(self, offset: int) -> int | None:
        """Where the complete line ending just before `offset` starts."""
        if offset <= 0:
            return None
        try:
            with open(self.path, "rb") as f:
                end = offset - 1  # the newline that closes that line
                while end > 0:
                    start = max(end - self.CHUNK, 0)
                    f.seek(start)
                    found = f.read(end - start).rfind(b"\n")
                    if found >= 0:
                        return start + found + 1
                    end = start
        except OSError:
            return None
        return 0

    def _end(self) -> int:
        """The offset just after the last complete line."""
        size = self._size()
        if not size:
            return 0
        try:
            with open(self.path, "rb") as f:
                f.seek(size - 1)
                if f.read(1) == b"\n":
                    return size
        except OSError:
            return 0
        at = self._previous(size + 1)
        return at or 0

    def _entry_lines(self, offset: int) -> list[str]:
        key = (offset, self._width)
        hit = self._cache.get(key)
        if hit is None:
            try:
                with open(self.path, "rb") as f:
                    f.seek(offset)
                    line = f.readline()
            except OSError:
                line = b""
            hit = []
            if offset == 0 and self.system_at is not None:  # the agent sees it first, wherever it was recorded
                hit += ["=== system prompt", *wrap(self._system_text, self._width)]
            for head, text in parts_of(_entry(line)):
                if head == "system prompt" and text == self._system_text:
                    hit += wrap(f"=== system prompt recorded here (unchanged, shown at the top; {len(text)} characters)",
                                self._width)
                    continue
                hit += [f"=== {head}", *wrap(text, self._width)] if text else [f"=== {head}"]
            if len(self._cache) >= self.KEEP:
                del self._cache[next(iter(self._cache))]
            self._cache[key] = hit
        return hit

    # -- positions
    def _back(self, offset: int, line: int, n: int) -> tuple[int, int]:
        """The position `n` display lines before (offset, line)."""
        while n > line:
            prev = self._previous(offset)
            if prev is None:
                return offset, 0
            n -= line
            offset, line = prev, len(self._entry_lines(prev))
        return offset, line - n

    def _forward(self, offset: int, line: int, n: int) -> tuple[int, int]:
        while True:
            have = len(self._entry_lines(offset)) if self._next(offset) is not None else 0
            if line + n < have:
                return offset, line + n
            after = self._next(offset)
            if after is None or self._next(after) is None:
                return offset, max(have - 1, 0)
            n -= max(have - line, 0)
            offset, line = after, 0

    def _last_top(self) -> tuple[int, int]:
        return self._back(self._end(), 0, self._height)

    def _take(self, offset: int, line: int, n: int) -> list[str]:
        out: list[str] = []
        while len(out) < n:
            after = self._next(offset)
            if after is None:
                break
            out += self._entry_lines(offset)[line:n - len(out) + line]
            offset, line = after, 0
        return out

    # -- the pager
    def window(self, width: int, height: int) -> list[str]:
        self._width, self._height = width, height
        where = (self._size(), width, height, self.follow, None if self.follow else (self.offset, self.line))
        if where != self._shown[0]:  # nothing is read again while the file and the position stay
            if self.follow:
                self.offset, self.line = self._last_top()
            self._shown = (where, self._take(self.offset, self.line, height))
        return self._shown[1]

    def scroll(self, n: int) -> None:
        if self.follow:
            if n > 0:
                return
            self.offset, self.line = self._last_top()
        if n < 0:
            self.follow = False
            self.offset, self.line = self._back(self.offset, self.line, -n)
            return
        self.offset, self.line = self._forward(self.offset, self.line, n)
        if (self.offset, self.line) >= self._last_top():
            self.follow = True

    def home(self) -> None:
        self.offset, self.line, self.follow = 0, 0, False

    def end(self) -> None:
        self.follow = True

    def system_note(self) -> str:
        return ("system prompt: recorded in the transcript (home shows the start)" if self.system_at is not None
                else "system prompt: not in the transcript")


def _entry(line: bytes) -> dict:
    if line.startswith(b'{"type":"api-request'):  # request bookkeeping: large, and nothing of it is shown
        return {}
    try:
        e = json.loads(line)
    except ValueError:
        return {}
    return e if isinstance(e, dict) else {}


# ---------------------------------------------------------------- diff

_DIFF_ENV = {"GIT_OPTIONAL_LOCKS": "0"}


def _git(m: Machine, p: Placement, folder: str, *args: str) -> gitx.GitResult:
    return gitx.run_git(m, p, folder, *gitx.SAFETY, *args, env=_DIFF_ENV, check=False, timeout_s=60)


def toplevel(m: Machine, p: Placement, folder: str | None) -> str | None:
    if not folder or not os.path.isdir(folder):
        return None
    r = _git(m, p, folder, "rev-parse", "--show-toplevel")
    return r.out.strip() or None if r.code == 0 else None


def work_tree(m: Machine, p: Placement, agent: Agent) -> str | None:
    """The git work tree of the agent's latest edit or `cd`, else of the folder its transcript last recorded."""
    for folder in (*agent.folders, agent.cwd):
        if top := toplevel(m, p, folder):
            return top
    return None


def diff_lines(m: Machine, p: Placement, agent: Agent, others: tuple[Agent, ...]) -> list[str]:
    """The agent's folder against its merge base with the default branch, uncommitted changes included. Read-only git:
    no optional locks, no external diff or textconv program."""
    top = work_tree(m, p, agent)
    if top is None:
        return [f"no git repository at {agent.cwd or 'an unknown folder'}, nor where its latest edits or `cd`s went"]
    sharers = [o for o in others if o.key != agent.key and o.state != "lost" and work_tree(m, p, o) == top]
    out = [f"folder: {top} (from its latest edit or cd, else the folder the transcript recorded)"]
    if sharers:
        names = ", ".join(f"{o.name} {o.title}".strip() for o in sharers[:6])
        out += [f"SHARED by {len(sharers) + 1} agents: this diff cannot be pinned to one. It is the folder's.",
                f"also here: {names}"]
    base = "HEAD"
    head = _git(m, p, top, "symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD").out.strip()
    for ref in (head, "origin/main", "origin/master", "main", "master"):
        if ref and _git(m, p, top, "rev-parse", "--verify", "-q", ref + "^{commit}").code == 0:
            merge = _git(m, p, top, "merge-base", "HEAD", ref)
            if merge.code == 0:
                base = merge.out.strip()
                out.append(f"base: merge base with {ref} ({base[:10]}), uncommitted changes included")
                break
    else:
        out.append("base: HEAD (no default branch found): uncommitted changes only")
    diff = _git(m, p, top, "diff", "--no-ext-diff", "--no-textconv", "--no-color", "--stat", "--patch", base, "--")
    if diff.code != 0:
        return out + ["git diff failed: " + one_line(diff.err)]
    body = diff.out.split("\n")
    untracked = _git(m, p, top, "ls-files", "--others", "--exclude-standard").out.split("\n")
    untracked = [u for u in untracked if u]
    if untracked:
        out += ["untracked files (not in the diff):", *("  " + u for u in untracked[:200])]
    if not diff.out.strip():
        return out + ["no changes against the base"]
    if len(body) > DIFF_LINES:
        body = body[:DIFF_LINES] + [f"... cut at {DIFF_LINES} lines"]
    return out + [""] + body
