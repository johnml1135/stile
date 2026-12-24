"""`stile queue step`: one pass of the dispatcher, driven by `queue_rules` through the contract in `queue_effects`.

It keeps `queue-dispatch.json` beside the ledger: when it last passed, what failed, the stage each entry's issues are
labelled with, and which batches and entries it told someone about. `stile queue status` and the doctor check D-Q1 read it."""
from __future__ import annotations

import dataclasses
import json
import os
import posixpath
import time
from collections.abc import Callable, Mapping

from . import queue_state
from .admit import LockBusy, _flock
from .errors import StileError
from .machine import Machine, Placement
from .queue_effects import Effects
from .queue_github import Reader
from .queue_rules import DONE, NEEDS_LEAD, Action, Entry, Facts, Room, advance, decide, due_ping, failed, plan
from .viewtext import one_line

STALE_S = 600  # the timer runs every minute; a pass may take a few
UNANSWERED_S = 3600
_TAKEN_BACK = ("update-branch", "dequeue", "disarm")


def load_state(folder: str) -> dict:
    """{last, errors: {entry or "": text}, batches: [told], told: {entry: time}, labelled: {entry: "batch:stage"}}."""
    try:
        with open(os.path.join(folder, "queue-dispatch.json"), encoding="utf-8") as f:
            got = json.load(f)
        if isinstance(got, dict):
            return {"last": None, "errors": {}, "batches": [], "told": {}, "labelled": {}, **got}
    except (OSError, ValueError):
        pass  # it only holds what was shown and told: losing it tells a batch twice
    return {"last": None, "errors": {}, "batches": [], "told": {}, "labelled": {}}


def save_state(folder: str, state: dict) -> None:
    from .agents import _write_json_atomic  # agents imports doctor, which imports this module
    _write_json_atomic(os.path.join(folder, "queue-dispatch.json"), state, mode=0o600)


class Dispatcher:
    def __init__(self, m: Machine, p: Placement, gh: Reader, world: Effects, folder: str,
                 clock: Callable[[], float] = time.time):
        self.m, self.p, self.gh, self.world, self.folder, self.clock = m, p, gh, world, folder, clock
        self.did: list[str] = []

    def step(self) -> list[str]:
        """What was done. A second dispatcher at the same time does nothing."""
        os.makedirs(self.folder, mode=0o700, exist_ok=True)
        try:
            with _flock(self.folder, "queue-dispatcher.lock", 0):
                self._step()
        except LockBusy:
            return ["another dispatcher is running"]
        return self.did

    def _facts(self, entries: list[Entry], only: set[str] | None = None) -> dict[str, Facts]:
        from .queue_cmd import _marks, gather
        return gather(self.m, entries, self.gh, self.world, _marks(self.folder), self.clock(),
                      paused=queue_state.paused(self.folder), only=only)

    def _step(self) -> None:
        from .queue_cmd import limits
        state = self.state = load_state(self.folder)
        state["errors"] = {}
        entries = list(queue_state.load_ledger(self.folder).entries.values())
        if entries:
            facts = self._facts(entries)
            for entry, action in plan(entries, facts, limits(self.m), self.world.pools()):
                try:
                    self._act(entry, action, facts[entry.key])
                except Exception as e:  # noqa: BLE001 - one entry's failure must not stop the others
                    self._error(entry.key, f"{action.kind}: {e}")
            self._label()
            self._tell()
        state["last"] = self.clock()
        save_state(self.folder, state)

    def _error(self, key: str, why: object) -> None:
        text = one_line(why, 300)
        known = self.state["errors"].get(key)
        self.state["errors"][key] = f"{known}; {text}" if known else text
        self.did.append(f"{key or 'queue'}: failed: {text}")

    # ---- saving

    def _unchanged(self, entry: Entry) -> bool:
        return queue_state.load_ledger(self.folder).entries.get(entry.key) == entry

    def _put(self, old: Entry, new: Entry) -> bool:
        """Under the ledger's lock: save `new` unless a command changed the entry since it was read."""
        ledger = queue_state.load_ledger(self.folder)
        if ledger.entries.get(old.key) != old:
            return False
        ledger.put(new)
        queue_state.save_ledger(self.folder, ledger)
        return True

    def _save(self, old: Entry, new: Entry) -> None:
        with queue_state.locked(self.folder):
            saved = self._put(old, new)
        if saved:
            self._moved(old, new)

    def _moved(self, old: Entry, new: Entry) -> None:
        if new.stage != old.stage:
            self.did.append(f"{new.key}: {old.stage} -> {new.stage}" + (f" ({new.reason})" if new.reason else ""))

    def _label(self) -> None:
        """Every issue whose label is not known to show its stage; a failed write is left for the next pass."""
        entries = queue_state.load_ledger(self.folder).entries
        labelled = self.state["labelled"] = {k: v for k, v in self.state["labelled"].items() if k in entries}
        known = {r.name for r in self.m.repos}
        for key, entry in entries.items():
            want = f"{entry.batch}:{entry.stage}"  # the batch: a removed and re-added issue starts over
            if labelled.get(key) == want or entry.repo not in known:
                continue
            try:
                for n in entry.numbers:
                    self.world.label(entry.repo, n, entry.stage)
                labelled[key] = want
            except StileError as e:
                self._error(key, f"label: {e}")

    # ---- one action

    def _act(self, entry: Entry, action: Action, facts: Facts) -> None:
        if action.kind == "start":
            return self._start(entry, action, facts)
        if action.kind == "merge":
            return self._merge(entry, action, facts)
        new = advance(entry, action, facts)
        # the pull request just read: the ledger may not name it yet
        target = dataclasses.replace(entry, pr=facts.pull.number) if facts.pull else entry
        drops = bool(entry.agent) and new.agent != entry.agent  # contract 5: stopped before the handle is dropped
        if drops or action.kind in _TAKEN_BACK:
            if not self._unchanged(entry):
                return
            if action.kind == "update-branch" and queue_state.paused(self.folder):
                return
            try:
                if drops:
                    self.world.stop(entry.agent)
                if action.kind == "update-branch":
                    self.world.update_branch(target, action.sha)
                elif action.kind == "dequeue":
                    self.world.dequeue(target)
                elif action.kind == "disarm":
                    self.world.disarm(target)
                if action.kind in _TAKEN_BACK:
                    self.did.append(f"{entry.key}: {action.kind}: {action.reason}")
            except StileError as e:
                kind = "stop" if drops else action.kind
                self._error(entry.key, f"{kind}: {e}")
                new = failed(entry, kind, facts)
        self._save(entry, new)

    def _start(self, entry: Entry, action: Action, facts: Facts) -> None:
        with queue_state.locked(self.folder):  # held until the scope exists, so `queue stop` sees the agent
            if not self._unchanged(entry) or queue_state.paused(self.folder):  # paused since the facts were read
                return
            if live := [h for n in entry.numbers for h in self.world.live(entry.repo, n)]:
                new = advance(entry, Action("needs-lead", f"an agent of it already runs: {', '.join(live)}"), facts)
                self._put(entry, new)
            else:
                new = advance(entry, action, facts)
                if not self._put(entry, new):
                    return
                path = self.world.start(new, action.role, action.handle, action.pool)
                self.did.append(f"{entry.key}: started the {action.role} in pool {action.pool}")
                started, new = new, dataclasses.replace(new, worktree=path)
                self._put(started, new)
        self._moved(entry, new)

    def _merge(self, entry: Entry, action: Action, planned: Facts) -> None:
        from .queue_cmd import limits, slug
        with queue_state.locked(self.folder):  # contract 6
            ledger = queue_state.load_ledger(self.folder)
            if ledger.entries.get(entry.key) != entry:
                return
            # read only what decides this merge, as commands wait for the lock: the entry, and any queued issue it was
            # blocked by, which may since have merged into another branch
            blockers = {b.ref for b in planned.blockers}
            only = {entry.key} | {e.key for e in ledger.entries.values()
                                  if e.repo in self.m.queue.repos and any(f"{slug(self.m, e.repo)}#{n}".lower() in blockers for n in e.numbers)}
            facts = self._facts(list(ledger.entries.values()), only)[entry.key]
            again = decide(entry, facts, Room(), limits(self.m))
            if (again.kind, again.sha) != ("merge", action.sha):
                return
            new = advance(entry, again, facts)
            self._put(entry, new)
            self.world.merge(new, again.sha)
            self.did.append(f"{entry.key}: asked GitHub to merge {again.sha[:12]}")

    # ---- telling people

    def _tell(self) -> None:
        entries = queue_state.load_ledger(self.folder).entries
        for entry in entries.values():
            due = due_ping(entry)
            if due is None:
                continue
            who, what = due
            try:  # never the reason: it can hold an agent's or an issue's text, and this is typed into a session
                self.world.ping(entry, who, f"stile queue: {entry.key} is {entry.stage}. "
                                            f"See `stile queue show {entry.key}`.")
                with queue_state.locked(self.folder):
                    ledger = queue_state.load_ledger(self.folder)
                    current = ledger.entries.get(entry.key)
                    if current is not None and due_ping(current) == due:
                        ledger.put(dataclasses.replace(current, pinged=what))
                        queue_state.save_ledger(self.folder, ledger)
                self.state["told"][entry.key] = self.clock()
                self.did.append(f"{entry.key}: told the {who}")
            except (StileError, OSError, LockBusy) as e:
                self._error(entry.key, f"ping: {e}")
        for batch in sorted({e.batch for e in entries.values()} - set(self.state["batches"])):
            mine = [e for e in entries.values() if e.batch == batch]
            if any(e.stage not in (DONE, NEEDS_LEAD) or e.agent for e in mine):
                continue
            summary = ", ".join(f"{e.key} {e.stage}" for e in mine)
            try:
                self.world.ping(mine[0], "lead", f"stile queue: batch {batch} is finished: {summary}.")
                self.state["batches"].append(batch)
                save_state(self.folder, self.state)
            except (StileError, OSError, LockBusy) as e:
                self._error("", f"ping for batch {batch}: {e}")


# ---------------------------------------------------------------- the doctor and the timer

def check_dq1(m: Machine, p: Placement, ctx):
    """D-Q1: with a repo enabled, the dispatcher passed lately and its last pass had no failures."""
    from .doctor import _res
    if not _needed(m, queue_state.state_dir(p)):
        return _res("D-Q1", p, "ok", "the queue is off (no [queue] repos, nothing unfinished)")
    state = load_state(queue_state.state_dir(p))
    fix = "systemctl --user status stile-queue.timer stile-queue.service; stile queue status"
    if state["last"] is None:
        return _res("D-Q1", p, "fail", "the queue dispatcher has never passed", "stile install --user; " + fix)
    age = time.time() - state["last"]
    if age > STALE_S:
        return _res("D-Q1", p, "fail", f"the queue dispatcher last passed {age / 60:.0f} min ago", fix)
    failures: Mapping[str, str] = state["errors"]
    if failures:
        return _res("D-Q1", p, "warn", f"the last pass had {len(failures)} failure(s): "
                    + one_line("; ".join(f"{k}: {v}" for k, v in failures.items()), 300), "stile queue status")
    return _res("D-Q1", p, "ok", f"the queue dispatcher passed {age:.0f} s ago with no failures")


CHECKS = [("D-Q1", "wsl", check_dq1)]


def _needed(m: Machine, folder: str) -> bool:
    """A repo is enabled, or an entry still has an agent or a merge request that a pass must look after."""
    if m.queue.repos:
        return True
    try:
        return any(map(queue_state.unfinished, queue_state.load_ledger(folder).entries.values()))
    except (StileError, OSError):
        return True  # an unreadable ledger may hold anything


def units(m: Machine, home_bin: str, state: str):
    """The timer and its service, while there is something for a pass to do."""
    from .units import BUILTIN_OWNER, Unit
    if not _needed(m, state):
        return []
    from .install import _template
    service = _template("stile-queue.service").replace("@@STILE@@", posixpath.join(home_bin, "stile"))
    return [Unit("stile-queue.service", BUILTIN_OWNER, "wsl-user", service, enabled=False),
            Unit("stile-queue.timer", BUILTIN_OWNER, "wsl-user", _template("stile-queue.timer"))]
