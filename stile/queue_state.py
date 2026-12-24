"""The queue's two files in stile's state directory (docs/queue.md, "Where the state lives").

`queue.json` is the run ledger: {"batches": n, "entries": {"repo#n": entry}}. `queue-marks.json` holds what only a person
or lead sets: {"issues": {"repo#n": {"holds": [{"sha"}], "approvals": [sha]}}}. Both are written under one lock, mode
0600, atomically; a key stile does not know is an error (ADR 0006). Unreadable is an error, never "nothing": a missing ledger is
an empty queue, but a missing marks file beside a ledger with entries is unreadable, so a lost hold never lets a merge
through."""
from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import time
from dataclasses import dataclass, field

from .admit import LockBusy, _flock
from .errors import Refused, StileError
from .machine import Placement
from .paths import paths_for
from .queue_rules import DONE, NEEDS_LEAD, STAGES, WAITS, Agent, Entry, Verdict

LOCK_S = 30.0
_TYPES = {"repo": str, "queued_by": str, "queued_at": (int, float), "text": str, "batch": int, "ask_before_merge": bool,
          "branch": str, "stage": str, "spent": (int, float), "seen": (int, float), "unread": (int, float, type(None)),
          "rounds": int, "total": int, "serial": int, "agent": str, "worktree": str, "pool": str,
          "pr": (int, type(None)), "past": int, "head": str, "start_sha": str, "merge_sha": str, "updated_sha": str,
          "enqueued": str, "pinged": str, "waiting": str, "waited": (int, float), "stray": str, "queue_failures": int, "reason": str,
          "fix": str}
_REQUIRED = ("repo", "numbers", "queued_by", "queued_at", "text", "batch", "stage")


def state_dir(p: Placement) -> str:
    return paths_for(p, os.environ).state


@dataclass
class Ledger:
    entries: dict[str, Entry] = field(default_factory=dict)
    batches: int = 0

    def covering(self, repo: str, number: int) -> Entry | None:
        return next((e for e in self.entries.values() if e.repo == repo and number in e.numbers), None)

    def put(self, entry: Entry) -> None:
        self.entries[entry.key] = entry


@contextlib.contextmanager
def locked(folder: str):
    os.makedirs(folder, mode=0o700, exist_ok=True)
    os.close(os.open(os.path.join(folder, "queue.lock"), os.O_CREAT | os.O_WRONLY, 0o600))
    try:
        held = _flock(folder, "queue.lock", LOCK_S)
        held.__enter__()
    except LockBusy as e:
        raise Refused("the queue is busy (the dispatcher may be asking GitHub to merge); run the command again") from e
    try:
        yield
    finally:
        held.__exit__(None, None, None)


def _read(path: str, what: str):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        raise StileError(f"{what} {path} cannot be read ({e}); fix it") from e


def _write(path: str, data) -> None:
    from .agents import _write_json_atomic
    _write_json_atomic(path, data, mode=0o600)


def _verdict(v) -> Verdict | None:
    if v is None:
        return None
    if not (isinstance(v, dict) and set(v) == {"agent", "sha", "text", "land"} and isinstance(v["land"], bool)
            and all(isinstance(v[k], str) for k in ("agent", "sha", "text"))):
        raise ValueError("verdict is not {agent, sha, text, land}")
    return Verdict(v["agent"], v["sha"], v["text"], v["land"])


def _report(r) -> Agent | None:
    if r is None:
        return None
    if not (isinstance(r, dict) and set(r) == {"state", "note", "verdict", "handle"}
            and all(isinstance(r[k], str) for k in ("state", "note", "handle"))):
        raise ValueError("report is not {handle, state, note, verdict}")
    return Agent(r["state"], r["note"], _verdict(r["verdict"]), r["handle"])


def entry_from(d: dict) -> Entry:
    """ValueError when a field is missing, unknown or of another type."""
    if not isinstance(d, dict) or any(k not in d for k in _REQUIRED):
        raise ValueError("an entry lacks a required key")
    if unknown := set(d) - {f.name for f in dataclasses.fields(Entry)}:
        raise ValueError(f"unknown key {sorted(unknown)[0]!r}")
    for k, t in _TYPES.items():
        if k in d and (not isinstance(d[k], t) or (isinstance(d[k], bool) and t is not bool)):
            raise ValueError(f"{k} has the wrong type")
    numbers, after, starts = d["numbers"], d.get("after", []), d.get("starts", {})
    if not (isinstance(numbers, list) and numbers and all(type(n) is int and n > 0 for n in numbers)):
        raise ValueError("numbers must be issue numbers")
    if not (isinstance(after, list) and all(isinstance(a, str) for a in after)):
        raise ValueError("after must be a list of references")
    if not (isinstance(starts, dict) and all(type(n) is int for n in starts.values())):
        raise ValueError("starts must count per stage")
    failures = d.get("failures", {})
    if not (isinstance(failures, dict) and all(type(n) is int for n in failures.values())):
        raise ValueError("failures must count per effect")
    if d.get("waiting", "") not in ("", *WAITS):
        raise ValueError(f"unknown wait {d['waiting']!r}")
    if d["stage"] not in STAGES:
        raise ValueError(f"unknown stage {d['stage']!r}")
    return Entry(**{**d, "numbers": tuple(numbers), "after": tuple(after), "starts": dict(starts), "failures": dict(failures),
                    "verdict": _verdict(d.get("verdict")), "report": _report(d.get("report"))})


def entry_dict(e: Entry) -> dict:
    d = dataclasses.asdict(e)  # the verdict and the report become dicts
    d.update(numbers=list(e.numbers), after=list(e.after), starts=dict(e.starts), failures=dict(e.failures))
    return d


def load_ledger(folder: str) -> Ledger:
    path = os.path.join(folder, "queue.json")
    data = _read(path, "the queue ledger")
    if data is None:
        return Ledger()
    try:
        if not (isinstance(data, dict) and set(data) == {"batches", "entries"} and isinstance(data["entries"], dict)
                and type(data["batches"]) is int):
            raise ValueError("not {batches, entries}")
        entries = {k: entry_from(v) for k, v in data["entries"].items()}
    except ValueError as e:
        raise StileError(f"the queue ledger {path} is damaged ({e}); fix or delete it") from e
    return Ledger(entries, data["batches"])


def save_ledger(folder: str, ledger: Ledger) -> None:
    _write(os.path.join(folder, "queue.json"),
           {"batches": ledger.batches, "entries": {k: entry_dict(e) for k, e in ledger.entries.items()}})


def load_marks(folder: str) -> dict:
    """The whole marks file. A StileError when it cannot be read, a missing one included."""
    path = os.path.join(folder, "queue-marks.json")
    data = _read(path, "the holds and approvals file")
    ok = isinstance(data, dict) and set(data) == {"issues"} and isinstance(data["issues"], dict) and all(
        isinstance(m, dict) and set(m) <= {"holds", "approvals"} and isinstance(m.get("holds", []), list) and isinstance(m.get("approvals", []), list)
        and all(isinstance(s, str) for s in m.get("approvals", [])) for m in data["issues"].values())
    if not ok:
        what = "is missing" if data is None else "is not {issues: {issue: {holds, approvals}}}"
        raise StileError(f"the holds and approvals file {path} {what}; fix it")
    return data


def save_marks(folder: str, marks: dict) -> None:
    _write(os.path.join(folder, "queue-marks.json"), marks)


def create_marks(folder: str) -> None:
    """At the first use only: an empty ledger means there is nothing a lost file could have held."""
    if not os.path.exists(os.path.join(folder, "queue-marks.json")) and not load_ledger(folder).entries:
        save_marks(folder, {"issues": {}})


def holds_and_approvals(marks: dict | None, entry: Entry) -> tuple[int | None, frozenset[str]]:
    """(holds, approved commits) over every issue of the entry; holds is None when the file could not be read. A commit
    is approved when every issue of the entry approves it."""
    if marks is None:
        return None, frozenset()
    mine = [marks["issues"].get(f"{entry.repo}#{n}", {}) for n in entry.numbers]
    return (sum(len(m.get("holds", [])) for m in mine),
            frozenset.intersection(*(frozenset(m.get("approvals", [])) for m in mine)))


def approve(marks: dict, entry: Entry, sha: str) -> None:
    for n in entry.numbers:
        mine = marks["issues"].setdefault(f"{entry.repo}#{n}", {})
        mine["approvals"] = sorted({*mine.get("approvals", []), sha})


def spent_pools(folder: str, now: float) -> dict[str, float]:
    """{pool: until} of the pools an agent found at their usage limit, while that lasts."""
    data = _read(os.path.join(folder, "queue-spent.json"), "the spent pools file") or {}
    return {k: v for k, v in data.items() if v > now}


def mark_spent(folder: str, pool: str, until: float) -> None:
    now = time.time()
    _write(os.path.join(folder, "queue-spent.json"), {**spent_pools(folder, now), pool: until})


def paused(folder: str) -> bool:
    """`stile queue pause`: nothing new starts or merges. A file that cannot be read pauses too."""
    try:
        got = _read(os.path.join(folder, "queue-paused.json"), "the pause file")
    except StileError:
        return True
    return got is not None and got != {"by": None}


def set_paused(folder: str, who: str | None) -> None:
    _write(os.path.join(folder, "queue-paused.json"), {"by": who})


def unfinished(entry: Entry) -> bool:
    """Whether the queue still has something to do for it: an agent, a request at GitHub, or a stage to work through."""
    return entry.stage != DONE and (entry.stage != NEEDS_LEAD or bool(entry.agent or entry.enqueued))
