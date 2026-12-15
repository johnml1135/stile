# The metrics stack

A local time-series store for the WSL placement, so the daily digest and agents can ask "who used the CPU, memory and
disk, and how long did the machine stall" with a query instead of a guess. It is required
([ADR 0012](adr/0012-required-metrics-and-priority-classes.md)): `stile install --user` installs it with the defaults below
when `machine.toml` says nothing.

## Settings and opting out

```toml
[placements.wsl.metrics]          # optional: omit the table to take every default below
# enabled = false                 # opt out; needs a reason (doctor D-L14 warns and prints it; without one it fails)
# reason = "disk too small"
vm_port = 18428                   # VictoriaMetrics (the query port)
node_port = 9100                  # node_exporter
cadvisor_port = 18480             # cAdvisor
process_port = 9256               # process-exporter
vmalert_port = 18880              # vmalert
retention = "1y"                  # VictoriaMetrics -retentionPeriod
memory_percent = 10               # VictoriaMetrics -memory.allowedPercent (the default of 60 lets caches grow)
scrape_interval_s = 15            # node, cAdvisor, VictoriaMetrics, vmalert
process_interval_s = 30           # process-exporter (the dearest to scrape)
store_warn_gb = 20                # doctor D-L17 warns above this
```

`stile install --user` (online) places it. Everything listens on `127.0.0.1` only. The five ports must differ from each other,
from `bridge_port` and from `build.sccache_port`; when another program already listens on one, install writes that component's unit but neither enables nor starts it (the rest installs; it is recorded in `~/.local/state/stile/metrics/port-held.json`), says so in its result, and doctor D-L14 FAILs naming the port key to change. `stile heal` never retries a held port; once it is free heal does `reset-failed`, `enable` and `restart` and clears the record (so does a later `stile install --user`). Proxy environment variables are ignored for these local calls.

## What is installed

| component | version | what it gives |
|---|---|---|
| VictoriaMetrics single node (`victoria-metrics-prod`) | v1.158.0 | the store; scrapes the others itself from `scrape.yml` (no vmagent) |
| vmalert | v1.158.0 | evaluates `rules.yml` against the store (a placeholder recording rule today, no notifier) |
| node_exporter | 1.13.1 | only the cpu, meminfo, diskstats, filesystem, pressure (PSI), loadavg and textfile collectors |
| cAdvisor | v0.61.1 | CPU, memory and pressure per cgroup, so per `stile run` scope and per unit; whitelisted to `stile.slice` and `app.slice` of the user manager, plus `/non-systemd` (agent panes) and `/system.slice`, so the CPU report can split the CPU no unit accounts for |
| process-exporter | 0.8.7 | CPU, memory and I/O per process group (rustc, cargo, dotnet, testhost, VBCSCompiler, msbuild, pwsh and python by script, sh loops, motif, pangloss, stile, claude) |

Versions, URLs and sha256 digests are one table, `stile/metrics_manifest.py`. The binaries go to
`~/.local/share/stile/metrics-bin/<name>-<version>/`; the store to `~/.local/share/stile/metrics`; the rendered configs
(`scrape.yml`, `process-exporter.yml`, `rules.yml`) and the node_exporter textfile folder to `~/.local/state/stile/metrics/`.
The five units are `stile-metrics-{vm,node,cadvisor,process,vmalert}.service`, declared units (ADR 0008) running at
`Nice=10` and `IOSchedulingClass=idle`. A unit does not start when its binary is missing (`ConditionFileIsExecutable`).

**Downloads.** `stile install` fetches a missing binary, verifies the sha256 of the download against the table and
refuses on a mismatch, writing nothing for that component. With `--skip-online` (or `STILE_SKIP_ONLINE=1`) nothing is
downloaded: the units and configs are still written, the step lists the binaries it did not place, the units stay
dormant, and doctor D-L14 fails until `stile install --user` runs online. `stile heal` never downloads.

## Costs (measured in a 9 minute spike, 2026-12-14; the disk figure is an estimate, not a measurement)

About 0.35 GB resident in all (VictoriaMetrics about 290 MB at `memory_percent = 10`) and about 4 % of one core at 15 s
(process-exporter is 3 % of that, hence 30 s). About 4,500 series and 25 M samples a day; disk 15 to 100 MB a day, so
1 year is roughly 5 to 35 GB. Re-measure with `vm_data_size_bytes` after a day; D-L17 warns above `store_warn_gb`.

Known limits. process-exporter sees only processes alive at a scrape, so short-lived rustc, rustfmt and sh children are
undercounted; use cAdvisor's per-cgroup CPU (a `stile run` scope keeps its exited children) for totals. cAdvisor loses
the last scrape interval of a scope that ends. There is no per-cgroup I/O (the user manager delegates no io controller).

## Checks and repair

| id | status |
|---|---|
| D-L14 | FAIL when a component is not installed, reports another version than the pin, or its unit is not active (fix: `stile install --user` with network access and no `--skip-online`, then `stile heal`). An opt-out WARNs and names its reason; an opt-out with no reason FAILs. D-L15..D-L17 pass on an opt-out |
| D-L15 | FAIL when a scrape target (`up`) is down or missing, or VictoriaMetrics does not answer |
| D-L16 | FAIL when no series has a sample in the last 2 minutes |
| D-L17 | WARN when the store is larger than `store_warn_gb` |

`stile heal` restarts a component whose unit is not active, after `systemctl --user reset-failed` so a unit that hit its start limit recovers (a missing binary or a port held by another program is reported). D-U1 also lists the five units.

## Query it

```
stile metrics status                       # targets up/down, newest sample age, store size
stile metrics query 'up'                   # a table, one row per series
stile metrics query --json 'sum by (groupname)(increase(namedprocess_namegroup_cpu_seconds_total[24h]))'
stile metrics query --time 2026-12-14T09:00:00Z 'node_load1'
```

`--json` prints `{query, result_type, result}` with the store's own series objects. The query is an instant query;
MetricsQL and PromQL both work. Useful digest queries:

```
topk(10, sum by (groupname)(increase(namedprocess_namegroup_cpu_seconds_total[24h])))
topk(10, sum by (id)(increase(container_cpu_usage_seconds_total{id=~".*stile.*(scope|slice)"}[24h])))
1 - avg(rate(node_cpu_seconds_total{mode="idle"}[24h]))
max_over_time(rate(node_pressure_cpu_waiting_seconds_total[5m])[24h:5m])
max_over_time((1 - node_memory_MemAvailable_bytes/node_memory_MemTotal_bytes)[24h:1m])
node_filesystem_avail_bytes{mountpoint=~"/|/home/you/work"}
```

The node_exporter textfile folder takes `*.prom` files (a finished `stile run` can leave a per-run line there).

## What stile publishes itself

Three files in the textfile folder, each written atomically (`stile/textfile.py`) by the code that produces the data. Nothing
is written when the folder does not exist (the stack is not installed).

| file, written by | metric | type and labels |
|---|---|---|
| `stile_admit.prom`, every admit answer | `stile_admit_decisions_total` | counter: `kind` (plain, lease, seed, release-blocker, lease-shrink), `result` (granted, refused), `reason` (none, cpu_pressure, load, build_jobs, memory, disk, grant_interval, lock_busy, readonly, other) |
| | `stile_admit_queue_wait_seconds` | histogram of granted waits (buckets 1, 5, 15, 60, 300, 900, 3600 s) |
| | `stile_admit_waiting` | gauge `reason`: asks waiting now. A waiting ask counts once in `stile_admit_decisions_total` at its first refusal and once at its outcome (granted, or `gave_up` after 10 min quiet), never once per poll |
| | `stile_admit_wait_seconds`, `stile_admit_wait_max_seconds` | histogram `outcome` (start, gave_up) of first refusal to outcome (same buckets); gauge of the longest finished wait |
| `stile_leases.prom`, the load sampler (each run, from its own two process snapshots) | `stile_leases`, `stile_lease_jobs` | gauges by `repo`: live leases and their jobs |
| | `stile_lease_declared_jobs`, `stile_lease_used_cpu_cores` | gauges by `repo`, `worktree`, summed over every holder in that worktree: declared jobs against measured cores. Cores = growth of the holder trees' cumulative CPU (utime+stime+cutime+cstime of the holder and its live descendants) since the previous sampler run, over the wall time between runs; the totals are kept in `<state>/load/lease-cpu.json` keyed by holder pid and start. A holder's first run has no reading. |
| `stile_builds.prom`, each recorded build check | `stile_build_check_result` (value 1, `result` label), `stile_build_check_last_duration_seconds`, `stile_build_check_last_work`, `stile_build_check_last_timestamp_seconds` | gauges by `repo`, `check`: the last result per repo |
| `stile_trim.prom`, each `stile worktree trim --apply` deletion | `stile_trim_bytes_total` | counter by `repo`, `kind` (the last folder of the glob, e.g. `incremental`): bytes freed (btrfs exclusive when it could be asked, else apparent size); kept in `<state>/worktree/trim-counters.json` |

The `stile_textfile_last_write_timestamp_seconds{file}` gauge is in each file. Alert on `time() - stile_textfile_last_write_timestamp_seconds{file="stile_leases"} > 300` (the sampler runs every minute) so a dead sampler shows; `stile_admit` and `stile_builds` change only on activity, so age them in hours.

Still missed by the used-cores gauge: CPU of descendants reparented away from the holder's tree (a daemonised child), and work done outside the tree (a systemd unit, Windows interop).

Not published: stile's own CPU. cAdvisor already reports follow-main, the metrics units and the stile slices
(`container_cpu_usage_seconds_total{id=~".*stile-.*"}`); only one-shot timer runs shorter than a scrape (load sample, heal,
cache trim) are undercounted.

For attribution by repo or worktree, run work in a `systemd-run --user --scope --unit=stile-<class>-<repo>-<id>`; cAdvisor
reports the unit name in the `id` label.

## The CPU report and the daily digest

```
stile cpu report [--since 24h] [--json] [--write]
```

One page from queries against the local store (no other source): utilisation (busy cores and runnable load against the core
count, mean and p95, the share of time over 100% and 200%), PSI stall for cpu, memory and io and the cpu stall of each stile
class slice, the top CPU piles with their share of the machine (process groups, marked a LOWER BOUND because process-exporter
misses short processes; cAdvisor units and scopes, which are exact; stile classes; `stile run` records once #102 writes them),
memory peaks, disk writes by group and device, stile's own overhead, waste detectors, and a "pull back" line naming the three
biggest non-interactive piles (stile-agents scopes and stile's own units are never suggested). It also says how much of the busy
CPU the two attribution sources see, so a pile that runs outside both shows up as the gap.

Waste detectors: (a) a command kind at or above 5% of the machine during the minutes the machine was over 100%; (b) jobs a lease
asked for against cores its tree used (flagged outside 0.5 to 1.5); (c) minutes the background class burned over half a core
while urgent or normal work stalled; (d) no-op checks that still did work; (e) asks that waited (count, median and longest wait) by reason. A section whose stile_*
series do not exist yet (they come from the textfile writers of #101 and #102) prints `no data yet (needs #101)` and the rest
still prints. Detectors that need data nobody records yet (repeat runs on an unchanged tree, cold dependency compiles,
re-admit loops per caller) are listed as pending. A store that holds less than the window says so and uses what it has.

`--write` also writes `cpu-digest-<date>.txt` and `.json` under `<state>/cpu-digest/` and drops that report's own files older
than 30 days. `stile-digest.timer` (user, daily 06:30, persistent) runs `stile-digest.service` for it: a oneshot in
`stile-background.slice` at `Nice=19` with idle IO. A store that does not answer fails the run, so the unit shows failed.
