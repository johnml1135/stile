"""The admit queue (issues 35, 106). An asker refused for CPU pressure holds a ticket (its arrival time); while an older
ticket waits for the same reason a newcomer is not admitted ahead of it, so a small ask cannot keep slipping in at every
pressure dip. There is no age ramp: pressure (PSI) is a measured stall, not a forecast of jobs, so nothing needs relaxing
and an old ticket is simply first in line. The store is a few small files."""
from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass

TICKET_GRACE_S = 60.0  # a ticket whose process is gone and that has not asked again for this long is dropped
TICKET_TTL_S = 600.0  # a ticket that has not asked again for this long is dropped, its process alive or not
TICKET_PREFIX = "wait."
WHY_CPU = "cpu_pressure"  # the ticket was written for a CPU-pressure refusal


@dataclass(frozen=True, slots=True)
class Ticket:
    key: str  # who is waiting, stable across a fresh shell per poll
    pid: int  # the latest caller seen
    jobs: int
    time: float  # arrival: the first refusal
    seen: float  # the latest ask
    kind: str = "plain"
    why: str = ""  # what the asker waits for: WHY_CPU, or "" for anything else (jobs cap)

    def to_json(self) -> dict:
        return asdict(self)


def head_of(others: Iterable[Ticket], mine: Ticket | None) -> Ticket | None:
    """The oldest ticket older than `mine` (any, when `mine` is None): who this asker must leave room for."""
    older = [t for t in others if mine is None or (t.time, t.key) < (mine.time, mine.key)]
    return min(older, key=lambda t: (t.time, t.key), default=None)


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
