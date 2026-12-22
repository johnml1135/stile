"""The metrics stack (WSL, systemd --user): VictoriaMetrics with node_exporter, cAdvisor, process-exporter and vmalert.

It is on when `[placements.wsl.metrics]` is in the machine file. Everything here follows ADR 0008: the five services are
declared units (`units()`), so `stile install` writes and starts them, `stile doctor` checks them (D-U1, and D-L14..D-L17
below) and `stile heal` repairs them. The pinned downloads are in metrics_manifest.py; `step_metrics` fetches and verifies
them. `stile metrics query` and `stile metrics status` read the store over its local HTTP port.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import posixpath
import re
import shutil
import socket
import subprocess
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass

from . import cli, spawn, textfile
from .errors import Refused, StileError, Usage
from .guard import gen_shim
from .machine import Machine, MetricsFacts, Placement
from .metrics_manifest import COMPONENTS, Component, by_name
from .paths import Paths
from .units import BUILTIN_OWNER, Unit, restarting_for_age

QUERY_TIMEOUT_S = 15.0
FRESH_S = 120  # D-L16: a sample must be this recent

# unit name -> component name. The order is the start order (the store first).
UNIT_OF = {"victoria-metrics": "stile-metrics-vm.service", "node_exporter": "stile-metrics-node.service",
           "cadvisor": "stile-metrics-cadvisor.service", "process-exporter": "stile-metrics-process.service",
           "vmalert": "stile-metrics-vmalert.service"}
KEY_OF = {"victoria-metrics": "vm_port", "node_exporter": "node_port", "cadvisor": "cadvisor_port",
          "process-exporter": "process_port", "vmalert": "vmalert_port"}
JOB_OF = {"victoria-metrics": "victoria-metrics", "node_exporter": "node", "cadvisor": "cadvisor",
          "process-exporter": "process", "vmalert": "vmalert"}


def facts(m: Machine, p: Placement) -> MetricsFacts | None:
    """The metrics settings on the wsl placement, None elsewhere."""
    return m.placements["wsl"].metrics if p == "wsl" else None


def active(m: Machine, p: Placement) -> MetricsFacts | None:
    """The settings when the stack is wanted here (wsl, not opted out), else None."""
    f = facts(m, p)
    return f if f is not None and f.enabled else None


# ---------------------------------------------------------------- where things live

@dataclass(frozen=True, slots=True)
class Layout:
    bin_root: str  # <share>/metrics-bin: one folder per component version
    store: str  # VictoriaMetrics -storageDataPath
    conf: str  # <state>/metrics: the rendered configs
    textfile: str  # node_exporter textfile directory (`stile run` and others drop *.prom here)

    def exe(self, c: Component) -> str:
        return posixpath.join(self.bin_root, c.folder, c.binary)

    @property
    def scrape(self) -> str:
        return posixpath.join(self.conf, "scrape.yml")

    @property
    def process_config(self) -> str:
        return posixpath.join(self.conf, "process-exporter.yml")

    @property
    def held(self) -> str:
        """The components install found a port conflict for: their units are written but neither enabled nor started."""
        return posixpath.join(self.conf, "port-held.json")

    @property
    def rules(self) -> str:
        return posixpath.join(self.conf, "rules.yml")


def layout(paths: Paths) -> Layout:
    share = posixpath.dirname(paths.bin)  # ~/.local/share/stile
    conf = posixpath.join(paths.state, "metrics")
    return Layout(bin_root=posixpath.join(share, "metrics-bin"), store=posixpath.join(share, "metrics"), conf=conf,
                  textfile=posixpath.join(conf, "textfile"))


# ---------------------------------------------------------------- rendered configs

def scrape_config(f: MetricsFacts) -> str:
    def job(name: str, port: int, interval: int) -> str:
        return (f"  - job_name: {name}\n    scrape_interval: {interval}s\n"
                f"    static_configs:\n      - targets: ['127.0.0.1:{port}']\n")
    return ("# managed by stile (metrics stack); edit machine.toml [placements.wsl.metrics], not this file\n"
            f"global:\n  scrape_interval: {f.scrape_interval_s}s\nscrape_configs:\n"
            + job("victoria-metrics", f.vm_port, f.scrape_interval_s) + job("node", f.node_port, f.scrape_interval_s)
            + job("cadvisor", f.cadvisor_port, f.scrape_interval_s)
            + job("process", f.process_port, f.process_interval_s) + job("vmalert", f.vmalert_port, f.scrape_interval_s))


# First match wins. comm is the kernel's 15-character process name; cmdline is a regex over the whole command line.
PROCESS_CONFIG = r"""# managed by stile (metrics stack)
process_names:
  - name: "rustc"
    comm: [rustc]
  - name: "rustfmt"
    comm: [rustfmt]
  - name: "cargo"
    comm: [cargo]
  - name: "sccache"
    comm: [sccache]
  - name: "dotnet-testhost"
    comm: [dotnet, testhost]
    cmdline: ['testhost']
  - name: "dotnet-VBCSCompiler"
    comm: [dotnet]
    cmdline: ['VBCSCompiler']
  - name: "dotnet-msbuild"
    comm: [dotnet]
    cmdline: ['MSBuild\.dll|msbuild|/nodeReuse']
  - name: "dotnet-build"
    comm: [dotnet]
    cmdline: ['dotnet(\.dll)?\s+(build|test|publish|restore|run)']
  - name: "dotnet-other"
    comm: [dotnet]
  - name: "csc"
    comm: [csc]
  - name: "pwsh:{{.Matches.s}}"
    comm: [pwsh]
    cmdline: ['\s(?:-File|-f)\s+["'']?(?:.*?[/\\])??(?P<s>[^/\\"'';|&$]+?\.ps1)(?:["'']|\s|$)']
  - name: "pwsh-other"
    comm: [pwsh]
  - name: "python:{{.Matches.s}}"
    comm: [python3, python]
    cmdline: ['python3?\s+(?:-\S+\s+)*\S*?(?P<s>[^/\s]+\.py)']
  - name: "python-other"
    comm: [python3, python]
  - name: "sh-loop"
    comm: [sh, dash]
  - name: "motif"
    comm: [motif]
  - name: "pangloss"
    comm: [pangloss]
  - name: "stile"
    comm: [stile]
  - name: "claude"
    cmdline: ['^(\S*/)?claude(\s|$)|/claude/versions/']
  - name: "agy"
    cmdline: ['^(\S*/)?(agy|antigravity)(\s|$)']
  - name: "herdr"
    comm: [herdr]
  - name: "bash"
    comm: [bash]
  - name: "{{.Comm}}"
    cmdline: ['.+']
"""

RULES = """# managed by stile (metrics stack): a placeholder for later rules.
# Edit this text in stile/metrics.py; stile install writes it and try-restarts vmalert when it changed.
groups:
  - name: stile-placeholder
    interval: 1m
    rules:
      - record: stile:cpu_busy:ratio_rate1m
        expr: 1 - avg(rate(node_cpu_seconds_total{mode="idle"}[1m]))
  - name: stile-claude-update
    interval: 5m
    rules:
      - alert: StileClaudeUpdateStale
        expr: time() - stile_claude_update_last_success_timestamp_seconds > 3 * 86400
        for: 1h
        annotations:
          summary: "no successful claude update for over 3 days; the self-updater is off, so Claude is frozen (doctor D-L19)"
  - name: stile-scrape-size
    interval: 1m
    rules:
      - alert: StileScrapeReplyNearLimit
        expr: scrape_response_size_bytes > 8 * 1024 * 1024
        for: 10m
        annotations:
          summary: "scrape reply of {{ $labels.job }} is over 8 MiB, half of VictoriaMetrics' 16 MiB limit, past which the target is dropped; restart its stile-metrics unit"
  - name: stile-disk-writes
    interval: 1m
    rules:
      - alert: StileAgentWriteRateHigh
        expr: rate(stile_agent_own_write_bytes_total[10m]) > 10 * 1024 * 1024
        for: 10m
        annotations:
          summary: "agent {{ $labels.agent }} own-thread write rate exceeds 10 MiB/s over 10m; inspect running {{ $labels.agent }} sessions and /proc/<pid>/task/*/io"
      - alert: StileDiskWriteRateHigh
        expr: sum by (device) (rate(node_disk_written_bytes_total{device=~"sd[a-z]+"}[5m])) > 50 * 1024 * 1024
        for: 15m
        annotations:
          summary: "disk {{ $labels.device }} write rate exceeds 50 MiB/s over 15m; inspect active builds or runaway writers"
      - alert: StileRootDiskWriteVolume24hHigh
        expr: increase(node_disk_written_bytes_total{device="sdd"}[24h]) > 500 * 1024 * 1024 * 1024
        for: 15m
        annotations:
          summary: "root disk / (sdd) wrote over 500 GiB in 24h; inspect runaway writers"
"""


# ---------------------------------------------------------------- the declared units

def _quote(arg: str) -> str:
    arg = arg.replace("$", "$$")
    if any(ch in arg for ch in " \t|()^&;<>*?[]{}\"'\\") or not arg:
        arg = '"' + arg.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return arg


def _args(args: list[str]) -> str:
    return " \\\n  ".join(_quote(a) for a in args)


def component_args(name: str, f: MetricsFacts, lay: Layout) -> list[str]:
    local = "127.0.0.1"
    if name == "victoria-metrics":
        return [f"-storageDataPath={lay.store}", f"-retentionPeriod={f.retention}", f"-httpListenAddr={local}:{f.vm_port}",
                f"-promscrape.config={lay.scrape}", f"-memory.allowedPercent={f.memory_percent}"]
    if name == "node_exporter":
        return ["--collector.disable-defaults", *(f"--collector.{c}" for c in
                ("cpu", "meminfo", "diskstats", "filesystem", "pressure", "loadavg", "textfile")),
                f"--collector.textfile.directory={lay.textfile}",
                "--collector.filesystem.mount-points-exclude=^/(dev|proc|run|sys|snap|mnt|usr/lib/wsl)($|/)",
                "--collector.filesystem.fs-types-exclude=^(tmpfs|9p|fuse.*|rootfs|overlay|squashfs|devtmpfs)$",
                f"--web.listen-address={local}:{f.node_port}"]
    if name == "cadvisor":
        user = "/user.slice/user-%U.slice/user@%U.service"
        return [f"-port={f.cadvisor_port}", f"-listen_ip={local}", "-docker_only=false",
                f"-housekeeping_interval={f.scrape_interval_s}s", "-store_container_labels=false",
                "-disable_metrics=disk,diskIO,network,tcp,udp,percpu,sched,process,hugetlb,referenced_memory,"
                "cpu_topology,resctrl,advtcp,memory_numa,oom_event",
                f"-raw_cgroup_prefix_whitelist={user}/stile.slice,{user}/app.slice,/non-systemd,/system.slice"]
    if name == "process-exporter":
        return [f"-config.path={lay.process_config}", "-recheck", "-threads=false", "-gather-smaps=false",
                f"-web.listen-address={local}:{f.process_port}"]
    if name == "vmalert":
        url = f"http://{local}:{f.vm_port}"
        return [f"-datasource.url={url}", f"-remoteWrite.url={url}", f"-rule={lay.rules}", "-evaluationInterval=1m",
                "-notifier.blackhole", f"-httpListenAddr={local}:{f.vmalert_port}"]
    raise KeyError(name)


_DESC = {"victoria-metrics": "stile metrics: VictoriaMetrics store", "node_exporter": "stile metrics: node_exporter",
         "cadvisor": "stile metrics: cAdvisor (per-cgroup CPU, memory, pressure)",
         "process-exporter": "stile metrics: process-exporter", "vmalert": "stile metrics: vmalert (rules)"}


def render_unit(c: Component, f: MetricsFacts, lay: Layout) -> str:
    pre = f"ExecStartPre=/usr/bin/mkdir -p {lay.textfile}\n" if c.name == "node_exporter" else ""
    after = "After=" + UNIT_OF["victoria-metrics"] + "\n" if c.name == "vmalert" else ""
    # process-exporter keeps every group it has ever seen, and script and program names never end: a daily restart is the bound.
    life = "RuntimeMaxSec=1d\n" if c.name == "process-exporter" else ""
    text = gen_shim.template("stile-metrics.service")
    for key, val in (("DESC", _DESC[c.name]), ("EXE", lay.exe(c)), ("AFTER", after), ("PRE", pre + life),
                     ("ARGS", _args(component_args(c.name, f, lay)))):
        text = text.replace(f"@@{key}@@", val)
    return text.replace("\n\n[Service]", "\n[Service]")


def read_held(lay: Layout) -> set[str]:
    try:
        with open(lay.held, encoding="utf-8") as fh:
            got = json.load(fh)
    except (OSError, ValueError):
        return set()
    return {n for n in got if n in UNIT_OF} if isinstance(got, list) else set()


def write_held(lay: Layout, names: set[str]) -> None:
    os.makedirs(lay.conf, exist_ok=True)
    with open(lay.held, "w", encoding="utf-8") as fh:
        json.dump(sorted(names), fh)


def units(m: Machine, p: Placement, paths: Paths) -> list[Unit]:
    """The five user units, with their rendered configs as companion files. Empty when the stack is opted out. A component
    install found a port conflict for (`port-held.json`) is written but not enabled, so nothing starts it and it never burns
    its start limit; `stile heal` starts it once the port is free. The same for a component whose binary is not installed
    (`--skip-online`, a failed download): nothing is enabled or started until `stile install --user` places it."""
    f = active(m, p)
    if f is None:
        return []
    lay = layout(paths)
    extras = {"victoria-metrics": (lay.scrape, scrape_config(f)), "process-exporter": (lay.process_config, PROCESS_CONFIG),
              "vmalert": (lay.rules, RULES)}
    out = []
    held = read_held(lay)
    for c in COMPONENTS:
        extra = ((*extras[c.name], 0o644),) if c.name in extras else ()
        out.append(Unit(UNIT_OF[c.name], BUILTIN_OWNER, "wsl-user", render_unit(c, f, lay),
                        enabled=runnable(c, lay, held), extra=extra))
    return out


def runnable(c: Component, lay: Layout, held: set[str]) -> bool:
    """The one answer to "may this component's unit be enabled": its binary is placed (offline, a failed download: written,
    never enabled or started) and its port is not held by another program. Units that depend on the store use it too."""
    return os.access(lay.exe(c), os.X_OK) and c.name not in held


DIGEST_SERVICE, DIGEST_TIMER = "stile-digest.service", "stile-digest.timer"


def digest_units(m: Machine, p: Placement, paths: Paths) -> list[Unit]:
    """The daily CPU digest (issue 103): a oneshot in stile-background.slice at Nice 19 and idle IO, run by a timer.
    `stile cpu report --write` is the same thing on demand. Empty when the stack is not active."""
    if active(m, p) is None:
        return []
    service = gen_shim.template(DIGEST_SERVICE).replace("@@STILE@@", posixpath.join(paths.bin, "stile"))
    lay = layout(paths)
    store_up = runnable(by_name("victoria-metrics"), lay, read_held(lay))  # a digest with no store to ask only fails
    return [Unit(DIGEST_SERVICE, BUILTIN_OWNER, "wsl-user", service, enabled=False),
            Unit(DIGEST_TIMER, BUILTIN_OWNER, "wsl-user", gen_shim.template(DIGEST_TIMER), enabled=store_up)]


# ---------------------------------------------------------------- install: the pinned downloads

Fetch = Callable[[str], bytes]


def http_fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "stile"})
    with urllib.request.urlopen(req, timeout=300) as r:  # noqa: S310 - https URLs from the manifest only
        return r.read()


def _verify(c: Component, data: bytes) -> None:
    got = hashlib.sha256(data).hexdigest()
    if got != c.sha256:
        raise StileError(f"{c.name} {c.version}: checksum mismatch (pinned {c.sha256}, downloaded {got} from {c.url}); "
                         "nothing was installed. The pin is in stile/metrics_manifest.py")


def install_component(c: Component, lay: Layout, fetch: Fetch) -> str:
    """Download, verify the sha256 and only then write the executable. Returns its path. A mismatch writes nothing."""
    data = fetch(c.url)
    _verify(c, data)
    dest = lay.exe(c)
    with tempfile.TemporaryDirectory() as tmp:
        staged = os.path.join(tmp, c.binary)
        if c.member:
            with tempfile.NamedTemporaryFile(dir=tmp, suffix=".tgz", delete=False) as t:
                t.write(data)
            with tarfile.open(t.name) as tf:
                try:
                    src = tf.extractfile(c.member)
                except KeyError:
                    src = None
                if src is None:
                    raise StileError(f"{c.url} has no {c.member}")
                with open(staged, "wb") as out:
                    shutil.copyfileobj(src, out)
        else:
            with open(staged, "wb") as out:
                out.write(data)
        os.chmod(staged, 0o755)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.copy2(staged, dest + ".new")
        os.replace(dest + ".new", dest)
    return dest


def _tcp_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def port_conflicts(f: MetricsFacts, run, probe: Callable[[int], bool] = _tcp_open) -> list[str]:
    """Components whose port something else already holds: listening while their own unit is not active."""
    out = []
    for name, port in f.ports.items():
        if not probe(port):
            continue
        r = run(["systemctl", "--user", "is-active", UNIT_OF[name]], capture_output=True, text=True, timeout=30,
                stdin=subprocess.DEVNULL, **spawn.kw())
        if (r.stdout or "").strip() != "active":
            out.append(name)
    return out


def step_metrics(m: Machine, p: Placement, dry: bool, paths: Paths, run=subprocess.run, *, online: bool = True,
                 fetch: Fetch | None = None, probe: Callable[[int], bool] = _tcp_open) -> dict:
    """Place the pinned binaries (sha256-verified) for the declared metrics units. With `online` False (`--skip-online`)
    nothing is downloaded: the missing binaries are listed, the units are still written, and a unit whose binary is absent
    does not start (ConditionFileIsExecutable); doctor D-L14 fails until an online `stile install` places them. A test root
    (not "/") never downloads unless a `fetch` is given."""
    from .install import _step
    f = active(m, p)
    if f is None:
        return _step("metrics", False, [])
    lay = layout(paths)
    missing = [c for c in COMPONENTS if not os.access(lay.exe(c), os.X_OK)]
    lines: list[str] = []
    if paths.root == "/" or probe is not _tcp_open:  # a port another program holds skips that component, not the install
        clash = port_conflicts(f, run, probe)
        lines += [f"PORT CONFLICT: {n} is not enabled or started (its unit is written), 127.0.0.1:{f.ports[n]} is in use "
                  f"by another process; set {KEY_OF[n]} in [placements.wsl.metrics] of machine.toml and run "
                  "stile install --user again, or free the port and run stile heal" for n in clash]
        if not dry and set(clash) != read_held(lay):
            write_held(lay, set(clash))
    if not missing:
        return _step("metrics", False, lines)
    if not online:
        return _step("metrics", False, lines + [f"skipped (--skip-online): {c.name} {c.version} is not installed, its unit is written "
                                        "but not enabled or started; doctor D-L14 fails until `stile install` runs online" for c in missing])
    if paths.root != "/" and fetch is None:
        return _step("metrics", False, lines)
    if dry:
        return _step("metrics", True, lines + [f"download {c.name} {c.version} from {c.url} and verify sha256 {c.sha256[:12]}"
                                       for c in missing])
    changed = False
    for c in missing:
        try:
            dest = install_component(c, lay, fetch or http_fetch)
        except (urllib.error.URLError, OSError) as e:  # no network: report it, install the rest; a checksum mismatch still raises
            lines.append(f"DOWNLOAD FAILED: {c.name} {c.version} from {c.url}: {e}; its unit is written but not enabled or "
                         "started; doctor D-L14 fails until `stile install --user` runs online")
            continue
        changed = True
        lines.append(f"installed {c.name} {c.version} to {dest} (sha256 {c.sha256[:12]} verified)")
    return _step("metrics", changed, lines)


# ---------------------------------------------------------------- HTTP queries

Get = Callable[[str], dict]


def http_json(url: str, timeout: float = QUERY_TIMEOUT_S) -> dict:
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # the store is local: never via a proxy
        with opener.open(url, timeout=timeout) as r:  # noqa: S310 - 127.0.0.1 only
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:300]
        raise StileError(f"VictoriaMetrics answered {e.code}: {body}") from e
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise StileError(f"cannot query VictoriaMetrics at {url.split('?')[0]}: {e}") from e


def query_url(f: MetricsFacts, promql: str, at: str | None = None) -> str:
    q = {"query": promql, **({"time": at} if at else {})}
    return f"http://127.0.0.1:{f.vm_port}/api/v1/query?{urllib.parse.urlencode(q)}"


def alerts_url(f: MetricsFacts) -> str:
    return f"http://127.0.0.1:{f.vmalert_port}/api/v1/alerts"


def run_query(f: MetricsFacts, promql: str, at: str | None = None, get: Get = http_json) -> dict:
    got = get(query_url(f, promql, at))
    if got.get("status") != "success":
        raise StileError(f"query failed: {got.get('error') or got}")
    data = got.get("data", {})
    return {"query": promql, "result_type": data.get("resultType"), "result": data.get("result", [])}


def _label(metric: dict) -> str:
    name = metric.get("__name__", "")
    rest = ", ".join(f'{k}="{v}"' for k, v in sorted(metric.items()) if k != "__name__")
    return f"{name}{{{rest}}}" if rest else (name or "{}")


def table(result_type: str | None, result: list) -> str:
    """One row per series: the labels, then the value. A scalar is one row."""
    if result_type in ("scalar", "string"):
        return f"{result[1]}\n" if len(result) > 1 else "\n"
    rows = []
    for r in result:
        value = r.get("value") or (r.get("values") or [[None, ""]])[-1]
        rows.append((_label(r.get("metric", {})), str(value[1])))
    if not rows:
        return "(no data)\n"
    width = max(len(a) for a, _ in rows)
    return "".join(f"{a.ljust(width)}  {b}\n" for a, b in rows)


def _need_facts(m: Machine, p: Placement) -> MetricsFacts:
    f = active(m, p)
    if f is None:
        raise Refused("the metrics stack is not active here: it lives on the wsl placement (use --placement wsl) and "
                      "is off only when machine.toml sets [placements.wsl.metrics] enabled = false")
    return f


def cmd_query(m: Machine, p: Placement, args: argparse.Namespace, get: Get = http_json) -> dict:
    f = _need_facts(m, p)
    if not args.promql.strip():
        raise Usage("the query is empty")
    got = run_query(f, args.promql, args.time, get)
    return {**got, "text": table(got["result_type"], got["result"])}


def status_rows(f: MetricsFacts, get: Get = http_json) -> dict:
    """Targets up and the freshest sample age, from the store itself."""
    up = run_query(f, "up", None, get)["result"]
    targets = {r["metric"].get("job", "?"): r["value"][1] == "1" for r in up}
    fresh = run_query(f, "time() - max(timestamp(up))", None, get)["result"]
    age = float(fresh[0]["value"][1]) if fresh else None
    size = run_query(f, "vm_data_size_bytes{type=~\"storage/.*\"}", None, get)["result"]
    return {"targets": targets, "newest_sample_age_s": age, "store_bytes": sum(float(r["value"][1]) for r in size)}


def cmd_status(m: Machine, p: Placement, args: argparse.Namespace, get: Get = http_json) -> dict:
    f = _need_facts(m, p)
    s = status_rows(f, get)
    lines = [f"{job}: {'up' if ok else 'DOWN'}" for job, ok in sorted(s["targets"].items())]
    age = s["newest_sample_age_s"]
    lines.append("newest sample: " + ("none" if age is None else f"{age:.0f} s ago"))
    lines.append(f"store: {s['store_bytes'] / 2 ** 20:.1f} MiB (retention {f.retention})")
    return {**s, "ports": f.ports, "text": "\n".join(lines) + "\n"}


def _query_args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("promql", help="a PromQL / MetricsQL expression, run as an instant query")
    sub.add_argument("--time", help="evaluate at this time (RFC 3339 or unix seconds); default now")


cli.register("metrics query", _query_args, cmd_query, read_only=True)
cli.register("metrics status", lambda sub: None, cmd_status, read_only=True)


# ---------------------------------------------------------------- own-thread agent I/O counters

AGENT_IO_METRICS = "stile_agent_io"
_AGENT_NAMES = ("agy", "claude")
_AGENT_PATTERNS = (
    ("claude", re.compile(r"^(\S*/)?claude(\s|$)|/claude/versions/")),
    ("agy", re.compile(r"^(\S*/)?(agy|antigravity)(\s|$)")),
)


def _classify_agent(cmdline: str) -> str | None:
    for agent, pat in _AGENT_PATTERNS:
        if pat.search(cmdline):
            return agent
    return None


def _proc_starttime(stat_text: str) -> str | None:
    if ")" not in stat_text:
        return None
    fields = stat_text.rsplit(")", 1)[1].split()
    return fields[19] if len(fields) > 19 else None


def _read_thread_io(path: str) -> tuple[int, int] | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return None
    wb = wc = 0
    for line in text.splitlines():
        k, _, v = line.partition(":")
        if k == "write_bytes":
            try:
                wb = int(v.strip())
            except ValueError:
                pass
        elif k == "wchar":
            try:
                wc = int(v.strip())
            except ValueError:
                pass
    return wb, wc


def _read_own_threads_io(task_dir: str) -> tuple[int, int] | None:
    """Sum write_bytes and wchar across /proc/<pid>/task/*/io ONLY (never /proc/<pid>/io)."""
    try:
        tids = os.listdir(task_dir)
    except OSError:
        return None
    wb = wc = 0
    for tid in tids:
        got = _read_thread_io(os.path.join(task_dir, tid, "io"))
        if got is not None:
            wb += got[0]
            wc += got[1]
    return wb, wc


def _nonneg_int(val: object) -> int:
    try:
        return max(0, int(val))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


def _load_agent_io_state(state_path: str) -> tuple[dict[str, dict[str, int]], dict]:
    totals = {a: {"write_bytes": 0, "wchar": 0} for a in _AGENT_NAMES}
    try:
        with open(state_path, encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        return totals, {}
    if not isinstance(doc, dict):
        return totals, {}
    raw_totals = doc.get("totals")
    if isinstance(raw_totals, dict):
        for a in _AGENT_NAMES:
            row = raw_totals.get(a)
            if isinstance(row, dict):
                totals[a] = {"write_bytes": _nonneg_int(row.get("write_bytes")),
                             "wchar": _nonneg_int(row.get("wchar"))}
    raw_pids = doc.get("pids")
    return totals, raw_pids if isinstance(raw_pids, dict) else {}


def collect_agent_io(state_dir: str, proc_root: str = "/proc") -> dict:
    """Accumulate monotonic own-thread agent write counters from /proc/<pid>/task/*/io per (pid, starttime)."""
    state_path = os.path.join(state_dir, "metrics", "agent-io-state.json")
    totals, prev_pids = _load_agent_io_state(state_path)
    counts = {a: 0 for a in _AGENT_NAMES}
    live_pids: dict[str, dict] = {}
    try:
        entries = sorted((n for n in os.listdir(proc_root) if n.isdigit()), key=int)
    except OSError:
        entries = []
    for entry in entries:
        pdir = os.path.join(proc_root, entry)
        try:
            with open(os.path.join(pdir, "cmdline"), "rb") as fh:
                raw_cmd = fh.read()
        except OSError:
            continue
        args = [a for a in raw_cmd.decode("utf-8", "replace").split("\0") if a]
        if not args:
            continue
        agent = _classify_agent(" ".join(args))
        if agent is None:
            continue
        try:
            with open(os.path.join(pdir, "stat"), encoding="utf-8", errors="replace") as fh:
                starttime = _proc_starttime(fh.read())
        except OSError:
            continue
        if starttime is None:
            continue
        io_sums = _read_own_threads_io(os.path.join(pdir, "task"))
        if io_sums is None:
            continue
        wb, wc = io_sums
        key = f"{entry}:{starttime}"
        counts[agent] += 1
        live_pids[key] = {"agent": agent, "write_bytes": wb, "wchar": wc}
        prev = prev_pids.get(key)
        if isinstance(prev, dict):
            totals[agent]["write_bytes"] += max(0, wb - _nonneg_int(prev.get("write_bytes")))
            totals[agent]["wchar"] += max(0, wc - _nonneg_int(prev.get("wchar")))
        else:
            totals[agent]["write_bytes"] += wb
            totals[agent]["wchar"] += wc
    os.makedirs(os.path.dirname(state_path), exist_ok=True)
    tmp = f"{state_path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"totals": totals, "pids": live_pids}, fh)
    os.replace(tmp, state_path)
    return {"totals": totals, "processes": counts, "pids": live_pids}


def write_agent_io_metrics(state_dir: str, proc_root: str = "/proc") -> bool:
    """Collect own-thread agent write counters and write stile_agent_io.prom; never raises. The same call takes the
    per-repo sample of every process (stile/cwdio.py)."""
    from . import cwdio
    cwdio.write_metrics(state_dir, proc_root=proc_root)
    try:
        tdir = textfile.dir_for(state_dir)
        if not os.path.isdir(proc_root) or not os.path.isdir(tdir):
            return False
        got = collect_agent_io(state_dir, proc_root=proc_root)
        lines = [
            *textfile.family(
                "stile_agent_own_write_bytes_total", "counter",
                "Monotonic cumulative own-thread storage bytes written (/proc/<pid>/task/*/io write_bytes) by agent.",
                [({"agent": a}, got["totals"][a]["write_bytes"]) for a in _AGENT_NAMES],
            ),
            *textfile.family(
                "stile_agent_own_wchar_bytes_total", "counter",
                "Monotonic cumulative own-thread wchar bytes written (/proc/<pid>/task/*/io wchar) by agent.",
                [({"agent": a}, got["totals"][a]["wchar"]) for a in _AGENT_NAMES],
            ),
            *textfile.family(
                "stile_agent_own_processes", "gauge",
                "Currently live agent processes counted for own-thread I/O.",
                [({"agent": a}, got["processes"][a]) for a in _AGENT_NAMES],
            ),
        ]
        return textfile.write_metrics(AGENT_IO_METRICS, lines, directory=tdir)
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------- doctor (D-L14 .. D-L17, D-L21) and heal

def _expected(name: str) -> Component:
    return by_name(name)


def doctor_components(m: Machine, p: Placement, ctx) -> dict:
    """Per component: (problems). D-L14 fails on a missing binary, a wrong version or a unit that is not running."""
    from .doctor_hosts import _unit_ctl
    from .paths import paths_for
    f = facts(m, p)
    lay = layout(paths_for("wsl", ctx.env))
    problems, keys = [], []
    for c in COMPONENTS:
        exe = lay.exe(c)
        if not ctx.exists(exe):
            problems.append(f"{c.name} {c.version} is not installed ({exe} is missing)")
            continue
        r = ctx.run([exe, c.version_flag], 30.0)
        said = (r.out + r.err)
        if r.code != 0 or c.version not in said:
            problems.append(f"{c.name}: `{os.path.basename(exe)} {c.version_flag}` does not report {c.version} "
                            f"(said {said.strip().splitlines()[0][:80] if said.strip() else 'nothing'})")
        un = Unit(UNIT_OF[c.name], BUILTIN_OWNER, "wsl-user", "")
        active = _unit_ctl(ctx, un, ["is-active", un.name])
        if active is None:
            problems.append("the systemd user manager could not be reached (no user bus)")
            break
        if active.strip() != "active" and not restarting_for_age(
                active, lambda: _unit_ctl(ctx, un, ["show", "-p", "Result", "--value", un.name]) or ""):
            why = f"{un.name} is {active.strip() or 'not running'}"
            if f and ctx.probe("127.0.0.1", f.ports[c.name]):
                why += f"; 127.0.0.1:{f.ports[c.name]} is held by another process"
                keys.append(KEY_OF[c.name])
            problems.append(why)
    return {"problems": problems, "port_keys": keys, "ports": f.ports if f else {}}


def _curl_json(ctx, url: str) -> dict | None:
    r = ctx.run(["curl", "-fsS", "--noproxy", "*", "-m", "10", url], 20.0)
    if r.code != 0:
        return None
    try:
        got = json.loads(r.out)
    except ValueError:
        return None
    return got if isinstance(got, dict) and got.get("status") == "success" else None


FIX_ONLINE = "run `stile install --user` from a shell with network access (no --skip-online), then `stile heal`"


def _opt_out(m, p, id, res):
    """The result for a stack that is not wanted here, or None when it is wanted. Only D-L14 speaks for an opt-out."""
    f = facts(m, p)
    if f is None:
        return res(id, p, "ok", "the metrics stack lives on the wsl placement")
    if f.enabled:
        return None
    if id != "D-L14":
        return res(id, p, "ok", "the metrics stack is opted out (see D-L14)")
    if not f.reason:
        return res(id, p, "fail", "the metrics stack is required (ADR 0012) and machine.toml opts out with no reason",
                   'set reason = "..." beside enabled = false in [placements.wsl.metrics], or remove the opt-out')
    return res(id, p, "warn", f"the metrics stack is opted out: {f.reason}", "remove `enabled = false` from [placements.wsl.metrics]")


def check_components(m, p, ctx, res):
    if (r := _opt_out(m, p, "D-L14", res)) is not None:
        return r
    f = facts(m, p)
    got = doctor_components(m, p, ctx)
    if got["problems"]:
        fix = FIX_ONLINE
        if got["port_keys"]:
            fix = (f"set {', '.join(got['port_keys'])} in [placements.wsl.metrics] of machine.toml to a free port, then "
                   "`stile install --user`; " + FIX_ONLINE)
        return res("D-L14", p, "fail", "; ".join(got["problems"]), fix)
    return res("D-L14", p, "ok", "victoria-metrics, node_exporter, cadvisor, process-exporter and vmalert run at their pinned versions")


def check_targets(m, p, ctx, res):
    if (r := _opt_out(m, p, "D-L15", res)) is not None:
        return r
    f = facts(m, p)
    got = _curl_json(ctx, query_url(f, "up"))
    if got is None:
        return res("D-L15", p, "fail", f"VictoriaMetrics does not answer on 127.0.0.1:{f.vm_port}", "stile heal")
    state = {r.get("metric", {}).get("job"): (r.get("value") or [0, "0"])[1] for r in got.get("data", {}).get("result", [])}
    bad = [f"{j} is {'missing' if j not in state else 'down'}" for j in JOB_OF.values() if state.get(j) != "1"]
    if bad:
        return res("D-L15", p, "fail", "scrape targets: " + "; ".join(bad), "stile heal, then stile metrics status")
    return res("D-L15", p, "ok", f"all {len(JOB_OF)} scrape targets are up")


def check_samples(m, p, ctx, res):
    if (r := _opt_out(m, p, "D-L16", res)) is not None:
        return r
    f = facts(m, p)
    got = _curl_json(ctx, query_url(f, f"count(count_over_time(up[{FRESH_S}s]))"))
    if got is None:
        return res("D-L16", p, "fail", f"VictoriaMetrics does not answer on 127.0.0.1:{f.vm_port}", "stile heal")
    res_ = got.get("data", {}).get("result", [])
    n = float(res_[0]["value"][1]) if res_ else 0.0
    if n <= 0:
        return res("D-L16", p, "fail", f"no samples in the last {FRESH_S} s", "stile heal; check journalctl --user -u stile-metrics-vm")
    return res("D-L16", p, "ok", f"{int(n)} series have a sample in the last {FRESH_S} s")


def check_store(m, p, ctx, res):
    from .paths import paths_for
    if (r := _opt_out(m, p, "D-L17", res)) is not None:
        return r
    f = facts(m, p)
    store = layout(paths_for("wsl", ctx.env)).store
    r = ctx.run(["du", "-sb", store], 60.0)
    first = r.out.split()[:1]
    if r.code != 0 or not first or not first[0].isdigit():
        return res("D-L17", p, "unknown", f"du -sb {store} gave no answer")
    gb = int(first[0]) / 2 ** 30
    if gb > f.store_warn_gb:
        return res("D-L17", p, "warn", f"the metrics store is {gb:.1f} GiB, over the {f.store_warn_gb:g} GiB threshold "
                   f"(retention {f.retention})", "shorten retention in [placements.wsl.metrics] or raise store_warn_gb")
    return res("D-L17", p, "ok", f"the metrics store is {gb:.2f} GiB (warns above {f.store_warn_gb:g})")


def check_alerts(m, p, ctx, res):
    if (r := _opt_out(m, p, "D-L21", res)) is not None:
        return r
    f = facts(m, p)
    got = _curl_json(ctx, alerts_url(f))
    if got is None:
        return res("D-L21", p, "unknown", f"vmalert does not answer on 127.0.0.1:{f.vmalert_port}")
    data = got.get("data") if isinstance(got, dict) else None
    alerts = data.get("alerts") if isinstance(data, dict) else None
    raw_alerts = alerts if isinstance(alerts, list) else []
    firing = [a for a in raw_alerts if isinstance(a, dict) and a.get("state") == "firing"]
    if firing:
        items, summaries = [], []
        for a in firing:
            name = a.get("name") or (a.get("labels") or {}).get("alertname") or "alert"
            summary = (a.get("annotations") or {}).get("summary") or ""
            items.append({"name": name, "summary": summary, "labels": a.get("labels") or {}})
            summaries.append(f"{name}: {summary}" if summary else name)
        return res("D-L21", p, "warn", f"{len(firing)} vmalert alert(s) firing: " + "; ".join(summaries),
                   f"inspect {alerts_url(f)} and run `stile cpu report --since 1h`", alerts=items)
    return res("D-L21", p, "ok", "no vmalert alerts firing")


def heal_metrics(m: Machine, p: Placement, dry: bool, *, run=None, env: dict | None = None,
                 probe: Callable[[int], bool] = _tcp_open) -> list[dict]:
    """Start each component whose unit is not active (the declared-unit repair has already rewritten drifted files). A unit
    that hit its start limit is `reset-failed` first. A port another program holds is reported, never retried; once it is
    free a component install skipped is enabled and started. A missing binary is reported: heal never downloads."""
    from .heal import _act, user_env
    f = active(m, p)
    if f is None:
        return []
    from .paths import paths_for
    run = run or subprocess.run
    penv = user_env(dict(os.environ if env is None else env))
    lay = layout(paths_for(p, penv))
    held = read_held(lay)
    acts = []

    def sc(*args: str):
        return run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=60, env=penv,
                   stdin=subprocess.DEVNULL, **spawn.kw())
    for c in COMPONENTS:
        unit = UNIT_OF[c.name]
        state = (sc("is-active", unit).stdout or "").strip()
        if state == "active" or restarting_for_age(state, lambda: sc("show", "-p", "Result", "--value", unit).stdout or ""):
            continue
        if not os.access(lay.exe(c), os.X_OK):
            acts.append(_act(unit, "metrics", "failed", f"{c.name} {c.version} is not installed; run `stile install --user` online"))
        elif probe(f.ports[c.name]):
            acts.append(_act(unit, "metrics", "failed", f"{unit} is {state or 'down'} and 127.0.0.1:{f.ports[c.name]} is held "
                             f"by another process; set {KEY_OF[c.name]} in [placements.wsl.metrics] of machine.toml"))
        elif dry:
            acts.append(_act(unit, "metrics", "would", f"{unit} is {state or 'down'}; would reset-failed, enable and restart it"))
        else:
            sc("reset-failed", unit)
            if c.name in held:
                held.discard(c.name)
                write_held(lay, held)
            sc("enable", unit)
            r2 = sc("restart", unit)
            ok = r2.returncode == 0
            acts.append(_act(unit, "metrics", "fixed" if ok else "failed",
                             f"{unit} was down; restarted" if ok else f"{unit} would not restart: {(r2.stderr or '').strip()[:150]}"))
    return acts
