"""What `stile view` shows and what each key does, without a terminal: tests drive it with keys and a screen size.
`open_body(action, row_key, snapshot)` gives the pane for t, v, d and s; everything returned by `render` is clean."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from .viewdata import Agent, Snapshot
from .viewtext import clean, clip, pad

GROUPS = ("lead", "repo", "stage")
STAGES = ("needs you", "working", "waiting", "quiet", "idle", "unknown")
TOP = "all"
ACTIONS = {"t": "tail", "v": "view", "d": "diff", "s": "summary"}
HINT = "arrows move/open  enter  g group  t tail  v view  s summary  d diff  q quit"
BODY_HINT = "up/down, pgup/pgdn, home/end scroll  q or left: back"


@dataclass(frozen=True, slots=True)
class Row:
    key: str
    depth: int
    text: str
    opens: bool | None = None  # None: a leaf; True: open; False: closed
    parent: str | None = None


@dataclass
class Body:
    title: str
    pager: object  # window(width, height), scroll(n), home(), end()
    close: Callable[[], None] = lambda: None  # called when the pane is left


def counts(snap: Snapshot) -> str:
    states = [a.state for a in snap.agents]
    return (f"{states.count('working')} working, {states.count('waiting')} waiting, {states.count('needs you')} need you, "
            f"{states.count('lost')} lost")


def _age(seconds) -> str:
    if seconds is None:
        return ""
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    return f"{s // 3600}h" if s < 86400 else f"{s // 86400}d"


def _text(a: Agent, width: int, lead: str = "") -> str:
    """A lead: name, state, age, what it last did. An agent: its task first (what a person scans for), then model/role
    (and `lead`, where the tree does not show it), state, age, last action."""
    if a.kind != "agent":
        what = a.step or a.title
        if a.leads:
            what = f"[{a.leads}] {what}"
        return f"{pad(a.name, max(min(width // 3, 32), 12))} {a.state:<9} {_age(a.idle_s):>4}  {what}"
    role = a.role or a.name
    if lead:
        role = f"{role} @{lead}"
    task = pad(a.title or "(no description)", max(min(width // 3, 44), 16))
    return f"{task} {pad(role, 32 if lead else 20)} {a.state:<9} {_age(a.idle_s):>4}  {a.step}"


class Model:
    def __init__(self, open_body: Callable[[str, str, Snapshot], Body]):
        self.open_body = open_body
        self.snap = Snapshot()
        self.loaded = False
        self.group = "lead"
        self.toggled: set[str] = set()  # rows whose open state the user changed
        self.selected = TOP
        self.index = 0
        self.top = 0
        self.body: Body | None = None
        self.message = ""
        self._height = 10

    # -- the tree
    def _open(self, key: str) -> bool:
        return (key == "lost") == (key in self.toggled)  # the lost group starts closed, the rest open

    def rows(self, width: int = 100) -> list[Row]:
        out = [Row(TOP, 0, f"everything: {counts(self.snap)}" if self.loaded else "reading agents...")]
        every = self.snap.agents
        lost = [a for a in every if a.state == "lost"]
        running = [a for a in every if a.state != "lost"]
        order = lambda a: (a.state != "needs you", a.name.lower(), a.key)

        def group(key: str, label: str, members: list[Agent], depth: int = 0) -> None:
            is_open = self._open(key)
            out.append(Row(key, depth, f"{label} ({len(members)})", is_open, TOP))
            if is_open:
                for a in sorted(members, key=order):
                    out.append(Row(a.key, depth + 1, _text(a, width), None, key))

        if self.group == "lead":
            keys = {a.key for a in every if a.kind == "lead"}
            for lead in sorted((a for a in running if a.kind == "lead"), key=order):
                mine = sorted((a for a in running if a.parent == lead.key), key=order)
                is_open = self._open(lead.key) if mine else None
                out.append(Row(lead.key, 0, _text(lead, width), is_open, TOP))
                if is_open:
                    out += [Row(a.key, 1, _text(a, width), None, lead.key) for a in mine]
            loose = [a for a in running if a.kind != "lead" and a.parent not in keys]
            if loose:
                group("loose", "no live lead", loose)
        else:
            names = {a.key: a.name for a in every}
            values = STAGES if self.group == "stage" else sorted({a.repo for a in running})
            for value in values:
                members = [a for a in running if (a.state if self.group == "stage" else a.repo) == value]
                if not members:
                    continue
                key = f"{self.group}:{value}"
                is_open = self._open(key)
                out.append(Row(key, 0, f"{value} ({len(members)})", is_open, TOP))
                if is_open:
                    for a in sorted(members, key=order):
                        out.append(Row(a.key, 1, _text(a, width, names.get(a.parent, "")), None, key))
        if lost:
            group("lost", "lost", lost)
        return out

    def set_snapshot(self, snap: Snapshot) -> None:
        self.snap, self.loaded = snap, True

    def _sync(self, rows: list[Row]) -> None:
        """Keep the selection on its row, or at its place when the row is gone."""
        for i, r in enumerate(rows):
            if r.key == self.selected:
                self.index = i
                return
        self.index = max(min(self.index, len(rows) - 1), 0)
        self.selected = rows[self.index].key

    def agent(self, key: str) -> Agent | None:
        return next((a for a in self.snap.agents if a.key == key), None)

    # -- keys
    def key(self, name: str) -> str | None:
        """Apply one key; "quit" when the program should end."""
        if self.body is not None:
            self._body_key(name)
            return None
        self.message = ""
        if name == "q":
            return "quit"
        rows = self.rows()
        self._sync(rows)
        row = rows[self.index]
        move = {"up": -1, "down": 1, "pgup": -self._height, "pgdn": self._height, "home": -len(rows), "end": len(rows)}
        if name in move:
            self.index = max(min(self.index + move[name], len(rows) - 1), 0)
            self.selected = rows[self.index].key
        elif name == "right" and row.opens is False or name == "enter" and row.opens is not None:
            self.toggled ^= {row.key}
        elif name == "right" and row.opens:
            self.key("down")
        elif name == "left":
            if row.opens:
                self.toggled ^= {row.key}
            elif row.parent:
                self.selected = row.parent
        elif name == "g":
            self.group = GROUPS[(GROUPS.index(self.group) + 1) % len(GROUPS)]
        elif name == "enter":
            self._action("tail", row)
        elif name in ACTIONS:
            self._action(ACTIONS[name], row)
        return None

    def _action(self, action: str, row: Row) -> None:
        agent = self.agent(row.key)
        if action == "summary" and (row.key == TOP or agent):
            pass
        elif agent is None:
            self.message = "s works on a lead, an agent or the top line; t, v and d on a lead or an agent"
            return
        elif action in ("tail", "view") and not agent.transcript:
            self.message = f"{agent.name}: no transcript here"
            return
        self.body = self.open_body(action, row.key, self.snap)

    def _body_key(self, name: str) -> None:
        pager = self.body.pager
        page = max(self._height - 1, 1)
        if name in ("q", "esc", "left"):
            self.body.close()
            self.body = None
        elif name in ("up", "down"):
            pager.scroll(1 if name == "down" else -1)
        elif name in ("pgup", "pgdn", " "):
            pager.scroll(-page if name == "pgup" else page)
        elif name == "home":
            pager.home()
        elif name == "end":
            pager.end()

    # -- drawing
    def render(self, width: int, height: int) -> tuple[list[str], int | None]:
        """(the screen's lines, the highlighted one). Every line is clean and fits `width` cells."""
        width, height = max(width, 1), max(height, 1)
        if height < 3 or width < 10:
            return [clip("too small", width)], None
        room = height - 2
        self._height = room
        head = f"stile view  {counts(self.snap)}" if self.loaded else "stile view"
        if self.body is not None:
            title, body = self.body.title, self.body.pager.window(width, room)
            lines = [f"{head}  |  {title}", *body, *[""] * (room - len(body)), BODY_HINT]
            mark = None
        else:
            rows = self.rows(width)
            self._sync(rows)
            self.top = min(self.top, self.index, max(len(rows) - room, 0))
            self.top = max(self.top, self.index - room + 1)
            shown = [f"{'  ' * r.depth}{'  ' if r.opens is None else '- ' if r.opens else '+ '}{r.text}"
                     for r in rows[self.top:self.top + room]]
            note = self.message or self.snap.note
            lines = [f"{head}  [by {self.group}]", *shown, *[""] * (room - len(shown)), note or HINT]
            mark = 1 + self.index - self.top
        return [clip(clean(ln).replace("\n", " "), width) for ln in lines], mark


class Text:
    """A pane whose lines arrive later (a diff, a summary): `lines` says what is being done until the worker thread sets
    `result`; each is written by one thread only."""

    def __init__(self, lines: list[str]):
        self.lines = lines
        self.result: list[str] | None = None

    def __call__(self) -> list[str]:
        return self.lines if self.result is None else self.result

