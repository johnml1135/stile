<p align="center"><img src="docs/images/stile-logo.png" alt="stile logo" width="160"></p>

# stile

Windows + WSL guardrails for local agentic development.

**What it is.** stile is the kit for one Windows 11 machine that runs WSL2 and has many coding agents working at once,
in many clones and worktrees on both sides. It is one standard-library Python package (3.13 or later, no
dependencies) that runs on both placements (the Windows side and the WSL side). It keeps the machine's facts in one
file and turns them into a profile agents read at startup, a guard against risky commands, a capacity check before
builds, warm build seeds, a git bridge between the placements, and worktree commands that refuse by default to delete unpushed or busy work.

**Who it's for.** The person who owns such a machine and the agents they run on it. A lane runner such as herdr (the
agent-session, pane and worktree orchestrator) is optional: any agent CLI that honours the hooks stile installs works.
That includes pi with a package that runs Claude Code's hooks from Claude's `settings.json` (such as
`one-code-extension`); the git shim treats pi's commands as an agent's through `PI_CODING_AGENT` in `guardrails.agent_env`.
stile names no such tool in code; the few places it meets one are machine-file settings and contributed units (below).
It is a tool, not a skill; agents learn it from the profile it renders.

```mermaid
flowchart LR
    M[machine.toml<br/>one file, both placements] --> P[profile<br/>startup text for agents]
    M --> G[guard<br/>git shim + hooks]
    M --> A[admit<br/>pressure, memory, disk]
    M --> F[follow-main<br/>warm build seeds]
    M --> B[bridge<br/>read-only git daemon]
    D[doctor] -. checks .-> M
    D -. checks .-> G
    D -. checks .-> A
    D -. checks .-> F
    D -. checks .-> B
    H[heal] -. repairs what doctor finds .-> D
    R[repo .stile/<br/>repo-owned rules] --> F
```

Read next: [GLOSSARY.md](GLOSSARY.md) for terms, [docs/](docs/) for design notes (build seeds, worktree state and
removal), and [docs/adr/](docs/adr/README.md) for why stile is built this way. Agents working on stile itself start at
[AGENTS.md](AGENTS.md).

Assumptions: Windows 11 with WSL2 (systemd enabled), git and Python 3.13+ on both sides, `gh` for GitHub, and agents
started through a lane runner or any agent CLI that honours the hooks stile installs. Nothing else is required of a lane runner.
`follow-main` for a Windows-merged repo fast-forwards the Windows clone through `stile run`, which needs no herdr.

## Metrics

A required local metrics stack on WSL (VictoriaMetrics, node_exporter, cAdvisor, process-exporter, vmalert; pinned,
sha256-verified, localhost only, [ADR 0012](docs/adr/0012-required-metrics-and-priority-classes.md)) is installed by default; `[placements.wsl.metrics]` in the machine file tunes it, and `enabled = false` with a `reason` opts out (doctor warns). `stile metrics status` and
`stile metrics query '<promql>'` read it; `stile cpu report [--since 24h] [--json] [--write]` says where the CPU went (and a daily timer writes it); doctor D-L14..D-L17 check it. `stile claude update` is the one daily Claude Code update (the timer runs it; the self-updater is off, doctor D-L18/D-W14): [docs/claude-updates.md](docs/claude-updates.md). Ports, retention, costs and queries are in
[docs/metrics.md](docs/metrics.md). `stile install --skip-online` downloads nothing (the pinned binaries then stay absent
and D-L14 fails until an online install).

## Install

stile needs a machine file describing your two placements. Copy [examples/machine.example.toml](examples/machine.example.toml),
edit it, then install on each placement with the same file:

```
# WSL (from a clone of this repo)
./install.sh --machine /path/to/machine.toml
# Windows (PowerShell, from the Windows clone)
.\install.ps1 -Machine C:\path\to\machine.toml
```

Each script copies the package to a versioned per-user app folder (`~/.local/share/stile/app` on WSL,
`%LOCALAPPDATA%\stile\app` on Windows), writes a launcher, stores the machine file (`~/.config/stile/machine.toml`,
`%APPDATA%\stile\machine.toml`) and runs `stile install` for that placement. Without a machine file the scripts refuse
and say what to do. Re-run them after pulling to update; omit the machine option to keep the installed file.

Environment: `STILE_MACHINE_FILE` names the machine file for the install scripts. Optional machine-file keys point at
things outside this repo, so units, scheduled tasks and hooks see them without any environment: `placements.wsl.audit_script`
(a deployment audit `stile heal` runs as `bash <script>` and, to repair, `bash <script> --fix`; its stdout lines are
`FIXED <what>`, `DRIFT <what>` or `MISSING <what>`, and exit 0 or 1 is a normal answer; omitted skips it, a wrong path fails
loudly) and
`placements.windows.machine_source` (the tracked copy you install from, so `stile doctor` D-X2 compares it with the
installed copies).

A lane runner is described by the `[lanes]` table, not by code: `env` names the environment variable a lane jail exports
(a stile process that sees it set refuses to heal or run doctor, which the jail would misreport), and `keep_markers` lists
root files, beside stile's own `.stile-keep`, that keep a worktree from the runner's cleanup. `stale_days` (a number above 0)
makes `stile worktree state` report a `stale` reason for a linked worktree idle that long, and `[lanes.repo_stale_days]`
overrides it per repo (`example-app = 30`; `0` exempts that repo). Removing a stale worktree whose branch is not known to be
in the default branch always needs `--rescue`, which saves its HEAD under `refs/stile/rescue/` first. See
[examples/machine.example.toml](examples/machine.example.toml).

## Cache caps

`[placements.<p>.build.caches]` in the machine file declares size-capped caches (`name = { path, cap }`; kinds sccache, nuget, cargo,
uv, pip, playwright). On every `stile heal` run, low disk or not, a cache over its cap loses its least recently used whole units
until it is under the cap (last use is the newest of the unit's own marker files, per kind in
[ADR 0010](docs/adr/0010-disk-reclaim-no-vhdx-compaction.md)); uv is pruned with `uv cache prune` instead. A path that is not the tool's own cache folder (home, a repo root, the wrong layout) is refused loudly (load, doctor, heal) and nothing is evicted; eviction is report-only on Windows for now. Nothing runs while a build tool that uses the cache is running. Every unit is listed in `<state>/heal/cache-<name>-<time>.txt`, and
`stile heal --dry-run` lists without deleting. The sccache cap is exported as `SCCACHE_CACHE_SIZE` by `stile build-env` (WSL) and the
persistent user environment on Windows (`stile install --user`), and doctor D-W12 / D-L12 check it.

On WSL, `stile install` also writes and enables `stile-sccache.service`, which runs the sccache server in the foreground in
`stile-normal.slice`, so cache-miss compiles run at normal weight (background builds included) and outlive agent panes. If
another server holds the port, it is replaced only once no build is running (by a later `stile install` or `stile heal`);
a changed unit file takes effect at the next server restart. The cache trim and heal restart the server through the unit,
and doctor D-L12 warns when the unit is down.

## Disk reclaim

`stile heal` frees space beyond the caps only while a `[disks]` entry is below its `warn_gb`, and only items on that disk
([ADR 0010](docs/adr/0010-disk-reclaim-no-vhdx-compaction.md)). It deletes temp folders untouched for `disk_reclaim.temp_age_hours` (default 24; report-only on Windows for now) that no live
process holds, and removes clean, landed worktrees idle for `disk_reclaim.worktree_idle_hours` (default 24) through the worktree verdict,
never forced. Each deletion is logged with its size and the run says how much it freed; `stile heal --dry-run` shows the same lines
and deletes nothing. stile never compacts the WSL `ext4.vhdx`.

## Units

One declared list of machine units drives `stile install`, `stile doctor` and `stile heal` ([ADR 0008](docs/adr/0008-one-declared-list-of-machine-units.md)).
stile's own units (the bridge, the heal task and timer, the load sampler timer, the page-cache reclaim timer, the work-disk attach, the
follow-main template) are on it; another tool adds its own by dropping a `*.toml` file in `~/.config/stile/units.d`
(`%APPDATA%\stile\units.d` on Windows):

```toml
[[unit]]
name = "example-cleanup.timer"   # a systemd unit file name, or a task path such as \tool\job on windows
owner = "example-tool"
placement = "wsl-user"           # wsl-user | wsl-system | windows-task
enabled = true                   # optional, default true
template = "example-cleanup.timer"   # a file beside this toml; @@STILE@@ @@HOME@@ @@USER@@ @@STATE@@ @@BIN@@ @@APP@@ are filled in
probe = "active"                 # optional: present | enabled | active | task
```

`stile install --user` writes each user unit and task, enables and starts the enabled ones and restarts a timer whose file
changed and `try-restart`s a running user service whose file changed (never a slice or an agent scope); doctor D-U1 warns "unit changed since start" when a running service's file is newer than its start; `--system` does the same for the `wsl-system` ones. `stile doctor` (D-U1) lists every declared unit with its
owner: present, current, enabled, active, and for a scheduled task its last run result. A nonzero result fails and names
the task, the code and the fix (`stile install --placement windows`); 267009 (0x41301, the task is running now), 267008
and 267011 (not run yet) are healthy. `stile heal` repairs the same drift for user units and tasks, and reports a
root-owned unit that needs `stile install --system`. Deleting an entry removes its unit at the next install or heal.

## Skills

`stile install` also copies the agent skills in [skills/](skills) (`operating-stile`, `cleaning-up-worktrees`) into each
Claude skills folder (`~/.claude/skills` and `~/.claude-personal/skills` on WSL, the same under the Windows profile).
They are copies, not links, so they work on Windows without symlink rights. A `.stile-skill` marker says stile owns the
folder: an outdated one is rewritten whole (a file you added inside it goes too), and anything else at that path, a
folder without the marker, a plain file or a symlink, is yours and is skipped with a warning.

## Commands

| Command | What it does |
|---|---|
| `profile` | Render the full machine profile (`--hook`: the short SessionStart text). |
| `doctor` | Check both placements. |
| `worktree new\|list\|remove\|adopt` | Create, list, remove and adopt worktrees. |
| `fetch-other` | Fetch refs from the other placement's bridge. |
| `build-env` | Print the build environment. |
| `twin new\|remove` | Create and remove a twin worktree. |
| `land` | Fast-forward the merge placement's main to a reviewed branch (refused for `direct` repos). |
| `install` | Install launchers, hooks, shim and rules for a placement. |
| `guard status\|events\|review\|block\|fix\|check` | Manage guardrail rules. |
| `hook session-start\|pre-tool-use` | Agent hook entry points. |
| `notice set\|clear` | Set or clear the profile notice. |
| `wait-main <repo>` | Poll GitHub (conditional `gh api`) until the repo's default branch tip moves; print the sha, exit 124 on timeout. |
| `manifest show\|refresh [repo]` | Print, or re-read from origin/main, a repo's `.stile/manifest.toml` ([ADR 0007](docs/adr/0007-repo-manifest.md)). |
| `builds` | The build-check log per repo: last result, pass/fail streak, last 7 days, seed in use versus main (`--json`). |
| `follow-main <repo>\|status` | One round of keeping a warm build at the tip of main for a repo whose manifest has a `[seed]` table (WSL only). |
| `run --placement <p> -- <cmd>` | Run a command on the other placement and return its exit code and output ([docs/run.md](docs/run.md)). |
| `reap <pid>...` | Kill a process you can prove you own (WSL only). |
| `usage [--json]` | Latest known Claude rate-limit state per account, read from transcripts (read-only; no API call). |
| `agents` | Survey Claude Code sessions, subagents and orphaned processes (WSL only; read-only unless `--reap-orphans`). |

### Session profile and the polling refusal
The SessionStart hook injects a short profile (under 450 words): placement and the other side being off limits, the
repos root and worktree commands, how each repo lands, `stile run --class` for heavy work, the few things never to do,
and where to look when something is wrong. A per-repo note from the machine file appears only for the repo the session's
working directory is in; low disk space appears only below the warning level. After a compaction (hook source
`compact`) only the placement, worktree and trouble lines are injected. `stile profile` prints the full text; Codex's
`AGENTS.md` carries it too.

`stile hook pre-tool-use` refuses a foreground Bash or PowerShell command that waits by polling: a `while`, `until`
or `for` loop containing `sleep`, or a `sleep` of 60 s or more. The refusal says this is not a blocker: start the command that
ends when the work ends with `run_in_background` (not `&` or `nohup`) and end the turn. It allows `run_in_background`, scripts written to a file (heredocs
and quoted text), and short sleeps, and fails open on anything it cannot read.

### Rate-limit usage

`stile usage [--json] [--config-dir DIR]...` prints one line per Claude account in `[agents] config_dirs`: per limit kind
(`session`, `weekly_all`, `weekly_scoped`) percent used, severity, reset time, and how old the reading is. It reads only the
tails (1 MiB) of the 4 newest transcripts per account, within a 5 s budget, and never calls the API or runs `claude`.
Sources, newest timestamp winning: `rate_limits.limits[]` (written by Claude's `/usage` command) and
`apiError: "usage_limit_reached"` records with `apiErrorParams.rate_limit_info`. A reading older than 1 h is `stale`; one
whose reset time has passed is `reset_passed`. `hit` is set only while the newest limit hit's reset is still ahead
(`last_hit` is always the newest). A transcript tail with no reading gives "no rate-limit data": run `/usage` in that
account to refresh it. JSON keys per account: `account`, `config_dir`, `found`, `limits[]` (`kind`, `percent`, `severity`,
`resets_at`, `observed_at`, `stale`, `reset_passed`), `hit`, `last_hit`, `newest_observed_at`, `stale`, `files_read`,
`truncated`; times are epoch seconds. Part of the usage-limit work in issue #64.

### Agent slices and `stile agents adopt`

`stile install --user` writes `stile-agents.slice`, `stile-urgent.slice`, `stile-normal.slice` and `stile-background.slice`
(weights only, no CPU quota) and `stile agents adopt [--dry-run | --apply] [--herdr-pid P]` moves a live herdr server and
its panes into them. Each pane scope is limited to 12G of memory (D-S3). Doctor D-S1 checks the slices, D-S2 warns while herdr or a pane is still in `/non-systemd`. Design,
risks and the exact commands: [docs/agent-slices.md](docs/agent-slices.md); decision: ADR 0012.

### Surveying agents

`stile agents [--json] [--config-dir DIR]... [--reap-orphans [--dry-run]] [--notify]` lists what Claude Code sessions
leave behind. It reads the session records `<root>/sessions/<pid>.json`, the transcripts
`<root>/projects/*/<sessionId>.jsonl` with `<sessionId>/subagents/agent-*.jsonl` and `.meta.json`, and `/proc`.
A session record is live when its pid exists with the recorded `procStart`. Anything a file lacks counts as unknown.

| Class | Meaning |
|---|---|
| `working` / `quiet` | A write within `working_minutes` or a running tool / live and between that and `idle_hours`. |
| `idle-session` | Live, no write for `idle_hours` (default 6). |
| `lost-subagent` | No `SubagentHandback`, not marked `finished`, and its parent session is dead. Shows description, first prompt line and last message. |
| `orphan-process` | `CLAUDE_PID` in its environment names a dead pid, or one that started after the process (pid reuse). The parent pid is never used: the harness re-parents live work. Build servers meant to outlive a session (sccache, MSBuild node reuse) are skipped. |
| `idle-subagent` | Same, but the parent session is live and the subagent has been quiet for `idle_subagent_hours` (default 1): it may be held on purpose, so it is listed for information and never notified. |
| `stale-record` | A session file `<root>/sessions/<pid>.json` naming a dead pid. `stile heal` deletes it (the only Claude file stile removes, logged in the removal log with caller heal) when the file and its session's transcript are older than `stale_record_days` (default 7) and no live process carries the session id; the text output says how many heal would delete. These records are per-process liveness files that `claude --resume` does not read (it resumes from the transcript), so deleting one never affects resuming. "Not resumable" here means only that no live process carries the session and the record and its transcript (or the absence of one) are older than `stale_record_days`. Heal deletes only `sessions/<pid>.json`; transcripts, subagent dirs, memory, tool-results and settings are never touched. WSL only, like the survey. |
| `pinned-worktree` | A session, subagent or orphan whose cwd is a linked worktree that has landed or may be removed (cheap `worktree state`). |

Each row carries age, last activity, cwd, branch and landed state, CPU, RSS, the child-tree summary, its domain and the
responsible target. `--reap-orphans` signals only pure wait-loop trees (sleep, `until`/`while` with sleep, `tail --pid`,
`timeout` around those) with a dead owner older than `reap_after_minutes` (default 10), through `reap`'s protected-process
rules and into `reap.jsonl`. Builds, tests and batches are reported, never killed; a `claude` process is never signalled.
`stile heal` runs the same reap and reports lost subagents; `stile doctor` D-A1 warns on lost subagents or CPU-burning orphans.

Responsibility follows the domain, never the pane or session that started the work. The optional `[agents]` table:

```toml
[agents]
config_dirs = ["~/.claude"]          # Claude config roots
pane_env = ["HERDR_PANE_ID"]         # informational only: where the work started
notify = ["send-tool", "{target}", "{text}"]   # argv, no shell; run once per responsible target per run; {target} or {pane}, {text}
default_target = "lead-a"            # for items no owner entry claims; with none they show as "no owner"
owners = [                           # a path prefix (longest wins) or a repo name
  { repo = "example-app", target = "lead-b" },
  { path = "/home/you/work/lane-x", target = "lead-c" },
]
# idle_hours = 6, working_minutes = 30, idle_subagent_hours = 1, window_hours = 72, reap_after_minutes = 10, stale_record_days = 7
```

`--notify` (and `stile heal`, when `notify` is set) appends new items to `<state>/agents/digest.md` (unowned items
included) and runs `notify` once per responsible target with one short message: its new lost subagents and orphans (kind,
age, id, repo or path) and the suggested action. Each item is sent once, whatever its age (ids are remembered in
`<state>/agents/notified.json` for 30 days); `idle-subagent` and unmapped items are never sent. The command is yours (stile
has no dependency on any terminal multiplexer); a failure never stops stile: it is printed, written to
`<state>/agents/notify-failed.json`, reported by `stile doctor` D-A2, and the items are sent again next run.

### Creating worktrees

Agents create worktrees with `stile worktree new <repo> <branch>`, never with `git worktree add` run from inside a
worktree. git copies the current worktree's `config.worktree` into the new one. For a worktree adopted from Windows,
that copy carries the Windows clone's settings (`core.autocrlf`, `core.symlinks`, `core.filemode`) and a
`core.excludesFile` that lives in the other worktree's admin directory. `stile worktree new` runs in the clone root, so
nothing is copied. A repo can declare `.stile/on-worktree-new`; on a POSIX placement `stile worktree new` runs the copy committed on the repo's default branch (never the new worktree's branch) with `sh` in the
new worktree (a non-zero exit or a 300 s timeout (the hook runs in its own process group, which is killed) is a failure: the worktree is kept and its path printed last, `stile worktree new` prints the hook's last output lines and a `FAILED` line and exits 1; with `--json` the result keeps its fields with `ok: false`, `error`, `hook_failed` and `hook_output`; the `hook` field says how it ended).
`stile twin new` treats a failed hook on either side as a twin failure and rolls both sides back.
`stile doctor` (D-X8) and `stile worktree adopt` list such copies.

If the branch already exists, `stile worktree new` says so (`reused existing branch <b> at <sha8>, N commits behind main, M commits not on main`; JSON `reuse`). A leftover (N > 0, M == 0) is refused: use a new name, or pass `--reset-to-main` to fast-forward it (refused when M > 0). A branch with its own commits (M > 0) is reused as a resume. `stile worktree remove <path> --delete-branch [--base REF] [--deep]` also deletes the branch, only when it has landed in the base (default: local main or origin/main): an ancestor, squash-merged (merging it would change nothing; a commit plus its revert counts, no content is lost), rebased and merged (every patch in the base, and no merge commits on the branch), or with `--deep` a merged pull request that `gh` reports for exactly that commit. Otherwise it reports why and keeps it.

`stile worktree remove <path>` removes a worktree only when nothing is lost: it refuses uncommitted or untracked files, submodule work, ignored files that are not build output or cache (a local `.env`, a database, an ignored nested git clone with unpushed, stashed or dirty work), per-worktree refs (`refs/bisect`, `refs/worktree`, `refs/rewritten`), commits on no branch, locks, keep markers and busy folders, and says which. `--force` overrides only the uncommitted-file kinds (dirty, ignored, submodule): it speaks for what the check saw, never for commits, refs, locks, keep markers or busy folders, and a file written after the check still refuses the removal (the tree is renamed aside, compared with the check, and deleted only if unchanged). `--rescue` first saves a detached HEAD's commits and the per-worktree refs under `refs/stile/rescue/`. See [docs/worktree-removal.md](docs/worktree-removal.md).

`stile worktree trim [path...] [--repo R] [--idle-for 6h] [--apply]` deletes the regenerable caches a repo declares as `trim = [...]` in its machine.toml entry (for example `rust/target/*/incremental`) from idle worktrees. It is a dry run unless `--apply`, and prints the reclaimable bytes per worktree (btrfs exclusive, or apparent size, labelled). It never touches the root clone, the seed, a kept worktree, a symlink or anything undeclared, and skips a worktree with a process cwd, open or mapped file, or a write within `--idle-for`. See [docs/worktree-trim.md](docs/worktree-trim.md).

`stile worktree sweep [--repo R] [--apply]` removes finished, idle worktrees and their local branches (a dry run unless `--apply`; WSL only): a merged pull request whose head commit is the worktree's HEAD (`pr` repos) or a HEAD that reached `origin/main` (`direct` and `wsl` repos), idle for 2 hours, and every refusal of `worktree remove` passing; a repo opts out with `auto_remove = false`. `stile worktree trim --auto` trims only worktrees idle for 48 hours, or 1 hour under the disk warn level. An hourly timer runs both; doctor D-L20 warns when it stops succeeding. See [docs/worktrees.md](docs/worktrees.md).

### Following main (warm build seeds)

Design record (seed contract, producer env `STILE_SEED_PRODUCER`, restore rules, `ignore_paths`, `quiet_seconds`/`max_stale_seconds`, onboarding checklist, measurements): [docs/build-seeds.md](docs/build-seeds.md). Optional `[seed]` keys: `ignore_paths = [globs]`, `quiet_seconds`, `max_stale_seconds`, `producer_admits`.

A repo opts in with a `[seed]` table in its own `.stile/manifest.toml` (`producer` names a `[build.modes]` command and is
required; `worktree` defaults to `seed-main`; WSL only), read from origin/main ([ADR 0007](docs/adr/0007-repo-manifest.md),
[examples/manifest.example.toml](examples/manifest.example.toml)). A repo without it is unaffected. machine.toml no longer
takes `follow_main`; `merge` stays.

- Units: `stile install --user` (run by the install scripts) writes `~/.config/systemd/user/stile-follow-main@.service`, enables and starts `stile-follow-main@<repo>` for every repo whose manifest has `[seed]`, and disables and stops the instance of a repo that lost it.
- Doctor: `stile doctor` checks D-F1 unit, D-F2 last result, D-F3 seed at main, D-F4 `gh auth status`, D-F5 seed worktree and keep markers, D-F6 the latest [no-op check](docs/build-seeds.md#no-op-check) (warns when it failed). D-F3 also fails when the seed is stale, idle and its main-move time is unknown for over 6 h.
- Heal: `stile heal` re-enables or restarts a missing, inactive or failed unit once per run and asks follow-main to recreate a missing seed worktree (it never deletes one).
- Pause: `stile follow-main pause <repo> [--reason ...]` writes `~/.local/state/stile/follow-main/<repo>.paused` and disables and stops the unit, so a reboot does not restart it (a paused round also exits at once). `stile install --user` and `stile heal` then leave the repo alone (an unreadable marker counts as paused) and doctor shows one WARN (D-F1) with the reason and the resume command.
- Resume: `stile follow-main resume <repo>` enables and starts the unit, then clears the marker (a repo whose unit is not installed just loses the marker; install enables it). Do not mask or hand-stop the unit: that is what pause is for.
- Bridge: `stile heal` also restarts a git bridge that does not accept connections (the Windows `\\stile\\bridge` task or `stile-bridge.service`). While the bridge is down, `stile worktree new` and `stile land` follow origin/main (only as a fast-forward) and say so on stderr and in the JSON `note`. To stop a bridge on purpose, `touch ~/.local/state/stile/bridge.paused` first (heal then skips bridges); remove the file to let heal restart it.

`stile follow-main <repo>` runs one round and exits (the systemd user unit `stile-follow-main@<repo>` restarts it):
wait for the GitHub tip to move (`wait-main`), sync local main as `stile worktree new` does (rechecking every 60 s for up
to 10 min until it reaches the tip, then seeding whatever local main is), create the detached worktree or fast-forward
it (a dirty one is refused, alerted through a profile notice, and left alone), write the keep markers there (`.stile-keep` and the `[lanes] keep_markers`; git-ignored
through the clone's `info/exclude`) so cleanup keeps it, and run the command under nice and ionice once
The admission gate says start. While it says wait, follow-main asks again every 5 s, so its ticket keeps its place and
arrival time, and re-reads the tip every 60 s; once admitted it syncs again and builds only the newest tip, asking once more if that took over 30 s. The tip is held as `pending_tip` until it is settled, so a restart takes it up again. (For
`producer_admits`, whose script does its own admission, exit 30 backs off instead: 30 s doubling to 10 min.) A failed round records the tip as attempted, alerts once per distinct message and waits
for the next move. `stile follow-main status [repo]` prints `~/.local/state/stile/follow-main/<repo>.json`. `--now` seeds the
current tip without waiting and `--command` replaces the command (dry runs).

For a repo whose main comes from the Windows placement (`merge = "windows"`, like example-app) each round first runs
`git fetch origin main:main` on the Windows clone through `stile run --placement windows` (fast-forward only, no working-tree change;
git refuses it when main is checked out there or the move is not a fast-forward). A refusal alerts loudly, is recorded
as `windows_ff` in the status file, and the round seeds whatever Windows main is, never the GitHub tip. The bridge fetch
then moves WSL main, rechecked every 10 s for up to 60 s. The build runs with the placement's `stile build-env` variables
plus a PATH holding `~/.dotnet`, `~/.local/bin` and `/usr/bin`, and without `CI`. If admit defers for 6 h the tip is kept
as `pending_tip` and the next round retries it at once.

**The seed worktree is nobody's working tree.** To remove it, delete the keep markers (`<worktree>/.stile-keep` and any `[lanes] keep_markers`) first:
`stile worktree remove` refuses while the marker exists. Agents never work, edit, commit or check out a branch in
`<repo>.worktrees/seed-main`; the profile says so for every opted-in repo. No commit guard enforces it: the guard has no
per-path marker today, so this is documentation only.

### Killing processes

Agents run under a permission classifier that denies plain `kill`. `stile reap <pid>... [--signal TERM|KILL]
[--dry-run] [--pid-file <path>] [--json]` is the one narrow command to allow instead. It signals a PID only when one
check proves the caller owns it:

- (a) the PID is listed in the `--pid-file`, which must lie inside the caller's lane root, and the process started no
  later than the file was last written (a process newer than the file means the PID was reused);
- (b) the process descends from the caller or its parent shell (sharing a session does not count: lanes share one);
- (c) the process's cwd, or any absolute path in its command line (`--root`, `--project`, `--wake-project`, `--x=/abs`,
  a bare `/abs` argument; its own command line only, never a parent's) is inside the caller's lane root (this covers an orphaned
  `Example.App.Worker --root <lane dir>` whose binary is in a shared bin directory; that directory alone proves nothing).

The lane root is the git top level of the current directory when it lies below the WSL `repos_root`; outside a git tree
it is the top-level folder directly under `repos_root` that holds the current directory (for example
`~/work/lane-20261116`). `repos_root` itself, home and `/` are never a lane root, and the folder fallback refuses shared folders: dot-dirs, `*.worktrees`, `*-lanes`, `tmp`, `accum-bin`, `.orphans`,
`_briefs`, `bin`, `lib`, `*-bin`, `bin-*`, `*-data`, `*-build`, and any folder holding a git checkout one or two
levels down (it contains lanes; run from inside one that is a git tree). The refusal names the rule that matched.

Otherwise it refuses, naming the process's user, cwd, command line and start time, each check that failed and what would satisfy it (exit 1).
It never signals init, system services, earlyoom, herdr, an agent's own CLI (`claude`, `codex`) or another user's
process. The signal is TERM unless you pass `--signal KILL`; a TERMed process that is still running after `--grace` seconds (default 20; `0` never escalates) gets SIGKILL, and the result says `escalated`. A stopped process is continued first. The target's start time is re-checked before every signal, so a reused pid is never signalled. A process that survives exits 7 (`not-gone`), distinct from a refusal (1). Every call is appended to
`<state>/reap/reap.jsonl` (`~/.local/state/stile/reap/reap.jsonl`). `--dry-run` judges and prints without signalling.
Extra shared folders (never a lane) beyond the built-in ones come from `placements.wsl.shared_dirs` in the machine file.
It reads `/proc`, so it works on WSL only.

### Native launchers (Windows)

Git Bash's `~\bin` holds real executables, `git.exe` and `stile.exe`, not sh scripts: Windows runs a file by its
extension, so an extensionless `git` shows "How do you want to open this file?". Both are copies of
`bin/stile-launcher.exe`, built from `native/launcher.c` (C, kernel32 only, no runtime), with a `<name>.exe.stile` text
file beside each that `stile install` writes (machine.toml digest, real git, python, app copy, guarded subcommands).
After editing `launcher.c`, run `native\build.cmd` (needs the Visual Studio C++ tools) and commit the rebuilt exe and
`native/launcher.sha256`; a test fails when they disagree. Install and heal delete the old extensionless scripts.

## Tests

From the repo root (the suite uses `tests/data/machine.toml`, a full fictional machine):

```
python3 tests/run.py [-j N] [test_module ...]    # `python tests/run.py` on Windows
```

The suite takes about 3 minutes. GitHub Actions runs it on Ubuntu and Windows, plus an install smoke job, on pushes to
`main` and on pull requests. A versioned pre-push hook runs the same suite before a push leaves your machine and refuses
the push when it fails. Enable it once per clone:

```
git config core.hooksPath scripts/hooks
```

Bypass it on purpose with `git push --no-verify`. `scripts/install-smoke.sh` installs into a throwaway HOME and runs
only in GitHub Actions; it refuses everywhere else.

## Admission

`stile run --class urgent|normal|background -- <cmd>` is the only way to get admitted; nothing else asks and there is no job
count or reservation. A run waits (polling every 5 s, saying why every 60 s) until the class is admitted, then starts the command
in its slice (docs/run-class.md). The answer comes from the class, CPU pressure (PSI), the memory floor and the disk floors.

The gate is CPU pressure (issue 106): `/proc/pressure/cpu` "some" avg10 and avg60 (percent of time some task waited for a core) and
`/proc/pressure/memory` "full" avg10, read at decision time. WSL requires them (`stile doctor` D-X11 fails without them). A normal
run (and a seed) is refused when avg10 >= 40% or avg60 >= 50% (reason `cpu pressure some avg10 45% (limit 40%), avg60 ...`, metrics
reason `cpu_pressure`) or memory full avg10 >= 10% while memory is also short; an urgent run is refused only at avg10 >= 80%,
avg60 >= 90% or memory full >= 25%. Without PSI on WSL a normal or background run is refused with an error naming `stile doctor` (D-X11); an urgent run passes on memory and disk with a stderr warning. Below the calm level (avg10 < 15% and avg60 < 20%) every ask is granted. Urgent skips the queue and the grant interval. Between calm and the
gate asks go oldest first, one grant per `grant_interval_s` (default 15; reason `a run was admitted N s ago ...`, metrics reason
`grant_interval`), so a burst cannot all pass one reading. Windows has no pressure counters and no queue: there only the grant interval, memory
and disk floors apply (waiting runs poll and the first to find the interval open starts), and the class sets the process priority. Memory refuses below `reserve_mem_gb` available (reason `memory 4.1 GB
free < 6 GB reserve`); a disk refuses at or below its block limit and warns below its warn limit. The background class takes only
the read-only, memory and disk floors, with starts spaced 10 s apart. `load_per_core` is no longer an admission gate; it is still read by the deep worktree scans (`scan_deferral`) and `stile load report`, which compare the load average with the
ceiling `stile load report` and the deep worktree scans compare the load average with.

A refused normal ask takes a ticket `<state>/admit/wait.<key>.json` (key: the run's own pid; it keeps its first-refusal time).
While an older ticket waits for CPU pressure and was seen asking within 180 s, a newcomer is held behind it unless pressure is calm
(`cpu pressure queue: an older ask ... goes first`). A ticket is dropped when its process is gone and it has not asked for 60 s, or
after 10 min of silence. Urgent runs and seeds do not queue behind waiters. Decisions run one at a time under
`<state>/admit/admit.lock`; a lock held too long is itself a wait.

Every answer is appended to `<state>/admit/decisions.jsonl` (repeated refusals from one run collapse into one row with a count),
with the 1, 5 and 15-minute load, `cpu_some10`, `cpu_some60`, `mem_full10` and `waited_s`. `stile load report [--since 24h]` shows
the peak and the share of samples over the ceiling for the 1, 5 and 15-minute load (WSL; the `stile-load` timer samples each minute
into `<state>/load/samples.jsonl`) and the admit answers of the same window.
