# Worktree trim

`stile worktree trim` frees disk held by regenerable build caches in worktrees nobody is using (issue 136). A worktree with
a seed or a warm build is never touched (issue 94: wiping a seed's output costs more than it frees). `remove` deletes a whole
worktree once work has landed; `trim` keeps the worktree and drops only what the repo's machine file declares.

## Declaring

```toml
[[repos]]
name = "example-app"
...
trim = ["rust/target/*/incremental", ".vscode-test"]
```

Each glob is relative to the worktree root and "/" separated. `*` and `?` match inside one folder level; `**`, `..`, `.git`,
a leading `/` or `!`, and a wildcard in the last folder are refused when the machine file loads. The last folder is always
named in full, so a glob can never match a worktree root or `.git`. Another way to read it: the glob names one folder at a
fixed depth, and trim deletes that folder whole.

For PanGloss on a machine that builds in `rust/target`, use `trim = ["rust/target/*/incremental"]`. This is a machine-file
setting; the repo's own manifest does not carry it.

## What it refuses

A path goes only when every line holds. A refusal is reported, not silent.

1. The path matches a declared glob, found by walking one folder level at a time with `scandir`. A symlink at any level, or a
   match that does not resolve to itself inside the worktree, is refused and never entered. `.git` is never listed.
2. The folder holds only cache: no git-tracked file, no untracked file that git does not ignore
   (`git ls-files --others --exclude-standard`), and no `.git` (a nested clone or worktree) anywhere below it. A git that
   cannot answer refuses. Git is given the path literally (`GIT_LITERAL_PATHSPECS=1`), so a folder named like pathspec magic
   cannot hide a tracked file. Where globs overlap, a match inside another match is dropped, so bytes count once.
3. The worktree is a linked worktree of a declaring repo, not locked with `git worktree lock`: not the root clone, not the follow-main seed (nor the default seed
   folder when the manifest is unconfirmed), not on `adopt_keep`, no `.stile-keep` or configured keep marker, no `.keep` in a
   build folder.
4. No process has its cwd, an executable, a mapped file or an open file descriptor under the worktree (a scan of `/proc`;
   a process of another user whose `/proc` entries are unreadable is not seen), and no live admit lease has its cwd under it.
   A `stile run --class` scope holds an admit lease and its processes have the cwd, so both checks cover it.
5. Nothing under the worktree, directories included, was modified or changed (the later of mtime and ctime, so `cp -a` and
   `tar x` cannot make fresh files look old) within `--idle-for` (default 6h, at least 1h: a shorter wait would trust
   `/proc` alone). The scan stops at the first recent time.

Before the first delete in a worktree, lock, keep markers and idleness are read again; before every delete, the path
(still a real folder inside the worktree), the busy checks and the content check are. The folder is then renamed aside and the
renamed folder removed. If the removal fails half way, the result is logged `partial` and the `<name>.stile-trim-<n>`
leftover stays beside it; the next run lists it as a target and finishes it, so a leftover is never lost track of. A leftover is judged by the name it had, so one of a folder ignored
by its exact name (`.vscode-test/`) is still finished. Only `<declared>.stile-trim-<digits>` counts as a leftover.

## What can still go wrong

The re-checks and the rename leave a window of milliseconds to seconds, not zero. A process that starts in the worktree, or a
swap of a folder for a symlink, after the last re-check and before the rename is not seen. Nothing is renamed or deleted by
following a symlink that was there at the re-check, but one that appears inside that window would be followed by `rename` and
`rmtree`. The threat model is accidental, not hostile. The realistic case is a build that starts in that window and loses its
incremental session mid-compile: that one build can fail and a rerun fixes it. Cache lost this way costs a rebuild, never
committed or uncommitted work, because the content check has already refused any folder holding any. A write a process makes
to a file it opened before the busy check is caught by the open-fd check; one by a user the machine cannot see in `/proc` is not.

## Output and records

Dry run is the default and deletes nothing. Each worktree prints its reclaimable bytes, labelled `exclusive` (`btrfs
filesystem du -s --raw`, what deleting really frees when extents are shared) or `apparent` (file sizes) when btrfs cannot
answer. `--apply` deletes.

Each deletion writes an intent and a result line to `<state>/worktree/removals.jsonl` (kind `trim`; `stile worktree removals`
lists them) and adds its bytes to the counter `stile_trim_bytes_total{repo,kind}` ([metrics](metrics.md)).

WSL placement only: it reads `/proc`.
