# Machine profile: $machine ($placement placement)
stile $version · machine.toml $digest8 · The repo's AGENTS.md decides *what* to run; this profile decides *where it runs and what it may use*.
$notice
$heal_note
## Where you are
- You are on the **$placement** placement. The other placement is **$other**; never work on its filesystem ($other_fs_example).
- Start every session under `$repos_root` (a worktree, or the root itself) and stay there. A session whose working directory is on the other filesystem gets a warning on every command, and `cd` cannot leave it: ask the owner to restart it under `$repos_root`. Read the other filesystem's files by absolute path; never `cd` into it.
- Repos root here: `$repos_root`. A repo's clone is `$repos_root$sep<repo>`; worktrees go in `$repos_root$sep<repo>.worktrees$sep<branch>`.
- Never work in a clone's root checkout; make a worktree.
## Repos on this placement
| repo | lands by | local main comes from |
|---|---|---|
$repo_rows
## Worktrees and branches
- New: `stile worktree new <repo> <branch>` (prints the path last). Remove: `stile worktree remove <path>`. List: `stile worktree list <repo>`.
- Never run `git worktree prune`: it drops the registration of a folder that only looks missing. Finished worktrees go with `stile worktree remove <path>`; on WSL a lane tool's cleanup timer, if one is installed, may also remove landed or long-idle ones. Nothing removes stale worktrees on Windows by itself.
- Your branches belong to this placement. The other placement's branches appear as `$other/<branch>`: read them, never commit to them. Refresh: `stile fetch-other <repo>`.
- Local main only fast-forwards. Never commit on main (except in `direct` repos, below).
$landing_lines
- Same commit on both placements (for example a gate on each): `stile twin new <repo> <ref>`.
## Builds and processes
$build_lines
- Claude Code's own updater is off (`DISABLE_AUTOUPDATER=1` in every Claude `settings.json`). On WSL stile updates it once a day (`stile-claude-update.timer`) and prunes old versions. Do not run `claude update` by hand or turn the updater back on (docs/claude-updates.md).
- stile also sets `CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS=100000` on both placements, so an idle session is compacted from 100k tokens (docs/claude-updates.md).
- Kill with `stile reap <pid>` (`pgrep -a <name>` finds the PID); plain `kill` only for PIDs you started in this shell; never `pkill -f`.
@{windows}
- Windows-only work runs here (for example desktop UI toolkit builds). Use `MSBUILDDISABLENODEREUSE=1` and `UseSharedCompilation=false` (`stile build-env`).
- MSBuild hangs on node reuse: use the build-env settings above.
- WSL work belongs in WSL: ask for a WSL agent rather than opening `\\wsl.localhost` paths.
@{end}
@{wsl}
- Linux work runs here: $work_volume. Much faster than `/mnt/<drive>`. The .NET SDK is at `~/.dotnet`.
- Never build under `/mnt/<drive>`.
- earlyoom kills runaway builds (`dotnet`, `cargo`, `rustc`, `testhost` first) when memory is low; agents and shells are protected.
- File cache above $floor_gb GB is returned to Windows every $interval_s s; you never need `drop_caches`.
- Finished worktrees are removed automatically within about an hour of merge and idleness; opt a repo out with `auto_remove = false` (docs/worktrees.md).
@{end}
## Capacity
- Run every heavy build or test as `stile run --class <urgent|normal|background> -- <cmd>` (`--memory-max SIZE` caps its memory); it waits until admitted. Limits here: $admit_line.
- Work holding up a release: `stile run --class urgent -- <cmd>` (higher pressure limits, never queues behind others; memory and disk floors unchanged). Everything else: `normal`; low-priority batch work: `background`.
$disk_lines
## Queue work as GitHub Issues
- File: `gh issue create -R <owner/repo> --title "<title>" --body-file <file>`; see the queue: `gh issue list -R <owner/repo>`. `<owner/repo>` is the repo's GitHub origin (`git -C <clone> remote get-url origin`; for example example-app is example-org/example-app).
## Guardrails ($guard_mode)
- Blocked or warned commands name the stile command to use instead. `STILE_ALLOW` is owner-only: never set it.
$guard_lines
## When something looks wrong
- `stile doctor --placement $placement` and report its failing lines; do not repair machine services yourself.
- `stile heal` repairs whatever it can without losing work (it also runs every 30 minutes); run it before asking anyone about a refused stile command. Inside a lane jail it and `stile doctor` cannot see the machine and say so: send the exact refusal to your lead instead. If stile still refuses, report it to the owner as a stile bug (each becomes a new heal repair); never work around it by hand.
