"""Guard state per placement under <state>/guard/ (spec 4.7): state.json, events.jsonl, allow.jsonl, errors.log.

Writes to state.json take a lock on state.lock (fcntl.flock on L, msvcrt.locking on W). A guarded call waits at most
200 ms and, on a timeout, skips its write: the guard fails open. The controller's commands (review, block, fix) wait
longer and refuse when the lock stays busy.
"""
from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from ..errors import Refused, StileError

if TYPE_CHECKING:
    from ..machine import Placement
    from ..paths import Paths
    from .decide import Call, Verdict

GuardMode = Literal["warn", "block"]
EVENTS_MAX = 10 * 1024 * 1024
ERRORS_MAX = 1024 * 1024
DAY_S = 86400
ADMIN_LOCK_S = 5.0


@dataclass(slots=True)
class GuardState:  # mutable; guard/state.json on each placement
    mode: GuardMode = "warn"
    mode_since: float = 0.0
    agent_seconds: float = 0.0
    review_due: bool = False
    reviewed_at: float | None = None
    fixes: list[dict] = field(default_factory=list)  # {"rule", "at", "note"}
    sessions: dict[str, float] = field(default_factory=dict)  # session key -> last guarded call time

    def to_json(self) -> dict:
        return {"mode": self.mode, "mode_since": self.mode_since, "agent_seconds": self.agent_seconds,
                "review_due": self.review_due, "reviewed_at": self.reviewed_at,
                "fixes": [dict(f) for f in self.fixes], "sessions": dict(self.sessions)}

    @classmethod
    def from_json(cls, d: object) -> GuardState:
        if not isinstance(d, dict) or d.get("mode") not in ("warn", "block"):
            raise ValueError("state.json is not a guard state")
        reviewed = d.get("reviewed_at")
        sessions = d.get("sessions") or {}
        fixes = d.get("fixes") or []
        if not isinstance(sessions, dict) or not isinstance(fixes, list):
            raise ValueError("state.json has a malformed sessions or fixes field")
        return cls(mode=d["mode"], mode_since=float(d.get("mode_since") or 0.0),
                   agent_seconds=float(d.get("agent_seconds") or 0.0), review_due=bool(d.get("review_due")),
                   reviewed_at=None if reviewed is None else float(reviewed),
                   fixes=[dict(f) for f in fixes if isinstance(f, dict)],
                   sessions={str(k): float(v) for k, v in sessions.items()})


@dataclass(frozen=True, slots=True)
class GuardEvent:
    at: float
    placement: Placement
    enforcer: str
    rule: str
    action: str
    agent: bool
    argv: list[str] | None
    command: str | None
    cwd: str
    session: str | None

    def to_json(self) -> dict:
        return dataclasses.asdict(self)


@dataclass(frozen=True, slots=True)
class AllowRecord:
    at: float
    placement: Placement
    rule: str
    argv: list[str] | None
    command: str | None
    cwd: str
    user: str
    parents: list[str]
    honoured: bool  # False: an agent set it

    def to_json(self) -> dict:
        return dataclasses.asdict(self)


# ---------------------------------------------------------------- files and the lock

def guard_dir(paths: Paths) -> str:
    return os.path.join(paths.state, "guard")


def _file(paths: Paths, name: str) -> str:
    return os.path.join(guard_dir(paths), name)


def _trylock(fd: int) -> None:
    if os.name == "nt":
        import msvcrt
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock(fd: int) -> None:
    if os.name == "nt":
        import msvcrt
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_UN)


@contextlib.contextmanager
def lock(paths: Paths, timeout_s: float = 0.2) -> Iterator[bool]:
    """Hold state.lock; yields False when it could not be taken within timeout_s (or at all)."""
    try:
        os.makedirs(guard_dir(paths), exist_ok=True)
        fd = os.open(_file(paths, "state.lock"), os.O_RDWR | os.O_CREAT, 0o644)
    except OSError:
        yield False
        return
    got = False
    try:
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                _trylock(fd)
                got = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.01)
        yield got
    finally:
        if got:
            with contextlib.suppress(OSError):
                _unlock(fd)
        os.close(fd)


def _read(paths: Paths) -> GuardState | None:
    """The stored state; None when absent. Raises ValueError when it is corrupt."""
    try:
        with open(_file(paths, "state.json"), encoding="utf-8") as f:
            raw = f.read()
    except FileNotFoundError:
        return None
    try:
        return GuardState.from_json(json.loads(raw))
    except (ValueError, TypeError) as e:
        raise ValueError(str(e)) from e


def load(paths: Paths) -> GuardState:
    """The placement's guard state; warn-mode defaults when it is absent, unreadable or corrupt."""
    try:
        return _read(paths) or GuardState()
    except (OSError, ValueError):
        return GuardState()


def save(paths: Paths, s: GuardState) -> None:
    """Write state.json atomically. The caller holds the lock."""
    os.makedirs(guard_dir(paths), exist_ok=True)
    path = _file(paths, "state.json")
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(s.to_json(), f, indent=2)
        f.write("\n")
    try:
        os.replace(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        raise


# ---------------------------------------------------------------- agent time

def review_due(total_seconds: float, warn_hours: float) -> bool:
    return total_seconds >= warn_hours * 3600


def record_call(paths: Paths, call: Call, now: float, *, idle_gap_s: int = 300,
                agent_env: tuple[str, ...] | None = None, ppid: int | None = None) -> None:
    """Account an agent's guarded call toward the warn period (4.7). Never raises; skips on a busy lock."""
    from .decide import DEFAULT_AGENT_ENV, is_agent
    try:
        if not is_agent(call, agent_env or DEFAULT_AGENT_ENV):
            return
        with lock(paths) as ok:
            if not ok:
                return
            try:
                s = _read(paths) or GuardState(mode_since=now)
            except ValueError:
                return  # corrupt: leave it for the controller, never overwrite
            key = f"{call.enforcer}:{call.session or (ppid if ppid is not None else os.getppid())}"
            delta = now - s.sessions.get(key, now)
            if 0 < delta <= idle_gap_s:
                s.agent_seconds += delta
            s.sessions[key] = now
            s.sessions = {k: v for k, v in s.sessions.items() if now - v <= DAY_S}
            save(paths, s)
    except Exception:  # noqa: BLE001 - fail open
        return


# ---------------------------------------------------------------- controller transitions

def update(paths: Paths, change: Callable[[GuardState], None], *, now: float | None = None,
           timeout_s: float = ADMIN_LOCK_S) -> GuardState:
    """Apply `change` under the lock and save. Refuses when the lock stays busy or state.json is corrupt."""
    with lock(paths, timeout_s) as ok:
        if not ok:
            raise Refused(f"the guard state at {guard_dir(paths)} is busy; try again")
        try:
            s = _read(paths) or GuardState(mode_since=time.time() if now is None else now)
        except ValueError as e:
            raise StileError(f"{_file(paths, 'state.json')} is corrupt ({e}); fix or remove it") from e
        change(s)
        save(paths, s)
        return s


def create(paths: Paths, now: float) -> GuardState:
    """stile install: create state.json in warn mode when absent. An existing state is never reset."""
    return update(paths, lambda s: None, now=now)


def set_review_due(paths: Paths, due: bool) -> GuardState:
    def change(s: GuardState) -> None:
        s.review_due = due
    return update(paths, change)


def mark_reviewed(paths: Paths, now: float) -> GuardState:
    def change(s: GuardState) -> None:
        s.reviewed_at = now
    return update(paths, change, now=now)


def block(paths: Paths, now: float) -> GuardState:
    """stile guard block on this placement: refused unless the review is due and has been done."""
    def change(s: GuardState) -> None:
        if not (s.review_due and s.reviewed_at is not None):
            raise Refused("stile guard block needs a completed warn period and a review: "
                          "run stile guard status, then stile guard review")
        if s.mode != "block":
            s.mode, s.mode_since = "block", now
    return update(paths, change, now=now)


def fix(paths: Paths, rule: str, note: str, now: float) -> GuardState:
    """A false-alarm fix: back to warn, and another full warn period (with its own review) begins."""
    def change(s: GuardState) -> None:
        s.mode, s.mode_since = "warn", now
        s.agent_seconds, s.review_due, s.reviewed_at = 0.0, False, None
        s.fixes.append({"rule": rule, "at": now, "note": note})
    return update(paths, change, now=now)


# ---------------------------------------------------------------- logs

def _append(path: str, line: str, *, rotate_at: int | None, rotated: str | None) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    data = (line + "\n").encode("utf-8")
    if rotate_at is not None and rotated is not None:
        try:
            size = os.path.getsize(path)
        except OSError:
            size = 0
        if size and size + len(data) > rotate_at:
            # On W the replace fails while another process has the file open; the next append retries. Two
            # concurrent rotations on L can lose one generation. Both are acceptable for a log.
            with contextlib.suppress(OSError):
                os.replace(path, rotated)
    with open(path, "ab") as f:
        f.write(data)


def append_event(paths: Paths, event: GuardEvent) -> None:
    _append(_file(paths, "events.jsonl"), json.dumps(event.to_json()), rotate_at=EVENTS_MAX,
            rotated=_file(paths, "events.1.jsonl"))


def append_allow(paths: Paths, record: AllowRecord) -> None:
    _append(_file(paths, "allow.jsonl"), json.dumps(record.to_json()), rotate_at=None, rotated=None)


def log_error(paths: Paths, text: str, now: float | None = None) -> None:
    """Record the guard's own failure in errors.log. Never raises."""
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() if now is None else now))
    with contextlib.suppress(Exception):
        _append(_file(paths, "errors.log"), f"{stamp} {text}", rotate_at=ERRORS_MAX,
                rotated=_file(paths, "errors.1.log"))


def read_jsonl(path: str) -> list[dict]:
    out = []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                with contextlib.suppress(ValueError):
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        out.append(obj)
    except OSError:
        pass
    return out


def _parents() -> list[str]:
    """The /proc/<pid>/comm chain above this process on L; [] where there is no /proc (W)."""
    chain: list[str] = []
    pid = os.getpid()
    for _ in range(16):
        try:
            with open(f"/proc/{pid}/stat", encoding="utf-8") as f:
                stat = f.read()
            with open(f"/proc/{pid}/comm", encoding="utf-8") as f:
                chain.append(f.read().strip())
        except OSError:
            break
        pid = int(stat.rsplit(")", 1)[1].split()[1])
        if pid <= 1:
            break
    return chain[1:]


def record_verdict(paths: Paths, call: Call, verdict: Verdict, now: float, *,
                   agent_env: tuple[str, ...] | None = None) -> None:
    """Append the GuardEvents of a warn or block (one per fired rule) and the AllowRecord of a STILE_ALLOW use."""
    from .decide import DEFAULT_AGENT_ENV, is_agent
    agent = is_agent(call, agent_env or DEFAULT_AGENT_ENV)
    argv = list(call.argv) if call.argv is not None else None
    if verdict.action in ("warn", "block"):
        for rid in verdict.rules or ((verdict.rule,) if verdict.rule else ()):
            append_event(paths, GuardEvent(now, call.placement, call.enforcer, rid, verdict.action, agent, argv,
                                           call.command, call.cwd, call.session))
    if verdict.stile_allow is not None and verdict.rule:
        user = call.env.get("USER") or call.env.get("USERNAME") or os.environ.get("USER") \
            or os.environ.get("USERNAME") or ""
        append_allow(paths, AllowRecord(now, call.placement, verdict.rule, argv, call.command, call.cwd, user,
                                        _parents() if os.name != "nt" else [], verdict.stile_allow))


def status(paths: Paths, warn_hours: float, now: float) -> dict | None:
    """This placement's guard summary (doctor D-X5; `guard status` totals both placements). None when state.json
    is absent or corrupt."""
    try:
        s = _read(paths)
    except (OSError, ValueError):
        return None
    if s is None:
        return None
    allows = read_jsonl(_file(paths, "allow.jsonl"))
    refused = [a for a in allows if a.get("honoured") is False]
    week = now - 7 * DAY_S
    return {"mode": s.mode, "agent_hours": round(s.agent_seconds / 3600, 3), "warn_hours": warn_hours,
            "review_due": s.review_due or review_due(s.agent_seconds, warn_hours), "reviewed_at": s.reviewed_at,
            "allow": {"honoured": sum(1 for a in allows if a.get("honoured") is True), "refused": len(refused)},
            "unhonoured_7d": sum(1 for a in refused if isinstance(a.get("at"), (int, float)) and a["at"] >= week)}
