# 0010. Reclaim disk by deleting; stile never compacts the WSL disk image

Status: accepted

## Context
A disk that drops below its `warn_gb` line freed nothing by itself. On 2026-12-11 three disks were close to their limits:
the WSL root, a work disk and a Windows drive. The sccache held 21 GB, the temp folder 72 GB, and nothing capped either.
The only automatic cleanup removed WSL worktrees that opt in through a marker file; no Windows worktree was ever
cleaned. Shrinking the WSL `ext4.vhdx` (`Optimize-VHD`, `diskpart compact`, `fstrim` plus a compact) was the obvious next
reach.

## Decision
- Space is reclaimed by deleting what is reproducible or stale. stile never compacts, shrinks or rewrites a WSL
  `ext4.vhdx` (or any disk image), in install, heal or any other command. Compaction rewrites the image into a more
  fragmented layout, so it trades free space for slower disk access on every later read (owner, 2026-12-11).
- Each placement may cap its sccache with `build.sccache_cache_size` in the machine file. `stile install` applies the cap
  wherever it sets the cache directory (`stile build-env` on WSL, the persistent user environment on Windows), and doctor
  checks that the running server reports it. No cap is the default: sccache then keeps its own.
- `stile heal` runs a reclaim step only when a `[disks]` entry is below its `warn_gb`, on both placements, and only
  acts on items that sit on a disk still below it. It works in this order and stops acting on a disk once what it
  has freed lifts that disk above `warn_gb`:
  1. Trim sccache to its cap. sccache evicts only when it next writes, and has no trim command, so heal stops the server,
     deletes the least recently written entry files down to the cap, and starts the server again. It does nothing while
     any compile process runs.
  2. Delete stale temp entries: direct children of the user's temp folder (`/tmp`, `%TEMP%`) that nothing changed for
     `disk_reclaim.temp_age_hours` (default 24) and that no live process holds (working directory, executable, mapped
     or open file, or a path on its command line). Never another user's file, a link, a folder with a socket, pipe or
     device in it, or a folder holding a `.git` (only the worktree remover deletes those). `claude-*` folders are
     opened and their children judged one by one, and a session that is alive keeps its project folder. Windows has no
     `/proc`: the folder is renamed beside itself first, which fails while a process has anything in it open, and process
     command lines are checked; if they cannot be listed, nothing is deleted. Until the step has been run on a real
     Windows machine it is report-only there: it lists what it would delete and deletes nothing. It looks only at the
     current user's own `%TEMP%` inside their profile (never `C:\Windows\Temp` or another profile).
  3. Remove clean, landed worktrees idle for `disk_reclaim.worktree_idle_hours` (default 24) through the one remover and
     its verdict ([ADR 0009](0009-the-verdict-is-safety-callers-own-policy.md)). Heal adds only the choice of which
     worktrees to ask about; it never passes `--force`, `--rescue` or `allow`, and the branch is kept.
- Temp details: age is the newer of mtime and ctime, so an extracted archive with old mtimes is not stale. Entries under 10 MB
  go only when deleting everything stale could still lift the disk to `warn_gb`. A process that cannot be read (another user's, non-dumpable; kernel threads do not count) does not stop the sweep, but while one exists an entry is
  deleted only if the newest mtime or ctime anywhere in its tree is older than 24 h, whatever `temp_age_hours` says: on Linux
  unlinking does not break a process's open files, so the risk is a process still using the path, and a tree idle for a day shows
  none. A missing process list deletes nothing. A disk is
  identified by its device, so a mount not in `[disks]` (a tmpfs `/tmp`) is never counted against one. Links and junctions are
  never walked. The sccache trim is also deferred while an admit lease is held, is checked again after the server stops
  (the server is started again at once, nothing deleted, if a build appeared), and needs a sccache executable to stop.
- Every deletion is logged with its size: a summary line, one line per entry of 100 MB or more, and every entry in
  `<state>/heal/reclaim-<time>.txt` (the last 10 are kept) in the heal record, and the last line says how much was freed. `--dry-run`
  prints the same lines as "would" and deletes nothing.

## Known limits
- Windows: a process that opened its files with `FILE_SHARE_DELETE` (.NET, Node, many editors) does not block the rename
  probe, so the command-line scan is the authoritative check, and it can miss 8.3 short names and `\\?\` forms. This is why
  Windows temp deletion stays report-only until it has been run on a real machine.
- A quiet, live Claude session whose folder is not named for its project directory (for example `/tmp/claude-<uid>/s/<id>`)
  is protected only by the age rule.

## Consequences
- A full disk gets relief without a person, and nothing is removed that the safety rules of ADR 0002 and 0009 would keep.
- The sweep deletes from outside the worktree owner, so `tests/test_single_owner.py` lists each new deletion with the
  reason it is not a worktree or branch.
- The disk image never shrinks: a disk that is full of live data needs a bigger disk or less data, not a compact.
