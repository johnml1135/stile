# 0007. The repo manifest: `.stile/manifest.toml`

Status: accepted (implements epic #3; extends [0001](0001-machine-file-and-repo-rules.md) and [0003](0003-build-seeds-at-main-tip.md))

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
| `[seed]` | present = the repo opts in to `stile follow-main` (was `follow_main`; WSL only). `producer` (required) names a build mode; `worktree` (`seed-main`), `jobs` (4), `priority` (was `seed_priority`), `producer_admits`, `ignore_paths`, `quiet_seconds`, `max_stale_seconds` keep their meaning from [0003](0003-build-seeds-at-main-tip.md) |
| `[[tools]]` | executables the repo needs on PATH: `name` (required), `why`, `fix` (how to install), `placements` (default both) |

Unknown keys are errors (a `[land]` table too). A tool entry is a name only: doctor never runs a command a repo supplies.

How stile reads it:
- From origin/main, with `git show origin/<main>:.stile/manifest.toml` in the clone. That needs a clone but no
  checkout, so follow-main knows its rules before any worktree exists. It is never read from the working tree.
- Through a cache, `<state>/manifests/<repo>.toml` (an empty file means origin/main has none). `load()` reads only
  the cache, so the guard shim and hooks run no git for it. A repo never cached is read once from origin/main.
- `stile manifest refresh [repo]` re-reads it; `stile manifest show` prints what is cached. follow-main refreshes at
  the start of a round and again after it fetches, so a round uses the rules of the tip it builds.
- A manifest that does not parse or validate gives its repo no seed and no declared tools, with the reason in
  `manifest_error`; it never stops stile from loading. Doctor D-M1 fails with the key.
- Doctor D-M2 checks each declared tool is on PATH. It holds no knowledge of any repo.

machine.toml rejects `follow_main`, with no shim and no fallback ([0006](0006-no-compat-shims-or-migrations.md)):
`repos[i].follow_main: moved to the repo's own manifest: declare it as the `[seed]` table ... in .stile/manifest.toml`.

## Consequences
- A repo changes its build modes, seed rules and tools in its own pull request. Adding a repo to a machine is a
  five-line `[[repos]]` entry.
- The manifest takes effect on a machine at its next refresh, not at merge: a merged manifest change reaches follow-main
  at the next round, and everything else at the next `stile manifest refresh`.
- Rollout is ordered: manifests land in the repos that seed first (stile before this change ignores `.stile/manifest.toml`), then
  stile, then the machine file and the stile pin together, because the new stile rejects the old machine file and the old
  stile rejects the new one.
