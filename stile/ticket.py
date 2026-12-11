"""The admit load gate's queue (issue 35). A refused asker holds a ticket (its arrival time); newcomers pass only if they
fit with the oldest live ticket's jobs added, so a small ask cannot keep slipping in ahead of a big one. A ticket judged
by the plain rule after WAIT_RELAX_S cannot wait forever behind load that never asks. A grant counts toward the load
until it shows in load1. The rules here are pure (the replay tool runs them too); the store is a few small files."""
from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass

LOAD_LAG_S = 60.0  # a started build shows in the 1-minute load about this long after the grant
WAIT_RELAX_S = 300.0  # after waiting this long the head ticket is judged by the plain rule: load1 <= ceiling, own jobs not added
FLOOR = 0.0  # the least share of its jobs a waiting asker is judged by
RAMP = True  # the asker's own jobs count for less as it waits, reaching nothing at WAIT_RELAX_S
RESERVE_AFTER_S = 0.0  # a head ticket reserves room for its jobs only after waiting this long
TICKET_GRACE_S = 60.0  # a ticket whose process is gone and that has not asked again for this long is dropped
TICKET_TTL_S = 600.0  # a ticket that has not asked again for this long is dropped, its process alive or not
TICKET_PREFIX = "wait."
GRANTS_FILE = "recent-grants.json"


@dataclass(frozen=True, slots=True)
class Ticket:
    key: str  # who is waiting, stable across a fresh shell per poll
    pid: int  # the latest caller seen
    jobs: int
    time: float  # arrival: the first refusal
    seen: float  # the latest ask
    kind: str = "plain"

    def to_json(self) -> dict:
        return asdict(self)


def unshown_jobs(grants: Iterable[tuple[float, int]], now: float, lag: float = LOAD_LAG_S) -> float:
    """Jobs granted but not yet in load1: each counts in full at the grant and fades to nothing over `lag` seconds."""
    return sum(j * (1.0 - (now - t) / lag) for t, j in grants if 0 <= now - t < lag)


def head_of(others: Iterable[Ticket], mine: Ticket | None) -> Ticket | None:
    """The oldest ticket older than `mine` (any, when `mine` is None): who this asker must leave room for."""
    older = [t for t in others if mine is None or (t.time, t.key) < (mine.time, mine.key)]
    return min(older, key=lambda t: (t.time, t.key), default=None)


def _owed(jobs: float, t: Ticket | None, now: float, relax: float, ramp: bool) -> float:
    """What `jobs` count for after waiting: in full when new, nothing at `relax` seconds (today's rule). A step at `relax`,
    or a straight ramp down to it when `ramp`."""
    if t is None or relax <= 0:
        return jobs
    age = max(now - t.time, 0.0)  # a clock stepped back must not make a ticket count for more than its jobs
    return jobs * min(max(1.0 - age / relax, FLOOR), 1.0) if ramp else (0.0 if age >= relax else jobs)


def load_room(jobs: float, mine: Ticket | None, head: Ticket | None, now: float, *, reserve_after: float = RESERVE_AFTER_S,
              relax: float = WAIT_RELAX_S, ramp: bool = RAMP) -> float:
    """Jobs the load must have room for: this asker's own, which count less the longer it has waited and not at all after
    `relax` seconds, plus the head ticket's (counted the same way) once that has waited `reserve_after` seconds."""
    own = _owed(jobs, mine, now, relax, ramp)
    if head is not None and now - head.time >= reserve_after:
        return own + _owed(head.jobs, head, now, relax, ramp)
    return own


def need_text(ceiling: float, room: float) -> str:
    return f"needs load <= {max(ceiling - room, 0):g}"


def alive(t: Ticket, now: float, pid_alive: Callable[[int], bool]) -> bool:
    quiet = now - t.seen
    return quiet < TICKET_TTL_S and (quiet < TICKET_GRACE_S or pid_alive(t.pid))


def _path(d: str, key: str) -> str:
    return os.path.join(d, f"{TICKET_PREFIX}{key}.json")


def read_tickets(d: str, now: float, pid_alive: Callable[[int], bool], *, prune: bool = True) -> list[Ticket]:
    """The live tickets; dead and unreadable ones are removed."""
    out = []
    try:
        names = sorted(n for n in os.listdir(d) if n.startswith(TICKET_PREFIX) and n.endswith(".json"))
    except OSError:
        return []
    for n in names:
        path = os.path.join(d, n)
        try:
            with open(path, encoding="utf-8") as f:
                t = Ticket(**json.load(f))
            ok = alive(t, now, pid_alive)
        except (OSError, ValueError, TypeError):
            ok, t = False, None
        if ok:
            out.append(t)
        elif prune:
            try:
                os.remove(path)
            except OSError:
                pass
    return out


def write_ticket(d: str, t: Ticket) -> None:
    os.makedirs(d, exist_ok=True)
    path = _path(d, t.key)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(t.to_json(), f)
    os.replace(tmp, path)


def drop_ticket(d: str, key: str) -> None:
    try:
        os.remove(_path(d, key))
    except OSError:
        pass


def read_grants(d: str, now: float, *, exclude_key: str | None = None, lag: float = LOAD_LAG_S) -> list[tuple[float, int, str]]:
    """Grants (time, jobs, key) younger than `lag`, from every path that grants (lease, plain, seed, release blocker)."""
    try:
        with open(os.path.join(d, GRANTS_FILE), encoding="utf-8") as f:
            rows = json.load(f)
        return [(float(t), int(j), str(k)) for t, j, k in rows if 0 <= now - float(t) < lag and k != exclude_key]
    except (OSError, ValueError, TypeError):
        return []


def record_grant(d: str, now: float, jobs: int, key: str, *, lag: float = LOAD_LAG_S) -> None:
    rows = [r for r in read_grants(d, now, lag=lag) if r[2] != key] + [(now, jobs, key)]
    path = os.path.join(d, GRANTS_FILE)
    tmp = f"{path}.{os.getpid()}.tmp"
    os.makedirs(d, exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(rows, f)
    os.replace(tmp, path)
