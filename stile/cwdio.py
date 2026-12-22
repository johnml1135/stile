"""Disk writes, CPU and memory per repo for all of the user's processes, commands outside `stile run` included (issue 165,
docs/metrics.md). One pass over /proc per sample; `metrics.write_agent_io_metrics` calls it, so it runs on the
`stile agents adopt` timer.

/proc/<pid>/io and the cutime/cstime of /proc/<pid>/stat hold a process's own use plus that of every child it has reaped.
So a sample adds each process's growth since the last sample, minus what was already counted for its children that have
gone since. A child that lived and died between two samples is in its parent's growth and takes the parent's repo.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os

from . import machine, metrics, profile, promfiles, textfile

NAME = "stile_cwd_io"
STATE_FILE = "cwd-io-state.json"
FALLBACKS = ("agents", "dotnet", "metrics", "other", "sccache")
# comm prefixes (the kernel keeps 15 characters). These are named by program, whatever folder they were started from.
_DAEMONS = (("sccache", "sccache"), ("victoria-metric", "metrics"), ("vmalert", "metrics"), ("node_exporter", "metrics"),
            ("cadvisor", "metrics"), ("process-exporte", "metrics"))
_N = 3  # write_bytes, cancelled_write_bytes, CPU ticks
_SIGCHLD_BIT = 1 << 16


def _read(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return None


def _scan(proc_root: str) -> dict[int, dict]:
    """Every process: comm, parent, start time, resident pages, and `v` (None when its io may not be read)."""
    out: dict[int, dict] = {}
    for pid in sorted(int(n) for n in os.listdir(proc_root) if n.isdigit()):  # parents mostly before children
        d = f"{proc_root}/{pid}"
        stat = _read(d + "/stat")
        if stat is None or ")" not in stat:
            continue
        head, tail = stat.rsplit(")", 1)
        f = tail.split()
        if len(f) < 22:
            continue
        v = None
        io = _read(d + "/io")
        if io is not None:
            got = dict(line.split(":", 1) for line in io.splitlines() if ":" in line)
            try:
                v = [int(got["write_bytes"]), int(got["cancelled_write_bytes"]), sum(int(x) for x in f[11:15])]
            except (KeyError, ValueError):
                pass
        out[pid] = {"comm": head.split("(", 1)[-1], "pp": int(f[1]), "start": int(f[19]), "rss": int(f[21]), "v": v}
    return out


def _ignores_sigchld(proc_root: str, pid: int) -> bool:
    """The kernel drops the counters of a child whose parent ignores SIGCHLD, so nothing is owed by that parent."""
    for line in (_read(f"{proc_root}/{pid}/status") or "").splitlines():
        if line.startswith("SigIgn:"):
            return bool(int(line.split()[1], 16) & _SIGCHLD_BIT)
    return False


class _Labels:
    """The `repo` label of a process: a daemon by name; else the repo of its cwd, or of the nearest ancestor whose cwd is in
    one; else `agents` for an agent and what it started; else `other`."""

    def __init__(self, m, procs: dict[int, dict], proc_root: str) -> None:
        self.m, self.procs, self.root = m, procs, proc_root
        self._repo: dict[int, str | None] = {}
        self._dir: dict[str, str | None] = {}
        self._agent: dict[int, bool] = {}

    def repo_of_dir(self, cwd: str) -> str | None:
        if cwd not in self._dir:
            found = profile.repo_for_cwd(self.m, "wsl", cwd)
            path = cwd
            while found is None and path not in ("/", "") and not path.startswith("/mnt/"):  # /mnt is slow to stat
                git = os.path.join(path, ".git")
                if os.path.isfile(git):  # a worktree kept outside <repo>.worktrees
                    found = profile.repo_for_cwd(self.m, "wsl", (_read(git) or "").removeprefix("gitdir:").strip())
                    break
                if os.path.isdir(git):
                    break
                path = os.path.dirname(path)
            self._dir[cwd] = found.name if found else None
        return self._dir[cwd]

    def _cwd_repo(self, pid: int) -> str | None:
        if pid not in self._repo:
            try:
                cwd = os.readlink(f"{self.root}/{pid}/cwd").removesuffix(" (deleted)")
            except OSError:
                self._repo[pid] = None
            else:
                self._repo[pid] = self.repo_of_dir(cwd)
        return self._repo[pid]

    def _is_agent(self, pid: int) -> bool:
        if pid not in self._agent:
            cmd = (_read(f"{self.root}/{pid}/cmdline") or "").replace("\0", " ").strip()
            self._agent[pid] = metrics._classify_agent(cmd) is not None
        return self._agent[pid]

    def _daemon(self, pid: int) -> str | None:
        """The label of a process named by program. A .NET build server is reused by builds of any repo, so its cwd says
        nothing; an MSBuild node of one build only (/nodeReuse:false) keeps its cwd."""
        comm = self.procs[pid]["comm"]
        for prefix, label in _DAEMONS:
            if comm.startswith(prefix):
                return label
        if comm in ("dotnet", "VBCSCompiler"):
            cmd = (_read(f"{self.root}/{pid}/cmdline") or "").lower()
            if "vbcscompiler" in cmd or ("msbuild.dll" in cmd and "/nodereuse:true" in cmd):
                return "dotnet"
        return None

    def of(self, pid: int) -> str:
        comm = self.procs[pid]["comm"]
        if label := self._daemon(pid):
            return label
        chain, at = [], pid
        while at in self.procs and at not in chain:
            chain.append(at)
            if not self._daemon(at):
                repo = self._cwd_repo(at)
                if repo:
                    return repo
            at = self.procs[at]["pp"]
        if comm.startswith("herdr") or any(self._is_agent(p) for p in chain):
            return "agents"
        return "other"


def _owed_by_parents(proc_root: str, prev: dict[str, dict], live: set[str]) -> dict[str, list[int]]:
    """For each process of the last sample that is gone: what was counted for it is now part of the counters of its nearest
    ancestor still alive (the parent reaped it), so that much of the ancestor's growth is not new."""
    by_pid = {int(k.split(":")[0]): k for k in prev}
    owed: dict[str, list[int]] = {}
    for key in set(prev) - live:
        rec = prev[key]
        amount = [a + b for a, b in zip(rec.get("v") or [0] * _N, rec.get("o") or [0] * _N)]
        if not any(amount):
            continue
        at, seen = rec["pp"], set()
        while at in by_pid and at not in seen:
            seen.add(at)
            up = by_pid[at]
            if up in live:
                if not _ignores_sigchld(proc_root, at):
                    owed[up] = [a + b for a, b in zip(owed.get(up, [0] * _N), amount)]
                break
            at = prev[up]["pp"]
    return owed


def state_path(state_dir: str) -> str:
    """Under the user's tmpfs runtime folder, so a sample writes nothing to disk: losing it at a reboot only restarts the
    counters. Beside the other metrics state when there is no such folder."""
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    if not os.path.isdir(runtime):
        return os.path.join(state_dir, "metrics", STATE_FILE)
    key = hashlib.sha256(state_dir.encode()).hexdigest()[:12]  # another state folder never shares the file
    return os.path.join(runtime, "stile", key, STATE_FILE)


def _counts(x: object) -> bool:
    return isinstance(x, list) and len(x) == _N and all(type(n) is int for n in x)


def _load(path: str) -> tuple[dict, dict, int | None, str | None]:
    """(totals, process records, uptime ticks, boot id) of the last sample; empty when there is none or it is not of the
    shape `collect` writes, so a damaged file costs one baseline and not every later sample."""
    try:
        with open(path, encoding="utf-8") as fh:
            state = json.load(fh)
        totals, procs, at, boot = state["totals"], state["procs"], state["at"], state["boot"]
        if (type(at) is int and isinstance(boot, str) and all(_counts(t) for t in totals.values())
                and all(k.split(":")[0].isdigit() and type(r["pp"]) is int
                        and all(x is None or _counts(x) for x in (r.get("v"), r.get("o"))) for k, r in procs.items())):
            return totals, procs, at, boot
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return {}, {}, None, None


def collect(m, state_dir: str, proc_root: str = "/proc") -> dict:
    """Take one sample: add to the per-repo totals in the state file and return them with each repo's resident bytes. A
    first sample, or the first after a boot, only records where every counter stands."""
    path = state_path(state_dir)
    totals, prev, since, boot_was = _load(path)
    boot = (_read(f"{proc_root}/sys/kernel/random/boot_id") or "").strip()
    now = int(float((_read(f"{proc_root}/uptime") or "").split()[0]) * os.sysconf("SC_CLK_TCK"))  # before the scan
    if boot != boot_was:
        prev, since = {}, None
    procs = _scan(proc_root)
    live = {f"{pid}:{p['start']}": pid for pid, p in procs.items()}
    owed = _owed_by_parents(proc_root, prev, set(live))
    labels = _Labels(m, procs, proc_root)
    repos = {r.name for r in m.repos if "wsl" in r.placements}
    for name in sorted(repos | set(FALLBACKS)):
        totals.setdefault(name, [0] * _N)
    rss = dict.fromkeys(totals, 0)
    page = os.sysconf("SC_PAGE_SIZE")
    records: dict[str, dict] = {}
    for key, pid in live.items():
        p, rec = procs[pid], prev.get(key)
        v, fresh = p["v"], owed.get(key, [0] * _N)
        carried = (rec or {}).get("o") or [0] * _N
        out: dict = {"pp": p["pp"], "v": v}
        records[key] = out
        if v is None:  # a zombie, or not ours: keep what is known until it goes
            out["v"] = (rec or {}).get("v")
            if any(o := [a + b for a, b in zip(carried, fresh)]):
                out["o"] = o
            continue
        label = labels.of(pid)
        total = totals.setdefault(label, [0] * _N)
        rss[label] = rss.get(label, 0) + p["rss"] * page
        if rec and rec.get("v") is not None:
            grown = [a - b - c - d for a, b, c, d in zip(v, rec["v"], carried, fresh)]
            # A child can go between the read of its parent and its own: it is owed for one more sample.
            if any(o := [min(max(0, -g), f) for g, f in zip(grown, fresh)]):
                out["o"] = o
        elif rec is None and since is not None and p["start"] >= since:
            grown = v  # born since the last sample: all of it is new
        else:
            continue
        totals[label] = [t + max(0, g) for t, g in zip(total, grown)]
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"totals": totals, "procs": records, "at": now, "boot": boot}, fh)
        os.replace(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        raise
    return {"totals": totals, "rss": rss}


def render(got: dict) -> list[str]:
    hz = os.sysconf("SC_CLK_TCK")
    rows = sorted(got["totals"].items())
    lines: list[str] = []
    for name, kind, help_, values in (
        ("stile_cwd_write_bytes_total", "counter", "Bytes the user's processes wrote (write_bytes) by repo of their cwd.",
         [({"repo": r}, t[0]) for r, t in rows]),
        ("stile_cwd_cancelled_write_bytes_total", "counter",
         "Bytes of those writes dropped before reaching a disk (cancelled_write_bytes).", [({"repo": r}, t[1]) for r, t in rows]),
        ("stile_cwd_cpu_seconds_total", "counter", "CPU seconds of the user's processes by repo of their cwd.",
         [({"repo": r}, t[2] / hz) for r, t in rows]),
        ("stile_cwd_rss_bytes", "gauge", "Resident bytes now, summed over processes (shared pages count in each).",
         [({"repo": r}, got["rss"].get(r, 0)) for r, _ in rows]),
    ):
        lines += textfile.family(name, kind, help_, values)
    return lines


def write_metrics(state_dir: str, proc_root: str = "/proc", m=None) -> bool:
    """Sample and write stile_cwd_io.prom; never raises. False when the stack is not installed, the machine file cannot be
    read (every repo would read as `other`) or another sample is running."""
    try:
        import fcntl
        tdir = textfile.dir_for(state_dir)
        if not os.path.isdir(tdir):
            return False
        m = m or machine.load()
        with open(os.path.join(state_dir, "metrics", "cwd-io.lock"), "a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            got = collect(m, state_dir, proc_root)
            return textfile.write_metrics(NAME, promfiles.stamped(NAME, render(got)), directory=tdir)
    except Exception:  # noqa: BLE001 - a metric is never a reason to fail the caller
        return False
