# 0001. The machine file holds machine facts; repos declare their own rules

Status: accepted

## Context
Two placements (Windows and WSL) must agree on one description of the machine: disks, memory, ports, where clones
live, which repo merges where. A repo's own knowledge (how to build, which paths its build reads, what to run on a new
worktree) changes with the repo, not the machine. When that knowledge sits in stile or in the machine file, a repo
change becomes a stile change (epic #3). Choosing `ignore_paths` safely needed a grep of each repo for files its build
reads, such as `include_str!` files; only the repo can keep that list right (`docs/build-seeds.md`, "Follow-main
scheduling").

## Decision
- `machine.toml` is the only source of machine facts. Both placements install the same file (`stile/machine.py`
  `load()`, `examples/machine.example.toml`). Nothing else in stile hard-codes a path, port or disk size.
- Repos declare their own rules in `.stile/` inside the repo. Two already work this way: `.stile/on-worktree-new`
  (run from the default branch, never the new worktree's branch, by `stile worktree new`) and `.retention`.
- New repo-specific settings go in `.stile/`, not in `machine.toml` and not in stile's code. Epic #3 moves the
  remaining ones (`follow_main` keys such as `ignore_paths`, required tools, the land route) there.

## Consequences
- A repo changes its build, seed producer or ignore list in its own pull request, reviewed by people who know it.
- stile can read a repo's declaration only where it has a clone or a cached copy; epic #3 covers reading it from
  origin/main before any checkout exists.
- Today `follow_main` settings still live in `machine.toml`. That is the state to remove, not a precedent.
- `stile doctor` stays generic: it checks declared things, with no checks written for one repo.
