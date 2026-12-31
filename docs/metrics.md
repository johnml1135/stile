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
| process-exporter | 0.8.7 | CPU, memory and I/O per process group (rustc, cargo, dotnet, testhost, VBCSCompiler, msbuild, pwsh and python by script, sh loops, motif, pangloss, stile, claude). Restarted daily: it keeps every group it has seen |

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

VictoriaMetrics drops a target whose reply is over 16 MiB. The `StileScrapeReplyNearLimit` alert fires at 8 MiB
(`scrape_response_size_bytes`), and D-L21 reports it. `stile-metrics-process.service` has `RuntimeMaxSec=1d`, because
process-exporter never forgets a group; its counters restart from zero then, which `increase()` and `rate()` handle.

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

Files in the textfile folder, each written atomically (`stile/textfile.py`) by the code that produces the data. Nothing
is written when the folder does not exist (the stack is not installed).

| file, written by | metric | type and labels |
|---|---|---|
| `stile_admit.prom`, every admit answer | `stile_admit_decisions_total` | counter: `kind` (plain), `result` (granted, refused), `reason` (none, cpu_pressure, memory, disk, grant_interval, lock_busy, readonly, other) |
| | `stile_admit_queue_wait_seconds` | histogram of granted waits (buckets 1, 5, 15, 60, 300, 900, 3600 s) |
| | `stile_admit_waiting` | gauge `reason`: asks waiting now. A waiting ask counts once in `stile_admit_decisions_total` at its first refusal and once at its outcome (granted, or `gave_up` after 10 min quiet), never once per poll |
| | `stile_admit_wait_seconds`, `stile_admit_wait_max_seconds` | histogram `outcome` (start, gave_up) of first refusal to outcome (same buckets); gauge of the longest finished wait |
| `stile_trim.prom`, each `stile worktree trim --apply` deletion | `stile_trim_bytes_total` | counter by `repo`, `kind` (the last folder of the glob, e.g. `incremental`): bytes freed (btrfs exclusive when it could be asked, else apparent size); kept in `<state>/worktree/trim-counters.json` |
| `stile_worktree_auto.prom`, each six-hourly cleanup step that succeeds | `stile_worktree_swept_total`, `stile_worktree_trimmed_bytes_total`, `stile_worktree_auto_last_success_timestamp_seconds` | counters by `repo` (worktrees removed by the sweep; bytes freed by `trim --auto`) and a gauge by `step`; kept in `<state>/worktree/auto-cleanup.json` (docs/worktrees.md) |
| `stile_cwd_io.prom`, each `stile agents adopt` timer run (2 min) | `stile_cwd_write_bytes_total`, `stile_cwd_cancelled_write_bytes_total`, `stile_cwd_cpu_seconds_total`, `stile_cwd_rss_bytes` | counters and a gauge by `repo`: every process of the user, inside `stile run` or not (below) |

The `stile_textfile_last_write_timestamp_seconds{file}` gauge is in each file. `stile_admit` changes only on activity, so age them in hours.


Not published: stile's own CPU. cAdvisor already reports the metrics units and the stile slices
(`container_cpu_usage_seconds_total{id=~".*stile-.*"}`); only one-shot timer runs shorter than a scrape (heal,
cache trim) are undercounted.

For attribution by repo or worktree, run work in a `systemd-run --user --scope --unit=stile-<class>-<repo>-<id>`; cAdvisor
reports the unit name in the `id` label.

## Writes, CPU and memory per repo

`stile_run_*` covers only `stile run`. The sampler in `stile/cwdio.py` covers every process of the user, read from
`/proc` once per `stile agents adopt` timer run. The `repo` label is, in order:

- `sccache`, or `metrics` (the stack's own five programs), by program name, wherever it was started;
- `dotnet` for the reused .NET build servers (VBCSCompiler, and MSBuild nodes with `/nodeReuse:true`), which work for any
  repo;
- the machine-file repo that holds the process's cwd (its clone, `<repo>.worktrees/`, or any worktree whose `.git` file
  points into the clone), else the repo of the nearest ancestor whose cwd is in one;
- `agents` for claude or agy and what they started outside every repo, and for herdr's own processes;
- `other`, which includes a shell under herdr outside every repo.

The kernel adds a reaped child's counters to its parent, so the sampler subtracts what it had already counted for each
child that has gone. A child that lived and died between two samples is counted through its parent, under the parent's
repo: a short command run by an agent whose cwd is in no repo reads as `agents`, whatever folder the command used.

GB written per repo over 6 h (use `[24h]` for a day), before and after what was cancelled:

```
sum by (repo) (increase(stile_cwd_write_bytes_total[6h])) / 1e9
sum by (repo) (increase(stile_cwd_write_bytes_total[6h]) - increase(stile_cwd_cancelled_write_bytes_total[6h])) / 1e9
```

What reached the disks, and the part these counters do not explain. That rest is the kernel's own writes, but also those of
root's and other unreadable processes and the last intervals that are lost (both below). Put your disks in `device` (the ones that hold `/` and the
repos; leave swap out; `lsblk` shows them, and the names can change at a boot):

```
sum by (device) (increase(node_disk_written_bytes_total{device=~"sd[a-z]+"}[6h])) / 1e9
(sum(increase(node_disk_written_bytes_total{device=~"sdd|sde"}[6h]))
  - sum(increase(stile_cwd_write_bytes_total[6h])) + sum(increase(stile_cwd_cancelled_write_bytes_total[6h]))) / 1e9
```

CPU seconds and peak resident memory per repo (the peak of the 2-minute samples; shared pages count in each process), and
the `stile run` part of the writes, to set against the total:

```
sum by (repo) (increase(stile_cwd_cpu_seconds_total[6h]))
max_over_time(stile_cwd_rss_bytes[6h]) / 1e9
sum by (repo) (increase(stile_run_write_bytes_total[6h])) / 1e9
```

What this cannot know:

- **Which disk.** `/proc` counts bytes per process, not per device, so only the totals can be compared.
- **Filesystem work.** Journal, metadata and second copies of metadata are written by the kernel and belong to no process.
- **tmpfs.** Writes to a tmpfs are not in `write_bytes`; they use memory, not the disk.
- **Gross bytes.** `write_bytes` counts dirtied pages. Subtracting `cancelled_write_bytes` removes those dropped by a delete
  or truncate before writeback; the cancel is charged to the process that deleted, which may have another repo.
- **The last interval of some processes.** A process whose parent the sampler cannot read (the user's `systemd`, so the
  main process of a service or transient unit; `init`; another user) takes what it did since the last sample with it, and
  one that also started since then is not seen. The same holds when the parent ignores `SIGCHLD`.
- **Reparented processes.** A process whose parent died and which itself exits before the next sample is reaped elsewhere,
  but is subtracted from its dead parent's nearest living ancestor, whose growth then reads a little low for that interval.
- **Gaps.** A first sample, and the first after a boot, is a baseline only. The sampler's state is in
  `$XDG_RUNTIME_DIR/stile/` (tmpfs), so the counters start again at zero after a reboot, which `increase()` allows for.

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

Waste detectors: (a) a command kind at or above 5% of the machine during the minutes the machine was over 100%; (b) minutes the
background class burned over half a core while urgent or normal work stalled; (c) asks that
waited (count, median and longest wait) by reason. A section whose stile_*
series do not exist yet (they come from the textfile writers of #101 and #102) prints `no data yet (needs #101)` and the rest
still prints. Detectors that need data nobody records yet (repeat runs on an unchanged tree, cold dependency compiles,
re-admit loops per caller) are listed as pending. A store that holds less than the window says so and uses what it has.

`--write` also writes `cpu-digest-<date>.txt` and `.json` under `<state>/cpu-digest/` and drops that report's own files older
than 30 days. `stile-digest.timer` (user, daily 06:30, persistent) runs `stile-digest.service` for it: a oneshot in
`stile-background.slice` at `Nice=19` with idle IO. A store that does not answer fails the run, so the unit shows failed.

## The scorecard

```
stile scorecard collect [--day D] [--backfill N]   # idempotent; a plain run redoes the last 3 complete days
stile scorecard [--day D] [--repo R] [--json]      # at most 25 lines, flags first
python3 -m sqlite3 <state>/scorecard.sqlite 'select ...'
```

One SQLite file, `<state>/scorecard.sqlite` (`--db` picks another), with `run` (one row per build or test run, kept 90
days), `day_repo`, `day_machine`, `day_writer` and `flag`. Days are complete local days. `stile-digest.service` runs `collect` each
morning. No model and no estimate: a number that cannot be had is NULL, prints `no data` and is never green. Flags only
warn; the exit code is nonzero only when collecting failed.

**The log.** The machine file declares, per repo, the log its build and test tool writes, one JSON object a line. A stile
without this command rejects the key, so update stile first.

```toml
[scorecard.repos.example-app]
log = "{git_common}/receipts/runs.jsonl"   # or {cache}/..., {home}/...
everything = "all"                         # the target value that means the whole suite
release_modes = ["release"]                # never counted as whole-suite runs
build_dirs = ["target"]                    # build folders inside a worktree
[scorecard.repos.example-app.fields]       # ours = theirs; only ts (UTC, ISO 8601) is required; dots reach into objects
ts = "ts"
mode = "mode"
target = "packages"
worktree = "worktree"
head = "head"
tree = "tree"                              # a hash of the content that was built
filter = "filter"                          # the test filter: "" is none, absent is not recorded
wait_s = "slot_s"
build_s = "build_s"
test_s = "test_s"
total_s = "total_s"
exit = "exit"
compiled = "units"                         # over 0: something was compiled
written_bytes = "disk.bytes"               # bytes the run sent to disk, not build folder growth
```

`run` is unique on the repo and a hash of the line. A line without its newline waits for the next collect. When the log's
writer has trimmed away lines that were never read, days before what is left show `no data` for the run counts: a log must
hold more than the time between two collects. A day has no run counts either when the log is missing or empty at this
collect, or has no line in the day or after it (a quiet day and a log that stopped being written look the same until the
next line). Collecting a day again after its sources are gone keeps what was stored. A tool that logs a test and its inner build as two lines counts two runs.

**Other sources.** CPU and writes per repo are `stile_cwd_*` (every process in the repo, agents too; net of cancelled
writes); runs for CPU per run are `stile_run_total`. A series that did not exist before the day is read with
`increase_pure`: plain `increase` ignores a new counter's first value. Disks are the placement's `disks`. Linux gives
out device names at boot, so each disk reading is matched to the device its mount point was on in the same scrape and the
steps are added up, across restarts too; a reading with no match, or none in the 3 days before, makes that disk and day
`no data`. Writes between the last scrape and a shutdown are not measured. Merged commits
are first-parent commits on the base branch by commit time. Worktrees and build folders are looked at as they are, so only
the day just ended has them. Idle is 3 days with no change to the folder, HEAD, index or last reflog entry. Build size is
allocated bytes, so extents shared by reflink count in each worktree.

**Writers.** Two lists that overlap and are never added: folder labels (`stile_cwd_write_bytes_total`, net) and run kinds
(`stile_run_write_bytes_total` by repo label and kind, with the number of runs). A job's bytes are counted on the day it ends.

**Rules.** A rule fires when the value is over its limit, or over 1.5 times the median of the 14 days before (at least 7
with data) and also over the rule's floor, on two days running; `run_written_gb` and `other_written_gb` fire at once. A value over
on one day only is printed under its own heading. Replace a limit in the machine file:

```toml
[scorecard.limits]
disk_written_gb = 700
```

| rule | value per day | default limit | median floor |
|---|---|---|---|
| `cpu_per_run_s` | repo CPU seconds / `stile run` runs | median only | 300 |
| `disk_written_gb`, `repo_written_gb` | GB written, per disk and per repo | 500, 100 | 200, 20 |
| `free_lost_gb` | free GB lost, per disk | 30 | 10 |
| `worktrees`, `worktrees_idle` | counts | 60, 30 | 20, 10 |
| `build_gb` | build folders, GB | 60 | 20 |
| `repeats` | runs whose worktree, mode, target, filter and tree had passed; without tree (head is used) or filter, "at most" | 200 | 50 |
| `whole_suite` | target is `everything` and filter is `""`; not known when not recorded | median only | 3 |
| `recompiles` | compiled although worktree, mode, target, head and tree had passed before | 100 | 30 |
| `repeat_failures` | the same worktree, mode, target, filter and tree failing again (needs tree); shows the exit code | 30 | 10 |
| `wait_h` | slot wait hours | 12 | 2 |
| `run_written_gb` | the largest single write of one logged run; and every run kind's total for the day | 50 | at once |
| `other_written_gb` | GB written by each folder label that is not a declared repo | 200 | at once |

CPU hours and merged commits are shown side by side and no rule divides one by the other; the failed share has no rule.
