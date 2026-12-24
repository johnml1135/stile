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

from . import agents, gitx, leads, spawn
from .errors import StileError
from .leads import parse_tabs, run_tabs  # noqa: F401 - the viewer's tabs are the registry's
from .machine import Machine, Placement
from .viewtext import clean, one_line, pieces, wrap_piece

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
    state: str  # needs you, working, waiting, quiet, idle, lost or unknown
    step: str = ""  # what it is doing now, one line
    title: str = ""  # an agent's task, a lead's session name
    idle_s: float | None = None
    repo: str = ""
    cwd: str | None = None
    transcript: str | None = None
    parent: str | None = None  # the lead's key
    folders: tuple[str, ...] = ()  # where its latest edits and `cd`s went, newest first (the shell starts over each call)
    role: str = ""  # an agent's model and role, short: sonnet/reviewer
    leads: str = ""  # what a lead is registered for: "example-app, example-lib#12"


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


AGENT_TOOLS = ("Agent", "Task")  # a call of one of these that has not returned is a wait for the agent
_FAMILIES = ("opus", "sonnet", "haiku", "fable")


def _waits(entries: list[dict]) -> bool:
    """True when the session has nothing to say until something else reports: its turn is over (the last message ended
    it), or it is inside a call that runs an agent."""
    returned: set = set()
    for e in reversed(entries):  # an agent call of this turn that has not returned, whatever came after it
        parts = agents._content(e)
        if e.get("type") == "user":
            if any(p.get("type") == "text" for p in parts):
                break
            returned.update(p.get("tool_use_id") for p in parts if p.get("type") == "tool_result")
        elif e.get("type") == "assistant" and any(p.get("type") == "tool_use" and p.get("name") in AGENT_TOOLS
                                                  and p.get("id") not in returned for p in parts):
            return True
    return agents.turn_ended(entries)


def family_of(entries: list[dict]) -> str:
    """opus, sonnet, ... from the model the latest message names."""
    model = next((str(e["message"].get("model") or "") for e in reversed(entries)
                  if e.get("type") == "assistant" and isinstance(e.get("message"), dict)), "")
    return next((f for f in _FAMILIES if f in model), "")


def short_role(agent_type: str, family: str) -> str:
    """model/role from the agent's type and its model's family: sonnet/reviewer."""
    head, _, rest = agent_type.partition("-")
    if head in _FAMILIES and rest:
        family, agent_type = family or head, rest
    return f"{family}/{agent_type}" if family else agent_type


def _session_state(row: dict, tab: dict, asks: bool, waits: bool, has_agents: bool) -> str:
    status = row.get("status")
    if asks or status == "waiting" or tab.get("status") == "blocked":
        return "needs you"
    if status == "shell" or status == "busy" and waits or status == "idle" and has_agents:
        return "waiting"  # on a background command or on its agents; `shell` is a turn that ended with one running
    if status == "busy":
        return "working"
    if row["class"] == "idle-session":
        return "idle"
    if status == "idle":
        return "quiet"
    return "working" if row["class"] == "working" else "quiet"


_TAB_STATES = {"blocked": "needs you", "working": "working", "idle": "idle", "done": "quiet"}


def build_snapshot(result: dict, tabs: list[dict], repo: Callable[[str | None], str], reads: agents.Reads,
                   note: str = "", registered: list[tuple[leads.Lead, list[str]]] = []) -> Snapshot:
    """The rows of one survey: every live session as a lead, its running subagents, and the lost ones. `registered` is
    `leads.Directory.by_tab`: a registered lead with no session here has a row too."""
    by_session = {t["session"]: t for t in tabs if "session" in t}
    by_pane = {t["pane"]: t for t in tabs if "pane" in t}
    used: set[str] = set()
    out: list[Agent] = []
    seen: set[str] = set()  # the lead rows' keys
    claims = {lead.tab: ", ".join(map(leads.show, mine)) for lead, mine in registered}
    led = {lead.pane: claims[lead.tab] for lead, _ in registered if lead.pane}
    unpaned = {lead.tab: claims[lead.tab] for lead, _ in registered if not lead.pane}

    def tail_facts(path):
        entries = reads.tail(path)
        return step_of(entries), _asks(entries), folders_of(entries), _waits(entries), family_of(entries)

    def worked_in(folders, cwd) -> str:
        for folder in folders:
            if (name := repo(folder)) != NO_REPO:
                return name
        return repo(cwd)

    now = result["now"]
    busy_parents = {r.get("session") for r in result["items"]
                    if r.get("kind") == "subagent" and r["class"] in ("working", "waiting")}
    for r in result["items"]:
        if r.get("kind") != "session" or r["class"] not in ("working", "quiet", "idle-session"):
            continue
        sid = r.get("id") or str(r.get("pid"))
        tab = by_session.get(sid) or by_pane.get(r.get("pane")) or {}
        if tab:
            used.add(tab["tab"])
        step, asks, folders, waits, _ = (reads.file(r["transcript"], tail_facts) if r.get("transcript")
                                         else ("", False, (), False, ""))
        name = tab.get("name") or (f"pane {r['pane']}" if r.get("pane") else f"session {sid[:8]}")
        key = f"s:{sid}"
        if key in seen:  # the same session recorded under two config dirs
            continue
        seen.add(key)
        last = r.get("last_activity")
        out.append(Agent(key, "lead", one_line(name, 60), _session_state(r, tab, asks, waits, sid in busy_parents), step, one_line(r.get("name") or "", 80),
                         max(now - last, 0) if last else None, worked_in(folders, r.get("cwd")), r.get("cwd"),
                         r.get("transcript"), folders=folders,
                         leads=led.get(r.get("pane") or tab.get("pane")) or unpaned.get(tab.get("tab"), "")))
    for t in tabs:
        if t["tab"] not in used and "program" in t and t.get("session") not in {k[2:] for k in seen}:
            used.add(t["tab"])
            out.append(Agent(f"t:{t['tab']}", "lead", t["name"], _TAB_STATES.get(t.get("status", ""), "unknown"),
                             f"{t['program']}: no Claude session here", repo=repo(None), leads=claims.get(t["tab"], "")))
    for lead, _ in registered:
        if lead.tab not in used:  # gone or unreachable needs the owner; unknown tabs say nothing about it
            state = "needs you" if lead.problem and lead.there is not None else "unknown"
            out.append(Agent(f"t:{lead.tab}", "lead", lead.name, state, lead.problem or "no agent session here",
                             repo=repo(None), leads=claims[lead.tab]))
    for r in result["items"]:
        if r.get("kind") != "subagent" or r["class"] not in ("working", "waiting", "idle-subagent", "lost-subagent"):
            continue
        state = {"working": "working", "waiting": "waiting", "idle-subagent": "quiet", "lost-subagent": "lost"}[r["class"]]
        path = r.get("transcript")
        step, _, folders, _, family = reads.file(path, tail_facts) if path else ("", False, (), False, "")
        kind = one_line(r.get("agent_type") or "agent", 40)
        if state == "lost":
            step = r.get("last") or ""
        parent = f"s:{r['session']}"
        out.append(Agent(f"a:{r['id']}", "agent", kind, state, one_line(step, 200),
                         one_line(r.get("description") or r.get("prompt") or "", 80), r.get("idle_s"),
                         worked_in(folders, r.get("cwd")), r.get("cwd"), path, parent if parent in seen else None, folders,
                         short_role(kind, family)))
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
        note, directory = self._tabs_note, None
        try:
            why = self._tabs_note or ("" if self._tabs else "no tabs listed")
            directory = leads.Directory(self.m, self.p, tabs=(self._tabs, why))
        except StileError as e:
            note = one_line(e, 200)
        result = agents.survey(self.m, self.p, config_dirs=self.config_dirs, trees=NoTrees(), reads=self.reads,
                               procs=without_descendants(self.procs(), os.getpid()), directory=directory)
        snap = build_snapshot(result, self._tabs, lambda cwd: self.reads.memo(("repo", cwd), lambda: repo_of(self.m, self.p, cwd)),
                              self.reads, note, directory.by_tab() if directory else [])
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


class Pager:
    """Scrolls display lines made a block at a time, only for what is on screen. A position is (block key, line within
    it); following keeps the end in view. A subclass says which blocks there are and what each one's lines are."""
    KEEP = 256  # wrapped blocks remembered

    def __init__(self, follow: bool):
        self.follow = follow
        self.at: tuple = (None, 0)
        self._height, self._width = 1, 80
        self._wrapped: dict = {}
        self._shown: tuple = (None, [])  # what the last window was made from, and its lines

    # -- the blocks
    def version(self):
        """Changes when the content does; a subclass forgets what it remembered then."""
        raise NotImplementedError

    def first(self):
        raise NotImplementedError

    def last(self):
        raise NotImplementedError

    def next(self, key):
        raise NotImplementedError

    def previous(self, key):
        raise NotImplementedError

    def block(self, key) -> list[str]:
        """The block's clean lines, each at most viewtext.PIECE characters, before wrapping."""
        raise NotImplementedError

    def forget(self) -> None:
        self._wrapped.clear()
        self._shown = (None, [])

    # -- display lines
    def _lines(self, key) -> list[str]:
        hit = self._wrapped.get((key, self._width))
        if hit is None:
            hit = [w for line in self.block(key) for w in wrap_piece(line, self._width)]
            if len(self._wrapped) >= self.KEEP:
                del self._wrapped[next(iter(self._wrapped))]
            self._wrapped[(key, self._width)] = hit
        return hit

    def _back(self, key, line: int, n: int) -> tuple:
        """The position `n` display lines before (key, line)."""
        while n > line:
            prev = self.previous(key)
            if prev is None:
                return key, 0
            n -= line
            key, line = prev, len(self._lines(prev))
        return key, line - n

    def _forward(self, key, line: int, n: int) -> tuple:
        while True:
            have = len(self._lines(key))
            if line + n < have:
                return key, line + n
            after = self.next(key)
            if after is None:
                return key, max(have - 1, 0)
            n -= max(have - line, 0)
            key, line = after, 0

    def _last_top(self) -> tuple:
        end = self.last()
        return (None, 0) if end is None else self._back(end, len(self._lines(end)), self._height)

    def _take(self, key, line: int, n: int) -> list[str]:
        out: list[str] = []
        while key is not None and len(out) < n:
            out += self._lines(key)[line:n - len(out) + line]
            key, line = self.next(key), 0
        return out

    # -- the pager
    def window(self, width: int, height: int) -> list[str]:
        version = self.version()
        self._width, self._height = width, height
        where = (version, width, height, self.follow, None if self.follow else self.at)
        if where != self._shown[0]:  # nothing is made again while the content and the position stay
            if self.follow:
                self.at = self._last_top()
            elif self.at[0] is None:
                self.at = (self.first(), 0)
            self._shown = (where, self._take(*self.at, height))
        return self._shown[1]

    def scroll(self, n: int) -> None:
        if self.follow:
            if n > 0:
                return
            self.at = self._last_top()
        if self.at[0] is None:
            return
        if n < 0:
            self.follow = False
            self.at = self._back(*self.at, -n)
            return
        self.at = self._forward(*self.at, n)
        if not self._below(self.at):
            self.follow = True

    def _below(self, at: tuple) -> bool:
        """True when more than a screen is left from `at`."""
        return len(self._take(*at, self._height + 1)) > self._height

    def home(self) -> None:
        self.at, self.follow = (None, 0), False

    def end(self) -> None:
        self.follow = True


class ListPager(Pager):
    """Over a list of lines; `source` may return new lines. A block is one piece of a line."""

    def __init__(self, source: Callable[[], list[str]], follow: bool = False):
        super().__init__(follow)
        self.source = source
        self._of: tuple = (None, -1)
        self._pieces: list[str] = []

    def version(self):
        lines = self.source()
        if lines is not self._of[0] or len(lines) != self._of[1]:
            self._of = (lines, len(lines))
            self._pieces = [p for line in lines for p in pieces(line)]
            self.forget()
            if (self.at[0] or 0) >= len(self._pieces):
                self.at = (None, 0)
        return len(self._pieces), id(lines)

    def first(self):
        return 0 if self._pieces else None

    def last(self):
        return len(self._pieces) - 1 if self._pieces else None

    def next(self, key):
        return key + 1 if key + 1 < len(self._pieces) else None

    def previous(self, key):
        return key - 1 if key > 0 else None

    def block(self, key):
        return [self._pieces[key]] if key < len(self._pieces) else []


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


class LogPager(Pager):
    """The whole transcript, read from disk around what is on screen. A block is (byte offset of an entry, piece number)."""
    CHUNK = 1 << 16
    ENTRIES = 16  # formatted entries remembered
    SIGN = 64  # bytes compared to tell an appended file from a rewritten one

    def __init__(self, path: str):
        super().__init__(follow=True)
        self.path = path
        self._entries: dict = {}
        self._seen: tuple = (None, b"", b"")  # (inode, size, mtime), the first and the last bytes then
        self.system_at, self._system_text = self._find_system()

    # -- the file
    def _stat(self) -> tuple | None:
        try:
            st = os.stat(self.path)
        except OSError:
            return None
        return st.st_ino, st.st_size, st.st_mtime_ns

    def _bytes(self, at: int, n: int) -> bytes:
        try:
            with open(self.path, "rb") as f:
                f.seek(max(at, 0))
                return f.read(n)
        except OSError:
            return b""

    def version(self):
        now = self._stat()
        old, head, tail = self._seen
        if now != old:
            if old is not None and (now is None or now[0] != old[0] or now[1] < old[1]
                                    or self._bytes(0, len(head)) != head
                                    or self._bytes(old[1] - len(tail), len(tail)) != tail):
                self._entries.clear()  # rewritten: nothing remembered holds, and the old position means nothing
                self.forget()
                self.system_at, self._system_text = self._find_system()
                self.at, self.follow = (None, 0), True
            size = now[1] if now else 0
            self._seen = (now, self._bytes(0, min(size, self.SIGN)), self._bytes(size - self.SIGN, min(size, self.SIGN)))
        return now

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

    def _after(self, offset: int) -> int | None:
        """The offset after the entry at `offset`; None when no complete line starts there."""
        try:
            with open(self.path, "rb") as f:
                f.seek(offset)
                line = f.readline()
        except OSError:
            return None
        return offset + len(line) if line.endswith(b"\n") else None

    def _before(self, offset: int) -> int | None:
        """Where the complete line ending just before `offset` starts."""
        if offset <= 0:
            return None
        end = offset - 1  # the newline that closes that line
        while end > 0:
            start = max(end - self.CHUNK, 0)
            found = self._bytes(start, end - start).rfind(b"\n")
            if found >= 0:
                return start + found + 1
            end = start
        return 0

    def _end(self) -> int:
        """The offset just after the last complete line."""
        stat = self._stat()
        size = stat[1] if stat else 0
        if not size or self._bytes(size - 1, 1) == b"\n":
            return size
        return self._before(size + 1) or 0

    def _entry_pieces(self, offset: int) -> list[str]:
        """The entry's lines; empty for one that shows nothing."""
        hit = self._entries.get(offset)
        if hit is None:
            try:
                with open(self.path, "rb") as f:
                    f.seek(offset)
                    line = f.readline()
            except OSError:
                line = b""
            hit = []
            if offset == 0 and self.system_at is not None:  # the agent sees it first, wherever it was recorded
                hit += ["=== system prompt", *pieces(self._system_text)]
            for head, text in parts_of(_entry(line)):
                if head == "system prompt" and text == self._system_text:
                    hit.append(f"=== system prompt recorded here (unchanged, shown at the top; {len(text)} characters)")
                    continue
                hit += pieces(f"=== {head}") + (pieces(text) if text else [])
            if len(self._entries) >= self.ENTRIES:
                del self._entries[next(iter(self._entries))]
            self._entries[offset] = hit
        return hit

    # -- the blocks
    def _from(self, offset: int | None):
        """The first block of the first entry at or after `offset` that shows anything."""
        while offset is not None:
            after = self._after(offset)
            if after is None:
                return None
            if self._entry_pieces(offset):
                return offset, 0
            offset = after
        return None

    def _until(self, offset: int | None):
        """The last block of the last entry before `offset` that shows anything."""
        while offset is not None and (offset := self._before(offset)) is not None:
            if found := self._entry_pieces(offset):
                return offset, len(found) - 1
        return None

    def first(self):
        return self._from(0)

    def last(self):
        return self._until(self._end())

    def next(self, key):
        offset, i = key
        if i + 1 < len(self._entry_pieces(offset)):
            return offset, i + 1
        return self._from(self._after(offset))

    def previous(self, key):
        offset, i = key
        return (offset, i - 1) if i > 0 else self._until(offset)

    def block(self, key):
        offset, i = key
        return self._entry_pieces(offset)[i:i + 1]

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

# A folder comes from a transcript, so its content is not trusted: a bare repository committed into a subfolder is not
# discovered (its config could name programs), nothing is fetched on demand, and no index is refreshed.
_DIFF_ENV = {"GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1"}
_UNTRUSTED = ("-c", "safe.bareRepository=explicit")


def _git(m: Machine, p: Placement, folder: str, *args: str) -> gitx.GitResult:
    return gitx.run_git(m, p, folder, *gitx.SAFETY, *_UNTRUSTED, *args, env=_DIFF_ENV, check=False, timeout_s=60)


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
