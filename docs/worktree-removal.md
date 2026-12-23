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
until the delete; that is outside what a path check can see (busy holders are refused earlier, by cwd, executables, mapped and open files, read from `/proc` again right before the delete).

If the delete fails part way, the remainder stays at the renamed path, which the error names; the worktree stays locked.
The renamed path is not a registered worktree, so G-RM-WORKTREE lets you delete it by hand.

## Ignored files

Git deletes ignored files without asking, so stile does the asking. `git ls-files --others --ignored --directory`
reports each wholly ignored directory once. A wholly ignored directory is build output only when its own name is one of `bin`, `obj`, `target`, `node_modules`,
`.gradle`, `.tox`, `.nox`, `.parcel-cache`, `.next`, `__pycache__`, `.pytest_cache`, `.hypothesis`, `.mypy_cache`, `.ruff_cache`, `.turbo`, or a name the repo lists under `[build] outputs`
in `.stile/manifest.toml` (plain directory names). The tool caches `__pycache__`, `.pytest_cache`, `.hypothesis`, `.mypy_cache`, `.ruff_cache` and `.turbo` count at any depth. The others count only at the worktree root or in a directory holding a project file (`*.csproj`, `Cargo.toml`, `package.json`, ...), and `.parcel-cache` and `.next` only beside `package.json` (even at the root): `local/bin` and `notes/.tox` are work. Data patterns still win inside a cache (`.hypothesis/x.db` blocks). Git lists the pieces of a cache whose own `.gitignore` is more than a bare `*` (Hypothesis writes a comment header) one by one, so any entry below a build directory counts as inside it. A file whose name is in `DISPOSABLE_FILES` or ends in
`DISPOSABLE_SUFFIXES` (`.pyc`, `.o`, `.class`, `.tsbuildinfo`, ...) is build output too, as is anything inside a CMake
build dir (one holding `CMakeCache.txt`) or a self-ignoring tool directory (its own `.gitignore` is exactly `*` plus a
tool marker such as `CACHEDIR.TAG`). A directory holding a `CACHEDIR.TAG` whose first line is the cachedir signature is build output under any name (a renamed cargo `target.aside`) (ignored or untracked; an untracked one only while no tracked file sits in it): it is never rescued and does not count toward the rescue limit, while data and secret names inside it still block. Everything else that is ignored (`out/`, `dist/`, `.cache/`, a `scratch/`) is work; a `.cache` counts only when it is a self-ignoring tool directory (see above), because people keep hand-made files there. A
parent that is not wholly ignored never makes its children disposable.

Project data (the patterns below) blocks every removal as `project-data`, whatever the flags, unless it is a tracked file whose bytes equal its HEAD blob (the commit holds it) or sits under `node_modules`/`.venv`: `--force` and `--rescue`
do not override it and a rescue never stores it. Name each file with `--delete-data <path>` (repeatable) to let it go.
A file named exactly is then not counted as `ignored-files` or `dirty` either, so it needs no `--rescue --force`. Every
other ignored or untracked path, a tracked change, and a data file with a secret name still block.

Data files are never build output, whatever directory they sit in, except under `node_modules` and `.venv` (package trees, which stile does not enter), under a `.vscode-test` directory, and for package content proven below. `.vscode-test` (a downloaded VS Code and its test profile) is regenerable: its `.db`, journal and `.fwdata` copies are not project data, not rescued and not an ignored-file block. That holds only while it is a real directory (never a symlink), git-ignored, holding no tracked file and no `.git` at any depth; otherwise its files are judged like any other. `test-results/` is not covered and still blocks.
A name is data when it contains `.sqlite`, `.sqlite3`, `.db`, `.fwdata`, `.fwbackup`, `.motif.db` or `.mdb` followed by any tail or none (`x.fwbackup.1`, `p.fwdata.2026-12-09`, `x.sqlite-wal`, `x.fwdata~`, `x.sqlite.gz`), or ends with `-wal`, `-shm`
or `-journal`, or matches a `[build] data` pattern as written (case-insensitive), unless its final extension is a code, binary or package type (`dll exe pdb so dylib a lib o obj nupkg nuspec sha512 metadata targets props cs fs vb rs py ts js deps runtimeconfig resx`; exports and dumps such as `.json`, `.xml`, `.txt`, `.cache` stay data). So `Microsoft.Data.Sqlite.dll` and `Foo.Sqlite.xml` are not data. Package content is proven by the package, not by a directory's shape: a data-named file in `.nuget/packages/<pkg>/<ver>/` is package content only if that dir's `.nupkg` holds an entry at the same relative path with the same bytes
(size, zip CRC32, SHA-256); a data-named regular file (never a symlink) inside a build directory (`bin`, `obj`, ...) is disposable only if byte-identical to an entry of a `.nupkg` in a NuGet cache (`**/.nuget/packages` in the worktree, or
`$NUGET_PACKAGES`, else `~/.nuget/packages`); a `Foo.xml` beside a regular `Foo.dll` is not data. A forged version dir excuses nothing and a modified copy still blocks. Secrets are never build output
either (`.env*`, `*.pem`, `*.key`, ssh key names, `credentials*`, `*.secret`, `gradle.properties`, `*.netrc`, and `.npmrc` or `.pypirc` that mention a token
or password). Package trees (`node_modules`, `.venv`, `.nuget/packages`) are not scanned.

An ignored nested git repo (for example a pinned clone of a fixture repo) is judged like a worktree, by its own state. It
is reproducible only if it is clean, has no stash, holds no ignored file that is work (the same scan runs inside it,
including its `info/exclude`), and every commit of any ref or any of its worktrees' HEADs (the stash is reported by
itself; `refs/prefetch/*` does not count) is on a remote-tracking ref of its own or in
the machine's own clone of the same origin URL (found through the machine file's repo list under the repos root; read
only, nothing is fetched). A pin fetched by sha leaves its remote-tracking refs stale, so that clone is what proves it is
pushed. Its submodules, checked out or only left under `.git/modules`, must be as clean and pushed as it is (a listing does not count their off-branch tags, a removal does). The blocker
names the submodule, ref or linked worktree that holds the work. A commit
that only a reflog holds does not block: git itself treats it as disposable. A removal also counts a commit under a tag as pushed when the nested repo's `origin` lists that tag with the same
name and object id (a fetched dependency sitting on a release tag), by the same proof as for a submodule
([worktree-state.md](worktree-state.md)); `stile worktree state` asks no remote and still reports it. A local-only or
moved tag, a commit on top of a tag, an `origin` that cannot be asked, or one inside what the removal deletes still
blocks. Otherwise it blocks as `nested-repo-work` (the detail says dirty, stash, unpushed or ignored work) or
`nested-repo-unknown`; with no such clone the unpushed check fails closed. An untracked directory that holds a repo is judged
the same way, and a submodule's `submodule-*` blockers likewise. None of these is overridable by `--force`, and `--rescue`
does not try to save a nested repo: commit and push it, or move it out. `verified` is never reported while one exists.

Any other ignored path blocks with `ignored-files`, listing up to five. `--force` never deletes unsaved work: the
blockers `dirty`, `ignored-files`, `unknown-dirty` and `unknown-ignored` give way only to `--rescue --force` (or to a
caller's own `rescue_work`, as the twin remover does). `--rescue --force` first saves every work file
(modified, untracked, ignored non-build) in a commit on `refs/stile/rescue/<name>-<sha12>-files-<tree12>`, with git's
`core.fsync=all` so the objects and the ref are on disk, then lists that commit's tree and checks it holds each one; only then
is the tree deleted. `--force` overrides only blockers that are not about content (see ADR 0009). A work file that no rescue commit can
hold (over 90 MB, or `STILE_RESCUE_MAX_BYTES`; all files together over 2 GB, or `STILE_RESCUE_MAX_TOTAL_BYTES`; unreadable) blocks as `rescue-incomplete`, with or without `--rescue`,
and neither `--force` nor `allow` overrides it: stile never deletes what it cannot save. The blocker names each file
and size; move it out or back it up. Build output is never checked. `state --json` carries the exact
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

## A worktree whose folder is gone

git lists a worktree only through its admin dir (`<common dir>/worktrees/<id>/gitdir`), so a registration with neither
folder nor admin dir does not exist. A missing folder is handled like any other: the admin dir is found by its
back-pointer, read the way git reads it (relative to the admin dir, one trailing `/.git` taken off, nothing else
changed), its per-worktree refs are read, and the usual blockers apply. A listed worktree whose admin dir stile cannot
match stays `unknown-refs` and is never a yes.

`twin remove` has no `--force`; a twin with edits is refused, and `stile worktree remove --force <path>` is the way out.
A twin made by this very `twin new` call is rolled back even when its hook left changes; an edit made at its path during
that window (the hook, the peer fetch and the peer `worktree new`) is accepted as part of the rollback.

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

## Removal log

Every worktree, twin and branch deletion is appended to `<state>/worktree/removals.jsonl` (size-capped rotation, `stile/jsonlog.py`): an `intent`
record before the delete starts and a `result` record after it, linked by `id`. Kinds: `worktree`, `branch` (with
`--delete-branch`) and `twin-ref`. A record has the time, placement, path, repo, branch, head, the verdict, the flags,
the rescue ref, `bytes_freed` and the caller (pid, ppid, a four-level parent chain, cwd, and `CLAUDE_CODE_SESSION_ID`,
`HERDR_PANE_ID`, `HERDR_LANE_NAME`, `INVOCATION_ID` when set). A refused removal writes nothing. The log never fails a
removal; an intent that cannot be written is reported on stderr. `stile worktree removals [--since 24h] [--path SUBSTR]
[--json]` lists it. Secret-looking values (secret flags, `key=value` with a secret-like key, `Bearer` tokens, `scheme://user:pass@`) are
masked in every string before it is written, and the file is created mode 0600 on POSIX. On Windows the parent chain
comes from a process snapshot and has names only: its records have no args. Install deletions are out of
scope, and `git worktree remove` or `rm -rf` bypass stile and this log.
