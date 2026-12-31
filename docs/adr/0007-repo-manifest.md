# 0007. The repo manifest: `.stile/manifest.toml`

Status: accepted; the `[seed]` and `[build.incremental]` parts are withdrawn (stile#170): stile reads neither (implements epic #3; extends [0001](0001-machine-file-and-repo-rules.md) and [0003](0003-build-seeds-at-main-tip.md))

## Context
`machine.toml` held repo knowledge that only the repo can keep right: the
`follow_main` table (seed producer command, `ignore_paths`, debounce, admission flags) and, in stile's code, which
tools a repo needs. The land route (`merge`) is a different kind of fact and stays. Choosing `ignore_paths` safely meant grepping the repo for files its build reads. A repo change
was a machine-file change, and the machine file is the most edited file.

## Decision
A repo that wants a seed or tool checks declares them in `.stile/manifest.toml`. The manifest is optional: a repo
without one has no seed and no declared tools, and doctor says nothing about it. `machine.toml` keeps machine facts
only: placements, disks, RAM, ports, clone locations (`repos_root`, `worktrees`), `origin`, `main`, `placements` per
repo, the free-text `note` and `merge`.

`merge` (the land route) stays in `machine.toml` because it is the machine owner's relationship to the repo, not a
rule of how the repo builds: who lands where on this machine. Some repos are upstream projects the owner does not
control and will never carry a `.stile/` file; their route must still be declared. A schema-1 manifest:

| Key | Meaning |
|---|---|
| `schema = 1` | required; everything else is optional |
| `[build.modes]` | named build modes, `mode = ["argv", ...]`. Documentation for people and agents, and the commands a `[seed]` refers to |
| `[build] outputs`, `[build] data` | `outputs`: plain directory names whose ignored contents a worktree removal may delete as build output (on top of `bin`, `obj`, `target`, `node_modules`, `__pycache__`, `.pytest_cache`, `.hypothesis`, `.mypy_cache`, `.gradle`). `data`: file name patterns that are never build output, wherever they sit (on top of `*.db`, `*.sqlite`, `*.sqlite3`, `*-wal`, `*-shm`, `*.motif.db*`, `*.fwdata`, `*.mdb`) |
| `[build.incremental]` | the no-op check's build: `command` (argv, required), `counter` (`files` default, `msbuild-corecompile`, `cargo-fresh`), `log` (msbuild only: a detailed log or `.binlog` the build writes) and `timeout_seconds` (1800) and `honours_hold` (false; [ADR 0011](0011-no-op-check-hold-is-a-request.md)). Without the table the check runs the `build` mode, if any, with the `files` counter |
| `[seed]` | present = the repo opts in to `stile follow-main` (was `follow_main`; WSL only). `producer` (required) names a build mode; `worktree` (`seed-main`), `jobs` (4), `priority` (was `seed_priority`), `producer_admits`, `ignore_paths`, `quiet_seconds`, `max_stale_seconds` keep their meaning from [0003](0003-build-seeds-at-main-tip.md) |
| `[[guard.rules]]` | amended by ADR 0014: commands the guard hook refuses when they act on the repo; data only ([repo-rules.md](../repo-rules.md)) |
| `[[guard.write_rules]]` | amended by ADR 0014: large files no agent's whole-file write replaces when they are in the repo; data only ([repo-rules.md](../repo-rules.md#write-rules)) |
| `[[tools]]` | executables the repo needs on PATH: `name` (required), `why`, `fix` (how to install), `placements` (default both) |

Unknown keys are errors (a `[land]` table too). A tool entry is a name only: doctor never runs a command a repo supplies.

How stile reads it:
- From origin/main, with `git show origin/<main>:.stile/manifest.toml` in the clone. That needs a clone but no
  checkout, so follow-main knows its rules before any worktree exists. It is never read from the working tree.
- Through a cache, `<state>/manifests/<repo>.toml` plus `<repo>.key`, the origin/main sha it was read at (an empty
  file means origin/main has none). `load()` reads only the cache, so the guard shim and hooks run no git for it. A
  repo never probed is probed once; a repo whose clone has no origin/main is remembered as such, not asked again.
- A failure is never cached as "no manifest". Only "origin/main exists and the file is not in its tree" is cached as
  absent. A missing clone, a missing origin/main or a git error keeps the previous cached copy and leaves the repo
  unconfirmed, and `stile install --user` then leaves that repo's follow-main unit as it is and says so.
- `stile manifest refresh [repo]` re-reads it; `stile manifest show` prints what is cached. `stile heal` and
  `stile install --user` refresh every repo on both placements first. follow-main refreshes at the start of a round and
  again after it fetches, and takes its debounce timings from the fetched tip, so a round uses the rules of the tip it
  builds. Refresh reads the clone's local origin/main; it never fetches, so a merged manifest is seen after the clone fetches.
- A manifest that does not parse or validate gives its repo no seed and no declared tools, with the reason in
  `manifest_error`; it never stops stile from loading. Doctor D-M1 fails with the key.
- Doctor D-M2 checks each declared tool is on PATH. It holds no knowledge of any repo.

machine.toml rejects `follow_main`, with no shim and no fallback ([0006](0006-no-compat-shims-or-migrations.md)):
`repos[i].follow_main: moved to the repo's own manifest: declare it as the `[seed]` table ... in .stile/manifest.toml`.

## Consequences
- A repo changes its build modes, seed rules and tools in its own pull request. Adding a repo to a machine is a
  five-line `[[repos]]` entry.
- The manifest takes effect on a machine at the next heal, install or `stile manifest refresh`, and for follow-main at
  the next round (after the clone fetches).
- Rollout is ordered. The old stile accepts the new machine file (its `follow_main` is optional) and silently treats
  every seed as off, and its `install --user` then disables the units; only the new stile with the old file hard-fails.
  So the new stile and the new machine file must arrive together, and never the file before the code:
  1. Land `.stile/manifest.toml` in each repo that seeds (the old stile ignores it).
  2. `git fetch origin` in each such clone on every placement.
  3. Land the new stile; do not bump the pin yet.
  4. One my-skills commit with the machine file and the pin bump; run setup on WSL and on Windows.
  5. `stile manifest refresh`, `stile install --user`, `stile doctor` (D-F1..D-F5, D-M1, D-M2).
