# 0012. A required metrics stack, and priority classes instead of caps

Status: accepted (owner, 2026-12-14; epic: see the issue list below)

## Context
On 2026-12-14 load1 reached 78 on a 20-core machine, and the admit gate (a load-average ceiling and declared job counts) could
neither prevent it nor say afterwards where the CPU went. Declared jobs are not CPU: a 4-job grant ran at 4.4 cores, a dotnet
build used far more than it declared, and about 3 cores of stile's own and lanes' unadmitted tooling ran at the peaks. A spike
the same day (versions, costs and queries measured on this machine) found the standard tools that fill the gap.

Goals (owner):
- Urgent work is never held up by background work.
- CPU is used near 100% by design. SSD and RAM use is minimal by design.
- Unneeded CPU work is found and removed.
- Monitoring says "we are at 200%, pull back X" or "rustfmt took 10% of CPU today".

These are priorities, not enforced caps.

## Decision
- **A metrics stack is required**, built from standard tools and installed, healed and checked by stile; doctor fails when it is
  missing or stale. All listen on localhost only, scrape every 15 s, and are pinned to a version and sha256-verified:
  - VictoriaMetrics single-node (v1.158.0 in the spike): store at `~/.local/share/stile/metrics` on the ext4 root, retention 1y,
    `-memory.allowedPercent=10` (the default 60% lets caches grow), scraping through `-promscrape.config` (no vmagent).
  - node_exporter (v1.13.1): PSI, cpu, meminfo, diskstats, filesystem and textfile; all other collectors off.
  - cAdvisor (v0.61.1) with `-docker_only=false`: per-cgroup cpu, memory and PSI, labelled with the unit name.
  - process-exporter (v0.8.7) at 30 s: which command kinds are running, their memory and IO. It is not used for CPU totals.
  - vmalert: live warnings from the same data.
  - Windows: windows_exporter scraped at `127.0.0.1:9182` (mirrored networking), a later step.
  - Measured cost: about 0.35 GB RSS and about 4% of one core in total.
- **Exact CPU comes from cgroups, not process sampling.** Heavy work runs in a stile scope:
  `stile run --class urgent|normal|background [--jobs N] -- cmd` starts a transient systemd user scope whose unit name carries
  the class, repo, worktree and pane. A cgroup's `cpu.stat` includes children that already exited, so the total is complete.
  Scrapes lose the last 15 s before a scope disappears, so at scope exit stile writes a final line to the node_exporter textfile
  directory.
- **Priority classes are slices**, with no CPU caps: `stile-urgent.slice` (high `CPUWeight`), `stile-normal.slice` (100) and
  `stile-background.slice` (`CPUWeight=idle` set on the slice). Background is seed builds, follow-main, cache trim, heal, scans,
  flake and fuzz loops and long lane runs. Idle starves completely under contention, so a background loop makes no progress
  while normal work saturates the cores; stile pairs it with a hold or timeout policy.
- **Moving herdr under the user manager is step 1 of the rollout, a prerequisite for classes** (coordinator correction,
  2026-12-14). `CPUWeight` (idle included) only orders siblings inside one parent. herdr, every agent pane and every build an
  agent runs outside a stile scope live in the root-level `/non-systemd` cgroup, a sibling of `user.slice` at weight 100. So
  `stile-background.slice` work, however idle inside `user@1000.service`, still gets up to about 50% of the CPU against agent
  work in `/non-systemd` under contention. herdr therefore runs as a user service (or its server moves into a
  `stile-interactive` or agents slice) so that all agent work lives inside the user manager, with per-pane scopes for exact
  per-pane CPU. `/non-systemd` is root-owned, so migrating a live herdr through `cgroup.procs` needs root or a herdr restart:
  an owner-scheduled step. After that, leads move their heavy work into stile scopes through their entry scripts (`pg.ps1`,
  `build.ps1`).
- **The digest** is `stile cpu report [--since 24h]`. It runs the spike's PromQL/MetricsQL queries and reports utilisation against
  cores, overcommit and PSI stall of urgent and normal work, the top piles by command kind, pane, repo and class, memory peaks,
  disk writes, and waste detectors: repeat runs on unchanged trees, no-op builds that did work, cold dependency compiles,
  re-admit loops, asked against used jobs, and stile's own overhead. A daily timer writes it under stile's state dir; the
  copy-on-write lead routes per-lead items.
- **Admission changes later.** Normal and urgent work is gated on RAM and on PSI stall of the urgent and normal slices instead of
  load average; background needs no CPU grant; the age ramp and the projection are removed after a week of data. The seed
  ceiling fix is separate and in flight (branch `background-idle-seed-ceiling`).

## Alternatives rejected
- **Netdata.** Costs more, groups only by name patterns, and its scripted queries are weak.
- **Our own time-series store.** A maintained single binary already does this at 0.7% of a core.
- **Enforced CPU caps.** The owner prefers priorities: near 100% use is the goal, and a cap idles cores while urgent work is absent.
- **Process sampling for CPU totals.** Measured: a loop of 1 s children burned 57.3 CPU-s while process-exporter reported 0.02 s;
  a mixed run captured about 55%. Short processes (rustc, rustfmt, sh) are invisible. systemd_exporter was also rejected: in user
  mode it gives unit state only, no cpu, memory or IO.

## Findings the decision rests on
- `CPUWeight=idle` on a scope alone fails: its parent slice still had weight 100 and competed as an equal (the idle scope got
  more CPU than each normal one). Set on the slice, normal scopes took 98 s against 2.5 s.
- The user manager delegates only the cpu, memory and pids controllers, so there is no per-scope IO; per-process IO comes from
  process-exporter.
- Since boot, `user.slice` used 210,879 CPU-s and `/non-systemd` 165,253; `herdr-x-pump.service` alone used 14,915 CPU-s
  (about 7% of a core continuously).

## Consequences
- doctor gains checks for the stack's units, versions and freshness; install and heal manage them (ADR 0008).
- The stack costs about 0.35 GB RSS and 4% of one core, and the store grows an estimated 15-100 MB a day (not yet measured over
  24 h; re-measure with `vm_data_size_bytes`).
- Rollout order: (1) herdr and the panes under the user manager, (2) the metrics stack, (3) `stile run` and slices, (4) the digest,
  then lead adoption, windows_exporter, admission changes. Until step 1 is done, classes do not protect agent work from
  background work at all, because the two sit in different top-level cgroups at equal weight.
- Until leads adopt `stile run`, unscoped work stays at equal weight with everything else and the digest can only see it by process.
- No cap is ever added by this decision. A class orders work; it does not refuse it.
- Related: stile#35 (admit gate design), stile#82 (cache-trim CPU), stile#93 (admit leases undercount dotnet).
