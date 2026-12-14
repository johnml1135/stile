# stile run --class (issue 102, ADR 0012)

```
stile run --class urgent|normal|background [--jobs N] [--name LABEL] [--json] -- <command> [args...]
```

Runs the command here, in a transient systemd user scope under `stile-<class>.slice` (weights only, no CPU caps), after
admission. Stdin, stdout and stderr stay attached; the exit code is the command's (a signal death is 128 + the signal).
`--class` and `--placement` are separate modes of `stile run`; combining them is refused.

## What starts

`systemd-run --user --scope --slice=stile-<class>.slice --unit=<name> --collect -- python -m stile.runclass ... -- <command>`.
systemd-run execs into a small wrapper inside the scope; the wrapper starts the command, forwards SIGTERM, SIGHUP and SIGQUIT to
it (a terminal's Ctrl-C already reaches both), waits, and reads the scope's own cgroup before it exits, so nothing is lost to
`--collect`. The caller process stays outside the scope, holds the admission lease for exactly the run's lifetime (the lease
dies with it, SIGKILL included), and forwards SIGTERM and SIGHUP to the scope.

Unit name: `stile-<class>-<repo>-<worktree>-<pane>-<kind>-<6 hex>.scope`. Each component is reduced to letters, digits and `_`
(at most 24 characters), so it holds no dash and needs no systemd escaping. Repo is the git toplevel's repo name
(`<repo>.worktrees/<wt>` maps to `<repo>`), worktree its directory name, pane `HERDR_PANE_ID` (`nopane` when unset), kind is
`--name` or the command's basename. cAdvisor labels CPU by this name.

## Admission

| Class | Admission |
|---|---|
| normal | `stile admit --jobs N --lease` for the run's own process. Waits (polls every 5 s, says why every 60 s) while admit answers 10. |
| urgent | The same, and when that waits, the release-blocker path with the reason `stile run --class urgent <kind>`: load ceiling doubled, jobs cap skipped; memory and disk floors, and the repo's single release-blocker lease, stay. The lease is held by the run, so it ends with it. A held slot makes the run wait like normal. |
| background | Only the read-only, memory and disk floors (`admit.admit_floors`): no load ceiling, jobs cap, grant interval, queue ticket or lease, because the idle class takes no CPU from anyone. `--jobs` still sizes the memory ask. |

Pair background with a time limit when it matters: `idle` weight starves fully under constant load.

## Exit record

When the command exits, the wrapper adds one run to an aggregate `<state>/run-class/run-class.json`, keyed
`class|repo|kind`, and rewrites the node_exporter textfile `stile_run.prom` (through `stile.textfile.write_metrics` once issue
101 lands it; until then an equivalent atomic write in the metrics layout's textfile directory). Per key, never per run (at
most 200 keys; more fold into kind `other`):

`stile_run_total`, `stile_run_failed_total`, `stile_run_unscoped_total`, `stile_run_cpu_seconds_total` (counters),
`stile_run_memory_peak_max_bytes`, `stile_run_last_exit_code`, `stile_run_last_cpu_seconds`,
`stile_run_last_memory_peak_bytes`, `stile_run_last_end_timestamp_seconds` (gauges). CPU is the scope's `cpu.stat usage_usec`
(children that already exited included); memory is `memory.peak`. A wrapper killed with SIGKILL writes nothing.

## Without systemd

If `systemd-run` is not on PATH or the user manager's bus is missing, the command runs through the same wrapper with no scope,
a warning on stderr, and the record counted in `stile_run_unscoped_total` (CPU and memory then come from `getrusage` of the
children). The class does not apply.

## Windows

No cgroups: after admission the command runs directly, at BELOW_NORMAL priority for background and the normal priority
otherwise. No exit record.
