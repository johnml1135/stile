"""`stile agents adopt`: move a live herdr server and every pane's process tree out of the root-level /non-systemd cgroup
into transient scopes under stile-agents.slice (ADR 0012, issue 99).

Why: CPUWeight orders siblings inside one parent only. herdr and its panes started from a WSL interop shell sit in
`/non-systemd`, a sibling of user.slice at equal weight, so no stile slice can protect them from background work until
they live inside the user manager. `/non-systemd` is root-owned, so the move goes through the user manager's D-Bus: it
may attach same-uid processes to a transient unit without root (tested 2026-12-14 on a harmless sleep).

The call sequence per target (the server, then each pane):
  1. scan /proc: the server's descendants, grouped by the HERDR_PANE_ID in their environment, plus any orphan that kept
     the pane's id and the pane's HERDR_SOCKET_PATH (so another server's panes are never touched);
  2. StartTransientUnit(<unit>.scope, "fail", [PIDs, Slice, Description, KillMode, OOMPolicy]) with the target's pids,
     parent first; when the scope already exists, AttachProcessesToUnit for the pids not yet in it;
  3. rescan and attach stragglers (a fork that raced the walk) until a pass finds nothing, at most MAX_PASSES.
It reports per target the pids moved and the pids left behind, and is idempotent: a pid already in its scope is skipped.

Safety of the scopes. They are the pane's only cgroup, so stopping one must not kill the pane. Properties set at creation:
KillMode=none (stopping the scope sends no signal, the processes outlive it) and OOMPolicy=continue (a memory kill in the
scope is not escalated to the whole scope). Remaining risks, also in docs/agent-slices.md: stopping the USER MANAGER
(`systemctl stop user@<uid>`, a logout without linger, a WSL shutdown) kills every scope's processes; and
`systemctl --user kill pane-*.scope` still signals. stile install and heal never stop, restart or reset a scope (they
manage unit FILES only; install does `daemon-reload`, which leaves running scopes alone).

Memory limit (issue 163). Every `--apply` pass also sets MemoryMax (the machine file's `pane_memory_max`, 12G by default) and
MemorySwapMax on each active `pane-*.scope` under stile-agents.slice that does not have them, guard scopes included, with
`set-property --runtime`: nothing is restarted or moved. It is set on live scopes only, never at creation, so a refusal can
never stop a pane from starting. The herdr server's scope is never limited.
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field

from . import spawn
from .errors import Refused, Usage
from .machine import Machine, Placement
from .slices import AGENTS_SLICE, GIB
from .units import BUILTIN_OWNER, Unit

MAX_PASSES = 5
PANE_PATTERN = "pane-*.scope"
# Swap a limited pane may use. Not unlimited, or a runaway would fill all of swap before the kill; not 0, or idle claude
# sessions could never be paged out again. Idle panes on this machine held up to 0.6 GB of swap (2026-12-22).
PANE_SWAP_MAX = 2 * GIB
_SHOW = ("Id", "ActiveState", "ActiveEnterTimestampMonotonic", "Slice", "ControlGroup", "MemoryMax", "MemorySwapMax")
YOUNG_SCOPE_S = 300  # D-S3 gives the timer this long to limit a new scope
PANE_SHOW_ARGS = ["show", PANE_PATTERN, *(x for name in _SHOW for x in ("-p", name))]
SERVER_UNIT = "herdr-server.scope"
NON_SYSTEMD = "/non-systemd"
_UNIT_CHARS = re.compile(r"[^A-Za-z0-9_.-]")


def pane_unit(pane_id: str) -> str:
    """`w4:p3` -> `pane-w4-p3.scope` (a colon is legal in a unit name but awkward in cgroup paths and metric labels)."""
    return f"pane-{_UNIT_CHARS.sub('-', pane_id)}.scope"


# ---- /proc ---------------------------------------------------------------------------------------------------

class ProcReader:
    """Plain /proc reads. The tests substitute a fake with the same methods; every method answers None for a process
    that is gone or unreadable (another uid, a kernel thread)."""

    def __init__(self, root: str = "/proc") -> None:
        self.root = root

    def pids(self) -> list[int]:
        return sorted(int(n) for n in os.listdir(self.root) if n.isdigit())

    def _read(self, pid: int, name: str) -> bytes | None:
        try:
            with open(f"{self.root}/{pid}/{name}", "rb") as f:
                return f.read()
        except OSError:
            return None

    def ppid(self, pid: int) -> int | None:
        raw = self._read(pid, "stat")
        if raw is None:
            return None
        try:
            return int(raw.decode("utf-8", "replace").rsplit(")", 1)[1].split()[1])
        except (IndexError, ValueError):
            return None

    def comm(self, pid: int) -> str | None:
        raw = self._read(pid, "comm")
        return raw.decode("utf-8", "replace").strip() if raw is not None else None

    def argv(self, pid: int) -> list[str] | None:
        raw = self._read(pid, "cmdline")
        return raw.decode("utf-8", "replace").rstrip("\0").split("\0") if raw is not None else None

    def environ(self, pid: int) -> dict[str, str] | None:
        raw = self._read(pid, "environ")
        if raw is None:
            return None
        return dict(kv.split("=", 1) for kv in raw.decode("utf-8", "replace").split("\0") if "=" in kv)

    def cgroup(self, pid: int) -> str | None:
        """The unified-hierarchy path ("/non-systemd", "/user.slice/.../pane-w4-p3.scope")."""
        raw = self._read(pid, "cgroup")
        if raw is None:
            return None
        for line in raw.decode("utf-8", "replace").splitlines():
            if line.startswith("0::"):
                return line[3:]
        return None


def is_server(argv: list[str] | None) -> bool:
    """`herdr server` (also `herdr --session x server`): argv[0] is herdr and a bare `server` word follows."""
    return bool(argv) and os.path.basename(argv[0]) == "herdr" and "server" in argv[1:]


def find_servers(rd) -> list[int]:
    return [pid for pid in rd.pids() if is_server(rd.argv(pid))]


# ---- the scan ------------------------------------------------------------------------------------------------

@dataclass(slots=True)
class Target:
    unit: str  # herdr-server.scope or pane-<id>.scope
    label: str  # "server" or the pane id
    pids: list[int] = field(default_factory=list)  # parent first
    pane_id: str | None = None


def _descendants(children: dict[int, list[int]], root: int) -> list[int]:
    out, todo = [], [root]
    while todo:
        pid = todo.pop(0)
        out.append(pid)
        todo.extend(children.get(pid, ()))
    return out


def nested_servers(rd, server_pid: int) -> list[int]:
    """herdr servers started inside the named server's panes (a nested session). Their trees are not this server's: scan
    leaves them out, and the report lists them apart."""
    children: dict[int, list[int]] = defaultdict(list)
    for pid in rd.pids():
        pp = rd.ppid(pid)
        if pp is not None:
            children[pp].append(pid)
    return [pid for pid in _descendants(children, server_pid)[1:] if is_server(rd.argv(pid))]


def scan(rd, server_pid: int) -> list[Target]:
    """The server and one target per pane, from a single pass over /proc. Pids are ordered parents first (breadth first),
    so the first pid moved is the one whose later forks inherit the new scope.

    Only pids that are still where herdr put them are targets: in /non-systemd, in the server's own cgroup, or already in
    their target scope. A descendant in any other scope (a `stile run` job, a background-class job, a guarded shell in its
    own pane-<id>-<pid>.scope) keeps its cgroup and its priority class. A nested herdr server's tree is left out."""
    children: dict[int, list[int]] = defaultdict(list)
    env: dict[int, dict[str, str]] = {}
    for pid in rd.pids():
        pp = rd.ppid(pid)
        if pp is not None:
            children[pp].append(pid)
        e = rd.environ(pid)
        if e is not None:
            env[pid] = e
    tree = _descendants(children, server_pid)
    skip: set[int] = set()
    for inner in nested_servers(rd, server_pid):
        skip.update(_descendants(children, inner))
    tree = [x for x in tree if x not in skip]
    in_tree = set(tree)
    home = {NON_SYSTEMD, rd.cgroup(server_pid)}

    def mine(pid: int, unit: str) -> bool:
        return rd.cgroup(pid) in home or in_scope(rd, pid, unit)

    panes: dict[str, list[int]] = {}
    sockets: dict[str, str] = {}
    for pid in tree[1:]:
        e = env.get(pid, {})
        pane = e.get("HERDR_PANE_ID")
        if pane and pane not in panes:  # the first process carrying an id is the pane's root (breadth first)
            panes[pane] = []
            sockets[pane] = e.get("HERDR_SOCKET_PATH", "")
    owned: set[int] = set()
    for pane, _ in list(panes.items()):
        roots = [pid for pid in tree[1:] if env.get(pid, {}).get("HERDR_PANE_ID") == pane
                 and env.get(rd.ppid(pid) or -1, {}).get("HERDR_PANE_ID") != pane]
        members: list[int] = []
        for root in roots:
            members += [x for x in _descendants(children, root) if x not in members]
        # an orphan re-parented away from the server keeps its pane id and the pane's own socket path
        for pid, e in env.items():
            if (pid not in in_tree and pid not in members and e.get("HERDR_PANE_ID") == pane
                    and sockets[pane] and e.get("HERDR_SOCKET_PATH") == sockets[pane]):
                members += [x for x in _descendants(children, pid) if x not in members]
        members = [x for x in members if x not in skip]
        panes[pane] = members
        owned.update(members)  # claimed even when left where they are: they are not the server's
    targets = [Target(SERVER_UNIT, "server", [server_pid] + [x for x in tree[1:] if x not in owned and mine(x, SERVER_UNIT)])]
    targets += [Target(pane_unit(pane), pane, [x for x in pids if mine(x, pane_unit(pane))], pane)
                for pane, pids in sorted(panes.items())]
    return targets


# ---- the D-Bus calls -----------------------------------------------------------------------------------------

class Bus:
    """The two Manager calls, through `busctl --user` (no Python D-Bus binding is needed or assumed). A fake with the
    same three methods stands in for it in the tests. Raises Refused with busctl's own message on a failed call."""

    def __init__(self, run: Callable = subprocess.run, cgroup_root: str = "/sys/fs/cgroup") -> None:
        self.run = run
        self.cgroup_root = cgroup_root

    def _call(self, member: str, sig: str, *args: str) -> None:
        argv = ["busctl", "--user", "call", "org.freedesktop.systemd1", "/org/freedesktop/systemd1",
                "org.freedesktop.systemd1.Manager", member, sig, *args]
        r = self.run(argv, capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL, **spawn.kw())
        if r.returncode != 0:
            raise Refused(f"{member} failed: {(r.stderr or r.stdout or '').strip()[:300]}")

    def start_transient(self, unit: str, slice_: str, pids: list[int], description: str) -> None:
        props = [("PIDs", "au", [str(len(pids)), *map(str, pids)]), ("Slice", "s", [slice_]),
                 ("Description", "s", [description]), ("KillMode", "s", ["none"]), ("OOMPolicy", "s", ["continue"]),
                 ("Delegate", "b", ["true"])]
        flat = [x for name, typ, vals in props for x in (name, typ, *vals)]
        self._call("StartTransientUnit", "ssa(sv)a(sa(sv))", unit, "fail", str(len(props)), *flat, "0")

    def attach(self, unit: str, pids: list[int]) -> None:
        self._call("AttachProcessesToUnit", "ssau", unit, "", str(len(pids)), *map(str, pids))

    def is_delegated(self, unit: str) -> bool:
        """Delegate=yes on a live unit. systemd refuses to attach processes into a non-delegated scope that was created
        without it ("Process migration not available on non-delegated units"); an unreadable answer counts as not delegated."""
        argv = ["systemctl", "--user", "show", "-p", "Delegate", "--value", unit]
        r = self.run(argv, capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL, **spawn.kw())
        return r.returncode == 0 and r.stdout.strip() == "yes"

    def unit_exists(self, unit: str) -> bool:
        argv = ["busctl", "--user", "call", "org.freedesktop.systemd1", "/org/freedesktop/systemd1",
                "org.freedesktop.systemd1.Manager", "GetUnit", "s", unit]
        r = self.run(argv, capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL, **spawn.kw())
        return r.returncode == 0


    def show_scopes(self, pattern: str) -> list[dict[str, str]]:
        argv = ["systemctl", "--user", "show", pattern, *(x for name in _SHOW for x in ("-p", name))]
        r = self.run(argv, capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL, **spawn.kw())
        if r.returncode != 0:
            raise Refused(f"show {pattern} failed: {(r.stderr or r.stdout or '').strip()[:300]}")
        return parse_show(r.stdout)

    def memory_use(self, control_group: str) -> int:
        """Bytes of the cgroup that a limit cannot reclaim: anon, shmem and what is in swap (page cache can be dropped).
        Raises OSError, KeyError or ValueError when the figures cannot be read."""
        if not control_group:
            raise ValueError("the scope has no cgroup")
        base = self.cgroup_root + control_group
        with open(f"{base}/memory.stat", encoding="ascii") as f:
            stat = dict(line.split() for line in f)
        with open(f"{base}/memory.swap.current", encoding="ascii") as f:
            swapped = int(f.read())
        return int(stat["anon"]) + int(stat["shmem"]) + swapped

    def set_memory(self, unit: str, memory: str, swap: str) -> None:
        argv = ["systemctl", "--user", "set-property", "--runtime", unit, f"MemoryMax={memory}", f"MemorySwapMax={swap}"]
        r = self.run(argv, capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL, **spawn.kw())
        if r.returncode != 0:
            raise Refused(f"set-property failed: {(r.stderr or r.stdout or '').strip()[:300]}")


def parse_show(text: str) -> list[dict[str, str]]:
    """`systemctl show` of several units: one block of Key=Value lines per unit, a blank line between."""
    blocks = [dict(line.split("=", 1) for line in b.splitlines() if "=" in line) for b in text.split("\n\n")]
    return [b for b in blocks if b.get("Id")]


# ---- the memory limit ----------------------------------------------------------------------------------------

def server_cgroups(rd) -> list[str]:
    """The cgroups of the root herdr servers (a session nested in a pane is part of that pane)."""
    found = find_servers(rd)
    nested = {n for s in found for n in nested_servers(rd, s)}
    return [cg for s in found if s not in nested and (cg := rd.cgroup(s))]


def limitable(rows: list[dict[str, str]], servers: list[str], slice_: str = AGENTS_SLICE) -> list[dict[str, str]]:
    """The active scopes of `slice_` that hold no herdr server."""
    def holds_server(cg: str) -> bool:
        return bool(cg) and any(s == cg or s.startswith(cg + "/") for s in servers)
    return [r for r in rows if r.get("ActiveState") == "active" and r.get("Slice") == slice_
            and not holds_server(r.get("ControlGroup", ""))]


def limit_panes(bus, rd, limit: int | None, *, dry: bool = False, pattern: str = PANE_PATTERN,
                slice_: str = AGENTS_SLICE, swap: int = PANE_SWAP_MAX) -> dict:
    """Give every pane scope MemoryMax=`limit` and MemorySwapMax=`swap`; one that has both is not touched. With no limit
    ("off"), take away a limit stile set (told apart by its swap value). A scope that already holds more than
    `limit` + `swap`, or whose use cannot be read, is not given a new or lower limit (the kernel would kill in it at once):
    it is listed as refused and tried again on the next pass. Never raises for a refusal:
    {"want": [max, swap], "changed": [units], "refused": {unit: why}}."""
    want = ("infinity", "infinity") if limit is None else (str(limit), str(swap))
    out: dict = {"want": list(want), "changed": [], "refused": {}}
    try:
        rows = limitable(bus.show_scopes(pattern), server_cgroups(rd), slice_)
    except (Refused, OSError, subprocess.SubprocessError) as e:
        out["refused"][pattern] = str(e)
        return out
    for r in rows:
        have = (r.get("MemoryMax"), r.get("MemorySwapMax"))
        if have == want or (limit is None and (have[0] == "infinity" or have[1] != str(swap))):
            continue
        if limit is not None and (have[0] == "infinity" or limit < int(have[0] or 0) or not have[0]):
            try:
                used = bus.memory_use(r.get("ControlGroup", ""))
            except (OSError, KeyError, ValueError) as e:
                out["refused"][r["Id"]] = f"its memory use cannot be read: {e}"
                continue
            if used > limit + swap:
                out["refused"][r["Id"]] = (f"it already holds {used / GIB:.1f}G (anon, shmem and swap), more than "
                                           f"{limit / GIB:g}G + {swap / GIB:g}G of swap")
                continue
        if not dry:
            try:
                bus.set_memory(r["Id"], *want)
            except (Refused, OSError, subprocess.SubprocessError) as e:
                out["refused"][r["Id"]] = str(e)
                continue
        out["changed"].append(r["Id"])
    return out


def _size(value: str) -> str:
    return value if value == "infinity" else f"{int(value) / GIB:g}G"


def render_limits(lim: dict, *, dry: bool = False, refused: list[str] | None = None) -> str:
    """One line for the scopes changed and one warning per refusal; empty when there is nothing to say."""
    lines = []
    if lim["changed"]:
        memory, swap = map(_size, lim["want"])
        verb = "would set" if dry else "set"
        lines.append(f"{verb} MemoryMax={memory} MemorySwapMax={swap} on {len(lim['changed'])} pane scope(s): "
                     + ", ".join(lim["changed"]))
    for unit in lim["refused"] if refused is None else refused:
        lines.append(f"warning: no memory limit on {unit}: {lim['refused'][unit]}")
    return "".join(line + "\n" for line in lines)


# ---- plan and apply ------------------------------------------------------------------------------------------

def in_scope(rd, pid: int, unit: str) -> bool:
    cg = rd.cgroup(pid)
    return bool(cg) and (cg.endswith("/" + unit) or ("/" + unit + "/") in cg)


def landing_unit(bus, unit: str) -> tuple[str, bool]:
    """Where pids for `unit` can go: (scope name, scope exists). The unit itself when it does not exist or is delegated;
    otherwise the first sibling `<base>-<n>.scope` that does not exist (to be started with Delegate=yes) or exists and is
    delegated. An existing scope is never stopped or restarted: a pane's shell lives in it."""
    if not bus.unit_exists(unit):
        return unit, False
    if bus.is_delegated(unit):
        return unit, True
    base, n = unit[: -len(".scope")], 1
    while True:
        cand = f"{base}-{n}.scope"
        if not bus.unit_exists(cand):
            return cand, False
        if bus.is_delegated(cand):
            return cand, True
        n += 1


def plan(rd, server_pid: int, bus=None) -> list[dict]:
    rows = []
    for t in scan(rd, server_pid):
        todo = [pid for pid in t.pids if not in_scope(rd, pid, t.unit)]
        into = landing_unit(bus, t.unit)[0] if bus is not None and todo else t.unit
        rows.append({"unit": t.unit, "into": into, "target": t.label, "slice": AGENTS_SLICE, "pids": t.pids, "todo": todo,
                     "already": [pid for pid in t.pids if pid not in todo],
                     "from": sorted({rd.cgroup(pid) or "?" for pid in todo})})
    return rows


def _move(bus, rd, t: Target, todo: list[int]) -> tuple[str, str]:
    """Move `todo` into t.unit (or, when that scope exists without Delegate=yes, into a sibling scope); returns
    (how, unit) with how "started", "attached" or "failed". A StartTransientUnit that fails because the scope exists
    (or because one pid vanished during the call) falls back to attaching pid by pid, so one dead pid loses only itself."""
    unit, exists = landing_unit(bus, t.unit)
    if not exists:
        try:
            bus.start_transient(unit, AGENTS_SLICE, todo, f"stile agents: {t.label}")
            return "started", unit
        except Refused:
            if not bus.unit_exists(unit):  # not created at all: start with the first pid that still works
                for i, pid in enumerate(todo):
                    try:
                        bus.start_transient(unit, AGENTS_SLICE, [pid], f"stile agents: {t.label}")
                    except Refused:
                        continue
                    for rest in todo[i + 1:]:
                        try:
                            bus.attach(unit, [rest])
                        except Refused:
                            pass
                    return "started", unit
                return "failed", unit
    try:
        bus.attach(unit, todo)
    except Refused as e:
        if "non-delegated" in str(e) and unit == t.unit:  # delegation unreadable above: go sibling now
            return _move_sibling(bus, t, todo)
        for pid in todo:
            try:
                bus.attach(unit, [pid])
            except Refused:
                pass
    return "attached", unit


def _move_sibling(bus, t: Target, todo: list[int]) -> tuple[str, str]:
    base, n = t.unit[: -len(".scope")], 1
    while bus.unit_exists(f"{base}-{n}.scope"):
        n += 1
    unit = f"{base}-{n}.scope"
    try:
        bus.start_transient(unit, AGENTS_SLICE, todo, f"stile agents: {t.label}")
    except Refused:
        return "failed", unit
    return "started", unit


def _settled(rd, unit: str, pids: list[int], sleep: Callable[[float], None], tries: int = 20) -> list[int]:
    """The pids now in `unit`. StartTransientUnit returns when the job is queued, before systemd has attached the pids, so
    wait (up to tries x 0.1 s) for every live pid to show up in the scope; a pid that never does is reported by the caller."""
    for _ in range(tries):
        pending = [pid for pid in pids if rd.cgroup(pid) is not None and not in_scope(rd, pid, unit)]
        if not pending:
            break
        sleep(0.1)
    return [pid for pid in pids if in_scope(rd, pid, unit)]


def apply(rd, bus, server_pid: int, *, passes: int = MAX_PASSES, sleep: Callable[[float], None] = time.sleep) -> list[dict]:
    """Adopt the server and its panes. Per target: pids moved, pids left behind (still alive and outside the scope after
    the last pass), and how many passes it took."""
    report: dict[str, dict] = {}
    for n in range(passes):
        progress = False
        for t in scan(rd, server_pid):
            row = report.setdefault(t.unit, {"unit": t.unit, "target": t.label, "moved": [], "left_behind": [], "passes": 0,
                                             "result": "already in place"})
            todo = [pid for pid in t.pids if not in_scope(rd, pid, t.unit)]
            if not todo:
                continue
            progress = True
            row["passes"] = n + 1
            how, into = _move(bus, rd, t, todo)
            moved = _settled(rd, into, todo, sleep)
            row["moved"] += [pid for pid in moved if pid not in row["moved"]]
            row["result"] = how if into == t.unit else f"{how} sibling {into}"
            row["left_behind"] = [pid for pid in todo if pid not in moved and rd.cgroup(pid) is not None]
        if not progress:
            break
        sleep(0.2)  # a short pause, then rescan: a fork that raced the walk is in the old cgroup by now
    for t in scan(rd, server_pid):  # the final judgement from a fresh scan
        row = report.setdefault(t.unit, {"unit": t.unit, "target": t.label, "moved": [], "left_behind": [], "passes": 0,
                                         "result": "already in place"})
        row["left_behind"] = [pid for pid in t.pids if not in_scope(rd, pid, t.unit)]
    return list(report.values())


# ---- the doctor row ------------------------------------------------------------------------------------------

def outside(rd) -> dict:
    """Every herdr server and pane process still in /non-systemd: {"servers": [pid], "panes": {id: [pid]}}. The herdr
    client (a human's attached terminal) is not counted: it belongs to the terminal that runs it."""
    servers = find_servers(rd)
    panes: dict[str, list[int]] = defaultdict(list)
    srv_out = [pid for pid in servers if rd.cgroup(pid) == NON_SYSTEMD]
    for pid in rd.pids():
        if rd.cgroup(pid) != NON_SYSTEMD:
            continue
        pane = (rd.environ(pid) or {}).get("HERDR_PANE_ID")
        if pane:
            panes[pane].append(pid)
    return {"servers": srv_out, "panes": dict(sorted(panes.items()))}


def check_ds2(m, p, ctx):
    """D-S2: WARN while herdr or a pane process is still in /non-systemd (root-level, equal weight with all of user.slice,
    so stile's priority classes cannot order agents against builds). It becomes a FAIL after the owner-approved move."""
    from .doctor import _res
    rd = ctx.proc_reader
    if rd is None:
        return None
    found = outside(rd)
    if not found["servers"] and not found["panes"]:
        return _res("D-S2", p, "ok", "no herdr server or pane process is in /non-systemd", servers=[], panes={})
    bits = []
    if found["servers"]:
        bits.append("herdr server " + ", ".join(map(str, found["servers"])))
    if found["panes"]:
        bits.append("pane " + ", ".join(found["panes"]))
    return _res("D-S2", p, DS2_STATUS, "still in /non-systemd: " + "; ".join(bits),
                "stile agents adopt --apply (owner-scheduled; see docs/agent-slices.md)",
                servers=found["servers"], panes={k: v for k, v in found["panes"].items()})


DS2_STATUS = "warn"  # becomes "fail" once the owner-approved move is done


def check_ds3(m, p, ctx):
    """D-S3: WARN while an active pane scope lacks the memory limit the machine file asks for (issue 163)."""
    from .doctor import _res
    from .doctor_hosts import _unit_ctl
    limit = m.placements[p].pane_memory_max
    if limit is None:
        return _res("D-S3", p, "ok", "the pane memory limit is off (pane_memory_max)")
    out = _unit_ctl(ctx, Unit(PANE_PATTERN, BUILTIN_OWNER, "wsl-user", ""), PANE_SHOW_ARGS)
    if out is None:
        return _res("D-S3", p, "unknown", "the systemd user manager could not be reached (no user bus)",
                    "run stile doctor from a WSL shell")
    servers = server_cgroups(ctx.proc_reader) if ctx.proc_reader is not None else []
    rows = limitable(parse_show(out), servers)
    want = (str(limit), str(PANE_SWAP_MAX))
    now = time.monotonic()  # the clock of ActiveEnterTimestampMonotonic on Linux

    def young(r: dict[str, str]) -> bool:
        since = int(r.get("ActiveEnterTimestampMonotonic") or 0)
        return since > 0 and now - since / 1e6 < YOUNG_SCOPE_S
    bad = [r["Id"] for r in rows if (r.get("MemoryMax"), r.get("MemorySwapMax")) != want and not young(r)]
    if bad:
        return _res("D-S3", p, "warn", f"{len(bad)} pane scope(s) without the {_size(want[0])} memory limit: {', '.join(bad)}",
                    "stile agents adopt --apply (stile-agents-adopt.timer does it every 2 minutes)", scopes=bad)
    return _res("D-S3", p, "ok", f"{len(rows)} pane scope(s), none older than {YOUNG_SCOPE_S // 60} minutes without the "
                f"{_size(want[0])} memory limit", scopes=[])


CHECKS = [("D-S2", "wsl", check_ds2), ("D-S3", "wsl", check_ds3)]


# ---- the command ---------------------------------------------------------------------------------------------

def render_plan(rows: list[dict], server_pid: int) -> str:
    lines = [f"herdr server pid {server_pid}"]
    for r in rows:
        if r["todo"]:
            into = r.get("into", r["unit"])
            sib = f" as sibling scope {into} (Delegate=yes; {r['unit']} exists without delegation)" if into != r["unit"] else ""
            lines.append(f"  {r['unit']}: move {len(r['todo'])} pid(s) {r['todo']} from {', '.join(r['from'])} to {AGENTS_SLICE}{sib}")
        else:
            lines.append(f"  {r['unit']}: already in place ({len(r['already'])} pid(s))")
    return "\n".join(lines) + "\n"


def render_apply(rows: list[dict]) -> str:
    lines = []
    for r in rows:
        left = f", left behind {r['left_behind']}" if r["left_behind"] else ""
        lines.append(f"  {r['unit']}: {r['result']}, moved {r['moved']}{left}")
    return "\n".join(lines) + "\n"


def _record_agent_io(rd, state_dir: str | None) -> None:
    proc_root = getattr(rd, "root", None)
    if proc_root is None:
        return
    try:
        from . import metrics
        from .paths import paths_for
        metrics.write_agent_io_metrics(state_dir or paths_for("wsl", os.environ).state, proc_root=proc_root)
    except Exception:  # noqa: BLE001
        pass


def cmd_adopt(m: Machine, p: Placement, args: argparse.Namespace, *, rd=None, bus=None, state_dir: str | None = None,
              now: float | None = None) -> dict:
    if p != "wsl":
        raise Usage("stile agents adopt works on WSL only (it moves processes between cgroups)")
    rd = rd or ProcReader()
    limit = m.placements[p].pane_memory_max
    server = args.herdr_pid
    if server is None:
        found = find_servers(rd)
        if getattr(args, "auto", False):  # the timer: only the root servers count, and nothing to do is not an error
            nested = {n for s in found for n in nested_servers(rd, s)}
            found = [s for s in found if s not in nested]
            if len(found) != 1:
                text = ""
                if args.apply:  # the pane scopes are limited whether or not a server can be picked
                    text = _auto_limit_text(limit_panes(bus or Bus(), rd, limit), state_dir,
                                            time.time() if now is None else now)
                    _record_agent_io(rd, state_dir)  # last: a sampler that hangs must not stop the limits
                return {"adopt": {"server": None, "applied": False, "skipped": len(found)}, "text": text}
        if len(found) != 1:
            raise Usage(f"{len(found)} herdr servers are running ({found}); name the one to adopt with --herdr-pid")
        server = found[0]
    elif not is_server(rd.argv(server)):
        raise Usage(f"pid {server} is not a `herdr server` process")
    bus = bus or Bus()
    rows = plan(rd, server, bus)
    nested = nested_servers(rd, server)
    note = f"nested herdr server(s) {nested} and their panes are not adopted (name one with --herdr-pid)\n" if nested else ""
    if not args.apply:
        lim = limit_panes(bus, rd, limit, dry=True)
        return {"adopt": {"server": server, "applied": False, "plan": rows, "nested": nested, "limits": lim},
                "text": "dry run (use --apply to move):\n" + render_plan(rows, server) + render_limits(lim, dry=True) + note}
    done = apply(rd, bus, server)
    lim = limit_panes(bus, rd, limit)  # after the move, so a scope started by this pass is limited too
    _record_agent_io(rd, state_dir)
    left = sum(len(r["left_behind"]) for r in done)
    if getattr(args, "auto", False):
        return _auto_result(server, done, nested, lim, state_dir, time.time() if now is None else now)
    return {"adopt": {"server": server, "applied": True, "targets": done, "nested": nested, "limits": lim}, "ok": left == 0,
            **({"error": {"message": f"{left} pid(s) were left behind"}} if left else {}),
            "text": f"adopted herdr server {server}:\n" + render_apply(done) + render_limits(lim) + note}


WARN_EVERY_S = 3600


def _not_warned(keys: list[str], name: str, state_dir: str | None, now: float) -> list[str]:
    """The `keys` not warned about in the last hour (a small state file), so a chronic one does not fill the journal."""
    import json
    from .paths import paths_for
    path = os.path.join(state_dir or paths_for("wsl", os.environ).state, name)
    try:
        with open(path, encoding="utf-8") as f:
            seen = {k: float(v) for k, v in json.load(f).items()}
    except (OSError, ValueError, AttributeError):
        seen = {}
    seen = {k: v for k, v in seen.items() if now - v < WARN_EVERY_S and k in keys}  # a gone one is forgotten
    fresh = [k for k in keys if k not in seen]
    seen.update(dict.fromkeys(fresh, now))
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(seen, f)
    except OSError:
        pass
    return fresh


def _auto_limit_text(lim: dict, state_dir: str | None, now: float) -> str:
    refused = _not_warned(sorted(lim["refused"]), "agents-limit-warned.json", state_dir, now) if lim["refused"] else []
    return render_limits(lim, refused=refused)


def _auto_result(server: int, done: list[dict], nested: list[int], lim: dict, state_dir: str | None, now: float) -> dict:
    """The timer's answer: silent when nothing changed, one summary line when pids moved or limits were set, and never a
    failure. A pid that cannot be moved, or a refused limit, is warned about at most once an hour."""
    moved = sum(len(r["moved"]) for r in done)
    left = sorted({pid for r in done for pid in r["left_behind"]})
    lines = [f"adopted {moved} pid(s) into {AGENTS_SLICE} (herdr server {server})"] if moved else []
    if left:
        fresh = _not_warned([str(pid) for pid in left], "agents-adopt-warned.json", state_dir, now)
        if fresh:
            lines.append(f"warning: {len(fresh)} pid(s) could not be moved: [{', '.join(fresh)}]")
    text = "".join(line + "\n" for line in lines) + _auto_limit_text(lim, state_dir, now)
    return {"adopt": {"server": server, "applied": True, "targets": done, "nested": nested, "left_behind": left,
                      "limits": lim}, "text": text}


def configure_adopt(sub: argparse.ArgumentParser, *, add_action: bool = True) -> None:
    """The adopt options, added to the `agents` leaf (`stile agents adopt`): `--dry-run` is the leaf's own."""
    if add_action:
        sub.add_argument("action", nargs="?", choices=["adopt"], help="adopt: move the herdr server and panes into stile-agents.slice")
    sub.add_argument("--apply", action="store_true", help="with adopt: move the processes (the default is a dry run that prints the plan)")
    sub.add_argument("--auto", action="store_true", help="with adopt: for the timer; one root herdr server is adopted; none or several is a quiet no-op, output only when pids move, always exit 0")
    sub.add_argument("--herdr-pid", type=int, metavar="P", help="with adopt: the herdr server to adopt (required when more than one runs)")


# ---- the timer -----------------------------------------------------------------------------------------------

TIMER_SERVICE, TIMER = "stile-agents-adopt.service", "stile-agents-adopt.timer"


def units(stile_bin: str) -> list:
    """The re-adopt timer as declared user units, next to the slices it needs (enabled with them; the service is started
    by the timer, never enabled)."""
    from .guard import gen_shim
    return [Unit(TIMER_SERVICE, BUILTIN_OWNER, "wsl-user", gen_shim.template(TIMER_SERVICE).replace("@@STILE@@", stile_bin), enabled=False),
            Unit(TIMER, BUILTIN_OWNER, "wsl-user", gen_shim.template(TIMER))]
