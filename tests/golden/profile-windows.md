# Machine profile: EXAMPLE-PC (windows placement)
stile 3f2a9c1 · machine.toml 8d41e0b2 · The repo's AGENTS.md decides *what* to run; this profile decides *where it runs and what it may use*.
> **Notice (until 14:30):** example-app has been split into one clone per placement. If you work in a WSL worktree of example-app, run `stile worktree new` on WSL now; at 14:30 the Windows ones are removed.
## Where you are
- You are on the **windows** placement. The other placement is **wsl**; never work on its filesystem (`\\wsl.localhost\...`).
- Start every session under `D:\repos` (a worktree, or the root itself) and stay there. A session whose working directory is on the other filesystem gets a warning on every command, and `cd` cannot leave it: ask the owner to restart it under `D:\repos`. Read the other filesystem's files by absolute path; never `cd` into it.
- Repos root here: `D:\repos`. A repo's clone is `D:\repos\<repo>`; worktrees go in `D:\repos\<repo>.worktrees\<branch>`.
- Never work in a clone's root checkout; make a worktree.
## Repos on this placement
| repo | lands by | local main comes from |
|---|---|---|
| example-app | windows | origin |
| example-assistant | windows | origin |
| example-lib | pr | origin |
| example-ui | pr | origin |
| example-vendor | pr | origin |
| example-conformance | wsl | wsl |
| example-direct | direct | origin |
| Example.TextEditing | windows | origin |
| example-core | pr | origin |
## Worktrees and branches
- New: `stile worktree new <repo> <branch>` (prints the path last). Remove: `stile worktree remove <path>`. List: `stile worktree list <repo>`.
- Never run `git worktree prune`: it drops the registration of a folder that only looks missing. Finished worktrees go with `stile worktree remove <path>`; on WSL a lane tool's cleanup timer, if one is installed, may also remove landed or long-idle ones. Nothing removes stale worktrees on Windows by itself.
- Your branches belong to this placement. The other placement's branches appear as `wsl/<branch>`: read them, never commit to them. Refresh: `stile fetch-other <repo>`.
- Local main only fast-forwards. Never commit on main (except in `direct` repos, below).
- `windows` repos (example-app, example-assistant, Example.TextEditing): the director lands them here with `stile land <repo> <branch>`; to ask for a landing, file a GitHub issue (`gh issue create -R <owner/repo>`).
- `wsl` repos (example-conformance): landed on WSL with `stile land`; your Windows branch is fetched from WSL, never pushed there.
- `pr` repos (example-lib, example-ui, example-vendor, example-core): push your branch (after a rebase, `git push --force-with-lease`; never a plain `--force`) and open a draft PR unless `gh pr list --head <branch>` shows one; never merge it.
- `direct` repos (example-direct): work here on either placement; commit on main (or on a branch fast-forwarded into main) and `git push origin main`; never force-push. Local main follows origin.
- example-vendor: PRs only: push branch, open a draft PR; never merge
- example-direct: tool fixes: commit to main, push origin, then run the installer so every session uses it
- Same commit on both placements (for example a gate on each): `stile twin new <repo> <ref>`.
## Builds and processes
- Build env: `stile build-env --shell` (max_build_jobs=8).
- Claude Code's own updater is off (`DISABLE_AUTOUPDATER=1` in every Claude `settings.json`). On WSL stile updates it once a day (`stile-claude-update.timer`) and prunes old versions. Do not run `claude update` by hand or turn the updater back on (docs/claude-updates.md).
- stile also sets `CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS=100000` on both placements, so an idle session is compacted from 100k tokens (docs/claude-updates.md).
- Kill with `stile reap <pid>` (`pgrep -a <name>` finds the PID); plain `kill` only for PIDs you started in this shell; never `pkill -f`.
- Windows-only work runs here (for example desktop UI toolkit builds). Use `MSBUILDDISABLENODEREUSE=1` and `UseSharedCompilation=false` (`stile build-env`).
- MSBuild hangs on node reuse: use the build-env settings above.
- WSL work belongs in WSL: ask for a WSL agent rather than opening `\\wsl.localhost` paths.
## Capacity
- Run every heavy build or test as `stile run --class <urgent|normal|background> -- <cmd>` (`--memory-max SIZE` caps its memory); it waits until admitted. Limits here: reserve 6 GB RAM; admission checks only the memory and disk floors and spaces starts by the grant interval, and the class sets the process priority (no CPU gate).
- Work holding up a release: `stile run --class urgent -- <cmd>` (higher pressure limits, never queues behind others; memory and disk floors unchanged). Everything else: `normal`; low-priority batch work: `background`.
- D:\: block under 25 GB, warn under 150 GB (measured now: 412 GB free)
- C:\: block under 15 GB, warn under 60 GB (measured now: 88 GB free)
## Queue work as GitHub Issues
- File: `gh issue create -R <owner/repo> --title "<title>" --body-file <file>`; see the queue: `gh issue list -R <owner/repo>`. `<owner/repo>` is the repo's GitHub origin (`git -C <clone> remote get-url origin`; for example example-app is example-org/example-app).
## Guardrails (warn mode: violations are logged and shown)
- Blocked or warned commands name the stile command to use instead. `STILE_ALLOW` is owner-only: never set it.
- `git worktree prune` → `stile worktree remove <path>` for a finished worktree; never prune
- `git worktree add` into a WSL path or clone → `stile worktree new <repo> <branch>` on WSL
- `git commit` on main (except direct-route ones) → `stile worktree new <repo> <branch>`
- commit on a `wsl/...` branch → `stile twin new <repo> wsl/<branch>` for a read-only copy
- `wsl --shutdown` → owner only
## When something looks wrong
- `stile doctor --placement windows` and report its failing lines; do not repair machine services yourself.
- `stile heal` repairs whatever it can without losing work (it also runs every 30 minutes); run it before asking anyone about a refused stile command. Inside a lane jail it and `stile doctor` cannot see the machine and say so: send the exact refusal to your lead instead. If stile still refuses, report it to the owner as a stile bug (each becomes a new heal repair); never work around it by hand.
