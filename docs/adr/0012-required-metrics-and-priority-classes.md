# 0012. A required metrics stack, and priority classes instead of caps

Status: accepted (stile#108). The owner approved the lead's recommendations on 2026-12-14: "Do it - integrate it directly into
stile - have it be required. Use this for feedback into what is actually taking time. Do your recommendations." Those
recommendations are decided here: VictoriaMetrics with exporters, vmalert live warnings, about 1y retention, the
urgent/normal/background classes, the digest with waste detectors, and admission on RAM and PSI. Details the recommendations did
not fix are marked "lead's choice".

## Context
On 2026-12-14 load1 reached 78 on a 20-core machine, and the admit gate (a load-average ceiling and declared job counts) could
neither prevent it nor say afterwards where the CPU went. Declared jobs are not CPU: a 4-job grant ran at 4.4 cores, a dotnet
build used far more than it declared, and about 3 cores of stile's own and lanes' unadmitted tooling ran at the peaks. A spike
the same day measured versions, costs and queries on this machine.

Goals (owner):
- Urgent work is never held up by background work.
- CPU is used near 100% by design. SSD and RAM use is minimal by design.
- Unneeded CPU work is found and removed.
- Monitoring says "we are at 200%, pull back X" or "rustfmt took 10% of CPU today".

These are priorities, not enforced caps.

One exception, approved by the owner on 2026-12-22 (#163): each agent pane scope has a memory limit, so that one runaway
cannot starve every session (docs/agent-slices.md, "The pane memory limit").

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
  - Measured cost, without vmalert (not measured): about 0.35 GB RSS and 1.5-4% of one core, with process-exporter at 30 s.
- **Exact CPU comes from cgroups, not process sampling.** Heavy work runs in a stile scope:
  `stile run --class urgent|normal|background [--jobs N] -- cmd` starts a transient systemd user scope whose unit name carries
  the class, repo, worktree and pane. A cgroup's `cpu.stat` includes children that already exited, so the total is complete.
  Scrapes lose the last 15 s before a scope disappears, so at scope exit stile writes a final line to the node_exporter textfile
  directory.
- **Priority classes are slices**, with no CPU caps: `stile-urgent.slice` (high `CPUWeight`), `stile-normal.slice` (100) and
  `stile-background.slice` (`CPUWeight=idle` set on the slice). The CPUWeight values for urgent and any `MemoryLow` are the lead's
  choice and not yet set. Background is seed builds, follow-main, cache trim, heal, scans,
  flake and fuzz loops and long lane runs. Idle starves completely under contention, so a background loop makes no progress
  while normal work saturates the cores; a hold or timeout policy for it is the lead's choice, still open.
- **Moving herdr under the user manager is step 1 and a prerequisite for classes.** `CPUWeight` (idle included) only orders
  siblings inside one parent. herdr, every agent pane and every build outside a stile scope run in the root-level
  `/non-systemd` cgroup, an equal-weight sibling of `user.slice`, so background work still competes with agent work as an equal
  (about half the CPU under contention by weight; not measured). herdr therefore runs as a user service (or in a
  `stile-interactive` slice) with per-pane scopes for exact per-pane CPU. `/non-systemd` is root-owned: migrating a live herdr
  needs root or a herdr restart, an owner-scheduled step. Then leads move heavy work into scopes through `pg.ps1` and `build.ps1`.
- **The digest** is `stile cpu report [--since 24h]`. It runs the spike's PromQL/MetricsQL queries and reports utilisation against
  cores, overcommit and PSI stall of urgent and normal work, the top piles by command kind, pane, repo and class, memory peaks,
  disk writes, and waste detectors (the list is the lead's choice): repeat runs on unchanged trees, no-op builds that did work, cold dependency compiles,
  re-admit loops, asked against used jobs, and stile's own overhead. A daily timer writes it under stile's state dir; the
  copy-on-write lead routes per-lead items.
- **Admission changes later** (decided as a direction; the timing is the lead's choice). Normal and urgent work is gated on RAM and on PSI stall of the urgent and normal slices instead of
  load average; background needs no CPU grant; the age ramp and the projection are removed (done in #106, on a day of measurements, since the PSI gate made them redundant). The seed
  ceiling fix is separate and in flight (branch `background-idle-seed-ceiling`).

## Alternatives rejected
- **Netdata.** Not measured; the lead judged it heavier, name-pattern grouping only, with weak scripted queries.
- **Our own time-series store.** A maintained single binary already does this at 0.7% of a core.
- **Enforced CPU caps.** The owner prefers priorities: near 100% use is the goal, and a cap idles cores while urgent work is absent.
- **Process sampling for CPU totals.** Measured: a loop of 1 s children burned 57.3 CPU-s while process-exporter reported 0.02 s;
  a mixed run captured about 55%. Short processes (rustc, rustfmt, sh) are invisible. systemd_exporter was also rejected: in user
  mode it gives unit state only, no cpu, memory or IO.

## Measurements behind it
- `CPUWeight=idle` on a scope alone failed (it got more CPU than each normal scope); on the slice, normal scopes took 98 s
  against 2.5 s.
- The user manager delegates only cpu, memory and pids: no per-scope IO; per-process IO comes from process-exporter.
- Since boot, `user.slice` used 210,879 CPU-s, `/non-systemd` 165,253, and `herdr-x-pump.service` alone 14,915 (about 7% of a
  core).

## Consequences
- Rollout order: (1) herdr and panes under the user manager (#99); (2) the metrics stack (#100); (2b) the stile /metrics textfile
  (#101, before #102 and #103); (3) `stile run` and slices (#102); (4) the digest (#103); then lead adoption (#104),
  windows_exporter (#105) and admission changes (#106). herdr-x-pump CPU (#107) is independent. Until step 1 is done, classes do
  not protect agent work.
- The stack costs a few percent of one core and the store grows an estimated 15-100 MB a day (not measured over 24 h; check
  `vm_data_size_bytes`).
- doctor gains checks for the stack's units, versions and freshness; install and heal manage them (ADR 0008).
- Admission (#106) gates on PSI, not load: normal needs cpu some avg10 < 40% and avg60 < 50% and memory full avg10 < 10%;
  urgent (release-blocker) 80% / 90% / 25%. Evidence: over 3 h load1 averaged 222% of cores while cpu "some" averaged 37%
  (load counts IO wait and lags); leases sat idle while counted (14 declared jobs, 0.4 cores used), so the jobs count charges
  measured cores once read. The age ramp and the grant projection are removed: they existed to forecast load, which a
  measured stall makes unnecessary; fairness is a FIFO behind an older ticket that waits for CPU. New reason `cpu_pressure`.
- Related: stile#35 (admit gate design), stile#82 (cache-trim CPU), stile#93 (admit leases undercount dotnet).
- `stile-load`, `stile-heal` and `wsl-cache-trim` are SYSTEM units in `system.slice`, outside the user manager, so
  `stile-background.slice`'s `CPUWeight=idle` does not reach them; they rely on their own `Nice=19`, idle IO and `CPUWeight=idle`
  inside `system.slice`. Adopting herdr moves its scopes under `user@1000.service`: stopping the user manager (linger is on; a
  WSL shutdown kills everything anyway) now ends every agent, which `/non-systemd` panes were outside of.
