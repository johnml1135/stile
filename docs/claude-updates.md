# Claude Code updates

Issue 130. Every running Claude Code process updates itself and writes about 0.6 GiB per release (a 313 MB download to
`~/.cache/claude/staging/<ver>.<pid>.*`, then a copy to `~/.local/share/claude/versions/`). A dozen processes make that about 7 GB
per release, and releases come almost daily. stile turns the self-updater off and updates once a day.

## Settings

`stile install` (user scope, both placements) converges these `env` values into every file in `paths.claude_settings`
(`~/.claude/settings.json` and `~/.claude-personal/settings.json`):

| Value | Placements |
|---|---|
| `DISABLE_AUTOUPDATER = "1"` | WSL (not Windows yet, see below) |
| `CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS = "100000"` | WSL and Windows |

- The file is merged: every other key and the key order stay. It is written atomically, and only when the content changes.
- An account whose config dir does not exist is skipped; stile never creates one.
- A change leaves one backup, `settings.json.stile-env-bak`, replaced by the next change.
- Unreadable JSON, or an `env` that is not an object, is refused and left alone.
- Doctor D-L18 (WSL) and D-W14 (Windows) fail when an existing settings file lacks one of its placement's values or has
  another one, and name it. Fix: `stile install --user`.

## Idle compaction threshold

Claude Code compacts an idle session by itself about 55 minutes after its last request, just before the one-hour prompt
cache expires, but by default only from 200k tokens. A smaller session that is prompted again later reads its whole context
at the full cache-write price. `CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS` lowers the threshold to 100k; below that a re-read
costs about as much as the compaction. The variable is not in the official Claude Code docs, so a release may change or drop
it.

To undo: remove its entry from `ENV` in `stile/claudeupdate.py` and delete that one entry, not the whole
`env` object, from each settings file (deleting only that entry lasts until the next `stile install`).

## Daily update (WSL)

`stile-claude-update.timer` (user, `OnCalendar=daily`, `Persistent=true`, `RandomizedDelaySec=1h`) starts
`stile-claude-update.service`, a oneshot in `stile-background.slice` (`Nice=19`, `IOSchedulingClass=idle`) that runs
`stile claude update --json`. Both are declared units (ADR 0008), so install enables them through the same `loadable()` gate as the
other units and heal repairs them. `stile claude update` can also be run by hand.

1. It takes a flock on `<state>/claude-update.lock`; a second run exits without doing anything.
2. It runs `~/.local/bin/claude update` with no `DISABLE_AUTOUPDATER` in the environment and `CLAUDE_CONFIG_DIR` set to an empty
   private folder (`<state>/claude-update-config`), so no settings file can switch off the one update that is meant to run.
   Tried on 2026-12-14 with the self-updater off and no newer release: `claude update` is non-interactive, takes about 2 s, prints
   `Claude Code is up to date (2.1.347)` and exits 0. A non-zero exit fails the run and prunes nothing.
3. It prunes `~/.local/share/claude/versions`. Kept: the version the launcher points to, the next older one, any newer one, and any
   version a running process has as `/proc/<pid>/exe` or in `/proc/<pid>/maps` (checked again just before each delete). If the
   launcher does not point into that folder, nothing is deleted.
4. It writes `<state>/metrics/textfile/stile_claude_update.prom` (only when the metrics stack's folder exists):
   `stile_claude_update_last_success_timestamp_seconds`, `stile_claude_version_info{version}` and the counter
   `stile_claude_versions_pruned_bytes_total` (kept across runs in `<state>/claude-update.json`).

## Windows

The updater is not managed on Windows yet: install sets only the compaction threshold there (turning the updater off with no update task would freeze Claude) and D-W14 says the updater is "not managed yet (#131)". `stile claude update` refuses on Windows. The task
(`\stile\claude-update`, a daily trigger like `\stile\heal`) needs its own prune rule, because the Windows launcher
`%USERPROFILE%\.local\bin\claude.exe` is a copy, not a link, and in-use detection is by file lock. It is a follow-up: issue 131.
