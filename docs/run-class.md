# stile run --class (issue 102, ADR 0012)

```
stile run --class urgent|normal|gpu|background [--name LABEL] [--json] -- <command> [args...]
```

Runs the command here, in a transient systemd user scope under `stile-<class>.slice` (weights only, no CPU caps), after
admission. Stdin, stdout and stderr stay attached; the exit code is the command's (a signal death is 128 + the signal).
`--class` and `--placement` are separate modes of `stile run`; combining them is refused.

## What starts

`systemd-run --user --scope --slice=stile-<class>.slice --unit=<name> --collect -- python -m stile.runclass ... -- <command>`.
systemd-run execs into a small wrapper inside the scope; the wrapper starts the command, forwards SIGTERM, SIGHUP and SIGQUIT to
it, waits, and reads the scope's own cgroup before it exits, so nothing is lost to
`--collect`. The caller process stays outside the scope. Both processes install their signal handlers before they spawn the next one, so a
signal in the spawn window is kept and forwarded as soon as the child exists. SIGTERM, SIGHUP and SIGQUIT are always passed
down (caller to wrapper to command); SIGINT is passed only when stdin is not a terminal, because a terminal's Ctrl-C already
reaches the whole foreground group.

## Stopping a run

After TERM, HUP, QUIT, or an INT that did not come from a terminal, the command gets the signal. Once it has ended, or 10 s
later (`STOP_GRACE_S`), everything still in the run's own scope is ended too, children that called `setsid` included: TERM,
then KILL 10 s later (`STOP_KILL_S`). That includes a build server that this run started and other runs may be using. The
exit code is still the command's and the exit record is written; the io of what was ended this way can be missing (the run
then counts as estimated).

- A terminal's Ctrl-C ends the scope only if the command then exits by it (killed by INT, or exit 130). A debugger or REPL
  that handles it goes on, and nothing else is ended.
- Only stdin tells whether an INT came from a terminal: with stdin piped or redirected, Ctrl-C counts as a stop.
- A run that ends without a signal is left alone: a background process it leaves behind keeps running.
- Without a scope of its own (the unscoped fallback, a nested run) only the command gets the signal. Stopping a nested run
  therefore never ends other processes of the outer run; stopping the outer run ends them all.
- SIGKILL cannot be caught, and no scope property ends a scope when one of its processes dies. A killed wrapper (the
  `stile.runclass` process) leaves the command and its children running with no exit record; `systemctl --user stop <unit>`
  ends them. A killed caller leaves the run going, as below.

Nothing is reserved after admission. If the caller is killed the command keeps running in its scope and still writes its exit
record; it is never unaccounted.

The exception is a deliberate stop. When the caller runs inside a user `.service` (not a pane scope, a plain shell or a system
service), the scope is `PartOf=` that service, so `systemctl --user stop <service>` stops the run too. A service that is killed
or ends by itself leaves the scope alone, and so does `systemctl --user restart` (systemd cannot restart a scope): stop it, then
start it.

Unit name: `stile-<class>-<repo>-<worktree>-<pane>-<kind>-<6 hex>.scope`. Each component is reduced to letters, digits and `_`
(at most 24 characters), so it holds no dash and needs no systemd escaping. Repo is the git toplevel's repo name
(`<repo>.worktrees/<wt>` maps to `<repo>`), worktree its directory name, pane `HERDR_PANE_ID` (`nopane` when unset), kind is
`--name` or the command's basename. cAdvisor labels CPU by this name.

## Admission

| Class | Admission |
|---|---|
| normal | The queued pressure, memory, swap and disk gate (README "Admission"), ticketed by the run's own pid. Waits (polls every 5 s, says why every 60 s) while it refuses. While memory is short (`< reserve + 25% of RAM`), the grant interval applies even when CPU is calm, and swap used >= 35% refuses. |
| urgent | The same gate with the urgent pressure limits (and swap limit 65% while memory is short), and it never queues behind waiting asks. Memory and disk floors stay. This is how release work gets through. |
| gpu | GPU feeders (`stile-gpu.slice`, `CPUWeight=50`, below normal builds and above idle background). Admitted through the same memory, swap and disk floors and 10 s start spacing as background, with no CPU PSI queue, so feeders start when RAM, swap and disk are healthy without waiting behind CPU builds. Left out of `admit.cgroup_roots()` so its CPU waits do not gate normal builds. |
| background | Only the read-only, memory, swap and disk floors (`admit.admit_floors`): no load ceiling, grant interval or queue ticket, because the idle class takes no CPU from anyone. Starts are spaced: under a small lock, one background start per 10 s (`BACKGROUND_SPACING_S`), and the floors are read afresh after the wait, so MemAvailable already includes what the previous start allocated. Without it, several runs passing the floors on one reading would start together. |

`stile-background.slice` also carries `MemoryHigh=75%` (of physical RAM, about 23 GiB on this 31 GiB machine). It is a throttle:
past it the kernel reclaims and slows the slice's allocators, it never kills and caps no CPU. It leaves the last quarter for
agents and the system; the slice's own start spacing and the floors keep it from reaching it by surprise. D-S1 does not check it.

Pair background with a time limit when it matters: `idle` weight starves fully under constant load.

## Exit record

When the command exits, the wrapper adds one run to an aggregate `<state>/run-class/run-class.json`, keyed
`class|repo|kind`, and rewrites the node_exporter textfile `stile_run.prom` (through `stile.textfile.write_metrics` once issue
101 lands it; until then an equivalent atomic write in the metrics layout's textfile directory). Per key, never per run (at
most 200 keys; more fold into kind `other`):

`stile_run_total`, `stile_run_failed_total`, `stile_run_unscoped_total`, `stile_run_cpu_seconds_total` (counters),
`stile_run_memory_peak_max_bytes`, `stile_run_last_exit_code`, `stile_run_last_cpu_seconds`,
`stile_run_last_memory_peak_bytes`, `stile_run_last_end_timestamp_seconds` (gauges). CPU is the scope's `cpu.stat usage_usec`
(children that already exited included); memory is `memory.peak`. The run's own block io is
`stile_run_write_bytes_total` and `stile_run_read_bytes_total`: the scope's `io.stat` (`rbytes`/`wbytes` summed over devices)
when readable, else the wrapper's `/proc/self/io` `read_bytes`/`write_bytes` delta across the run (a reaped child's counters
fold into its parent's, and `write_bytes` counts at page-dirty time, so pending writeback is included). A scoped run
adds to that delta the `/proc/<pid>/io` counters of every other process still in its scope, and counts as estimated (a lower
bound) if one of them cannot be read. Not covered: what such a process writes after the command has exited; what a detached
process wrote if it exits before the command does and nothing in the run reaps it; and work done for this run by a process that
an earlier run started (a long-lived build server or Motif Worker). Only when the wrapper's own counters are unreadable, or the run is unscoped without it, `getrusage(RUSAGE_CHILDREN)` `ru_inblock`/`ru_oublock` x 512, an
estimate that misses flusher-thread writeback. `stile_run_io_estimated_total` counts the runs that used this
estimate or had an unreadable leftover process. `stile cpu report` lists the top writers by kind. A wrapper killed with SIGKILL writes nothing. The `last_*`
series stay per key forever: alert on the age of `stile_run_last_end_timestamp_seconds` (for example
`time() - stile_run_last_end_timestamp_seconds > 3600` for a job expected hourly) and read `stile_run_last_exit_code` only
together with it. Keys past 200 fold into kind `other` (up to 20 such keys), then into one `other|other|other` key.

## Without systemd

If `systemd-run` is not on PATH or the user manager's bus is missing, the command runs through the same wrapper with no scope,
a warning on stderr, and the record counted in `stile_run_unscoped_total` (CPU and memory then come from `getrusage` of the
children). The class does not apply.

## Windows

There is no CPU gate and no queue on Windows: admission is the memory and disk floors plus the grant interval (waiting runs poll; the first to find the interval open starts), and the class sets the priority.

No cgroups, so no slices and no systemd. After admission `stile run --class C -- cmd` starts the command directly in the
caller's console at a process priority per class: urgent ABOVE_NORMAL, normal and gpu BELOW_NORMAL, background IDLE. The command
joins a Job Object (kernel32 through ctypes) that reports its CPU time, peak memory and bytes read and written when it
ends, and the same exit record and `stile_run_*` metrics are written as on Linux. The environment, `--cwd` and the exit code
pass through. If the job cannot be made or assigned the command still runs, with no figures and the record counted unscoped.
`--cwd DIR` (both placements) sets the directory the command runs in and the repo it is named for.

Details. The command is started suspended, put in the job, then resumed, so nothing it starts escapes the accounting. The
job also carries the class's priority, so a grandchild gets the same priority as the command (without it Windows hands on
only IDLE and BELOW_NORMAL, and an urgent grandchild would run at Normal). The first word is resolved through `PATH` and
`PATHEXT`, so `stile run --class normal -- code --version` finds `code.cmd`. On Ctrl-C the command gets a few seconds to
stop (the console delivers the Ctrl-C to it as well), the exit record is written and stile exits 130. If stile itself is
killed the command keeps running, as a systemd scope outlives its wrapper on Linux, but with no exit record.

## Memory cap

`--memory-max SIZE` (K, M or G suffix, powers of 1024) caps the command's memory; `--memory-max none` (or `off`) means no cap,
in any class. Without the option a `background` run gets the machine file's `background_memory_max` for its placement
(default `"8G"`; `"off"` for none; below `1G` is refused). `urgent`, `normal` and `gpu` runs have no default. A `background`
run that has a cap says so on stderr when it starts, for example
`stile run: memory cap 8G (default for background; --memory-max to change)`.

On Linux the cap is the scope's `MemoryMax` with `MemorySwapMax=0`, a hard cap: no swap (the kernel OOM-kills inside the scope
when it is hit; without systemd it is not applied and a warning says so). The scope gets `OOMPolicy=continue`, so the kill of
one process leaves the rest of the run going. Files the run writes to `/dev/shm` or another tmpfs count against the cap, and
without swap they cannot be reclaimed. On Windows it is the job's memory limit, which counts committed memory rather than
resident memory: the command's allocations fail past it.

On Linux, a run in which a process was killed at the cap says so on stderr, naming the cap and `--memory-max`; a keyed or
detached run also gets that line in its log. This is read from the scope's `memory.events` (`oom` and `oom_kill`), so a kill
only because the whole machine ran out of memory is not reported as the cap. The run's exit code is unchanged; if it is 0 the
line says so and the result is not reusable. Linux does not set an exit reason. Windows cannot tell that the limit was hit: a
run that exits non-zero, not interrupted, with the job's peak at 90% of the limit or more prints its peak and the cap, and its
exit record carries `exit_reason` `memory-max` (`last_exit_reason` and `exit_reasons` counts in `run-class.json`).

## Nested runs

A `stile run --class X` started inside an admitted `stile run --class` (a gate that wraps each stage, a build that calls a
wrapped tool) runs its command in place: no admission, no new scope or Job Object, and no second exit record or metric row. The command's exit code and output pass through unchanged. The outer run's class governs.

The outer run puts `STILE_RUN_SCOPE=<class>:<run id>:<1 if it has a memory cap, given or default, else 0>` in its command's environment (Linux only
when the run really got a scope). The marker alone is not trusted, because a daemon started from inside a run inherits it:

- Linux: this process's cgroup (`/proc/self/cgroup`) must still be the outer run's `stile-<class>-...-<run id>.scope`. A daemon
  that left the scope, or a marker from another run, gets normal admission.
- Windows: the run id must have a live run record (`<state>/run-class/live/<run id>`, removed when the outer run ends). Job
  membership is not checked.

The inner class may be the same, lower or higher. A higher one (urgent inside background) also runs in place and prints one stderr
note that the outer class is kept. The inner run gets no default cap. `--memory-max` on the inner run is ignored with a stderr note: the outer run's cap governs
when it has one, otherwise there is none (`--memory-max none` inside an uncapped run says nothing).

## Keys, results and detached runs

```
stile run --class C --key K [--reuse-pass TTL] [--detach] -- <command>
stile result <run id or key> [--json]
```

**Reuse is for checks only:** a reused pass makes no build output in the worktree. **Leave `--key` out when any input is
unknown.** stile never computes or guesses a key.
The key must cover the directory and the repository the check runs in, not just the command: stile adds only the repo's
folder name, so two subfolders, or two repos of one name, otherwise share results.

- `K` is 1 to 200 of `A-Z a-z 0-9 . _ : / = -`. The identity is the key, the exact argv and the repo of the working
  directory, so one key with another command never matches.
- Without `--reuse-pass` the command always runs; with `--key` its result is recorded.
- `--reuse-pass TTL` (`30m`, `24h`, at most `7d`): when the newest recorded run of this identity passed less than TTL ago,
  stile exits 0 without admission and prints `stile run: reused pass key=<K> at=<time> log=<path>`. When the same identity is
  running, stile waits for it, returns its exit code and prints the same line with `joined`; if that run ends without a
  result, the command runs. A run stopped by a signal is never reused or handed to a joined caller, whatever its exit code. Only a clean exit 0 is reused: never a failure, a signal, a timeout, a stopped run, a voided run
  or a run whose end was not recorded. Whenever stile cannot show that a pass is whole, it runs the command: a record
  that cannot be read stops the reuse of older passes of its identity (its file name holds the counter and a digest of the
  identity), and the void file is checked again when a pass is about to be given. A joined caller is given a pass only under the
  same conditions. A newer failure beats an older pass; newer is by a counter taken under the lock,
  not the clock, and where the order cannot be shown (overlapping runs, a later run that was lost) nothing is reused.
- `CI` or `STILE_NO_REUSE` set to a non-empty value turns reuse and joining off.
- A keyed run's command gets `STILE_RUN_VOID`, the path of a file that does not exist yet: callers should recompute the key
  when the check ends and create that file if the key changed or cannot be computed, whenever others can edit the tree during
  the run. The result is then recorded as not reusable (also when stile cannot tell whether the file exists), a joined caller
  runs the command itself, and the run's own exit code is unchanged. A keyed run inside another that ends voided voids
  the outer one too, as does one that is stopped, or whose own record is missing or unreadable. `--detach` is refused
  inside a keyed run.
- A keyed run inside another `stile run` still runs in place, and reuses, joins and records like any other. It never joins a
  run it is inside of.
- A keyed or detached run's stdout and stderr are pipes: they are copied to the caller and to a log (the first 256 KiB and
  the last 512 KiB are kept). The command therefore sees no terminal on them, and it goes on if the reader goes away. A
  process it leaves behind that still writes to them after the command ends gets a broken pipe.
- `--detach` (Linux only) records the run, starts it as the user service `stile-detached-<id>.service`, prints the id and
  returns 0. The unit is admitted like any run and runs in the same class scope with the same `--memory-max` (or, for `background`, the default cap); stopping the
  unit stops the run. With `--reuse-pass`, the unit does the reusing or joining. The unit gets the argv and environment
  from a job file (mode 0600) under `$XDG_RUNTIME_DIR`, removed once read or on any failure, and swept by a later keyed,
  detached or result call when its run is dead. Without `XDG_RUNTIME_DIR`, `--detach` is refused.
- `stile result` shows the state (`waiting`, `running`, `finished`, `lost`), the command's exit code, whether it is
  reusable, the times and the log. Its own exit code: 0 a finished result was found, 10 still waiting or running, 11 lost,
  1 no record.
- Records and logs are in `<state>/run-class/results/`: the newest 500, at most 7 days, readable by the user only. A record that
  cannot be read or lacks a field is no record, so the command runs; `stile result <key>` refuses rather than show a run
  older than an unreadable record.
- `stile hook session-start` lists, in at most 5 lines, the detached runs started in this worktree that are running, or
  finished or lost and not yet read with `stile result`.
- A reused or joined call counts in `stile_run_reused_total` or `stile_run_joined_total`, not as a run.
