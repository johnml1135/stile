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
2. The folder holds no git-tracked file (`git ls-files`; a git that cannot answer refuses).
3. The worktree is a linked worktree of a declaring repo: not the root clone, not the follow-main seed (nor the default seed
   folder when the manifest is unconfirmed), not on `adopt_keep`, no `.stile-keep` or configured keep marker, no `.keep` in a
   build folder.
4. No process has its cwd, an executable, a mapped file or an open file descriptor under the worktree (a scan of `/proc`;
   a process of another user whose `/proc` entries are unreadable is not seen), and no live admit lease has its cwd under it.
   A `stile run --class` scope holds an admit lease and its processes have the cwd, so both checks cover it.
5. Nothing under the worktree, directories included, changed within `--idle-for` (default 6h). The scan stops at the first
   recent time.

The busy checks run again right before each delete, and the folder is renamed aside before it is removed, so a build that
starts in between finds an empty path rather than a half-deleted one.

## Output and records

Dry run is the default and deletes nothing. Each worktree prints its reclaimable bytes, labelled `exclusive` (`btrfs
filesystem du -s --raw`, what deleting really frees when extents are shared) or `apparent` (file sizes) when btrfs cannot
answer. `--apply` deletes.

Each deletion writes an intent and a result line to `<state>/worktree/removals.jsonl` (kind `trim`; `stile worktree removals`
lists them) and adds its bytes to the counter `stile_trim_bytes_total{repo,kind}` ([metrics](metrics.md)).

WSL placement only: it reads `/proc`.
