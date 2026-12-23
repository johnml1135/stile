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

`stile scratch` (read only) lists every folder quiet for `list_after_hours`: when it will be deleted, or why it is kept.
Each deletion is a line with its size in the heal log (`<state>/heal/heal.jsonl`, `stile heal --digest`).

## What keeps a folder

A folder goes only when all of these hold; a check that cannot answer keeps it, and only "not found" counts as absent.

1. Its name is 12 digits, it is a real directory (not a symlink) and this user owns it.
2. It holds no git repository: no `.git` file or folder, and no directory with `HEAD`, `objects` and `refs`, anywhere
   below. It is listed with "holds N git repositories, a person decides" and its size. A git bundle, or files that are the
   work tree of a repository elsewhere with no `.git` inside, do not count: they are ordinary scratch files here.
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

## Why a git repository keeps a folder

A repository can be used from outside the folder (a separate git dir, a linked worktree, a clone that borrows its
objects), and git often keeps no pointer back, so no check of the folder can tell. On the machine this was built on,
7 of 87 folders held a repository, though they held over half the space: a person can clear those by hand.

## Deleting

A due folder is judged, then judged again from a fresh look right before it is deleted in place: its changes first, then
sessions, `KEEP`, mounts and, last, processes. No symlink is followed. Two passes at once are harmless: what one finds
already gone is not a failure. An error on one folder keeps that one (or what is left of it) and is reported.

## What can still go wrong

- A process of another user, or one whose `/proc` entries are unreadable, is not seen.
- A session resumed, or a process started, after the second look and before the deletion ends is not seen: what it
  writes may be deleted with the folder.
- Scratch is for files that may go: nothing is protected for what it holds, only as above.
