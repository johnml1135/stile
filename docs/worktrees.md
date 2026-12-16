# Worktrees

Creating, listing, removing and trimming worktrees each have a page: `stile worktree new` and `list` are in the
[README](../README.md), removal is [worktree-removal.md](worktree-removal.md), cache trimming is
[worktree-trim.md](worktree-trim.md), and the state facts are [worktree-state.md](worktree-state.md). This page covers the
hourly cleanup that uses them.

## Automatic cleanup

Finished worktrees are removed automatically within about an hour of merge and idleness. Once an hour (WSL only) a
user timer, `stile-worktree-cleanup.timer` (`Persistent=true`, `RandomizedDelaySec=10min`), starts
`stile-worktree-cleanup.service` in `stile-background.slice`. The service runs two commands in order, and the second runs
even when the first fails:

1. `stile worktree sweep --apply` removes finished, idle worktrees and their local branches.
2. `stile worktree trim --auto --apply` trims the declared caches (see below).

Both are dry runs without `--apply`: `stile worktree sweep [--repo R]` prints what it would remove and, for every worktree it
keeps, why, followed by one line per repo (`r: would remove 3 of 9; kept: 4 not-finished, 1 blocked:dirty, 1 busy`).

### What the sweep removes

It adds no deleter. Each candidate goes to the code behind `stile worktree remove --delete-branch` (ADR 0002): the same
survey, verdict and rename-aside removal, never `--force`, never `--rescue`. A worktree is removed only when all of these
hold, and a fact stile could not learn counts as "no":

- **Finished.**
  - `pr` repos: a pull request whose head branch is the worktree's branch was merged in the last 7 days, and the worktree's
    HEAD equals that pull request's head commit. Extra commits after the merge, or the same branch name reused for a new
    pull request, keep the worktree. A closed, unmerged pull request never counts. One `gh pr list -R <repo> --state merged
    --search "merged:>=<date>" --limit 100` call per repo per run; the removal reuses its answer and asks gh nothing more.
    The gh it runs is the placement's `gh` in machine.toml (`stile install` gives the cleanup unit a PATH with `~/.local/bin`
    too). When gh cannot answer, the repo is not swept and the run exits non-zero, and the error says which way it failed:
    could not start (with the PATH it had), timed out, or exit code and first line of stderr.
  - `direct` and `wsl` repos: HEAD is an ancestor of `origin/<main>` after `git fetch origin <main>`.
  - `windows` repos (main merged on the other placement) are not swept from WSL.
- **Idle for 2 hours:** nothing under the worktree and none of its git admin files (HEAD, index, HEAD reflog) changed (mtime or
  ctime), and no process has it as cwd, executable, mapped file or open file. These are the signals `trim` uses.
- **Every refusal of `stile worktree remove` passes:** uncommitted or untracked files that are not ignored, ignored files that
  are work, unpushed commits, keep markers (`.stile-keep`, `.keep` in a build folder, the manifest's `[worktree] keep`), the
  follow-main seed, the root clone, `adopt_keep`, a git lock, busy processes, a nested `.git` with work, project data.
  A worktree whose branch is not known to have landed is kept even if its pull request merged.
- **The repo is not opted out** (below), the worktree is under the repo's worktrees root, and its branch is not the other
  placement's (`windows/...` from WSL). A detached worktree has no branch to match and is kept.

A removal that happens deletes the worktree and its local branch. If the branch cannot go (checked out elsewhere, or moved),
the worktree still goes and the reason is printed.

### Opting a repo out

```toml
[[repos]]
name = "example-data"
...
auto_remove = false
```

`auto_remove` defaults to `true`. With `false`, the sweep keeps every worktree of the repo and does not even ask gh about it.
`stile worktree remove` by hand still works.

### The trim policy

`stile worktree trim --auto` (no paths, no `--idle-for`) trims the globs a repo declares in `trim = [...]`, only in worktrees
idle for at least 48 hours, or for at least 1 hour while the filesystem holding the repos root is below its `warn_gb` in
`[disks]` (the level doctor and `stile heal` already use). Every trim refusal still applies (docs/worktree-trim.md). A disk
that is not listed or cannot be read counts as not low.

### What it records

- The journal (`journalctl --user -u stile-worktree-cleanup.service`) has one line per worktree kept or removed and per
  folder trimmed.
- `<state>/worktree/auto-cleanup.jsonl` has one record per removal or trim (time, step, repo, path, branch, pull request
  number, bytes). The removal log (`stile worktree removals`) also holds each deletion.
- `<state>/worktree/auto-cleanup.json` holds the totals and the time of each step's last success. A sweep that could not
  look at a repo does not record a success.
- Metrics, in `stile_worktree_auto.prom`: `stile_worktree_swept_total{repo}`, `stile_worktree_trimmed_bytes_total{repo}` and
  `stile_worktree_auto_last_success_timestamp_seconds{step="sweep"|"trim"}`.
- Doctor D-L20 (WSL) warns when either step last succeeded over 3 hours ago, or never.

### Limits

- WSL only. The idle check reads `/proc`, which the Windows placement does not have, so `sweep` refuses there.
- A `direct` or `wsl` repo's worktree whose branch never had a commit of its own (its reflog holds only its creation, as for a worktree made at `origin/<main>` for planned work) is kept: "no commits yet".
- Put a `.stile-keep` file in a worktree you want to leave alone, or set `auto_remove = false` for the repo.
- An unexpected error on one worktree or repo is reported as `kept: error ...` and the run goes on; each removal is logged (and flushed) as it happens.
