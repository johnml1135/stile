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

Git deletes ignored files without asking, so stile does the asking. `git ls-files --others --ignored --directory`
reports each wholly ignored directory once. A wholly ignored directory whose own name is in `DISPOSABLE_DIRS` (build
dirs such as `bin`, `obj`, `build`, `dist`, `target`, `out`, `node_modules`, `.venv`, `__pycache__`, and caches such as
`.cache`, `.tox`, `.hypothesis`, `CMakeFiles`, `cmake-build-*`, `.tsc`, `coverage`) is reproducible and goes, as does a
file whose name is in `DISPOSABLE_FILES` or ends in `DISPOSABLE_SUFFIXES` (`.pyc`, `.o`, `.class`, `.tsbuildinfo`, ...),
and anything beside a `CMakeCache.txt`. A parent that is not wholly ignored never makes its children disposable:
`packages/web/.env.local` is work although `packages` is a build name.

A directory is also disposable when it is a CMake build dir (it, or an ancestor inside the worktree, holds
`CMakeCache.txt`, which covers `_deps`) or a self-ignoring tool directory: its own `.gitignore` is exactly `*` and it also carries a tool marker (a
`CACHEDIR.TAG` with the standard signature, `pyvenv.cfg` as in uv's `.venv`, or a name on the disposable list such as
`.pytest_cache`). A bare `*` alone is not enough, so a `scratch/` or `local-data/` directory you ignored yourself keeps
blocking removal until its files are moved or you force.

Secrets are never disposable, wherever they sit, except inside the package trees `node_modules` and `.venv`, which are
not scanned: `.env*`, `*.pem`, `*.key`, ssh key names (`id_rsa*`, `id_ed25519*`, `id_ecdsa*`, `id_dsa*`, with `.pub`),
`credentials*`, `*.secret`, and `.npmrc` or `.pypirc` that mention a token or password.

An ignored nested git repo (for example a pinned clone of a fixture repo) is judged like a worktree, by its own state. It
is reproducible only if it is clean, has no stash, holds no ignored file that is work (the same scan runs inside it,
including its `info/exclude`), and every commit on HEAD, a branch or a tag is on a remote-tracking ref of its own or in
the machine's own clone of the same origin URL (found through the machine file's repo list under the repos root; read
only, nothing is fetched). A pin fetched by sha leaves its remote-tracking refs stale, so that clone is what proves it is
pushed. Otherwise it blocks as `nested-repo-dirty`, `nested-repo-stash`, `nested-repo-unpushed` or `nested-repo-ignored`;
with no such clone the unpushed check fails closed.

Any other ignored path blocks with `ignored-files`, listing up to five. `--force` overrides `ignored-files`,
`nested-repo-*` and `unknown-ignored`; `--rescue` does not (it does not copy files). `state --json` carries the exact
`ignored_count` and the first 20 paths (`ignored`), and `nested_repos`, never the full list.

## Per-worktree refs

`refs/bisect/*`, `refs/worktree/*` and `refs/rewritten/*` live in the worktree's admin dir and would go with it. They
block with `worktree-refs`; `--force` does not override it. The admin dir is found from the worktree's `.git` file, or,
when the folder is missing, by the back-pointer in each `<common dir>/worktrees/<id>/gitdir` (the common dir comes from git, so a clone whose `.git` is a file works), so a missing folder is
checked too. `--rescue` copies each ref, create-only, to
`refs/stile/rescue/<name>-refs/<sha12 of the ref>/<ref without "refs/">` first; the sha in the name means a later
rescue of a worktree with the same name cannot replace an earlier one. When the refs cannot be read (no admin dir
found, or a reftable repo, whose refs are not read) the removal is refused as `unknown-refs`. The HEAD reflog of the
worktree is not kept; the commits HEAD holds are covered by the branch or `detached-unique` checks, and a branch's
reflog is shared and stays.

## A registration with nothing behind it

`git worktree list` can name a worktree whose folder and admin dir are both gone. `worktree state` reports it with
`registration_gone: true` and no `unknown-refs`, and `stile worktree remove <path>` clears that one registration
(`"registration_only": true` in the result). It does so only when all of this holds: git itself calls the row prunable;
`lstat` says the folder is not found; its parent folder is readable and is not an empty folder on another device that is
not a mount (a missing drive looks like that); no admin dir under the common dir points back at the path, so no
per-worktree ref of it can remain; and the repo is not reftable. Anything unreadable counts as not proven and the
`unknown-refs` refusal stands. The action is `git worktree lock`, `unlock` and `remove --force` on that path, never
`git worktree prune`, and the clone's other registrations are listed before and after to prove none changed.

## After an interruption

Ctrl-C and SIGTERM during the removal (before the delete starts) move the tree back and release the lock. A SIGKILL, an
out-of-memory kill or a reboot between the rename and the end of the delete cannot be undone by stile, and leaves
`<path>.stile-removing-<pid>` (whole or partial) and a worktree locked with "stile: removing this worktree". `stile
doctor` (D-R6) warns about both. `heal` never deletes the leftover. To recover:

1. If the leftover tree is whole, move it back: `mv <path>.stile-removing-<pid> <path>`. Otherwise delete it.
2. `git worktree unlock <path>`.
3. Run `stile worktree remove <path>` again if the worktree should go.

The fingerprint skips only wholly ignored directories (and package trees), so a tracked file in a `bin/` or `packages/`
directory is checked like any other.
