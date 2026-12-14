"""`stile cpu report`: where the CPU went, from the local metrics store (ADR 0012, issue 103).

Every number comes from a PromQL/MetricsQL query against the store (docs/metrics.md); nothing here reads /proc or logs. The
queries are built by small functions of the window, so a test checks them as text; the report is built from a `Query`
callable (promql -> list of (labels, value)), so a test runs it with a fake store. A section whose metrics do not exist yet
says so and the report goes on: the stile_* series of #101 and #102 are probed, never assumed.

Limits to keep in mind when reading it:
- process-exporter sees only processes alive at a scrape, so its piles are a LOWER BOUND (short rustc/rustfmt/sh children are
  missed). cAdvisor's per-cgroup CPU is exact, but only for what runs in its own unit or scope.
- "machine share" is core-seconds against cores x window.
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass

from . import cli, metrics, spawn
from .errors import StileError, Usage
from .load import parse_since
from .machine import Machine, Placement
from .paths import paths_for

Sample = tuple[dict, float]
Query = Callable[[str], list[Sample]]

DEFAULT_CORES = 20
TOP = 8
KEEP_DAYS = 30
SHARE_FLAG = 0.05  # detector (a): a command kind at or above this share of the machine while cpu was stalled
PSI_LEVELS = (0.10, 0.50)  # over-subscription: share of time cpu PSI "some" (waiting) was above these
RATIO_LOW, RATIO_HIGH = 0.5, 1.5  # detector (b): used/asked CPU outside this band
DIGEST_RE = re.compile(r"^cpu-digest-(\d{4}-\d{2}-\d{2})\.(txt|json)$")

# What #101 and #102 write (node_exporter textfile; stile/promfiles.py and stile/runclass.py). A section whose series do not
# exist yet reports "no data yet" and the report goes on.
M_ADMIT = "stile_admit_decisions_total"        # {kind, result="granted|refused|gave_up", reason}: once per ask, not per poll
M_WAIT = "stile_admit_wait_seconds"            # histogram {outcome="start|gave_up"}: first refusal to outcome
M_WAIT_MAX = "stile_admit_wait_max_seconds"    # gauge: the longest wait of any finished ask
M_DECLARED = "stile_lease_declared_jobs"       # gauge {repo, worktree}: jobs a live lease asked for
M_USED = "stile_lease_used_cpu_cores"          # gauge {repo, worktree}: cores the leaseholder's tree actually used
M_CHECK = "stile_build_check_last_work"        # gauge {repo, check}: work a no-op check saw (0 = nothing rebuilt)
M_RUN = "stile_run_cpu_seconds_total"          # counter {class, repo, kind}: CPU of finished `stile run` scopes
NEEDS_101 = "no data yet (needs #101)"
NEEDS_102 = "no data yet (needs #102)"
NEEDS_BOTH = "no data yet (needs #101/#102)"

PENDING_DETECTORS = ("repeat runs on an unchanged tree (needs a tree hash on the run line)",
                     "cold dependency compiles (needs a cache-hit field on the run line)",
                     "re-admit loops (needs admit decisions per caller)")

CLASS_SLICE = "stile-(agents|urgent|normal|background)[.]slice"
LEAF = ".*[.](scope|service)"
NOISE = ("stile-metrics-", "stile-follow-main", "stile-digest", "stile-heal", "stile-load")  # stile's own units
PROTECTED = ("stile-agents", "herdr", "pane-")  # interactive work: never suggested for pull back
WORK_ROOT = "/home/johnm/work"
TOP_CGROUPS = ("/non-systemd", "/system.slice")  # whitelisted in cAdvisor beside the stile and app slices


# ---------------------------------------------------------------- query construction (pure)

def window(since_s: float) -> str:
    return f"{max(int(since_s), 60)}s"


def q_cores() -> str:
    return 'count(count by (cpu)(node_cpu_seconds_total{mode="idle"}))'


def q_span(w: str) -> str:
    """Seconds of data the store really holds inside the window (it may have been up for less than asked)."""
    return f"time() - min_over_time(timestamp(node_load1)[{w}:1m])"


def q_ages(w: str) -> dict[str, str]:
    """Seconds between the first and last sample inside the window of each cgroup id / process group: a series younger than the window
    must be divided by its own lifespan (first to last sample in the window), not by the whole window (issue 118)."""
    def span(sel: str, by: str) -> str:
        ts = f"timestamp({sel})[{w}:1m]"
        return f"max by ({by})(max_over_time({ts}) - min_over_time({ts}))"
    return {"id": span("container_cpu_usage_seconds_total", "id"), "groupname": span("namedprocess_namegroup_cpu_seconds_total", "groupname")}


def q_busy_over(span_s: float) -> str:
    return f'sum(increase(node_cpu_seconds_total{{mode!="idle"}}[{window(span_s)}]))'


def q_coverage(w: str) -> dict[str, str]:
    return {"busy": f'sum(increase(node_cpu_seconds_total{{mode!="idle"}}[{w}]))',
            "groups": f"sum(increase(namedprocess_namegroup_cpu_seconds_total[{w}]))",
            "top_cgroups": f'sum by (id)(increase(container_cpu_usage_seconds_total{{id=~"{"|".join(TOP_CGROUPS)}"}}[{w}]))'}


def q_busy(w: str) -> dict[str, str]:
    busy = 'sum(rate(node_cpu_seconds_total{mode!="idle"}[1m]))'
    return {"mean": f"avg_over_time({busy}[{w}:1m])", "p95": f"quantile_over_time(0.95, {busy}[{w}:1m])",
            "max": f"max_over_time({busy}[{w}:1m])"}


def q_load(w: str, cores: int) -> dict[str, str]:
    return {"mean": f"avg_over_time(node_load1[{w}:1m])", "p95": f"quantile_over_time(0.95, node_load1[{w}:1m])",
            "max": f"max_over_time(node_load1[{w}:1m])",
            "over1x": f"avg_over_time((node_load1 > bool {cores})[{w}:1m])",
            "over2x": f"avg_over_time((node_load1 > bool {2 * cores})[{w}:1m])"}


def q_psi_over(w: str) -> dict[str, str]:
    """Share of the window in which cpu PSI some (a task was waiting for a core) was above each level."""
    r = "rate(node_pressure_cpu_waiting_seconds_total[1m])"
    return {f"over{int(lv * 100)}": f"avg_over_time(({r} > bool {lv})[{w}:1m])" for lv in PSI_LEVELS}


def q_psi(w: str) -> dict[str, str]:
    out = {}
    for res in ("cpu", "memory", "io"):
        r = f"rate(node_pressure_{res}_waiting_seconds_total[5m])"
        out[f"{res}_mean"] = f"avg_over_time({r}[{w}:1m])"
        out[f"{res}_max"] = f"max_over_time({r}[{w}:1m])"
    out["memory_stalled_mean"] = f"avg_over_time(rate(node_pressure_memory_stalled_seconds_total[5m])[{w}:1m])"
    out["io_stalled_mean"] = f"avg_over_time(rate(node_pressure_io_stalled_seconds_total[5m])[{w}:1m])"
    return out


def q_class_psi(w: str) -> dict[str, str]:
    r = f'rate(container_pressure_cpu_waiting_seconds_total{{id=~".*/{CLASS_SLICE}"}}[5m])'
    return {"mean": f"avg_over_time({r}[{w}:1m])", "max": f"max_over_time({r}[{w}:1m])"}


def q_groups(w: str) -> str:
    return f"topk({TOP}, sum by (groupname)(increase(namedprocess_namegroup_cpu_seconds_total[{w}])))"


def q_units(w: str) -> str:
    return f'sum by (id)(increase(container_cpu_usage_seconds_total{{id=~"{LEAF}"}}[{w}]))'


def q_classes(w: str) -> str:
    return f'sum by (id)(increase(container_cpu_usage_seconds_total{{id=~".*/{CLASS_SLICE}"}}[{w}]))'


def q_runs(w: str) -> str:
    return f"topk({TOP}, sum by (class, repo, kind)(increase({M_RUN}[{w}])))"


def q_mem(w: str) -> dict[str, str]:
    return {"host_peak_bytes": f"max_over_time((node_memory_MemTotal_bytes - node_memory_MemAvailable_bytes)[{w}:1m])",
            "host_total_bytes": "node_memory_MemTotal_bytes",
            "groups": f'topk(5, max_over_time(namedprocess_namegroup_memory_bytes{{memtype="resident"}}[{w}]))',
            "units": f'topk(5, max_over_time(container_memory_working_set_bytes{{id=~"{LEAF}"}}[{w}]))'}


def q_disk(w: str) -> dict[str, str]:
    return {"groups": f"topk(5, sum by (groupname)(increase(namedprocess_namegroup_write_bytes_total[{w}])))",
            "devices": f'increase(node_disk_written_bytes_total{{device=~"sd[a-z]+|nvme.*"}}[{w}])',
            # per cgroup: only exists where the io controller is delegated (cAdvisor's fs series); empty on WSL
            "cgroups": f'topk(5, sum by (id)(increase(container_fs_writes_bytes_total{{id=~"{LEAF}"}}[{w}])))',
            # a job's own writes, from `stile run --class` exit records (issue 122)
            "runs": f"topk(5, sum by (class, repo, kind)(increase(stile_run_write_bytes_total[{w}])))",
            "runs_estimated": f"sum(increase(stile_run_io_estimated_total[{w}]))",
            "runs_total": f"sum(increase(stile_run_total[{w}]))"}


def q_overhead(w: str) -> dict[str, str]:
    units = ".*/stile-(metrics-.*|follow-main@.*|digest.*)[.](service|scope)"
    return {"units_cpu": f'sum by (id)(increase(container_cpu_usage_seconds_total{{id=~"{units}"}}[{w}]))',
            "units_mem": f'sum by (id)(max_over_time(container_memory_working_set_bytes{{id=~"{units}"}}[{w}]))',
            "stile_procs": f'sum(increase(namedprocess_namegroup_cpu_seconds_total{{groupname="stile"}}[{w}]))'}


def q_over_groups(w: str) -> dict[str, str]:
    """CPU of each command kind counted only in the minutes the machine was over-subscribed (cpu PSI some above the first level)."""
    over = f"(rate(node_pressure_cpu_waiting_seconds_total[1m]) > {PSI_LEVELS[0]})"
    rate = "sum by (groupname)(rate(namedprocess_namegroup_cpu_seconds_total[1m]))"
    return {"groups": f"topk(10, sum by (groupname)(sum_over_time(({rate} and on() {over})[{w}:1m])) * 60)",
            "minutes": f"count_over_time({over}[{w}:1m])"}


def q_background_while_stalled(w: str) -> str:
    bg = f'sum(rate(container_cpu_usage_seconds_total{{id=~".*/stile-background[.]slice"}}[1m])) > 0.5'
    stall = 'max(rate(container_pressure_cpu_waiting_seconds_total{id=~".*/stile-(urgent|normal)[.]slice"}[1m])) > 0.1'
    return f"count_over_time(({bg} and on() {stall})[{w}:1m])"


def q_asked_used(w: str) -> dict[str, str]:
    return {"asked": f"avg_over_time({M_DECLARED}[{w}])", "used": f"avg_over_time({M_USED}[{w}])"}


def q_noop_work() -> str:
    return f"{M_CHECK} > 0"


def q_refusals(w: str) -> str:
    return f'sum by (reason)(increase({M_ADMIT}{{result="refused"}}[{w}]))'


def q_waits(w: str) -> dict[str, str]:
    """Asks that waited (a first refusal each): how many finished waiting, their median and longest wait."""
    return {"count": f"sum(increase({M_WAIT}_count[{w}]))",
            "median": f"histogram_quantile(0.5, sum by (le)(increase({M_WAIT}_bucket[{w}])))",
            "max": f"max(max_over_time({M_WAIT_MAX}[{w}]))"}


# ---------------------------------------------------------------- store access

def make_query(f, get=None) -> Query:
    """The live store as a Query: one instant query, values as floats, NaN rows dropped."""
    def q(promql: str) -> list[Sample]:
        got = metrics.run_query(f, promql, None, get or metrics.http_json)
        out: list[Sample] = []
        for r in got["result"]:
            try:
                v = float(r["value"][1])
            except (KeyError, IndexError, ValueError, TypeError):
                continue
            if v == v:
                out.append((r.get("metric", {}), v))
        return out
    return q


def _one(q: Query, promql: str) -> float | None:
    rows = q(promql)
    return rows[0][1] if rows else None


def _safe(fn: Callable[[], dict]) -> dict:
    """A section that cannot be built is reported, never fatal: one failed query must not hide the rest."""
    try:
        return fn()
    except StileError as e:
        return {"status": "error", "note": str(e)}


def _exists(q: Query, metric: str) -> bool:
    try:
        return bool(q(f"count({metric})"))
    except StileError:
        return False


def unit_of(id_: str) -> str:
    return id_.rstrip("/").rsplit("/", 1)[-1].replace("\\x2d", "-")


_PANE_UNIT = re.compile(r"^pane-(w\d+-p[0-9A-Za-z]+?|.+?)(?:-\d+)*\.scope$")


def pane_of(id_: str) -> str | None:
    """The herdr pane a unit belongs to: `pane-w4-p3.scope`, its sibling `pane-w4-p3-1.scope` and a guard scope
    `pane-w4-p3-1234.scope` all answer `w4:p3`. None for any other unit."""
    m = _PANE_UNIT.match(unit_of(id_))
    return re.sub(r"^(w\d+)-(p[0-9A-Za-z]+)$", r"\1:\2", m.group(1)) if m else None


def class_of(id_: str) -> str:
    m = re.search(CLASS_SLICE, id_)
    if m:
        return m.group(1)
    return "app" if "/app.slice/" in id_ else "other"


def _overhead_unit(id_: str) -> bool:
    return any(unit_of(id_).startswith(n) for n in NOISE)


# ---------------------------------------------------------------- sections

def _share(cpu_s: float, cores: int, since_s: float) -> float:
    return cpu_s / (cores * since_s) if cores and since_s else 0.0


def sec_utilisation(q: Query, w: str, cores: int, since_s: float) -> dict:
    busy = {k: _one(q, v) for k, v in q_busy(w).items()}
    load = {k: _one(q, v) for k, v in q_load(w, cores).items()}
    stall = {k: _one(q, v) for k, v in q_psi_over(w).items()}
    if busy["mean"] is None and load["mean"] is None:
        return {"status": "no-data", "note": "no CPU or load samples in the window"}

    def pct(v):
        return None if v is None else 100 * v

    return {"status": "ok", "cores": cores, "busy_cores": busy,
            "busy_pct": {k: None if v is None else 100 * v / cores for k, v in busy.items()},
            "cpu_stall_time_pct": {k: pct(v) for k, v in stall.items()},
            "load1": load, "load1_pct_of_cores": {k: None if load[k] is None else 100 * load[k] / cores
                                                  for k in ("mean", "p95", "max")},
            "load1_over_1x_cores_pct": pct(load["over1x"]), "load1_over_2x_cores_pct": pct(load["over2x"])}


def sec_psi(q: Query, w: str) -> dict:
    host = {k: _one(q, v) for k, v in q_psi(w).items()}
    classes: dict[str, dict] = {}
    for stat, promql in q_class_psi(w).items():
        for labels, v in q(f"max by (id)({promql})"):
            classes.setdefault(class_of(labels.get("id", "")), {})[stat] = v
    if all(v is None for v in host.values()):
        return {"status": "no-data", "note": "no PSI samples in the window"}
    return {"status": "ok", "host": host, "classes": classes,
            "classes_note": None if classes else "no per-slice PSI (cAdvisor has no stile slice yet)"}


def drop_parents(samples: list[Sample]) -> list[Sample]:
    """A cgroup that is a path prefix of another returned id holds its CPU: summing both would count it twice, so it goes."""
    ids = [l.get("id", "") for l, _ in samples]
    return [(l, v) for l, v in samples if not any(o != l.get("id", "") and o.startswith(l.get("id", "").rstrip("/") + "/")
                                                  for o in ids)]


YOUNG_SLACK_S = 120  # a series whose first sample is within this of the window start counts as full-window


def _ages(q: Query, w: str) -> dict[str, dict[str, float]]:
    """{label: {value: age_s}}; empty when the store cannot say (every series is then treated as full-window)."""
    out: dict[str, dict[str, float]] = {}
    for key, promql in q_ages(w).items():
        try:
            out[key] = {l.get(key, ""): v for l, v in q(promql)}
        except StileError:
            out[key] = {}
    return out


def _age_of(ages: dict[str, float], name: str, since_s: float) -> float | None:
    """The series' own age when it is clearly younger than the window, else None."""
    a = ages.get(name)
    return a if a is not None and 60 <= a < since_s - YOUNG_SLACK_S else None


def sec_piles(q: Query, w: str, cores: int, since_s: float) -> dict:
    ages = _ages(q, w)

    def rows(samples: list[Sample], key: str, name=lambda s: s) -> list[dict]:
        out = []
        for l, v in samples:
            if v <= 0:
                continue
            age = _age_of(ages[key], l.get(key, ""), since_s)
            out.append({"name": name(l.get(key, "?")), "core_hours": v / 3600,
                        "share_pct": 100 * _share(v, cores, age or since_s),
                        **({"since_s": int(age)} if age else {}), **({"id": l["id"], **({"pane": pane_of(l["id"])} if pane_of(l["id"]) else {})} if key == "id" else {})})
        return sorted(out, key=lambda r: -r["core_hours"])

    groups = rows(q(q_groups(w)), "groupname")
    unit_samples = drop_parents(q(q_units(w)))
    units_all = rows(unit_samples, "id", lambda i: f"{unit_of(i)} [{class_of(i)}]")
    classes: dict[str, float] = {}
    for l, v in q(q_classes(w)):
        classes[class_of(l.get("id", ""))] = classes.get(class_of(l.get("id", "")), 0.0) + v
    class_rows = sorted(({"name": k, "core_hours": v / 3600, "share_pct": 100 * _share(v, cores, since_s)}
                         for k, v in classes.items()), key=lambda r: -r["core_hours"])
    if _exists(q, M_RUN):
        runs = [{"name": "/".join(l.get(k, "?") for k in ("class", "repo", "kind")),
                 "core_hours": v / 3600, "share_pct": 100 * _share(v, cores, since_s)}
                for l, v in q(q_runs(w)) if v > 0]
        runs.sort(key=lambda r: -r["core_hours"])
        run_sec: dict = {"status": "ok", "rows": runs[:TOP]}
    else:
        run_sec = {"status": "pending", "note": NEEDS_102}
    cov = {k: _one(q, v) for k, v in q_coverage(w).items() if k != "top_cgroups"}
    units_s = sum(v for _, v in unit_samples)
    top = {l.get("id", ""): v for l, v in q(q_coverage(w)["top_cgroups"])}
    coverage = {"busy_core_hours": None if cov["busy"] is None else cov["busy"] / 3600,
                "process_groups_pct": _ratio_pct(cov["groups"], cov["busy"]),
                "units_pct": _ratio_pct(units_s, cov["busy"]) if unit_samples else None}
    split, split_span = None, None
    if cov["busy"]:
        # One common span for the whole split, so its parts sum to ~100%: the youngest listed cgroup's lifespan.
        young = [a for cg in TOP_CGROUPS if cg in top and (a := _age_of(ages["id"], cg, since_s))]
        span = min(young) if young else None
        busy_s, units_c, top_c = cov["busy"], units_s, top
        if span:
            own = _one(q, q_busy_over(span))
            if own:
                ws = window(span)
                busy_s = own
                units_c = sum(v for _, v in drop_parents(q(q_units(ws))))
                top_c = {l.get("id", ""): v for l, v in q(q_coverage(ws)["top_cgroups"])}
                split_span = int(span)
        parts = [{"name": "units cAdvisor lists (user manager)", "pct": 100 * units_c / busy_s}]
        known = units_c
        for cg in TOP_CGROUPS:
            if cg in top_c:
                parts.append({"name": cg, "pct": 100 * top_c[cg] / busy_s})
                known += top_c[cg]
            else:
                parts.append({"name": cg, "pct": None, "note": "not exposed yet; `stile install --user` widens the cAdvisor whitelist"})
        parts.append({"name": "rest of user.slice and kernel (unlisted)", "pct": max(0.0, 100 * (busy_s - known) / busy_s)})
        split = parts
    return {"status": "ok" if groups or units_all else "no-data", "coverage": coverage, "cgroup_split": split, "cgroup_split_span_s": split_span,
            "process_groups": {"lower_bound": True, "rows": groups[:TOP]},
            "units": {"exact": True, "rows": units_all[:TOP]}, "classes": {"exact": True, "rows": class_rows},
            "stile_runs": run_sec, "_units_all": units_all}


# ---------------------------------------------------------------- who owns a unit

def work_name(cwd: str, root: str = WORK_ROOT) -> str:
    """`repo/worktree` for a path under the work root (`<repo>.worktrees/<worktree>` or `<repo>`); else the path itself."""
    if cwd != root and not cwd.startswith(root.rstrip("/") + "/"):
        return cwd
    parts = [x for x in cwd[len(root):].split("/") if x]
    if not parts:
        return cwd
    if parts[0].endswith(".worktrees") and len(parts) > 1:
        return f"{parts[0][:-len('.worktrees')]}/{parts[1]}"
    return parts[0]


def resolve_owner(id_: str, *, run=subprocess.run, cgroot: str = "/sys/fs/cgroup", proc: str = "/proc") -> dict:
    """Who a live unit belongs to, at report time: systemd's Description, then the cwd and command line of its first process.
    {"state": "ended"} when the cgroup is gone. Never raises: a unit that cannot be read is {"state": "unknown"}."""
    unit = unit_of(id_)
    path = cgroot.rstrip("/") + id_
    if not os.path.isdir(path):
        return {"state": "ended"}
    out: dict = {"state": "live"}
    try:
        scope = "--user" if "/user@" in id_ else "--system"
        got = run(["systemctl", scope, "show", "-p", "Description,MainPID", unit], capture_output=True, text=True, timeout=5,
                  stdin=subprocess.DEVNULL, **spawn.kw())
        kv = dict(line.split("=", 1) for line in got.stdout.splitlines() if "=" in line)
        if kv.get("Description") and kv["Description"] != unit:
            out["description"] = kv["Description"][:80]
        pids = [x for x in open(os.path.join(path, "cgroup.procs"), encoding="utf-8").read().split() if x.isdigit()]
        pid = pids[0] if pids else (kv.get("MainPID") if kv.get("MainPID", "0") != "0" else None)
        if pid:
            cwd = os.readlink(os.path.join(proc, pid, "cwd"))
            cmd = open(os.path.join(proc, pid, "cmdline"), "rb").read().replace(b"\0", b" ").decode("utf-8", "replace").strip()
            out.update(pid=int(pid), cwd=cwd, where=work_name(cwd), cmd=cmd[:80])
    except (OSError, ValueError, subprocess.SubprocessError):
        if len(out) == 1:
            out["state"] = "unknown"
    return out


def owner_text(o: dict | None) -> str:
    if not o:
        return ""
    if o["state"] != "live":
        return o["state"]
    bits = [o.get("where"), o.get("cmd") or o.get("description")]
    return " ".join(f"{b}" for b in (bits[0] and f"in {bits[0]}:", bits[1]) if b) or "live (no owner found)"


def _ratio_pct(a: float | None, b: float | None) -> float | None:
    return None if a is None or not b else 100 * a / b


def _bytes_rows(samples: list[Sample], key: str, name=lambda s: s) -> list[dict]:
    return sorted(({"name": name(l.get(key, "?")), "bytes": v} for l, v in samples if v > 0), key=lambda r: -r["bytes"])


def sec_memory(q: Query, w: str) -> dict:
    qs = q_mem(w)
    peak, total = _one(q, qs["host_peak_bytes"]), _one(q, qs["host_total_bytes"])
    if peak is None:
        return {"status": "no-data", "note": "no memory samples in the window"}
    return {"status": "ok", "host_peak_bytes": peak, "host_total_bytes": total,
            "host_peak_pct": None if not total else 100 * peak / total,
            "groups": _bytes_rows(q(qs["groups"]), "groupname"),
            "units": _bytes_rows(q(qs["units"]), "id", unit_of)}


def sec_disk(q: Query, w: str) -> dict:
    qs = q_disk(w)
    groups = _bytes_rows(q(qs["groups"]), "groupname")
    devices = _bytes_rows(q(qs["devices"]), "device")
    cgroups = _bytes_rows(q(qs["cgroups"]), "id", unit_of)
    runs = sorted(({"name": "/".join(l.get(k, "?") for k in ("class", "repo", "kind")), "bytes": v}
                   for l, v in q(qs["runs"]) if v > 0), key=lambda r: -r["bytes"])
    if not groups and not devices and not cgroups and not runs:
        return {"status": "no-data", "note": "no disk write samples in the window"}
    return {"status": "ok", "groups": groups, "devices": devices, "cgroups": cgroups, "runs": runs,
            "runs_estimated": _one(q, qs["runs_estimated"]), "runs_total": _one(q, qs["runs_total"])}


def sec_overhead(q: Query, w: str, cores: int, since_s: float) -> dict:
    qs = q_overhead(w)
    cpu = {unit_of(l.get("id", "")): v for l, v in q(qs["units_cpu"])}
    mem = {unit_of(l.get("id", "")): v for l, v in q(qs["units_mem"])}
    procs = _one(q, qs["stile_procs"])
    if not cpu and procs is None:
        return {"status": "no-data", "note": "no stile units seen by cAdvisor"}
    rows = [{"name": n, "core_hours": v / 3600, "share_pct": 100 * _share(v, cores, since_s), "mem_bytes": mem.get(n)}
            for n, v in sorted(cpu.items(), key=lambda kv: -kv[1])]
    total = sum(cpu.values())
    return {"status": "ok", "units": rows, "units_core_hours": total / 3600,
            "units_share_pct": 100 * _share(total, cores, since_s),
            "stile_process_core_hours": None if procs is None else procs / 3600}


def det_over(q: Query, w: str, cores: int) -> dict:
    qs = q_over_groups(w)
    minutes = _one(q, qs["minutes"])
    if not minutes:
        return {"status": "ok", "over_minutes": 0, "flagged": [], "note": "cpu was not stalled in the window"}
    rows = []
    for l, v in q(qs["groups"]):
        share = v / (cores * minutes * 60)
        rows.append({"name": l.get("groupname", "?"), "share_pct": 100 * share, "core_hours": v / 3600})
    rows.sort(key=lambda r: -r["share_pct"])
    flagged = [r for r in rows if r["share_pct"] >= 100 * SHARE_FLAG]
    return {"status": "ok", "over_minutes": minutes, "threshold_pct": 100 * SHARE_FLAG, "flagged": flagged,
            "top": rows[:5], "lower_bound": True}


def det_asked_used(q: Query, w: str) -> dict:
    """Declared jobs against cores really used, per live lease (averaged over the samples where it was alive)."""
    if not (_exists(q, M_DECLARED) and _exists(q, M_USED)):
        return {"status": "pending", "note": NEEDS_101}
    qs = q_asked_used(w)
    key = lambda l: (l.get("repo", "?"), l.get("worktree", "?"))  # noqa: E731
    asked = {key(l): v for l, v in q(qs["asked"])}
    used = {key(l): v for l, v in q(qs["used"])}
    rows = []
    for k in sorted(set(asked) & set(used)):
        ratio = used[k] / asked[k] if asked[k] else None
        rows.append({"name": "/".join(k), "asked_jobs": asked[k], "used_cores": used[k], "ratio": ratio,
                     "flag": ratio is not None and (ratio < RATIO_LOW or ratio > RATIO_HIGH)})
    rows.sort(key=lambda r: (not r["flag"], r["name"]))
    return {"status": "ok", "rows": rows, "band": [RATIO_LOW, RATIO_HIGH]}


def det_noop_work(q: Query) -> dict:
    if not _exists(q, M_CHECK):
        return {"status": "pending", "note": NEEDS_101}
    rows = [{"name": f"{l.get('repo', '?')}/{l.get('check', '?')}", "work": v} for l, v in q(q_noop_work())]
    return {"status": "ok", "rows": sorted(rows, key=lambda r: -r["work"])}


def det_refusals(q: Query, w: str) -> dict:
    if not _exists(q, M_ADMIT):
        return {"status": "pending", "note": NEEDS_101}
    rows = [{"name": l.get("reason", "?"), "count": v} for l, v in q(q_refusals(w)) if v > 0]
    waits = None
    if _exists(q, f"{M_WAIT}_count"):
        qs = q_waits(w)
        n = _one(q, qs["count"])
        if n:
            waits = {"count": n, "median_s": _one(q, qs["median"]), "max_s": _one(q, qs["max"])}
    return {"status": "ok", "rows": sorted(rows, key=lambda r: -r["count"]), "waits": waits}


def det_background_stalling(q: Query, w: str) -> dict:
    minutes = _one(q, q_background_while_stalled(w))
    return {"status": "ok", "minutes": minutes or 0}


def pull_back(piles: dict, util: dict, units_all: list[dict], owner=lambda id_: None) -> dict:
    """The three biggest piles that are not interactive work and not stile's own metrics: what to pause or deprioritise."""
    def ok(name: str) -> bool:
        unit = name.split(" ")[0]
        return not (unit.endswith(".slice") or unit.startswith(NOISE) or any(x in unit for x in PROTECTED))

    rows = []
    for u in units_all:
        if len(rows) == 3:
            break
        if not ok(u["name"]):
            continue
        o = owner(u["id"])
        if o and o.get("state") == "ended":
            continue  # nothing left to pause
        rows.append({"name": u["name"], "id": u["id"], "core_hours": u["core_hours"], "share_pct": u["share_pct"],
                     "source": "unit", **({"owner": o} if o else {})})
    if len(rows) < 3:
        skip = ("claude", "herdr", "stile", "bash", "2.1.")
        rows += [{**g, "source": "process group (lower bound)"} for g in piles.get("process_groups", {}).get("rows", [])
                 if not g["name"].startswith(skip)][: 3 - len(rows)]
    ok_ = util.get("status") == "ok"
    return {"cpu_stall_over_50_pct_of_time": (util["cpu_stall_time_pct"].get("over50") or 0) if ok_ else 0,
            "load1_over_2x_pct_of_time": (util["load1_over_2x_cores_pct"] or 0) if ok_ else 0, "rows": rows}


# ---------------------------------------------------------------- the report

def build_report(q: Query, since_s: float, *, now: float | None = None, owner=None) -> dict:
    asked_s = since_s
    span = _one(q, q_span(window(since_s)))
    since_s = min(since_s, span) if span and span >= 60 else since_s
    w = window(since_s)
    cores_v = _one(q, q_cores())
    cores = int(cores_v) if cores_v else DEFAULT_CORES
    util = _safe(lambda: sec_utilisation(q, w, cores, since_s))
    piles = _safe(lambda: sec_piles(q, w, cores, since_s))
    units_all = piles.pop("_units_all", [])
    over = _safe(lambda: det_over(q, w, cores))
    waste = {"over_subscribed_command_kinds": over,
             "asked_vs_used": _safe(lambda: det_asked_used(q, w)),
             "noop_did_work": _safe(lambda: det_noop_work(q)),
             "admit_refusals": _safe(lambda: det_refusals(q, w)),
             "background_while_stalled": _safe(lambda: det_background_stalling(q, w)),
             "pending": list(PENDING_DETECTORS)}
    owner = resolve_owner if owner is None else owner
    seen: dict[str, dict] = {}

    def owner_once(id_: str) -> dict:
        return seen.setdefault(id_, owner(id_))

    report = {"generated": round(time.time() if now is None else now), "window_s": int(since_s), "asked_window_s": int(asked_s), "cores": cores,
            "utilisation": util, "psi": _safe(lambda: sec_psi(q, w)), "piles": piles,
            "memory": _safe(lambda: sec_memory(q, w)), "disk": _safe(lambda: sec_disk(q, w)),
            "overhead": _safe(lambda: sec_overhead(q, w, cores, since_s)), "waste": waste,
            "pull_back": pull_back(piles, util, units_all, owner_once)}
    for row in [*(piles.get("units", {}).get("rows", []) if piles.get("status") == "ok" else []), *report["pull_back"]["rows"]]:
        if row.get("id"):
            row["owner"] = owner_once(row["id"])
    return report


# ---------------------------------------------------------------- text

def _x100(v: float | None) -> float | None:
    return None if v is None else 100 * v


def _pct(v: float | None, nd: int = 0) -> str:
    return "n/a" if v is None else f"{v:.{nd}f}%"


def _gib(b: float | None) -> str:
    return "n/a" if b is None else f"{b / 2 ** 30:.1f} GiB"


def _mib(b: float | None) -> str:
    return "n/a" if b is None else (f"{b / 2 ** 30:.1f} GiB" if b >= 2 ** 30 else f"{b / 2 ** 20:.0f} MiB")


def _note(sec: dict) -> str | None:
    if sec.get("status") == "error":
        return f"unavailable ({sec['note']})"
    if sec.get("status") in ("no-data", "pending"):
        return sec.get("note", "no data")
    return None


def _pile_lines(title: str, rows: list[dict], n: int = 5) -> list[str]:
    if not rows:
        return [f"  {title}: none"]
    out = [f"  {title}:"]
    out += [f"    {r['name'][:46]:<46} {r['core_hours']:7.2f} core-h  {r['share_pct']:5.1f}%"
            + (f" (since {_span(r['since_s'])} ago)" if r.get("since_s") else "")
            + (f"  <- {owner_text(r['owner'])}" if r.get("owner") else "") for r in rows[:n]]
    return out


def _span(s: float) -> str:
    return f"{s / 3600:.3g} h" if s >= 3600 else f"{s / 60:.3g} min"


def report_text(r: dict) -> str:
    L = [f"stile cpu report: last {_span(r['window_s'])}, {r['cores']} cores, "
         f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(r['generated']))}"]
    if r["window_s"] < r["asked_window_s"]:
        L.append(f"  note: the store holds only {_span(r['window_s'])} of the {_span(r['asked_window_s'])} asked; shares use that")
    u = r["utilisation"]
    L.append("UTILISATION")
    if _note(u):
        L.append(f"  {_note(u)}")
    else:
        b, rp, st = u["busy_cores"], u["load1_pct_of_cores"], u["cpu_stall_time_pct"]
        L.append(f"  busy cores: mean {b['mean']:.1f}, p95 {b['p95']:.1f}, max {b['max']:.1f} of {u['cores']}"
                 if None not in b.values() else "  busy cores: n/a")
        h = r["psi"].get("host", {}) if r["psi"].get("status") == "ok" else {}
        L.append("  over-subscription (cpu PSI some = a task waited for a core): mean "
                 f"{_pct(_x100(h.get('cpu_mean')), 1)}, max {_pct(_x100(h.get('cpu_max')), 1)}; stall above "
                 f"{PSI_LEVELS[0]:.0%} for {_pct(st.get('over10'))} of the time, above {PSI_LEVELS[1]:.0%} for {_pct(st.get('over50'))}")
        L.append(f"  load1 (also counts IO wait, lags) vs cores: mean {_pct(rp['mean'])}, p95 {_pct(rp['p95'])}; "
                 f"load1 above 1x cores {_pct(u['load1_over_1x_cores_pct'])} of the time, above 2x {_pct(u['load1_over_2x_cores_pct'])}")
    p = r["psi"]
    L.append("PSI (some = a task waited; full = all tasks stalled)")
    if _note(p):
        L.append(f"  {_note(p)}")
    else:
        h = p["host"]
        L.append("  host some: " + ", ".join(f"{res} mean {_pct(_x100(h[res + '_mean']), 1)} max {_pct(_x100(h[res + '_max']), 1)}"
                                              for res in ("cpu", "memory", "io")))
        L.append(f"  host full (stalled) mean: memory {_pct(_x100(h['memory_stalled_mean']), 1)}, "
                 f"io {_pct(_x100(h['io_stalled_mean']), 1)}")
        if p["classes"]:
            L.append("  cpu stall by class: " + ", ".join(
                f"{k} mean {_pct(_x100(v.get('mean')), 1)} max {_pct(_x100(v.get('max')), 1)}"
                for k, v in sorted(p["classes"].items())))
        else:
            L.append(f"  {p['classes_note']}")
    pl = r["piles"]
    L.append("TOP CPU PILES (share = of the whole machine)")
    if _note(pl):
        L.append(f"  {_note(pl)}")
    else:
        c = pl["coverage"]
        L.append(f"  busy {c['busy_core_hours']:.2f} core-h; process groups see {_pct(c['process_groups_pct'])}, "
                 f"cAdvisor units see {_pct(c['units_pct'])}"
                 if c["busy_core_hours"] is not None else "  busy core-hours: n/a")
        if pl.get("cgroup_split"):
            L.append("  where the busy CPU runs (cAdvisor): " + "; ".join(
                f"{x['name']} {_pct(x['pct'])}" if x["pct"] is not None else f"{x['name']} n/a, {x['note']}"
                for x in pl["cgroup_split"]) + (f" (over the last {_span(pl['cgroup_split_span_s'])}, where every part exists)"
                                                if pl.get("cgroup_split_span_s") else ""))
        L += _pile_lines("by process group (LOWER BOUND, short processes missed)", pl["process_groups"]["rows"])
        L += _pile_lines("by unit/scope (exact, cAdvisor; no parent cgroup counted with its children)", pl["units"]["rows"])
        L += _pile_lines("by stile class (exact)", pl["classes"]["rows"])
        if pl["stile_runs"]["status"] == "ok":
            L += _pile_lines("by stile run class/repo/kind", pl["stile_runs"]["rows"])
        else:
            L.append(f"  by stile run class/repo/kind: {pl['stile_runs']['note']}")
    m = r["memory"]
    L.append("MEMORY AND DISK")
    if _note(m):
        L.append(f"  memory: {_note(m)}")
    else:
        L.append(f"  memory peak {_gib(m['host_peak_bytes'])} of {_gib(m['host_total_bytes'])} ({_pct(m['host_peak_pct'])}); "
                 "largest resident: " + (", ".join(f"{g['name'][:28]} {_mib(g['bytes'])}" for g in m["groups"][:4]) or "n/a"))
    d = r["disk"]
    if _note(d):
        L.append(f"  disk writes: {_note(d)}")
    else:
        top = lambda rows, n=4: ", ".join(f"{g['name'][:28]} {_mib(g['bytes'])}" for g in rows[:n])  # noqa: E731
        L.append("  disk writes by cgroup: " + (top(d["cgroups"]) or "not available here (no per-cgroup io series; the io "
                                                            "controller is not delegated to the user manager)"))
        if d["runs"]:
            est = d.get("runs_estimated") or 0
            L.append("  disk writes by stile run class/repo/kind (the job's own, " + (
                f"{est:.0f} of {d.get('runs_total') or 0:.0f} runs are getrusage estimates" if est else "exact") + "): " + top(d["runs"]))
        else:
            L.append("  disk writes by stile run class/repo/kind: no records yet")
        L.append("  disk writes by process group (INCLUDES REAPED CHILDREN: a parent such as claude or bash shows its "
                 "children's totals; a lower bound per real writer, not an exclusive share): " + (top(d["groups"]) or "n/a"))
        L.append("  disk writes by device: " + (", ".join(f"{g['name']} {_mib(g['bytes'])}" for g in d["devices"][:3]) or "n/a"))
    o = r["overhead"]
    L.append("STILE OVERHEAD")
    if _note(o):
        L.append(f"  {_note(o)}")
    else:
        L.append(f"  stile units {o['units_core_hours']:.2f} core-h ({_pct(o['units_share_pct'], 1)} of the machine)"
                 + (f", stile processes {o['stile_process_core_hours']:.2f} core-h"
                    if o["stile_process_core_hours"] is not None else "")
                 + ": " + ", ".join(f"{x['name']} {x['core_hours']:.2f}" for x in o["units"][:4]))
    L.append("WASTE DETECTORS")
    w = r["waste"]
    a = w["over_subscribed_command_kinds"]
    if _note(a):
        L.append(f"  (a) command kinds while cpu stalled: {_note(a)}")
    elif not a["over_minutes"]:
        L.append("  (a) command kinds while cpu stalled: it never stalled above the first level in the window")
    elif a["flagged"]:
        L.append(f"  (a) cpu stalled over {PSI_LEVELS[0]:.0%} for {a['over_minutes']:.0f} min; at or above {a['threshold_pct']:g}% of the machine then: "
                 + ", ".join(f"{x['name']} {x['share_pct']:.0f}%" for x in a["flagged"]))
    else:
        L.append(f"  (a) cpu stalled over {PSI_LEVELS[0]:.0%} for {a['over_minutes']:.0f} min; no command kind at or above {a['threshold_pct']:g}%")
    b = w["asked_vs_used"]
    if _note(b):
        L.append(f"  (b) asked vs used jobs: {_note(b)}")
    elif not b["rows"]:
        L.append("  (b) asked vs used jobs: no lease with both numbers in the window")
    else:
        L.append(f"  (b) asked jobs vs cores used (flag outside {b['band'][0]:g}-{b['band'][1]:g}): " + ", ".join(
            f"{x['name']} {x['asked_jobs']:.0f} vs {x['used_cores']:.1f}{' FLAG' if x['flag'] else ''}" for x in b["rows"][:5]))
    c = w["background_while_stalled"]
    L.append("  (c) background class running while urgent/normal stalled: " + (
        f"unavailable ({c['note']})" if c["status"] == "error" else f"{c['minutes']:.0f} min"))
    n = w["noop_did_work"]
    if _note(n):
        L.append(f"  (d) no-op builds that did work: {_note(n)}")
    else:
        L.append("  (d) no-op builds that did work: " + (", ".join(f"{x['name']} ({x['work']:g})" for x in n["rows"][:5])
                                                         or "none"))
    rf = w["admit_refusals"]
    if _note(rf):
        L.append(f"  (e) admit refusals by reason: {_note(rf)}")
    else:
        wt = rf.get("waits")
        by = ", ".join(f"{x['name']} {x['count']:.0f}" for x in rf["rows"][:5]) or "none"
        if wt:
            def sec(v):
                return "?" if v is None or v != v else f"{v:.0f}"
            L.append(f"  (e) {wt['count']:.0f} asks waited (median {sec(wt['median_s'])} s, max {sec(wt['max_s'])} s) by reason: {by}")
        else:
            L.append(f"  (e) asks that waited by reason: {by}")
    L.append("  pending data: " + "; ".join(w["pending"]))
    pb = r["pull_back"]
    stall, load2 = pb["cpu_stall_over_50_pct_of_time"], pb["load1_over_2x_pct_of_time"]
    L.append(f"PULL BACK (cpu stall above {PSI_LEVELS[1]:.0%} for {_pct(stall)} of the window; load1 above 2x cores for "
             f"{_pct(load2)}): the biggest non-interactive piles")
    for i, x in enumerate(pb["rows"], 1):
        own = owner_text(x.get("owner"))
        L.append(f"  {i}. {x['name']}  {x['core_hours']:.2f} core-h, {x['share_pct']:.1f}%  [{x['source']}]"
                 + (f"  <- {own}" if own else ""))
    if not pb["rows"]:
        L.append("  nothing to suggest (no piles)")
    return "\n".join(L) + "\n"


# ---------------------------------------------------------------- files, command

def digest_dir(p: Placement, env=None) -> str:
    return os.path.join(paths_for(p, os.environ if env is None else env).state, "cpu-digest")


def write_digest(directory: str, report: dict, text: str, *, today: str, keep_days: int = KEEP_DAYS) -> list[str]:
    """`cpu-digest-<date>.txt` and `.json`, replacing the same day's pair, then dropping this report's own files whose date
    is more than `keep_days` old (only names that match the pattern exactly: nothing else in the folder is touched)."""
    import json
    os.makedirs(directory, exist_ok=True)
    written = []
    for ext, body in (("txt", text), ("json", json.dumps(report, indent=2, sort_keys=True) + "\n")):
        path = os.path.join(directory, f"cpu-digest-{today}.{ext}")
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(body)
        os.replace(tmp, path)
        written.append(path)
    cutoff = time.strftime("%Y-%m-%d", time.localtime(time.mktime(time.strptime(today, "%Y-%m-%d")) - keep_days * 86400))
    for name in sorted(os.listdir(directory)):
        m = DIGEST_RE.match(name)
        if m and m.group(1) < cutoff:
            os.remove(os.path.join(directory, name))
    return written


def _args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("--since", default="24h", help="the window, a number and s, m, h or d (default 24h)")
    sub.add_argument("--write", action="store_true",
                     help=f"also write cpu-digest-<date>.txt and .json under the state dir, keeping {KEEP_DAYS} days")


def cmd_report(m: Machine, p: Placement, args: argparse.Namespace, get=None) -> dict:
    since_s = parse_since(args.since)
    if since_s < 60:
        raise Usage("--since must be at least 1m: the queries step by a minute")
    f = metrics._need_facts(m, p)
    q = make_query(f, get)
    q("up")  # a store that does not answer is an error (the timer unit fails), not an empty report
    r = build_report(q, since_s)
    text = report_text(r)
    out: dict = {**r, "text": text}
    if args.write:
        out["written"] = write_digest(digest_dir(p), r, text, today=time.strftime("%Y-%m-%d"))
    return out


cli.register("cpu report", _args, cmd_report, read_only=True)
