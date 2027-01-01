"""Run results of `stile run --key` and `--detach` (issue 140, docs/run-class.md "Keys, results and detached runs").

One JSON record and one log per run under `<state>/run-class/results/`. A record that cannot be read or parsed is no record,
so the command runs. Every change is made under one lock and written atomically. stile never computes a key: the identity is
the caller's key, the exact argv and the repo name.
"""
from __future__ import annotations

import collections
import contextlib
import hashlib
import json
import os
import re
import secrets
import sys
import threading
import time
from collections.abc import Callable, Mapping
from datetime import datetime

from . import admit, runclass
from .errors import Refused, Usage

KEEP_COUNT = 500
KEEP_S = 7 * 86400.0
TTL_MAX_S = 7 * 86400.0
LAUNCH_GRACE_S = 60.0  # a detached record with no process yet counts as alive this long
JOIN_POLL_S = 1.0
LOG_HEAD = 256 * 1024
LOG_TAIL = 512 * 1024
LOG_FLUSH_S = 10.0  # past the head, the tail is rewritten at most this often (bytes written to disk stay bounded)
DRAIN_S = 5.0  # after the command exits: how long to wait for a process it left behind to close its output
JOINS_ENV = "STILE_RUN_JOINS"  # ids of the keyed runs this command runs inside: never joined (it would wait for itself)
LIST_LINES = 5
# A keyed run's command gets this path; a file there when it ends voids the pass (the caller's inputs changed meanwhile).
VOID_ENV = "STILE_RUN_VOID"

_KEY = re.compile(r"[A-Za-z0-9._:/=-]{1,200}")
_ID = re.compile(r"[0-9a-f]{6}")
_TTL = re.compile(r"(\d+)([smhd])")
# <run id>.<counter>.<identity digest>.json: a record that cannot be read still says whose it is and how new. The counter
# is the claim's number, and the end's once the run has finished.
_NAME = re.compile(r"([0-9a-f]{6})\.(\d+)\.([0-9a-f]{16}|none)\.json")


def check_key(key: str) -> str:
    if not _KEY.fullmatch(key):
        raise Usage("--key takes 1 to 200 of A-Z a-z 0-9 . _ : / = -")
    return key


def parse_ttl(text: str) -> float:
    m = _TTL.fullmatch(text)
    secs = int(m.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)] if m else 0
    if not 0 < secs <= TTL_MAX_S:
        raise Usage(f"--reuse-pass {text!r}: give a time such as 30m, 24h or 7d, at most 7d")
    return float(secs)


def reuse_off(environ: Mapping[str, str]) -> bool:
    return bool(environ.get("CI") or environ.get("STILE_NO_REUSE"))


def identity_of(key: str, argv: list[str], repo: str) -> str:
    return hashlib.sha256(json.dumps([key, list(argv), repo]).encode("utf-8", "surrogateescape")).hexdigest()


def worktree_top(cwd: str) -> str:
    """The nearest folder at or above `cwd` that holds `.git`, else `cwd`. No git process: the session-start hook uses it."""
    start = here = os.path.realpath(cwd)
    while True:
        if os.path.exists(os.path.join(here, ".git")):
            return here
        parent = os.path.dirname(here)
        if parent == here:
            return start
        here = parent


def stamp(t: float | None) -> str:
    return "-" if t is None else datetime.fromtimestamp(t).astimezone().strftime("%Y-%m-%dT%H:%M:%S%z")


# ---------------------------------------------------------------- records

def results_dir(state_dir: str) -> str:
    return os.path.join(state_dir, "results")


def digest_of(identity: str | None) -> str:
    return identity[:16] if identity else "none"


def entries(state_dir: str) -> dict[str, tuple[int, str, str]]:
    """{run id: (counter, identity digest, path)} of every record file, readable or not."""
    folder = results_dir(state_dir)
    found: dict[str, tuple[int, str, str]] = {}
    try:
        names = os.listdir(folder)
    except OSError:
        return found
    for n in names:
        m = _NAME.fullmatch(n)
        if m and (m[1] not in found or int(m[2]) > found[m[1]][0]):
            found[m[1]] = (int(m[2]), m[3], os.path.join(folder, n))
    return found


def record_path(state_dir: str, rid: str) -> str | None:
    entry = entries(state_dir).get(rid)
    return entry[2] if entry else None


def log_path(state_dir: str, rid: str) -> str:
    return os.path.join(results_dir(state_dir), f"{rid}.log")


def void_path(state_dir: str, rid: str) -> str:
    return os.path.join(results_dir(state_dir), f"{rid}.void")


def voided(state_dir: str, rid: str) -> bool:
    """True when the run's void file exists, or when that cannot be told."""
    try:
        os.stat(void_path(state_dir, rid))
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def private(path: str, flags: int) -> int:
    """An `open` opener: records and logs are the user's alone (logs can hold secrets)."""
    return os.open(path, flags, 0o600)


@contextlib.contextmanager
def locked(state_dir: str):
    folder = results_dir(state_dir)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    os.chmod(folder, 0o700)
    with admit._flock(results_dir(state_dir), "results.lock", 10):
        yield


_NUMBER, _OPTIONAL_INT = (int, float), (int, type(None))
# every field of a record and the types it may have; one missing or of another type makes the record corrupt
_FIELDS = {"id": str, "key": (str, type(None)), "identity": (str, type(None)), "claimed": bool, "top": str, "detached": bool,
           "read": bool, "state": str, "created": _NUMBER, "started": (*_NUMBER, type(None)),
           "ended": (*_NUMBER, type(None)), "exit_code": _OPTIONAL_INT, "stopped": bool, "reusable": bool,
           "pid": _OPTIONAL_INT, "start": _OPTIONAL_INT, "log": str, "seq": int, "done_seq": _OPTIONAL_INT}


def _read(rid: str, entry: tuple[int, str, str]) -> dict | None:
    """The record in `entry`, or None when it cannot be read, lacks a field or does not agree with its file name."""
    number, digest, path = entry
    try:
        with open(path, encoding="utf-8") as f:
            r = json.load(f)
        ok = (all(isinstance(r[name], types) for name, types in _FIELDS.items()) and r["id"] == rid
              and r["state"] in ("waiting", "running", "finished")
              and (r["state"] != "finished" or None not in (r["exit_code"], r["ended"], r["done_seq"]))
              and number == _number(r) and digest == digest_of(r["identity"]))
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return r if ok else None


def _number(rec: dict) -> int:
    return rec["done_seq"] if rec["state"] == "finished" else rec["seq"]


def load(state_dir: str, rid: str) -> dict | None:
    entry = entries(state_dir).get(rid)
    return _read(rid, entry) if entry else None


def scan(state_dir: str) -> tuple[list[dict], list[tuple[int, str, str]]]:
    """(readable records, oldest claim first: by the counter, not the clock; (counter, digest, path) of the others)."""
    good, bad = [], []
    for rid, entry in entries(state_dir).items():
        rec = _read(rid, entry)
        if rec:
            good.append(rec)
        else:
            bad.append(entry)
    return sorted(good, key=lambda r: r["seq"]), bad


def records(state_dir: str) -> list[dict]:
    return scan(state_dir)[0]


def write(state_dir: str, rec: dict) -> None:
    rid = rec["id"]
    path = os.path.join(results_dir(state_dir), f"{rid}.{_number(rec)}.{digest_of(rec['identity'])}.json")
    old = record_path(state_dir, rid)
    if old and old != path:  # renamed first: cut off here, the old content under the new name reads as unreadable
        os.replace(old, path)
    tmp = os.path.join(results_dir(state_dir), f"{rid}.{os.getpid()}.{threading.get_ident()}.tmp")
    with open(tmp, "w", encoding="utf-8", opener=private) as f:
        json.dump(rec, f)
    os.replace(tmp, path)


def next_seq(state_dir: str) -> int:
    """The next number of the counter that orders claims and ends (call under `locked`). The clock can step back; this
    cannot: without its file it goes on from the highest number any record holds."""
    path = os.path.join(results_dir(state_dir), "seq")
    try:
        with open(path, encoding="utf-8") as f:
            last = int(f.read())
    except (OSError, ValueError):
        good, bad = scan(state_dir)
        last = max([*(max(r["seq"], r["done_seq"] or 0) for r in good), *(n for n, _, _ in bad)], default=0)
    with open(f"{path}.tmp", "w", encoding="utf-8", opener=private) as f:
        f.write(str(last + 1))
    os.replace(f"{path}.tmp", path)
    return last + 1


def alive(rec: dict, *, now: float, start_fn: Callable[[int], int | None] | None = None) -> bool:
    if rec.get("pid") is None:
        return 0 <= now - rec["created"] < LAUNCH_GRACE_S
    return rec.get("start") is not None and (start_fn or runclass.process_start)(rec["pid"]) == rec["start"]


def state_of(rec: dict, *, now: float | None = None, start_fn: Callable[[int], int | None] | None = None) -> str:
    """waiting, running, finished or lost (not finished and its process is gone)."""
    if rec["state"] == "finished" or alive(rec, now=time.time() if now is None else now, start_fn=start_fn):
        return rec["state"]
    return "lost"


def remove(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def evict(state_dir: str, now: float) -> None:
    """Keep the newest KEEP_COUNT records, none older than KEEP_S. A run that is still going is never evicted."""
    folder = results_dir(state_dir)
    found = entries(state_dir)
    ages: dict[str, float] = {}
    order: dict[str, int] = {}
    loaded: dict[str, dict | None] = {}
    for n in os.listdir(folder):
        rid = n.split(".", 1)[0]
        path = os.path.join(folder, n)
        if not _ID.fullmatch(rid) or (n.endswith(".json") and not _NAME.fullmatch(n)):
            if n.endswith((".json", ".tmp")):  # a name that cannot be read goes by age alone
                with contextlib.suppress(OSError):
                    if now - os.path.getmtime(path) > KEEP_S:
                        remove(path)
            continue
        if rid not in loaded:
            loaded[rid] = _read(rid, found[rid]) if rid in found else None
        rec = loaded[rid]
        if rec and rec["state"] != "finished" and alive(rec, now=now):
            continue
        try:
            t = (rec.get("ended") or rec["created"]) if rec else os.path.getmtime(path)
        except OSError:
            continue
        ages[rid] = max(t, ages.get(rid, 0.0))
        order[rid] = found[rid][0] if rid in found else 0
    newest = sorted(ages, key=lambda rid: (order[rid], ages[rid]), reverse=True)
    gone = {rid for i, rid in enumerate(newest) if i >= KEEP_COUNT - 1 or now - ages[rid] > KEEP_S}
    for n in os.listdir(folder):
        if n.split(".", 1)[0] in gone:
            remove(os.path.join(folder, n))


def create(state_dir: str, *, key: str | None, identity: str | None, claimed: bool, top: str, detached: bool,
           now: float, pid: int | None) -> dict:
    """A new waiting record (call under `locked`)."""
    evict(state_dir, now)
    rid = secrets.token_hex(3)
    while rid in entries(state_dir):
        rid = secrets.token_hex(3)
    rec = {"id": rid, "key": key, "identity": identity, "claimed": claimed, "top": top, "detached": detached,
           "read": False, "state": "waiting", "created": now, "started": None, "ended": None, "exit_code": None,
           "stopped": False, "reusable": False, "pid": pid, "start": None if pid is None else runclass.process_start(pid),
           "log": log_path(state_dir, rid), "seq": next_seq(state_dir), "done_seq": None}
    remove(void_path(state_dir, rid))
    write(state_dir, rec)
    return rec


def update(state_dir: str, rid: str, *, only_waiting: bool = False, **fields) -> None:
    """Change a record. Never a reason to fail the run: an error is reported and the record is left (it then reads as lost)."""
    try:
        with locked(state_dir):
            rec = load(state_dir, rid)
            if not rec:
                entry = entries(state_dir).get(rid)
                if entry and fields.get("state") == "finished":  # damaged: its name still has to say when it ended
                    name = f"{rid}.{next_seq(state_dir)}.{entry[1]}.json"
                    os.replace(entry[2], os.path.join(results_dir(state_dir), name))
                return
            if only_waiting and rec["state"] != "waiting":
                return
            if "pid" in fields:
                fields["start"] = runclass.process_start(fields["pid"])
            if fields.get("state") == "finished":
                fields["done_seq"] = next_seq(state_dir)
            write(state_dir, {**rec, **fields})
    except (OSError, admit.LockBusy) as e:
        print(f"stile run: result not recorded: {e}", file=sys.stderr)


def void(state_dir: str, rid: str) -> None:
    """Void run `rid`: its result is not a pass to reuse."""
    touch_outer({VOID_ENV: void_path(state_dir, rid)})


def finish(state_dir: str, rid: str, code: int, *, stopped: bool = False) -> None:
    update(state_dir, rid, state="finished", exit_code=code, stopped=stopped, reusable=not stopped and not voided(state_dir, rid),
           ended=time.time())


def void_outer(state_dir: str, rid: str, environ: Mapping[str, str]) -> None:
    """An inner run voids the keyed run it is inside unless its own record shows a whole run: ended, not stopped, not voided.
    That one's pass covers what this one checked."""
    rec = load(state_dir, rid)
    if not rec or rec["state"] != "finished" or rec["stopped"] or voided(state_dir, rid):
        touch_outer(environ)


# ---------------------------------------------------------------- reuse, join or run

def clean_pass(state_dir: str, rec: dict) -> bool:
    """Exit 0, not stopped and not voided, judged now: a void file that appeared after the end still counts."""
    return (rec["state"] == "finished" and rec["reusable"] and rec["exit_code"] == 0 and not rec["stopped"]
            and not voided(state_dir, rec["id"]))


def outdone(state_dir: str, rec: dict, *, now: float, start_fn: Callable[[int], int | None] | None = None) -> bool:
    """True when another record of this run's identity cannot be shown to be older than it: one unreadable or ended without
    a pass after this one was claimed, or one claimed later that was lost."""
    good, bad = scan(state_dir)
    digest = digest_of(rec["identity"])
    if any(d == digest and number > rec["seq"] for number, d, _ in bad):
        return True
    for r in good:
        if r["identity"] != rec["identity"] or not r["claimed"] or r["id"] == rec["id"]:
            continue
        if r["state"] == "finished":
            if not clean_pass(state_dir, r) and r["done_seq"] > rec["seq"]:
                return True
        elif r["seq"] > rec["seq"] and not alive(r, now=now, start_fn=start_fn):
            return True
    return False


def reusable_pass(state_dir: str, identity: str, ttl: float, *, now: float,
                  start_fn: Callable[[int], int | None] | None = None) -> dict | None:
    """The newest pass of this identity, or None when it is too old or outdone."""
    last = next((r for r in reversed(records(state_dir))
                 if r["identity"] == identity and r["claimed"] and clean_pass(state_dir, r)), None)
    if not last or not 0 <= now - last["ended"] < ttl or outdone(state_dir, last, now=now, start_fn=start_fn):
        return None
    return last


def touch_outer(environ: Mapping[str, str]) -> None:
    """Void the keyed run this process is inside, if there is one."""
    outer = environ.get(VOID_ENV)
    if outer:
        try:
            with open(outer, "a", encoding="utf-8"):
                pass
        except OSError as e:
            print(f"stile run: the run could not be voided: {e}", file=sys.stderr)


def _reread(state_dir: str, rec: dict) -> dict | None:
    """The record now, read under the lock so a rename by its writer is not seen half done."""
    try:
        with locked(state_dir):
            return load(state_dir, rec["id"])
    except (OSError, admit.LockBusy):
        return rec


def keyed(state_dir: str, *, key: str | None, argv: list[str], repo: str, top: str, ttl: float | None,
          run: Callable[[str | None], int], environ: Mapping[str, str], rid: str | None = None,
          note: Callable[[str, dict], None] = lambda how, rec: None, warn: Callable[[str], None] | None = None,
          now: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep,
          start_fn: Callable[[int], int | None] | None = None) -> tuple[int, str, str | None]:
    """Reuse a pass, join a running identical run, or claim the identity and call `run(record id)`. Returns (exit code,
    "run"|"reused"|"joined", record id). The choice and the claim are one step under the lock, so starters at the same
    moment start one run. `rid` is the record a detached run already has. Reuse and joining need `ttl`."""
    warn = warn or (lambda s: print(s, file=sys.stderr))
    identity = identity_of(key, argv, repo) if key else None
    reuse = bool(identity and ttl) and not reuse_off(environ)
    skip = {rid, *environ.get(JOINS_ENV, "").split(",")}
    while True:
        other = None
        how = "run"
        try:
            with locked(state_dir):
                if reuse:
                    last = reusable_pass(state_dir, identity, ttl, now=now(), start_fn=start_fn)
                    if last:
                        other, how = last, "reused"
                    else:
                        live = [r for r in records(state_dir) if r["identity"] == identity and r["claimed"]
                                and r["state"] != "finished" and r["id"] not in skip and alive(r, now=now(), start_fn=start_fn)]
                        if live:
                            other, how = live[-1], "joined"
                if how == "run":
                    if rid is None:
                        rid = create(state_dir, key=key, identity=identity, claimed=True, top=top, detached=False,
                                     now=now(), pid=os.getpid())["id"]
                    else:
                        rec = load(state_dir, rid)
                        if rec:
                            write(state_dir, {**rec, "claimed": True, "pid": os.getpid(), "seq": next_seq(state_dir),
                                              "start": runclass.process_start(os.getpid())})
        except (OSError, admit.LockBusy) as e:
            warn(f"stile run: results unavailable, running without one: {e}")
            try:
                return run(None), "run", None
            finally:
                touch_outer(environ)  # with no record, nothing shows this run was whole
        if other is None:
            try:
                return run(rid), "run", rid
            finally:
                void_outer(state_dir, rid, environ)
        note(how, other)
        while other and other["state"] != "finished" and alive(other, now=now(), start_fn=start_fn):
            sleep(JOIN_POLL_S)
            other = _reread(state_dir, other)
        if other and other["state"] != "finished":  # it may have finished between the read and the liveness check
            other = _reread(state_dir, other)
        # the one gate for a result that another run made: whole, and a pass only if a later call could reuse it
        if other and other["state"] == "finished" and (
                not other["reusable"] or voided(state_dir, other["id"])
                or (other["exit_code"] == 0 and outdone(state_dir, other, now=now(), start_fn=start_fn))):
            warn("stile run: the result of the other run cannot be shown to be whole and current; running the command")
            continue
        if other and other["state"] == "finished":
            if rid:  # the detached caller's own record gets the answer
                update(state_dir, rid, state="finished", exit_code=other["exit_code"], reusable=True, ended=now(),
                       log=other["log"])
            return other["exit_code"], how, rid or other["id"]
        warn("stile run: the run that was joined ended without a result")


# ---------------------------------------------------------------- the log

class Log:
    """A run's output, at most about LOG_HEAD + LOG_TAIL bytes: the head is written as it comes, after that only the last
    LOG_TAIL bytes are kept and rewritten behind the head."""

    def __init__(self, path: str, clock: Callable[[], float] = time.monotonic) -> None:
        self.f = open(path, "wb", opener=private)
        self.clock = clock
        self.head = 0
        self.tail: collections.deque[bytes] = collections.deque()
        self.size = 0  # bytes in tail
        self.dropped = 0
        self.flushed = clock()
        self.lock = threading.Lock()

    def write(self, data: bytes) -> None:
        with self.lock:
            if self.f.closed:
                return
            room = max(0, LOG_HEAD - self.head)
            if room:
                self.f.write(data[:room])
                self.f.flush()
                self.head += len(data[:room])
                data = data[room:]
            if data:
                self.tail.append(data)
                self.size += len(data)
                while self.size > LOG_TAIL:
                    cut = min(self.size - LOG_TAIL, len(self.tail[0]))
                    if cut == len(self.tail[0]):
                        self.tail.popleft()
                    else:
                        self.tail[0] = self.tail[0][cut:]
                    self.size -= cut
                    self.dropped += cut
                if self.clock() - self.flushed >= LOG_FLUSH_S:
                    self._flush_tail()

    def _flush_tail(self) -> None:
        self.f.seek(self.head)
        if self.dropped:
            self.f.write(f"\n... {self.dropped} bytes left out ...\n".encode())
        self.f.write(b"".join(self.tail))
        self.f.truncate()
        self.f.flush()
        self.flushed = self.clock()

    def close(self) -> None:
        with self.lock:
            if not self.f.closed:
                if self.tail:
                    self._flush_tail()
                self.f.close()


class Tee:
    """Copy a child's piped stdout and stderr to this process's own and to the log. A reader that goes away (the caller
    died) does not stop the copy into the log."""

    def __init__(self, child, path: str) -> None:
        try:
            self.log: Log | None = Log(path)
        except OSError as e:
            print(f"stile run: no log: {e}", file=sys.stderr)
            self.log = None
        self.threads = []
        for pipe, out in ((getattr(child, "stdout", None), 1), (getattr(child, "stderr", None), 2)):
            if pipe is not None:
                t = threading.Thread(target=self._pump, args=(pipe, out), daemon=True)
                t.start()
                self.threads.append(t)

    def _pump(self, pipe, out: int) -> None:
        passing = True
        while True:
            try:
                data = os.read(pipe.fileno(), 65536)
            except (OSError, ValueError):
                return
            if not data:
                return
            if self.log:
                try:
                    self.log.write(data)
                except OSError:
                    self.log = None
            view = memoryview(data)
            while passing and view:
                try:
                    view = view[os.write(out, view):]
                except OSError:
                    passing = False

    def close(self) -> None:
        end = time.monotonic() + DRAIN_S
        for t in self.threads:
            t.join(max(0.0, end - time.monotonic()))
        if self.log:
            with contextlib.suppress(OSError):
                self.log.close()


# ---------------------------------------------------------------- reading

def find(state_dir: str, what: str) -> dict | None:
    """The record with this run id, else the newest one with this key (call under `locked`)."""
    if _ID.fullmatch(what):
        rec = load(state_dir, what)
        if rec:
            return rec
    good, bad = scan(state_dir)
    rec = next((r for r in reversed(good) if r["key"] == what), None)
    newer = rec and next((path for number, _, path in bad if number > rec["seq"]), None)
    if newer:  # it may be this key's newest run: an older result must not stand in for it
        raise Refused(f"{newer} cannot be read and may be newer than run {rec['id']} of this key; "
                      f"`stile result {rec['id']}` shows that one")
    return rec


def unread_lines(state_dir: str, cwd: str) -> list[str]:
    """At most LIST_LINES lines: detached runs started in the worktree of `cwd` that are running, or finished or lost and unread."""
    top = worktree_top(cwd)
    lines = []
    for r in reversed(records(state_dir)):
        if not r.get("detached") or r.get("top") != top:
            continue
        state = state_of(r)
        if state in ("finished", "lost") and r["read"]:
            continue
        code = f" exit={r['exit_code']}" if state == "finished" else ""
        key = f" key={r['key']}" if r.get("key") else ""
        lines.append(f"- detached run {r['id']} {state}{code}{key}: `stile result {r['id']}`")
    if len(lines) > LIST_LINES:
        lines[LIST_LINES - 1:] = [f"- and {len(lines) - LIST_LINES + 1} more detached runs"]
    return lines
