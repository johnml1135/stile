<p align="center"><img src="docs/images/stile-logo.png" alt="stile logo" width="160"></p>

# stile

Windows + WSL guardrails for local agentic development.

**What it is.** stile is the kit for one Windows 11 machine that runs WSL2 and has many coding agents working at once,
in many clones and worktrees on both sides. It is one standard-library Python package (3.13 or later, no
dependencies) that runs on both placements (the Windows side and the WSL side). It keeps the machine's facts in one
file and turns them into a profile agents read at startup, a guard against risky commands, a capacity check before
builds, a git bridge between the placements, and worktree commands that refuse by default to delete unpushed or busy work.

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
    M --> B[bridge<br/>read-only git daemon]
    D[doctor] -. checks .-> M
    D -. checks .-> G
    D -. checks .-> A
    D -. checks .-> B
    H[heal] -. repairs what doctor finds .-> D
    R[repo .stile/<br/>repo-owned rules] --> D
```

Read next: [GLOSSARY.md](GLOSSARY.md) for terms, [docs/](docs/) for design notes (worktree state and
removal), and [docs/adr/](docs/adr/README.md) for why stile is built this way. Agents working on stile itself start at
[AGENTS.md](AGENTS.md).

Assumptions: Windows 11 with WSL2 (systemd enabled), git and Python 3.13+ on both sides, `gh` for GitHub, and agents
started through a lane runner or any agent CLI that honours the hooks stile installs. Nothing else is required of a lane runner.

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

## Session scratch folders

`[placements.wsl.scratch]` in the machine file makes `stile heal` delete the scratch folders of ended Claude sessions once
they have been quiet for 48 hours; `stile scratch` lists what is due and what is kept, and why. A folder holding a git
repository is never deleted. Without the table nothing is deleted. See [docs/scratch.md](docs/scratch.md).

## Antigravity CLI retention

`[placements.wsl.agy_prune]` (WSL only, optional) makes `stile heal` prune strict-UUID entries under
`<root>/brain/<uuid>` and `<root>/conversations/<uuid>{.pb,.db,.db-wal,.db-shm}` quiet past `keep_days` (default `7`, minimum `1`; `root`
defaults to `~/.gemini/antigravity-cli`). Without the table, `stile heal` deletes nothing. `stile agy prune`
(`[--keep-days N] [--root PATH] [--apply]`) works even without the table and is a dry run unless `--apply` is given.
Entries holding a git repository, a `KEEP` file, a mount point, or referenced by a live process are kept (fail closed).

## Low disks

stile frees nothing because a disk is low: doctor D-W9 and D-L9 warn below a `[disks]` entry's `warn_gb` and fail below
`block_gb`. stile never compacts the WSL `ext4.vhdx`.

## Units

One declared list of machine units drives `stile install`, `stile doctor` and `stile heal` ([ADR 0008](docs/adr/0008-one-declared-list-of-machine-units.md)).
stile's own units (the bridge, the heal task and timer, the page-cache reclaim timer, the work-disk attach) are
on it; another tool adds its own by dropping a `*.toml` file in `~/.config/stile/units.d`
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
| `heal` | Apply lossless repairs for machine drift, stale locks, cache caps and down bridges (`--dry-run`, `--digest`). |
| `worktree new\|list\|state\|remove\|removals\|trim\|sweep` | Create, list, inspect, safely remove, audit, trim caches and sweep finished idle worktrees. |
| `clone-configure` | Apply bridge remote and git safety settings to a repo clone. |
| `fetch-other` | Fetch refs from the other placement's bridge. |
| `build-env` | Print the build environment. |
| `twin new\|remove` | Create and remove a twin worktree. |
| `land` | Fast-forward the merge placement's main to a reviewed branch (refused for `direct` repos). |
| `install` | Install launchers, hooks, shim and rules for a placement. |
| `guard status\|events\|block\|fix\|check` | Manage guardrail rules. |
| `hook session-start\|pre-tool-use\|pre-invocation` | Agent hook entry points. agy cannot be shown a warning with the answer to a tool call, so `pre-invocation` shows it before that conversation's next model call, once. |
| `notice set\|clear` | Set or clear the profile notice. |
| `manifest show\|refresh [repo]` | Print, or re-read from origin/main, a repo's `.stile/manifest.toml` ([ADR 0007](docs/adr/0007-repo-manifest.md)); its `[[guard.rules]]` are refused by the guard hook ([repo rules](docs/repo-rules.md)). |
| `run [--class <c>] [--placement <p>] -- <cmd>` | Run a command in a priority class or on the other placement ([docs/run.md](docs/run.md), [docs/run-class.md](docs/run-class.md)). |
| `result <run id or key>` | Show the state, exit code and log of a keyed or detached run ([docs/run-class.md](docs/run-class.md)). |
| `reap <pid>...` | Kill a process you can prove you own (WSL only). |
| `usage [--json]` | Latest known Claude rate-limit state per account, read from transcripts (read-only; no API call). |
| `agents` | Survey Claude Code sessions, subagents and orphaned processes (WSL only; read-only unless `--reap-orphans`). |
| `lead register\|unregister\|list` | Which tab answers for a repo, an issue, a path or the rest (WSL only; [Registered leads](#registered-leads)). |
| `queue add\|status\|show\|approve\|retry\|stop\|remove\|step\|pause\|resume` | Queue GitHub issues for headless agent runs and review ([docs/queue.md](docs/queue.md), WSL only). |
| `view` | Full-screen terminal page of every agent by lead, with transcripts, diffs and summaries (WSL only, read-only). |
| `metrics status\|query` | Check target health or run an instant PromQL/MetricsQL query against the local metrics store ([docs/metrics.md](docs/metrics.md)). |
| `cpu report` | Summarize CPU usage and waste from the local metrics store (`--since 24h`, `--write`). |
| `scorecard [collect\|sql]` | Daily per-repo CPU, disk, worktree, build and test numbers in SQLite, with limits that only warn ([docs/metrics.md](docs/metrics.md#the-scorecard)). |
| `claude update` | Run the one daily Claude Code update and prune unused versions (WSL only; [docs/claude-updates.md](docs/claude-updates.md)). |
| `scratch` | List ended Claude session scratch folders due for deletion or kept ([docs/scratch.md](docs/scratch.md), WSL only). |
| `agy prune` | List or prune old ended Antigravity CLI brain/conversation data (dry run unless `--apply`, WSL only). |

### Session profile and the polling refusal
The SessionStart hook injects a short profile (under 450 words): placement and the other side being off limits, the
repos root and worktree commands, how each repo lands, `stile run --class` for heavy work, the few things never to do,
and where to look when something is wrong. A per-repo note from the machine file appears only for the repo the session's
working directory is in; low disk space appears only below the warning level. After a compaction (hook source
`compact`) only the placement, worktree and trouble lines are injected. `stile profile` prints the full text; Codex's
`AGENTS.md` carries it too.

On WSL the launcher starts `stile hook pre-tool-use` only for a command that some rule can match by its text or
working directory ([ADR 0004](docs/adr/0004-guard-is-shim-and-hooks.md)). After editing `machine.toml`, run
`stile install --user`; until then every command runs the guard.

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

`stile install --user` writes `stile-agents.slice`, `stile-urgent.slice`, `stile-normal.slice`, `stile-gpu.slice` and `stile-background.slice`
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
| `waiting` | A subagent whose turn ended while a background command it started runs, or whose last message starts with `WAITING`. Normal: never notified. Dropped after `idle_subagent_hours` when its parent lives, lost when its parent is dead. |
| `idle-subagent` | Same, but the parent session is live and the subagent has been quiet for `idle_subagent_hours` (default 1): it may be held on purpose, so it is listed for information and never notified. |
| `stale-record` | A session file `<root>/sessions/<pid>.json` naming a dead pid. `stile heal` deletes it (the only Claude file stile removes, logged in the removal log with caller heal) when the file and its session's transcript are older than `stale_record_days` (default 7) and no live process carries the session id; the text output says how many heal would delete. These records are per-process liveness files that `claude --resume` does not read (it resumes from the transcript), so deleting one never affects resuming. "Not resumable" here means only that no live process carries the session and the record and its transcript (or the absence of one) are older than `stale_record_days`. Heal deletes only `sessions/<pid>.json`; transcripts, subagent dirs, memory, tool-results and settings are never touched. WSL only, like the survey. |
| `pinned-worktree` | A session, subagent or orphan whose cwd is a linked worktree that has landed or may be removed (cheap `worktree state`). |

Each row carries age, last activity, cwd, branch and landed state, CPU, RSS, the child-tree summary, its domain and the
responsible target. `--reap-orphans` signals only pure wait-loop trees (sleep, `until`/`while` with sleep, `tail --pid`,
`timeout` around those) with a dead owner older than `reap_after_minutes` (default 10), through `reap`'s protected-process
rules and into `reap.jsonl`. Builds, tests and batches are reported, never killed; a `claude` process is never signalled.
`stile heal` runs the same reap and reports lost subagents; `stile doctor` D-A1 warns on lost subagents or CPU-burning orphans.

Responsibility follows the domain, never the pane or session that started the work: the lead registered for it
([Registered leads](#registered-leads)). The longest registered path prefix that holds the work wins, then the lead of
its repo, then the default lead. A subagent's work is where it last edited, else where it `cd`ed, else its cwd (which is
its parent's). The optional `[agents]` table:

```toml
[agents]
config_dirs = ["~/.claude"]          # Claude config roots
pane_env = ["HERDR_PANE_ID"]         # the variables that name the pane a process runs in
notify = ["send-tool", "{pane}", "{text}"]     # argv, no shell; run once per lead per run; {pane} is the lead's present pane
tabs = ["my-tabs-adapter"]           # prints the lane runner's tabs as JSON (below)
# idle_hours = 6, working_minutes = 30, idle_subagent_hours = 1, window_hours = 72, reap_after_minutes = 10, stale_record_days = 7
```

`--notify` (and `stile heal`, when `notify` is set) appends new items to `<state>/agents/digest.md` (items without a lead
included) and runs `notify` once per lead's pane with one short message: its new lost subagents and orphans (kind,
age, id, repo or path) and the suggested action. Each item is sent once, whatever its age (ids are remembered in
`<state>/agents/notified.json` for 30 days); `idle-subagent` items are never sent. Items without a lead, and those of an unresolved lead, wait and are reported
as a failed send (D-A2), which names them. The command is yours (stile
has no dependency on any terminal multiplexer); a failure never stops stile: it is printed, written to
`<state>/agents/notify-failed.json`, reported by `stile doctor` D-A2, and the items are sent again next run.

### Registered leads

A lead registers its tab for what it answers for. The registration is keyed on the tab's ID, so restarting the agent or
switching its account or program changes nothing. WSL only; needs `[agents] tabs`.

```sh
stile lead register example-app            # this tab leads the repo
stile lead register 'example-app#12'       # and this one issue of it: an issue wins over its repo
stile lead register --path ~/work/lane-x   # work under a folder, and --default for what nothing else covers
stile lead register example-lib --tab lib-lead   # another tab, by ID or name
stile lead list                            # who leads what, their present panes, and whether each tab is there
stile lead unregister example-app
```

A path prefix covers its folder and everything under it. One that ends in `-` or `_` covers every name that starts
with it, so `--path ~/work/app.worktrees/research-` takes in worktrees created later. For a piece of work, a path prefix
that covers its folder wins, then the issue's lead, then the repo's.

A renamed tab keeps its registrations. A tab that is gone is replaced by the one tab with the same name, which
`lead list` says until someone registers again; with none or several the lead is unresolved, with the reason, and nothing
is guessed. A lead is also unresolved while its registered pane has no agent: another agent in the same tab never
inherits it. An account hand-off restarts the agent in the same pane, so it needs nothing. A tabs command that fails or lists nothing
changes nothing. Taking over, or removing, what another live tab leads needs `--take-over`. An agent (`CLAUDECODE` and
the like are set) may act on its own tab, and on others only when it leads something; this is a guard against mistakes,
not a security boundary. The registrations are in `<state>/leads.json`; if it cannot be read, that is an error and never
read as empty.

### The queue

`stile queue` takes GitHub issues of repos that land by pull request ([docs/queue.md](docs/queue.md)), starts headless
agents that implement, review and fix them, merges what a reviewer passed with green required checks, and pings the lead only
for a decision. WSL only.

```sh
stile queue add example-lib 101 102 then 104   # 104 after both have merged; --one-pr, --ask-before-merge
stile queue status [example-lib | 101]
stile queue show 101
stile queue approve 101 --sha 1a2b3c4         # the commit `show` prints
stile queue retry 101; stile queue stop 101; stile queue remove 101
stile queue show 101 watch                    # or summary, diff
stile queue step --dry-run                     # what the dispatcher would do now, and why
stile queue pause; stile queue resume          # nothing new starts or merges; running agents finish
```

Each takes `--json`. Only the owner and the registered lead may change the queue. A repo is off until the machine file
enables it:

```toml
[queue]
repos = ["example-lib"]           # each with merge = "pr"
# ask_before_merge = []           # repos whose every merge waits for `stile queue approve`
# per_repo = 3                    # issues at once per repo, at most 3
# max_agents = 3                  # agents on the machine
# implement_hours = 4             # time limits; also review_hours = 1, fix_hours = 2, merge_hours = 6
# pools = ["queue-pools"]         # and one [queue.agents.<pool>] table per pool: docs/queue.md, "Enabling a repo"
```

The ledger is `<state>/queue.json`; holds and approvals are `<state>/queue-marks.json`, and while that cannot be read
nothing merges.

### Watching agents

`stile view [--config-dir DIR]...` is a full-screen page over the facts of `stile agents`: each live session as a lead with
its running subagents, lost ones folded at the bottom, and a top line counting working, waiting, needing you, and lost
([docs/queue.md](docs/queue.md), "The viewer"). An agent's row starts with its task, then model/role, state, age and last
action, and a registered lead's row what it leads; a registered lead with no session has a row too, "needs you" when it
is unresolved. A lead reads "waiting" while it waits on a background command or on its agents. It refreshes every 5 s and writes
nothing but its summary cache, a folder and file only their owner can read.

| Key | Does |
|---|---|
| up, down, page up, page down, home, end | move |
| right, left, enter | open, close, go to the lead; enter on an agent is `t` |
| `g` | group by lead, repo or stage |
| `t` | the last steps of the selected lead or agent, live |
| `v` | its transcript in full: system prompt where recorded, brief, messages, tool calls and results; follows at the end |
| `d` | `git diff` of the folder of its latest edit or `cd` against the merge base with the default branch, saying when others share it (see below) |
| `s` | a summary: of an agent, of a lead and its agents, or (top line) of everything |
| `q` | close the pane; in the tree, quit |

`d` reads a folder that a transcript named, so it treats it as untrusted: no external diff or textconv program, no lazy
fetch, and no bare repository found inside a folder. A normal repository's own filters (git-lfs, say) still run, and may
write under its `.git`; setting one up takes write access to that repository.

"Needs you" means a session waiting at a prompt or question, or a tab the lane runner reports as blocked. Two optional
machine file commands feed it (`tabs` also serves `stile lead`); both are argv lists run without a shell:

```toml
[agents]
# prints the lane runner's tabs as JSON, so leads read as their tab names; without it they show as panes or sessions
tabs = ["my-tabs-adapter"]
# makes the summaries: prompt on stdin, text on stdout. The prompt holds transcript text, which is untrusted:
# give the model no tools and save no session
summarise = ["claude", "-p", "--model", "haiku", "--tools", "", "--safe-mode", "--strict-mcp-config",
             "--disable-slash-commands", "--no-session-persistence"]
```

`tabs` prints one JSON list: `[{"tab": "id", "name": "tab name", "pane": "pane id", "session": "Claude session id",
"program": "agent program", "status": "working|blocked|idle|done"}]`. `tab` and `name` are required. A session is matched
by `session`, else by `pane` (the value of `[agents] pane_env`). A tab with several agents is listed once per agent. The
command must list every tab, one without an agent too (`pane`, `session`, `program` and `status` null): a tab it leaves
out cannot be registered and counts as gone, so another tab with its name takes over. A tab with a `program` and no matching session is listed
with what the tab says, so agents of other programs show too. A summary is kept until its subject's transcript grows; a
summary of many is made from the summaries of its parts, at most 4 calls at once and one pass per subject: `s` again
shows the pass that runs, leaving the pane starts no further calls, and quitting ends the running ones.

### Creating worktrees

Agents create worktrees with `stile worktree new <repo> <branch>`, never with `git worktree add` run from inside a
worktree. git copies the current worktree's `config.worktree` into the new one. For a worktree once moved from the Windows clone,
that copy carries the Windows clone's settings (`core.autocrlf`, `core.symlinks`, `core.filemode`) and a
`core.excludesFile` that lives in the other worktree's admin directory. `stile worktree new` runs in the clone root, so
nothing is copied. A repo can declare `.stile/on-worktree-new`; on a POSIX placement `stile worktree new` runs the copy committed on the repo's default branch (never the new worktree's branch) with `sh` in the
new worktree (a non-zero exit or a 300 s timeout (the hook runs in its own process group, which is killed) is a failure: the worktree is kept and its path printed last, `stile worktree new` prints the hook's last output lines and a `FAILED` line and exits 1; with `--json` the result keeps its fields with `ok: false`, `error`, `hook_failed` and `hook_output`; the `hook` field says how it ended).
`stile twin new` treats a failed hook on either side as a twin failure and rolls both sides back.
`stile doctor` (D-X8) lists such copies and `stile heal` repairs them.

If the branch already exists, `stile worktree new` says so (`reused existing branch <b> at <sha8>, N commits behind main, M commits not on main`; JSON `reuse`). A leftover (N > 0, M == 0) is refused: use a new name, or pass `--reset-to-main` to fast-forward it (refused when M > 0). A branch with its own commits (M > 0) is reused as a resume. `stile worktree remove <path> --delete-branch [--base REF] [--deep]` also deletes the branch, only when it has landed in the base (default: local main or origin/main): an ancestor, squash-merged (merging it would change nothing; a commit plus its revert counts, no content is lost), rebased and merged (every patch in the base, and no merge commits on the branch), or with `--deep` a merged pull request that `gh` reports for exactly that commit. Otherwise it reports why and keeps it.

`stile worktree remove <path>` removes a worktree only when nothing is lost: it refuses uncommitted or untracked files, submodule work, ignored files that are not build output or cache (a local `.env`, a database, an ignored nested git clone with unpushed, stashed or dirty work), per-worktree refs (`refs/bisect`, `refs/worktree`, `refs/rewritten`), commits on no branch, locks, keep markers and busy folders (a process with its cwd, an executable, a mapped or an open file there), and says which. `--force` overrides only the uncommitted-file kinds (dirty, ignored, submodule): it speaks for what the check saw, never for commits, refs, locks, keep markers or busy folders, and a file written after the check still refuses the removal (the tree is renamed aside, compared with the check, and deleted only if unchanged). `--rescue` first saves a detached HEAD's commits and the per-worktree refs under `refs/stile/rescue/`. See [docs/worktree-removal.md](docs/worktree-removal.md).

`stile worktree trim [path...] [--repo R] [--idle-for 6h] [--apply]` deletes the regenerable caches a repo declares as `trim = [...]` in its machine.toml entry (for example `rust/target/*/incremental`) from idle worktrees. It is a dry run unless `--apply`, and prints the reclaimable bytes per worktree (btrfs exclusive, or apparent size, labelled). It never touches the root clone, a kept worktree, a symlink or anything undeclared, and skips a worktree with a process cwd, open or mapped file, or a write within `--idle-for`. See [docs/worktree-trim.md](docs/worktree-trim.md).

`stile worktree sweep [--repo R] [--apply]` removes finished, idle worktrees and their local branches (a dry run unless `--apply`; WSL only): a merged pull request whose head commit is the worktree's HEAD (`pr` repos) or a HEAD that reached `origin/main` (`direct` and `wsl` repos), idle for 2 hours, and every refusal of `worktree remove` passing; a repo opts out with `auto_remove = false`. `stile worktree trim --auto` trims only worktrees idle for 48 hours, or 1 hour under the disk warn level. A timer runs both every 6 hours; doctor D-L20 warns when it stops succeeding. See [docs/worktrees.md](docs/worktrees.md).

### New worktrees and build seeds

stile never builds. `stile worktree new` runs the repo's own `.stile/on-worktree-new`, taken from the default branch; a
repo that keeps build seeds restores one there, and its own build scripts save them.

### Bridge

`stile heal` also restarts a git bridge that does not accept connections (the Windows `\\stile\\bridge` task or `stile-bridge.service`). While the bridge is down, `stile worktree new` and `stile land` follow origin/main (only as a fast-forward) and say so on stderr and in the JSON `note`. To stop a bridge on purpose, `touch ~/.local/state/stile/bridge.paused` first (heal then skips bridges); remove the file to let heal restart it.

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

`stile run --class urgent|normal|gpu|background -- <cmd>` is the only way to get admitted; nothing else asks and there is no job
count or reservation. A run waits (polling every 5 s, saying why every 60 s) until the class is admitted, then starts the command
in its slice (docs/run-class.md). The answer comes from the class, CPU pressure (PSI), the memory floor and the disk floors.

The gate is CPU pressure (issue 106): `/proc/pressure/cpu` "some" avg10 and avg60 (percent of time some task waited for a core) and
`/proc/pressure/memory` "full" avg10, read at decision time. WSL requires them (`stile doctor` D-X11 fails without them). A normal
run is refused when avg10 >= 40% or avg60 >= 50% (reason `cpu pressure some avg10 45% (limit 40%), avg60 ...`, metrics
reason `cpu_pressure`) or memory full avg10 >= 10% while memory is also short; an urgent run is refused only at avg10 >= 80%,
avg60 >= 90% or memory full >= 25%. Without PSI on WSL a normal or background run is refused with an error naming `stile doctor` (D-X11); an urgent run passes on memory and disk with a stderr warning. Below the calm level (avg10 < 15% and avg60 < 20%) every ask is granted. Urgent skips the queue and the grant interval. Between calm and the
gate asks go oldest first, one grant per `grant_interval_s` (default 15; reason `a run was admitted N s ago ...`, metrics reason
`grant_interval`), so a burst cannot all pass one reading. Windows has no pressure counters and no queue: there only the grant interval, memory
and disk floors apply (waiting runs poll and the first to find the interval open starts), and the class sets the process priority. Memory refuses below `reserve_mem_gb` available (reason `memory 4.1 GB
free < 6 GB reserve`); a disk refuses at or below its block limit and warns below its warn limit. The background class takes only
the read-only, memory and disk floors, with starts spaced 10 s apart. `load_per_core` is not an admission gate: the deep worktree scans
(`scan_deferral`) compare the load average with it.

A refused normal ask takes a ticket `<state>/admit/wait.<key>.json` (key: the run's own pid; it keeps its first-refusal time).
While an older ticket waits for CPU pressure and was seen asking within 180 s, a newcomer is held behind it unless pressure is calm
(`cpu pressure queue: an older ask ... goes first`). A ticket is dropped when its process is gone and it has not asked for 60 s, or
after 10 min of silence. Urgent runs do not queue behind waiters. Decisions run one at a time under
`<state>/admit/admit.lock`; a lock held too long is itself a wait.

Every answer is appended to `<state>/admit/decisions.jsonl` (repeated refusals from one run collapse into one row with a count),
with the 1, 5 and 15-minute load, `cpu_some10`, `cpu_some60`, `mem_full10` and `waited_s`.
