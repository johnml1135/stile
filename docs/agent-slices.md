# Agent slices and the pane scopes (issue 99, ADR 0012)

## Why

`CPUWeight` orders siblings inside one parent. herdr and every pane started from a Windows Terminal WSL tab sit in the
root-level `/non-systemd` cgroup, a sibling of `user.slice` at equal weight, so stile's priority classes cannot protect agent
work from background work until the agents live inside the user manager. `/non-systemd` is root-owned: a plain write to its
`cgroup.procs` needs root. The user manager can attach same-uid processes to a transient unit without root (tested), which is
what `stile agents adopt` does.

## The slices (`stile install --user`, doctor D-S1)

| Slice | CPUWeight | MemoryLow | For |
|---|---|---|---|
| `stile-agents.slice` | 1000 | 6G | herdr and every pane (interactive) |
| `stile-urgent.slice` | 1000 | | work that must not wait |
| `stile-normal.slice` | 100 | | the default class |
| `stile-background.slice` | idle | | seed builds, follow-main, trim, scans, loops |

No CPU quota anywhere. `stile-background.slice` also has `MemoryHigh=75%` of RAM: a reclaim throttle, not a kill and not a CPU cap (see run-class.md). `CPUWeight=idle` is set on the slice: on a scope under a weight-100 slice it competes as an equal.
`MemoryLow=6G` (a fifth of 31 GiB, about what 8 to 10 live claude panes hold) protects only as far as every ancestor also
has a `memory.low`, and `user.slice` and `user@<uid>.service` have none, so today it is declared intent. Making it bite needs
a system drop-in on `user.slice` (root): `MemoryLow=6G`. D-S1 checks the declared value, not the effective one. After
`stile install --user` the weights apply to running slices at the `daemon-reload` install already runs (tested: a live slice
changes cpu.weight and cpu.idle on reload).

### What the slices do not reach

`stile-load`, `stile-heal` and `wsl-cache-trim` are SYSTEM units in `system.slice`, outside the user manager. The
`CPUWeight=idle` of `stile-background.slice` does not apply to them; they rely on their own `Nice=19`, idle IO scheduling and
`CPUWeight=idle` inside `system.slice`.

## `stile agents adopt`

```
stile agents adopt                          # dry run (default): print the plan, move nothing
stile agents adopt --apply [--herdr-pid P]  # move
```

It finds the `herdr server` process (or takes `--herdr-pid`; with two servers running it refuses to guess), reads /proc,
and groups the server's descendants by the `HERDR_PANE_ID` in their environment. An orphan that was re-parented away
joins its pane only when it also carries the same `HERDR_SOCKET_PATH`, so another server's panes are never touched. Then,
per target (`herdr-server.scope`, `pane-<id>.scope` with `:` written as `-`, all under `stile-agents.slice`):

Only pids still where herdr put them are moved: those in `/non-systemd`, in the server's own cgroup, or already in their
target scope. A descendant in any other scope (a `stile run` job, a background-class job, a guarded shell in its own
`pane-<id>-<pid>.scope`) keeps its cgroup and class. A herdr server started inside a pane (a nested session) and its panes
are left alone and listed apart as `nested`, never as left behind.

1. `StartTransientUnit` (busctl, user bus) with `PIDs` (parent first), `Slice`, `KillMode=none`, `OOMPolicy=continue`, `Delegate=yes` (without it systemd refuses later attaches: "Process migration not available on non-delegated units");
2. wait for the pids to show up in the scope (the call returns when the job is queued);
3. rescan and `AttachProcessesToUnit` for stragglers, up to 5 passes; a rejected pid is retried alone, so one dead pid
   loses only itself.

The report names, per target, the pids moved and the pids left behind. It is idempotent (a pid already in its scope is
skipped; a second run does nothing). New panes the moved server starts inherit `herdr-server.scope`, so they are inside
`stile-agents.slice` at once; the pane guard below gives each its own scope.

### Risks of the scopes

- An accidental `systemctl --user stop pane-*.scope` does not kill the pane: `KillMode=none` sends no signal. Tested: the
  processes keep running in the same cgroup, the unit reads `inactive (dead)`, `stile agents adopt` still sees them in place
  (it goes by cgroup path), and `systemctl --user daemon-reload` clears the dead unit. `systemctl --user kill` and
  `kill-scope` style calls still signal.
- Lifecycle change: adopted scopes live under `user@1000.service`, `/non-systemd` panes were outside it. Stopping the user manager (`systemctl stop user@<uid>`, losing linger and logging out, a WSL shutdown) ends every scope's
  processes. The machine has `Linger=yes`; `/non-systemd` panes would not have been affected by a manager stop, these are.
- `stile install`, `heal` and `doctor` never stop, restart or reset a scope: they write unit files and `daemon-reload`.
- A scope belongs to the herdr that created it. Pane ids restart at `w1:p1` in a new server, so a stale `pane-w1-p1.scope`
  from an earlier server makes adopt attach the new pane's pids into it. Harmless for accounting; the old scope vanishes
  when its processes exit.
- Memory already charged stays with the old cgroup (no charge migration); only new pages count in the scope.
- Nothing survives a WSL reboot: the next `herdr` started from a WT tab is in `/non-systemd` again. Run adopt after it, or
  use the pane guard so at least each pane gets its scope.

## The pane guard (`~/.local/share/stile/bin/pane-guard.sh`)

`stile install --user` writes it. my-skills' herdr integration (or a human) sources it from `~/.bashrc`:

```bash
[ -f "$HOME/.local/share/stile/bin/pane-guard.sh" ] && . "$HOME/.local/share/stile/bin/pane-guard.sh"
```

The guard's scope gets the same `KillMode=none`, `OOMPolicy=continue` and `Delegate=yes` as an adopted one. It re-executes only a real terminal session (no command string, a tty on stdin) and keeps the shell's own arguments and login-ness.

An existing pane scope created without `Delegate=yes` is never stopped or restarted. Its left-behind pids go to a sibling scope `pane-<id>-<n>.scope` (Delegate=yes, same slice); the dry run shows it, D-S2 counts it as adopted and the CPU report maps it to the pane.

In an interactive shell with `HERDR_PANE_ID` set that is not already in a `pane-*.scope`, it runs a throwaway
`systemd-run --user --scope` first and only if that works does it `exec systemd-run --user --scope --slice=stile-agents.slice
--unit=pane-<id>-$$ bash -l`. The pid, pty and pane do not change (tested: `herdr pane process-info` reports the same shell
pid). Sourcing it twice, a failing `systemd-run`, no `systemd-run`, a non-interactive shell and `STILE_PANE_GUARD=0` all
leave the plain shell. If `.bashrc` is not read by login shells on your machine, source it from `.profile` too.

## Doctor

- D-S1: each slice is loaded with the declared `CPUWeight` (and `MemoryLow` for agents).
- D-S2: WARN while the herdr server or any pane process is in `/non-systemd`, naming the pane ids. After the owner-approved
  move it becomes FAIL: change `DS2_STATUS` in `stile/agentscope.py`. The herdr client (a terminal's attached UI) is not
  counted.

## The live move (owner-scheduled)

```
stile install --user                 # writes the slices and pane-guard.sh; daemon-reload applies the weights
stile doctor                         # D-S1 ok, D-S2 warn
stile agents adopt --herdr-pid $(pgrep -xf '/home/.*/herdr server')   # read the plan
stile agents adopt --apply --herdr-pid <that pid>
stile doctor                         # D-S2 ok
```
