# Machine profile: EXAMPLE-PC (wsl placement)
stile 3f2a9c1 · machine.toml 8d41e0b2 · The repo's AGENTS.md decides *what* to run; this profile decides *where it runs and what it may use*.
## Where you are
- You are on the **wsl** placement. The other placement is **windows**; never work on its filesystem (`/mnt/d/...`).
- Start every session under `/home/you/work` (a worktree, or the root itself) and stay there. A session whose working directory is on the other filesystem gets a warning on every command, and `cd` cannot leave it: ask the owner to restart it under `/home/you/work`. Read the other filesystem's files by absolute path; never `cd` into it.
- Repos root here: `/home/you/work`. A repo's clone is `/home/you/work/<repo>`; worktrees go in `/home/you/work/<repo>.worktrees/<branch>`.
- Never work in a clone's root checkout; make a worktree.
## Repos on this placement
| repo | lands by | local main comes from |
|---|---|---|
| example-app | windows | windows |
| example-assistant | windows | windows |
| example-lib | pr | origin |
| example-ui | pr | origin |
| example-vendor | pr | origin |
| example-conformance | wsl | origin |
| example-direct | direct | origin |
| example-tool | direct | origin |
| example-rig | wsl | origin |
## Worktrees and branches
- New: `stile worktree new <repo> <branch>` (prints the path last). Remove: `stile worktree remove <path>`. List: `stile worktree list <repo>`.
- Never run `git worktree prune`: it drops the registration of a folder that only looks missing. Finished worktrees go with `stile worktree remove <path>`; on WSL a lane tool's cleanup timer, if one is installed, may also remove landed or long-idle ones. Nothing removes stale worktrees on Windows by itself.
- Your branches belong to this placement. The other placement's branches appear as `windows/<branch>`: read them, never commit to them. Refresh: `stile fetch-other <repo>`.
- Local main only fast-forwards. Never commit on main (except in `direct` repos, below).
- `windows` repos (example-app, example-assistant): landed on Windows by the director with `stile land`; to ask for a landing, file a GitHub issue (`gh issue create -R <owner/repo>`); your WSL branch is fetched over the bridge, never pushed.
- `wsl` repos (example-conformance, example-rig): land here with `stile land <repo> <branch>` (the director's or the owner's call).
- `pr` repos (example-lib, example-ui, example-vendor): push your branch (after a rebase, `git push --force-with-lease`; never a plain `--force`) and open a draft PR unless `gh pr list --head <branch>` shows one; never merge it.
- `direct` repos (example-direct, example-tool): work here on either placement; commit on main (or on a branch fast-forwarded into main) and `git push origin main`; never force-push. Local main follows origin.
- example-vendor: PRs only: push branch, open a draft PR; never merge
- example-direct: tool fixes: commit to main, push origin, then run the installer so every session uses it
- example-tool: standing authorisation to push, fast-forward and merge reviewed, green work to main without asking
- example-rig: the rig owner owns main; others send a LAND-REQUEST
- example-app: the worktree `seed-main` under its worktree root is a build-seed worktree kept at the tip of main by `stile follow-main`. It is nobody's working tree: never work, edit, commit or check out a branch there. To remove it, delete its `.stile-keep` file first.
- example-lib: the worktree `seed-main` under its worktree root is a build-seed worktree kept at the tip of main by `stile follow-main`. It is nobody's working tree: never work, edit, commit or check out a branch there. To remove it, delete its `.stile-keep` file first.
- New worktrees of example-app, example-lib restore a build seed automatically; do nothing, except set EXAMPLE-APP_BUILD_SEED=0 / EXAMPLE-LIB_BUILD_SEED=0 for a throwaway build. To stop seeding on purpose run `stile follow-main pause <repo> --reason ...` (undo: `stile follow-main resume <repo>`); never stop, disable or mask the unit by hand, install and heal would undo it.
- Same commit on both placements (for example a gate on each): `stile twin new <repo> <ref>`.
## Builds and processes
- Build env: `stile build-env --shell` (max_build_jobs=12).
- Wrap long builds: `nice -n 10 ionice -c 3 <cmd>`.
- Claude Code's own updater is off (`DISABLE_AUTOUPDATER=1` in every Claude `settings.json`). On WSL stile updates it once a day (`stile-claude-update.timer`) and prunes old versions. Do not run `claude update` by hand or turn the updater back on (docs/claude-updates.md).
- Kill with `stile reap <pid>` (`pgrep -a <name>` finds the PID); plain `kill` only for PIDs you started in this shell; never `pkill -f`.
- Linux work runs here: `/` is ext4 (OS, home, caches, `/tmp`); repos and builds live under `/home/you/work`, btrfs (copy-on-write, reflink-capable) on its own 550 GiB disk. Much faster than `/mnt/<drive>`. The .NET SDK is at `~/.dotnet`.
- Never build under `/mnt/<drive>`.
- earlyoom kills runaway builds (`dotnet`, `cargo`, `rustc`, `testhost` first) when memory is low; agents and shells are protected.
- File cache above 6 GB is returned to Windows every 60 s; you never need `drop_caches`.
- Finished worktrees are removed automatically within about an hour of merge and idleness; opt a repo out with `auto_remove = false` (docs/worktrees.md).
## Capacity
- Run every heavy build or test as `stile run --class <urgent|normal|background> -- <cmd>` (`--memory-max SIZE` caps its memory); it waits until admitted. Limits here: reserve 6 GB RAM; admission waits on CPU pressure, memory and disk.
- Work holding up a release: `stile run --class urgent -- <cmd>` (higher pressure limits, never queues behind others; memory and disk floors unchanged). Everything else: `normal`; low-priority batch work: `background`.
- /: block under 15 GB, warn under 40 GB (measured now: 131 GB free)
- /home/you/work: block under 25 GB, warn under 75 GB (measured now: 431 GB free)
## Queue work as GitHub Issues
- File: `gh issue create -R <owner/repo> --title "<title>" --body-file <file>`; see the queue: `gh issue list -R <owner/repo>`. `<owner/repo>` is the repo's GitHub origin (`git -C <clone> remote get-url origin`; for example example-app is example-org/example-app).
## Guardrails (blocking)
- Blocked or warned commands name the stile command to use instead. `STILE_ALLOW` is owner-only: never set it.
- `git worktree prune` → `stile worktree remove <path>` for a finished worktree; never prune
- `git worktree add` into `/mnt/...` or a Windows clone → `stile worktree new <repo> <branch>`
- builds under `/mnt/<drive>` → `stile worktree new <repo> <branch>` (builds land on the repos root, never `/mnt/<drive>`)
- `git commit` on main (except direct-route ones) → `stile worktree new <repo> <branch>`
- `pkill -f` → `stile reap <pid>`; plain `kill` only for PIDs you started in this shell
## When something looks wrong
- `stile doctor --placement wsl` and report its failing lines; do not repair machine services yourself.
- `stile heal` repairs whatever it can without losing work (it also runs every 30 minutes); run it before asking anyone about a refused stile command. Inside a lane jail it and `stile doctor` cannot see the machine and say so: send the exact refusal to your lead instead. If stile still refuses, report it to the owner as a stile bug (each becomes a new heal repair); never work around it by hand.
