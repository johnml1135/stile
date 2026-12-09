# Removing a worktree

`stile worktree remove` asks `stile/worktree_state.py` whether the worktree may go. The order is survey, lock, survey
again, act.

1. Survey: facts about HEAD, uncommitted work, submodules, ignored files, per-worktree refs, locks, keep markers and
   holders. Any blocker refuses; nothing is touched.
2. Lock the worktree with git, take a fingerprint of its files (path, size, mtime and mode of everything except `.git`
   and build dirs), and survey again. HEAD must be unchanged and the verdict still a yes.
3. `--rescue` writes its refs first (see below).
4. Rename the worktree to a sibling `<path>.stile-removing-<pid>`. A rename is atomic: afterwards no write can reach the
   files by their old path. Take the fingerprint again. If it differs from step 2, the tree is renamed back, the lock is
   released and the removal is refused ("changed after it was checked"). If the rename fails (something holds the folder
   open) the removal is refused and nothing moved.
5. Delete the renamed tree, then the worktree's git admin dir (`<clone>/.git/worktrees/<id>`, which also holds its
   per-worktree refs, HEAD reflog and the lock file).

This holds for plain and `--force` removals alike: `--force` accepts losing what the surveys saw, never a change made
after the fingerprint. A process that already had a file open in the tree can still write to it through that handle
until the delete; that is outside what a path check can see (busy holders are refused earlier, by cwd and mapped files).

If the delete fails part way, the remainder stays at the renamed path, which the error names; the worktree stays locked.

## Ignored files

Git deletes ignored files without asking, so stile does the asking. Ignored paths whose path has a component in
`DISPOSABLE_NAMES` (build dirs such as `bin`, `obj`, `build`, `dist`, `target`, `node_modules`, `.venv`, `__pycache__`,
and caches such as `.cache`, `.tox`, `.ruff_cache`, `coverage`) or a suffix in `DISPOSABLE_SUFFIXES` (`.pyc`, `.pyo`,
`.egg-info`) are reproducible and go. Any other ignored path (a local `.env`, a database, notes) blocks with
`ignored-files`, listing up to five. `--force` overrides it; `--rescue` does not (it does not copy files).

## Per-worktree refs

`refs/bisect/*`, `refs/worktree/*` and `refs/rewritten/*` live in the worktree's admin dir and would go with it. They
block with `worktree-refs`; `--force` does not override it. `--rescue` copies each under
`refs/stile/rescue/<name>-refs/<ref without "refs/">` first. The HEAD reflog of the worktree is not kept; the commits
HEAD holds are covered by the branch or `detached-unique` checks, and a branch's reflog is shared and stays.
