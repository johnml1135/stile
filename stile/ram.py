"""`stile ram`: host RAM/swap, admission gate headroom, per-pane agent usage, and top non-pane holders (WSL /proc).

Read-only. Reuses `stile.admit`'s memory and swap constants so gate status and reclaim targets never drift from
`stile run --class`. Process, cgroup, /dev/shm and `herdr` reads go through injectable helpers so tests run on every
platform without touching /proc or a live `herdr` server.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass

from . import admit, cli, cpureport, spawn
from .errors import Usage
from .machine import Machine, Placement

_MIB = 1024 ** 2
OTHER_MIN_SWAP_MB = 50.0
OTHER_MIN_RSS_MB = 500.0
OTHER_TOP_N = 8
HERDR_TIMEOUT_S = 5.0
_NON_PANE_GROUPS = ("/non-systemd", "/herdr-server.scope")
_OTHER_SLICE_MARKERS = (
    "stile-normal.slice",
    "stile-urgent.slice",
    "stile-background.slice",
    "stile-gpu.slice",
)


# ---------------------------------------------------------------- /proc & /dev/shm reader

class RamReader:
    """Plain /proc, /sys/fs/cgroup and /dev/shm reads. Tests substitute a fake with the same interface."""

    def __init__(self, proc_root: str = "/proc", cgroup_root: str = "/sys/fs/cgroup", shm_path: str = "/dev/shm") -> None:
        self.proc_root = proc_root
        self.cgroup_root = cgroup_root
        self.shm_path = shm_path

    def meminfo(self) -> str:
        with open(os.path.join(self.proc_root, "meminfo"), encoding="utf-8") as f:
            return f.read()

    def shm_usage(self) -> dict | None:
        try:
            st = os.statvfs(self.shm_path)
        except (OSError, AttributeError):
            return None
        total = st.f_blocks * st.f_frsize
        free = st.f_bavail * st.f_frsize
        used = max(0, total - free)
        return {
            "total_mb": round(total / _MIB, 1),
            "used_mb": round(used / _MIB, 1),
            "free_mb": round(free / _MIB, 1),
            "used_pct": round(100.0 * used / total, 1) if total > 0 else 0.0,
        }

    def uptime_s(self) -> float | None:
        try:
            with open(os.path.join(self.proc_root, "uptime"), encoding="utf-8") as f:
                return float(f.read().split()[0])
        except (OSError, ValueError, IndexError):
            return None

    def clk_tck(self) -> int:
        try:
            return int(os.sysconf("SC_CLK_TCK"))
        except (OSError, ValueError, AttributeError):
            return 100

    def pids(self) -> list[int]:
        try:
            return sorted(int(n) for n in os.listdir(self.proc_root) if n.isdigit())
        except OSError:
            return []

    def _read_bytes(self, pid: int, name: str) -> bytes | None:
        try:
            with open(os.path.join(self.proc_root, str(pid), name), "rb") as f:
                return f.read()
        except OSError:
            return None

    def stat_info(self, pid: int) -> tuple[str, int, int] | None:
        """(state, ppid, start_ticks) from /proc/<pid>/stat, or None when gone/unreadable."""
        raw = self._read_bytes(pid, "stat")
        if raw is None:
            return None
        try:
            rest = raw.decode("utf-8", "replace").rsplit(")", 1)[1].split()
            return rest[0], int(rest[1]), int(rest[19])
        except (IndexError, ValueError):
            return None

    def status_kb(self, pid: int) -> tuple[int, int]:
        """(rss_kb, swap_kb) from /proc/<pid>/status."""
        raw = self._read_bytes(pid, "status")
        if raw is None:
            return 0, 0
        rss_kb = 0
        swap_kb = 0
        for line in raw.decode("utf-8", "replace").splitlines():
            if line.startswith("VmRSS:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    rss_kb = int(parts[1])
            elif line.startswith("VmSwap:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    swap_kb = int(parts[1])
        return rss_kb, swap_kb

    def comm(self, pid: int) -> str | None:
        raw = self._read_bytes(pid, "comm")
        return raw.decode("utf-8", "replace").strip() if raw is not None else None

    def argv(self, pid: int) -> list[str] | None:
        raw = self._read_bytes(pid, "cmdline")
        if raw is None:
            return None
        text = raw.decode("utf-8", "replace").rstrip("\0")
        return text.split("\0") if text else []

    def cwd(self, pid: int) -> str | None:
        try:
            return os.readlink(os.path.join(self.proc_root, str(pid), "cwd"))
        except OSError:
            return None

    def environ(self, pid: int) -> dict[str, str] | None:
        raw = self._read_bytes(pid, "environ")
        if raw is None:
            return None
        return dict(kv.split("=", 1) for kv in raw.decode("utf-8", "replace").split("\0") if "=" in kv)

    def cgroup(self, pid: int) -> str | None:
        raw = self._read_bytes(pid, "cgroup")
        if raw is None:
            return None
        for line in raw.decode("utf-8", "replace").splitlines():
            if line.startswith("0::"):
                return line[3:]
        return None

    def cgroup_memory(self, cg_path: str) -> tuple[int | None, int | None]:
        """(memory.current, memory.max) in bytes for a cgroup v2 path; 'max' maps to None."""
        if not cg_path:
            return None, None
        base = self.cgroup_root + cg_path

        def read_int(name: str) -> int | None:
            try:
                with open(os.path.join(base, name), encoding="ascii") as f:
                    val = f.read().strip()
                return None if val == "max" else int(val)
            except (OSError, ValueError):
                return None

        return read_int("memory.current"), read_int("memory.max")


# ---------------------------------------------------------------- host & gate math

def _parse_host_kb(meminfo_text: str) -> dict[str, int]:
    """Extract unrounded RAM/swap kB counters from /proc/meminfo."""
    kb = admit._parse_meminfo_kb(meminfo_text)
    mem_total_kb = kb.get("MemTotal", 0)
    mem_avail_kb = kb.get("MemAvailable", 0)
    swap_total_kb = kb.get("SwapTotal", 0)
    swap_free_kb = kb.get("SwapFree", 0)
    return {
        "mem_total_kb": mem_total_kb,
        "mem_avail_kb": mem_avail_kb,
        "swap_total_kb": swap_total_kb,
        "swap_free_kb": swap_free_kb,
        "swap_used_kb": max(0, swap_total_kb - swap_free_kb),
    }


def parse_host_memory(meminfo_text: str) -> dict:
    """Parse /proc/meminfo into host RAM/swap figures in MB (rounded for display/JSON)."""
    raw = _parse_host_kb(meminfo_text)
    swap_total_kb = raw["swap_total_kb"]
    swap_used_kb = raw["swap_used_kb"]
    return {
        "mem_total_mb": round(raw["mem_total_kb"] / 1024.0, 1),
        "mem_available_mb": round(raw["mem_avail_kb"] / 1024.0, 1),
        "swap_total_mb": round(swap_total_kb / 1024.0, 1),
        "swap_free_mb": round(raw["swap_free_kb"] / 1024.0, 1),
        "swap_used_mb": round(swap_used_kb / 1024.0, 1),
        "swap_used_pct": round(100.0 * swap_used_kb / swap_total_kb, 1) if swap_total_kb > 0 else 0.0,
    }


def _mb_to_drop_strictly_below(current_mb: float, limit_mb: float) -> int:
    diff = current_mb - limit_mb
    if diff < 0:
        return 0
    return int(math.floor(diff)) + 1


def _host_to_kb(host: dict, raw_kb: dict[str, int] | None) -> dict[str, float]:
    if raw_kb is not None:
        return {k: float(v) for k, v in raw_kb.items()}
    return {
        "mem_total_kb": host["mem_total_mb"] * 1024.0,
        "mem_avail_kb": host["mem_available_mb"] * 1024.0,
        "swap_total_kb": host["swap_total_mb"] * 1024.0,
        "swap_free_kb": host["swap_free_mb"] * 1024.0,
        "swap_used_kb": host["swap_used_mb"] * 1024.0,
    }


def _eval_tier(kb: dict[str, float], reserve_mem_gb: float, swap_limit: float) -> dict:
    mem_total_kb = kb["mem_total_kb"]
    mem_avail_kb = kb["mem_avail_kb"]
    swap_total_kb = kb["swap_total_kb"]
    swap_used_kb = kb["swap_used_kb"]
    reserve_kb = reserve_mem_gb * 1024.0 * 1024.0
    short_below_kb = reserve_kb + admit.MEM_SHORT_SHARE * mem_total_kb
    mem_short = mem_total_kb > 0 and mem_avail_kb < short_below_kb

    reasons: list[str] = []
    ram_to_free_mb = 0
    swap_to_free_mb = 0

    if mem_avail_kb < reserve_kb:
        ram_to_free_mb = int(math.ceil((reserve_kb - mem_avail_kb) / 1024.0))
        reasons.append(f"RAM {mem_avail_kb / (1024 * 1024):.1f} GB free < {reserve_mem_gb:g} GB reserve")

    if mem_short and swap_total_kb > 0:
        frac = swap_used_kb / swap_total_kb
        if frac >= swap_limit:
            swap_to_free_mb = _mb_to_drop_strictly_below(
                swap_used_kb / 1024.0, (swap_limit * swap_total_kb) / 1024.0,
            )
            reasons.append(
                f"swap {swap_used_kb / (1024 * 1024):.1f}/{swap_total_kb / (1024 * 1024):.1f} GB "
                f"({frac * 100:.0f}% >= {swap_limit * 100:.0f}%) while RAM short (< {short_below_kb / (1024 * 1024):.1f} GB)"
            )

    return {
        "status": "BLOCKED" if reasons else "OPEN",
        "swap_limit_pct": int(round(swap_limit * 100)),
        "ram_to_free_mb": ram_to_free_mb,
        "swap_to_free_mb": swap_to_free_mb,
        "reasons": reasons,
    }


def compute_gate(host: dict, reserve_mem_gb: float, *, raw_kb: dict[str, int] | None = None) -> dict:
    """Evaluate normal and urgent RAM/swap admission gates using `stile.admit`'s constants and unrounded kB math."""
    kb = _host_to_kb(host, raw_kb)
    mem_total_kb = kb["mem_total_kb"]
    mem_avail_kb = kb["mem_avail_kb"]
    short_below_kb = reserve_mem_gb * 1024.0 * 1024.0 + admit.MEM_SHORT_SHARE * mem_total_kb
    mem_short = mem_total_kb > 0 and mem_avail_kb < short_below_kb
    ram_to_exit_short_mb = int(math.ceil((short_below_kb - mem_avail_kb) / 1024.0)) if mem_short else 0
    return {
        "reserve_mem_gb": reserve_mem_gb,
        "short_below_gb": round(short_below_kb / (1024.0 * 1024.0), 2),
        "mem_short": mem_short,
        "ram_to_exit_short_mb": ram_to_exit_short_mb,
        "normal": _eval_tier(kb, reserve_mem_gb, admit.SWAP_USED_NORMAL),
        "urgent": _eval_tier(kb, reserve_mem_gb, admit.SWAP_USED_URGENT),
    }


# ---------------------------------------------------------------- herdr integration

def fetch_herdr_map(subcommand: str, key: str, *, run=subprocess.run, timeout: float = HERDR_TIMEOUT_S) -> dict[str, dict]:
    """Run `herdr <subcommand> list` and index `result.<key>` by `pane_id`. Returns {} on any error."""
    try:
        r = run(["herdr", subcommand, "list"], capture_output=True, text=True, timeout=timeout,
                stdin=subprocess.DEVNULL, **spawn.kw())
    except (OSError, subprocess.SubprocessError):
        return {}
    if r.returncode != 0 or not r.stdout:
        return {}
    try:
        data = json.loads(r.stdout)
    except ValueError:
        return {}
    items = (data.get("result") or {}).get(key) if isinstance(data, dict) else None
    if not isinstance(items, list):
        return {}
    out: dict[str, dict] = {}
    for entry in items:
        if isinstance(entry, dict) and isinstance(entry.get("pane_id"), str):
            out[entry["pane_id"]] = entry
    return out


# ---------------------------------------------------------------- process & pane scan

@dataclass(slots=True)
class ProcRow:
    pid: int
    ppid: int
    state: str
    start_ticks: int
    comm: str
    argv: tuple[str, ...]
    cgroup: str
    rss_kb: int
    swap_kb: int
    pane_id: str | None
    kind: str | None  # "claude", "agy", or None


def detect_agent_kind(comm: str, argv: Iterable[str]) -> str | None:
    """Return 'claude' or 'agy' if the process is one of those interactive CLIs, else None."""
    args = list(argv)
    raw0 = args[0].replace("\\", "/") if args else ""
    base0 = os.path.basename(raw0) if raw0 else ""
    if comm == "agy" or base0 == "agy":
        return "agy"
    if comm == "claude" or base0 == "claude" or "/claude/versions/" in raw0:
        return "claude"
    if base0 in ("node", "nodejs") and len(args) >= 2:
        script = args[1].replace("\\", "/")
        if script.endswith("/claude") or "claude-code" in script:
            return "claude"
    return None


def _pane_from_env(env: dict[str, str] | None, pane_env: tuple[str, ...]) -> str | None:
    if not env:
        return None
    for key in pane_env:
        val = env.get(key)
        if val:
            return val
    return None


def _is_other_slice(cg: str) -> bool:
    if not cg:
        return False
    unit = cpureport.unit_of(cg)
    if unit.startswith("run-") and unit.endswith(".scope"):
        return True
    return any(marker in cg for marker in _OTHER_SLICE_MARKERS)


def _pane_for_proc(cg: str, env: dict[str, str] | None, pane_env: tuple[str, ...]) -> str | None:
    if cg:
        pane = cpureport.pane_of(cg)
        if pane:
            return pane
        if _is_other_slice(cg):
            return None
        if cg not in _NON_PANE_GROUPS and not cg.endswith(_NON_PANE_GROUPS):
            # Inside some other user/system scope not belonging to a pane.
            return None
    return _pane_from_env(env, pane_env)


def _pick_primary(rows: list[ProcRow]) -> ProcRow:
    """Choose the primary process of a pane: prefer top-most agent ('claude'/'agy'), else largest memory holder."""
    agents = [r for r in rows if r.kind in ("claude", "agy")]
    if agents:
        agent_pids = {r.pid for r in agents}
        roots = [r for r in agents if r.ppid not in agent_pids]
        pool = roots or agents
        return max(pool, key=lambda r: (r.swap_kb + r.rss_kb, -r.start_ticks, -r.pid))
    return max(rows, key=lambda r: (r.swap_kb + r.rss_kb, -r.start_ticks, -r.pid))


def _short_label(entry: dict | None) -> str:
    if not entry:
        return ""
    name = entry.get("name")
    if isinstance(name, str) and name.strip():
        return name.strip()
    title = entry.get("terminal_title_stripped")
    if isinstance(title, str) and title.strip():
        return title.strip()[:40]
    return ""


def _primary_pane_cgroup(rows: list[ProcRow], pane_id: str) -> str | None:
    """Pick the pane's primary `pane-<id>.scope` cgroup path for memory.current / memory.max."""
    expected = f"pane-{pane_id.replace(':', '-')}.scope"
    cgs = [r.cgroup for r in rows if r.cgroup and cpureport.pane_of(r.cgroup) == pane_id]
    if not cgs:
        return None
    for cg in cgs:
        if cpureport.unit_of(cg) == expected:
            return cg
    return min(cgs, key=len)


def _short_cmdline(comm: str, argv: tuple[str, ...], limit: int = 80) -> str:
    text = " ".join(argv).strip() if argv else comm
    if len(text) <= limit:
        return text
    return text[:limit - 1] + "…"


def _format_age(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return "?"
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    h, m = divmod(s // 60, 60)
    if h < 48:
        return f"{h}h{m:02d}m"
    d, h = divmod(h, 24)
    return f"{d}d{h:02d}h"


def collect_ram(
    m: Machine,
    p: Placement,
    *,
    reader: RamReader | None = None,
    herdr_agents: dict[str, dict] | None = None,
    herdr_panes: dict[str, dict] | None = None,
    run=subprocess.run,
) -> dict:
    """Gather host RAM/swap, gate status, /dev/shm, per-pane agent usage, and top non-pane processes."""
    rd = reader or RamReader()
    pane_env = m.agents.pane_env
    reserve_mem_gb = m.placements[p].admit.reserve_mem_gb

    meminfo_text = rd.meminfo()
    raw_kb = _parse_host_kb(meminfo_text)
    host = parse_host_memory(meminfo_text)
    gate = compute_gate(host, reserve_mem_gb, raw_kb=raw_kb)
    dev_shm = rd.shm_usage()
    uptime = rd.uptime_s()
    hz = rd.clk_tck() or 100

    if herdr_agents is None:
        herdr_agents = fetch_herdr_map("agent", "agents", run=run)
    if herdr_panes is None:
        herdr_panes = fetch_herdr_map("pane", "panes", run=run)

    by_pane: dict[str, list[ProcRow]] = {}
    others: list[ProcRow] = []

    for pid in rd.pids():
        st = rd.stat_info(pid)
        if st is None:
            continue
        state, ppid, start_ticks = st
        if state == "Z":
            continue
        comm = rd.comm(pid) or ""
        argv = tuple(rd.argv(pid) or ())
        cg = rd.cgroup(pid) or ""
        rss_kb, swap_kb = rd.status_kb(pid)
        env = None
        if not (cg and cpureport.pane_of(cg)) and not _is_other_slice(cg):
            env = rd.environ(pid)
        pane_id = _pane_for_proc(cg, env, pane_env)
        row = ProcRow(
            pid=pid,
            ppid=ppid,
            state=state,
            start_ticks=start_ticks,
            comm=comm,
            argv=argv,
            cgroup=cg,
            rss_kb=rss_kb,
            swap_kb=swap_kb,
            pane_id=pane_id,
            kind=detect_agent_kind(comm, argv),
        )
        if pane_id is not None:
            by_pane.setdefault(pane_id, []).append(row)
        else:
            others.append(row)

    panes: list[dict] = []
    for pane_id, rows in by_pane.items():
        primary = _pick_primary(rows)
        h_agent = herdr_agents.get(pane_id) or {}
        h_pane = herdr_panes.get(pane_id) or {}
        kind = primary.kind
        swap_mb = round(sum(r.swap_kb for r in rows) / 1024.0, 1)
        rss_mb = round(sum(r.rss_kb for r in rows) / 1024.0, 1)
        age_s = round(max(0.0, uptime - primary.start_ticks / hz), 1) if uptime is not None else None
        cg_path = _primary_pane_cgroup(rows, pane_id)
        cg_cur, cg_max = rd.cgroup_memory(cg_path) if cg_path else (None, None)
        session = h_agent.get("agent_session") or h_pane.get("agent_session") or {}
        session_id = session.get("value") if isinstance(session, dict) else None
        panes.append({
            "pane": pane_id,
            "pid": primary.pid,
            "kind": kind,
            "procs": len(rows),
            "age_s": age_s,
            "swap_mb": swap_mb,
            "rss_mb": rss_mb,
            "cgroup": cpureport.unit_of(cg_path) if cg_path else None,
            "cgroup_current_mb": round(cg_cur / _MIB, 1) if cg_cur is not None else None,
            "cgroup_max_mb": round(cg_max / _MIB, 1) if cg_max is not None else None,
            "state": h_agent.get("agent_status") or h_pane.get("agent_status") or None,
            "label": _short_label(h_agent) or _short_label(h_pane) or "",
            "session_id": session_id if isinstance(session_id, str) else None,
        })

    panes.sort(key=lambda r: (-r["swap_mb"], -r["rss_mb"], r["pane"]))
    panes_total = {
        "count": len(panes),
        "swap_mb": round(sum(r["swap_mb"] for r in panes), 1),
        "rss_mb": round(sum(r["rss_mb"] for r in panes), 1),
    }

    other_top_rows = [
        r for r in others
        if (r.swap_kb / 1024.0) >= OTHER_MIN_SWAP_MB or (r.rss_kb / 1024.0) >= OTHER_MIN_RSS_MB
    ]
    other_top_rows.sort(key=lambda r: (-r.swap_kb, -r.rss_kb, r.pid))
    other_top = [
        {
            "pid": r.pid,
            "name": r.comm,
            "swap_mb": round(r.swap_kb / 1024.0, 1),
            "rss_mb": round(r.rss_kb / 1024.0, 1),
            "scope": cpureport.unit_of(r.cgroup) if r.cgroup else "",
            "cmdline": _short_cmdline(r.comm, r.argv),
        }
        for r in other_top_rows[:OTHER_TOP_N]
    ]

    return {
        "host": host,
        "gate": gate,
        "dev_shm": dev_shm,
        "panes": panes,
        "panes_total": panes_total,
        "other_top": other_top,
    }


# ---------------------------------------------------------------- rendering

def _render_gate_line(name: str, tier: dict, ram_to_exit_short_mb: int) -> str:
    if tier["status"] == "OPEN":
        return f"  {name:<7} OPEN     (swap limit {tier['swap_limit_pct']}%)"
    parts: list[str] = []
    if tier["ram_to_free_mb"]:
        parts.append(f"free {tier['ram_to_free_mb']} MB RAM (reserve)")
    if tier["swap_to_free_mb"]:
        parts.append(f"free {tier['swap_to_free_mb']} MB swap or {ram_to_exit_short_mb} MB RAM")
    fix = "; ".join(parts)
    detail = "; ".join(tier["reasons"])
    return f"  {name:<7} BLOCKED  ({detail}) -> {fix}"


def render(data: dict) -> str:
    host = data["host"]
    gate = data["gate"]
    shm = data.get("dev_shm")
    lines = [
        "Host memory:",
        (f"  RAM:  {host['mem_available_mb']:,.1f} / {host['mem_total_mb']:,.1f} MB available "
         f"(short below {gate['short_below_gb'] * 1024:,.0f} MB, reserve {gate['reserve_mem_gb']:g} GB)"),
        (f"  Swap: {host['swap_used_mb']:,.1f} / {host['swap_total_mb']:,.1f} MB used "
         f"({host['swap_used_pct']:.1f}%, {host['swap_free_mb']:,.1f} MB free)"),
    ]
    if shm is not None:
        lines.append(
            f"  /dev/shm: {shm['used_mb']:,.1f} / {shm['total_mb']:,.1f} MB used "
            f"({shm['used_pct']:.1f}%, {shm['free_mb']:,.1f} MB free)"
        )
    lines += [
        "Admission gates:",
        _render_gate_line("normal", gate["normal"], gate["ram_to_exit_short_mb"]),
        _render_gate_line("urgent", gate["urgent"], gate["ram_to_exit_short_mb"]),
    ]

    panes = data["panes"]
    tot = data["panes_total"]
    lines.append("")
    lines.append(f"Agent panes ({tot['count']}):")
    if panes:
        lines.append(f"  {'PANE':<10} {'KIND':<7} {'PID':>7} {'AGE':>6} {'SWAP MB':>8} {'RSS MB':>8} {'CG CUR/MAX':>13} {'STATE':<8} LABEL")
        for r in panes:
            if r["cgroup_current_mb"] is not None:
                cg_max = f"{r['cgroup_max_mb']:.0f}" if r["cgroup_max_mb"] is not None else "max"
                cg_str = f"{r['cgroup_current_mb']:.0f}/{cg_max}"
            else:
                cg_str = "-"
            lines.append(
                f"  {r['pane']:<10} {(r['kind'] or '-'):<7} {r['pid']:>7} {_format_age(r['age_s']):>6} "
                f"{r['swap_mb']:>8.1f} {r['rss_mb']:>8.1f} {cg_str:>13} {(r['state'] or '-'):<8} {r['label']}"
            )
        lines.append(
            f"  {'TOTAL':<10} {'':<7} {'':>7} {'':>6} {tot['swap_mb']:>8.1f} {tot['rss_mb']:>8.1f}"
        )
    else:
        lines.append("  (none)")

    other = data["other_top"]
    lines.append("")
    lines.append(f"Top non-pane holders (swap >= {OTHER_MIN_SWAP_MB:g} MB or RSS >= {OTHER_MIN_RSS_MB:g} MB):")
    if other:
        lines.append(f"  {'PID':>7} {'NAME':<16} {'SWAP MB':>8} {'RSS MB':>8} {'SCOPE':<28} CMD")
        for r in other:
            lines.append(
                f"  {r['pid']:>7} {r['name'][:16]:<16} {r['swap_mb']:>8.1f} {r['rss_mb']:>8.1f} "
                f"{r['scope'][:28]:<28} {r['cmdline']}"
            )
    else:
        lines.append("  (none)")

    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- command

def cmd_ram(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    if p != "wsl":
        raise Usage("stile ram works on WSL only (it reads /proc)")
    data = collect_ram(m, p)
    return {**data, "text": render(data)}


def _configure(sub: argparse.ArgumentParser) -> None:
    # No extra options beyond the leaf's standard --json and --placement.
    pass


cli.register(
    "ram",
    _configure,
    cmd_ram,
    read_only=True,
    help="Show host RAM/swap, admission gate headroom, per-pane agent usage, and top non-pane holders (WSL only).",
)
