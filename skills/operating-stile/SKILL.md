---
name: operating-stile
description: Use when operating stile as the machine lead of a Windows and WSL machine, for example to add a repo to the machine file, edit machine.toml, update or pin stile, run stile install, stile heal, stile doctor, read a doctor id (D-X, D-R, D-W, D-L, D-U, D-A, D-M, D-S, D-Q), `stile run --class` admission waits, reap a stuck process, a stile refusal or machine drift.
allowed-tools: Read Bash Glob Grep Edit
---

# Operating stile

stile is the kit for a Windows machine that runs WSL. Agents learn the everyday commands from the generated profile
(`stile profile`); this skill is for the person or lead who keeps the machine healthy. Terms: `GLOSSARY.md`. Details:
`README.md`, `docs/`, and `stile --help`.

Boundary: stile owns worktrees, admission, heal/doctor, the lead registry, the issue queue, and metrics/usage; your lane
runner owns panes, messaging, and account/pool switches.

## Heal first, then doctor

On any stile refusal, odd git state or "machine drift", run in this order:

1. `stile heal` (add `--repo example-app`, `--dry-run` to preview). It applies every repair that cannot lose work (stale
   locks, moved refs kept on a backup branch, a down bridge) and reports what it
   cannot fix. It also runs on a timer.
2. Retry what failed.
3. `stile doctor` (`--json`, `--only D-R2,D-R4`, `--repo example-app`, `--placement both`) for what heal could not fix.
4. If heal itself is wrong or loops, report it as a stile bug with the output; do not work around it by hand.

`stile heal --digest` lists the last day's repairs and problems.

## Reading doctor ids

Each result has an id, a status (`ok`, `warn`, `fail`, `unknown`), a summary and a `fix` command. Do the fix, then rerun
only that id. `unknown` means stile could not look (the other placement did not answer), not "fine".

| Prefix | About |
|---|---|
| `D-X` | The machine: name and machine file (X1 and X2 compare the copies on both placements; they must be byte-identical), the other placement answering (X3), version skew (X4, fix: `stile install --user` on both), guard `STILE_ALLOW` attempts (X5), foreign worktree registrations (X6, X8), `gh` auth (X7), sccache and bwrap (X9, X10), PSI readable (X11), installed skills (X12), Claude and agy wired with the same hooks (X13). |
| `D-R` | One repo on one placement: clone and origin (R2), registrations (R3), the bridge remote (R4), main vs origin (R5), locks (R6), stale twins (R7), branch owned by both sides (R8). |
| `D-W`, `D-L` | Windows and WSL host checks: Defender, `.wslconfig`, bridge task or service, hooks, disks, units and timers. |
| `D-U` | The declared units (U1, one result per unit with its owner): present, current, enabled, active, and for a scheduled task its last run result. A nonzero result names the task and the code; the fix is the `stile install` it prints. 267009 (running now) is healthy. Add a unit by dropping a file in `units.d` (README, Units); remove one by deleting its entry. |
| `D-A` | lost subagents or CPU-burning orphans with no live owner (A1, warn); run `stile agents`. Failed agent notices (A2, warn). |
| `D-M` | Repo `.stile/manifest.toml` syntax/validity (M1) and declared tool / `gh` availability on PATH (M2). |
| `D-S` | Priority slices loaded with declared weights (S1), live processes still in `/non-systemd` (S2), pane scopes missing `MemoryMax` (S3). |
| `D-Q` | Queue dispatcher freshness and last-pass failures when `[queue] repos` is enabled (Q1). |

## Add a repo to the machine file

1. Edit the installed `machine.toml` (WSL `~/.config/stile/machine.toml`, Windows `%APPDATA%\stile\machine.toml`) or,
   better, your tracked source copy named by `placements.windows.machine_source`. Add a block, copied from
   `examples/machine.example.toml`:

   ```
   [[repos]]
   name = "example-app"
   merge = "pr"                       # or "windows" (main merged on Windows) or "direct"
   placements = ["windows", "wsl"]
   origin = "https://github.com/example-org/example-app.git"
   ```

   A repo that wants tool checks or worktree rules declares them in its own optional `.stile/manifest.toml`
   (docs/adr/0007, `examples/manifest.example.toml`); stile reads it from origin/main. `merge` stays here.
   After the manifest lands, `stile manifest refresh <repo>`; `stile doctor` D-M1 and D-M2 check it.

2. Install the file on **both** placements (`./install.sh --machine <file>` in WSL, `.\install.ps1 -Machine <file>` on
   Windows); the two copies must match.
3. Clone the repo into each placement's `repos_root`, then `stile heal` and `stile doctor --repo example-app`.
   D-R2 fails until the clone exists with the right origin.

## Update stile (and pin it)

stile's version is the git sha of the checkout you install from. To update: `git pull` in the stile clone on each
placement, then rerun `./install.sh` (WSL) and `.\install.ps1` (Windows); omit the machine option to keep the installed
file. To pin, check out the sha or tag you want before running them; the install copies exactly that. Keep the last
three app copies for rollback (rerun the installer from the older checkout). Then `stile doctor`: D-X4 warns when the
two placements run different versions; `stile install --user` on the lagging one fixes it. `stile --version` shows the
installed sha.

## Admission and priority classes

Run every heavy build or test as `stile run --class urgent|normal|gpu|background -- <cmd>`; it waits until admitted (CPU pressure,
memory/swap floor, disk floors) and then runs the command in the class's slice (docs/run-class.md). There is no `stile admit`, no job
count and nothing to release. Release work uses `--class urgent`: higher pressure limits and no queueing behind waiting asks;
memory and disk floors do not change. GPU feeders use `--class gpu` (`CPUWeight=50`, floor/spacing gated without a CPU PSI queue).
D-X11 fails on WSL when `/proc/pressure` is unreadable, because admission then has no CPU signal.

## Reaping a stuck process

`stile reap <pid>... [--signal TERM|KILL] [--dry-run]` (WSL only) signals only a process you can prove you own: it is
in your `--pid-file` inside your lane root, descends from you, or runs inside your lane root. Plain `kill` is denied to
agents. A refusal names what would satisfy it; exit 7 means the process survived. Try `--dry-run` first.

## Surveying agents

`stile agents` (WSL) lists idle sessions, lost subagents, orphaned processes and stale session records; read-only. `--reap-orphans` signals only pure wait-loop orphans whose owning session is dead; everything else is reported for its lead (`stile lead list`; a lead registers its own tab with `stile lead register <repo>[#issue]`). `stile heal` does the safe reap and doctor D-A1 warns on lost subagents.

## Other operational commands

- Queue: `stile queue status|show|step|pause|resume` (`stile queue --help` for all subcommands; WSL; `docs/queue.md`, D-Q1).
- Watching & usage: `stile view` (live full-screen agent tree, WSL) and `stile usage` (rate-limit readings from transcripts).
- Metrics & CPU: `stile metrics status|query '<promql>'` and `stile cpu report [--since 24h] [--write]` (`docs/metrics.md`).
- Maintenance: `stile scratch` (ended session scratch folders due/kept, WSL), `stile agy prune` (Antigravity CLI brain/conversation retention, dry run unless `--apply`, WSL), `stile worktree sweep|trim` (dry run by default; see `cleaning-up-worktrees`), and `stile claude update` (daily Claude update and prune, WSL).

## Common mistakes

- Hand-fixing drift before running `stile heal`.
- Editing one placement's machine file only (D-X2 then fails).
- Running `git worktree prune`, `git worktree remove` or `rm -rf` of a worktree folder; use `stile worktree remove` (the guard blocks all three).
- Treating `unknown` in doctor as healthy.
