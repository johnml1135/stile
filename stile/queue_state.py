"""The queue's two files in stile's state directory (docs/queue.md, "Where the state lives").

`queue.json` is the run ledger: {"batches": n, "entries": {"repo#n": entry}}. `queue-marks.json` holds what only a person
or lead sets: {"issues": {"repo#n": {"holds": [{"sha"}], "approvals": [sha]}}}. Both are written under one lock, mode
0600, atomically; keys this version does not know are kept. Unreadable is an error, never "nothing": a missing ledger is
an empty queue, but a missing marks file beside a ledger with entries is unreadable, so a lost hold never lets a merge
through."""
from __future__ import annotations

import dataclasses
import json
import os
from dataclasses import dataclass, field

from .admit import _flock
from .errors import StileError
from .machine import Placement
from .paths import paths_for
from .queue_rules import STAGES, Entry, Verdict

LOCK_S = 30.0
_TYPES = {"repo": str, "queued_by": str, "queued_at": (int, float), "text": str, "batch": int, "ask_before_merge": bool,
          "branch": str, "stage": str, "since": (int, float), "rounds": int, "serial": int, "agent": str,
          "worktree": str, "pool": str, "pr": (int, type(None)), "head": str, "start_sha": str, "merge_sha": str,
          "updated_sha": str, "queue_failures": int, "reason": str}
_REQUIRED = ("repo", "numbers", "queued_by", "queued_at", "text", "batch", "stage")


def state_dir(p: Placement) -> str:
    return paths_for(p, os.environ).state


@dataclass
class Ledger:
    entries: dict[str, Entry] = field(default_factory=dict)
    batches: int = 0
    extra: dict = field(default_factory=dict)

    def covering(self, repo: str, number: int) -> Entry | None:
        return next((e for e in self.entries.values() if e.repo == repo and number in e.numbers), None)

    def put(self, entry: Entry) -> None:
        self.entries[entry.key] = entry


def locked(folder: str):
    os.makedirs(folder, mode=0o700, exist_ok=True)
    os.close(os.open(os.path.join(folder, "queue.lock"), os.O_CREAT | os.O_WRONLY, 0o600))
    return _flock(folder, "queue.lock", LOCK_S)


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


def entry_from(d: dict) -> Entry:
    """ValueError when a field is missing or has another type."""
    if not isinstance(d, dict) or any(k not in d for k in _REQUIRED):
        raise ValueError("an entry lacks a required key")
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
    if d["stage"] not in STAGES:
        raise ValueError(f"unknown stage {d['stage']!r}")
    v = d.get("verdict")
    if v is not None:
        if not (isinstance(v, dict) and all(isinstance(v.get(k), str) for k in ("agent", "sha", "text"))
                and isinstance(v.get("land"), bool)):
            raise ValueError("verdict is not {agent, sha, text, land}")
        v = Verdict(v["agent"], v["sha"], v["text"], v["land"])
    known = {f.name for f in dataclasses.fields(Entry)} - {"extra"}
    got = {k: d[k] for k in known if k in d}
    got.update(numbers=tuple(numbers), after=tuple(after), starts=dict(starts), verdict=v)
    return Entry(**got, extra={k: x for k, x in d.items() if k not in known})


def entry_dict(e: Entry) -> dict:
    d = {f.name: getattr(e, f.name) for f in dataclasses.fields(Entry) if f.name != "extra"}
    d.update(numbers=list(e.numbers), after=list(e.after), starts=dict(e.starts),
             verdict=e.verdict and dataclasses.asdict(e.verdict))
    return {**e.extra, **d}


def load_ledger(folder: str) -> Ledger:
    path = os.path.join(folder, "queue.json")
    data = _read(path, "the queue ledger")
    if data is None:
        return Ledger()
    try:
        if not (isinstance(data, dict) and isinstance(data.get("entries"), dict) and type(data.get("batches")) is int):
            raise ValueError("not {batches, entries}")
        entries = {k: entry_from(v) for k, v in data["entries"].items()}
    except ValueError as e:
        raise StileError(f"the queue ledger {path} is damaged ({e}); fix or delete it") from e
    return Ledger(entries, data["batches"], {k: v for k, v in data.items() if k not in ("entries", "batches")})


def save_ledger(folder: str, ledger: Ledger) -> None:
    _write(os.path.join(folder, "queue.json"), {**ledger.extra, "batches": ledger.batches,
                                               "entries": {k: entry_dict(e) for k, e in ledger.entries.items()}})


def load_marks(folder: str) -> dict:
    """The whole marks file. A StileError when it cannot be read, a missing one included."""
    path = os.path.join(folder, "queue-marks.json")
    data = _read(path, "the holds and approvals file")
    ok = isinstance(data, dict) and isinstance(data.get("issues"), dict) and all(
        isinstance(m, dict) and isinstance(m.get("holds", []), list) and isinstance(m.get("approvals", []), list)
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
