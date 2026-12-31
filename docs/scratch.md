# Scratch folders of ended sessions

Each Claude Code session gets `<tmp>/claude-<uid>/s/<12 digits>/`, with a `scratchpad/` inside. Nothing removes it when
the session ends. `stile heal` (on its existing 30 minute timer) does, once the machine file opts in:

```toml
[placements.wsl.scratch]
list_after_hours = 24     # quiet this long: `stile scratch` lists it
delete_after_hours = 48   # quiet this long: `stile heal` deletes it, if nothing keeps it
report_only = false       # true: heal only says what it would delete
```

Without the table nothing happens. WSL only: it reads `/proc`. `<tmp>` is `/tmp`.

`stile scratch` (read only) lists every folder quiet for `list_after_hours`, when it will be deleted, or why it is kept.
Doctor D-L9 totals the size of folders marked "a person decides", counting each once even if it holds several repositories.
Each deletion is a line with its size in the heal log (`<state>/heal/heal.jsonl`, `stile heal --digest`).

## What keeps a folder

A folder goes only when all of these hold; a check that cannot answer keeps it, and only "not found" counts as absent.

1. Its name is 12 digits, it is a real directory (not a symlink) and this user owns it.
2. Every repository it holds is an ordinary checkout with no local work other than deleted files (see below).
3. No running session names it. A session is running when `<config dir>/sessions/<pid>.json` names a pid that runs with
   that `procStart`; its folder is the `scratchpadDirectory` of the environment record in its transcript
   `<config dir>/projects/*/<session id>.jsonl`. A mention of a folder elsewhere is not that. The config dirs are those of
   `[agents] config_dirs`, `~/.claude`, `~/.claude-*` and `$CLAUDE_CONFIG_DIR`. A session record stile cannot read while
   its process runs keeps every folder.
4. If a running session's folder is not known (no transcript, one that cannot be read, or a newest one without the field),
   only a folder that the transcript of an ended session names may go; every other is kept as "a live session's folder is
   unknown".
5. Nothing in it, directories included, changed within `delete_after_hours` (the later of mtime and ctime).
6. No file named `KEEP` is at its top or in `scratchpad/`. Make one to hold a folder.
7. No filesystem is mounted on or under it.
8. No process has its cwd, an executable, a mapped file or an open file under it, or names it on its command line.

An unreadable, mode-000 `ov/work/work` directory owned by this user with two links is treated as an empty overlayfs
work directory for the listing. Before deleting any files, heal tries to remove each such directory with `rmdir`.
If it contains even one file or the removal fails, heal stops there and reports the failure. Other unreadable
directories keep the folder.

## Why a git repository keeps a folder

For each checkout, `git status --porcelain -uno` must show only staged or unstaged deletions, if anything.
`git ls-files` checks for untracked files outside the standard ignores and index entries marked assume-unchanged
or skip-worktree. Any of these keeps the folder, as does a stash (`git stash list`) or a commit reachable only
locally (`git rev-list --all --not --remotes`). These reads use local remote-tracking refs and do not fetch.
Ignored files are ordinary scratch data.

A failed check, a bare or separate git directory, a gitfile, linked worktrees, submodule metadata or a git lock
also leaves the decision to a person. The listing names the first repository that needs attention.

**Use `KEEP` if another clone borrows objects from here.** A `git clone --shared` records that dependency only in
the borrower. Deleting an otherwise clean source can break the borrower. Git bundles and files with their git
directory elsewhere and no `.git` inside count as ordinary scratch files.

## Deleting

A due folder is judged, then judged again from a fresh look right before it is deleted in place. Each pass checks
changes and repositories first, then sessions, `KEEP`, mounts and, last, processes. No symlink is followed. Two passes
at once are harmless. A folder already gone is no failure. An error on one folder keeps that one (or what is left
of it) and is reported.

## What can still go wrong

- A process of another user, or one whose `/proc` entries are unreadable, is not seen.
- A session resumed, or a process started, after the second look and before the deletion ends is not seen: what it
  writes may be deleted with the folder.
- Scratch is for files that may go: nothing is protected for what it holds, only as above.
