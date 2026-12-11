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
- Every cache gets a cap (owner, 2026-12-11). A placement declares its caches in `build.caches`, a table of
  `name = { path, cap }` like `[disks]` (the name is the kind, one of sccache, nuget, cargo, uv, pip, playwright, unless `kind`
  says otherwise; one cap per kind; `~/` is the user's home). The sccache entry replaces the old separate size key (no alias):
  its path defaults to `build.sccache_dir` and its cap is exported as `SCCACHE_CACHE_SIZE` wherever install sets the cache
  directory (`stile build-env` on WSL, the persistent user environment on Windows), and doctor checks that the running server
  reports it. No entry is the default: the tool keeps its own limit.
- Cap enforcement is a separate heal step that runs on every tick, whether or not a disk is low (a cap is a cap). A cache over
  its cap loses least-recently-used units until it is under: a unit is the tool's whole entry and is deleted whole or not at
  all. Last use is the newest mtime or atime among the unit's own marker files, plus, for nuget, cargo and playwright, the
  newest atime of up to 200 of its files that is later than their mtime (a read since the install; relatime and strictatime
  record one, noatime mounts and NTFS often do not). A folder's own atime is ignored (anyone listing it moves it). Honestly: the markers of
  nuget (`.nupkg.metadata`), cargo (`.crate`, `.cargo-ok`) and playwright (`INSTALLATION_COMPLETE`) are written at install, so where
  no read time is recorded these kinds are "least recently installed", and an old but constantly used package can go first
  and be downloaded again. sccache and pip entries are rewritten or read as the tool uses them:
  sccache, an entry file (its own times); nuget, a `<pkg>/<ver>` folder (`.nupkg.metadata`, `*.nupkg`, `*.nupkg.sha512`; the emptied
  package folder goes too); cargo, a crate (`registry/cache/<index>/<crate>.crate` together with `registry/src/<index>/<crate>/`;
  the `.crate` and the src dir's `.cargo-ok`; `registry/index` is never touched); playwright, a `<browser>-<build>` folder
  (`INSTALLATION_COMPLETE`); pip, a `wheels/` leaf folder or an `http*/` file (its own files). uv is the exception: its entries
  refer to one another and it has no size-based eviction, so stile runs `uv cache prune` and reports a cache that is still over
  its cap, deleting nothing by hand. Where the tool evicts by itself (sccache on write) stile only does so when the cache is
  idle over its cap: it stops the server, deletes, and starts it again.
- A cache path must be the tool's own folder, checked at load (machine file refusal), by doctor (D-W12/D-L12 fail) and on every
  heal run (a failed action, nothing deleted): the folder's name is the tool's (`packages`, `registry`, `ms-playwright`, `pip`,
  `uv`, a folder named `sccache` or `build.sccache_dir`), it is never `/`, a drive root, the home folder or a folder holding it,
  `repos_root`, a worktree root or anything inside those, and, when the folder exists, its contents match the kind's layout
  (nuget `<id>/<ver>/.nupkg.metadata`, sccache hex folders, cargo `cache/` and `src/`, playwright `<browser>-<build>`, pip
  `wheels/`, `http*/`). A mistyped path therefore cannot turn eviction into deleting a checkout.
- The bytes that are not units (cargo `registry/index`, a nuget root file, pip's other folders) count toward the size but are never
  evicted. If they alone are at or over the cap, eviction could never meet it and would only empty the cache, so heal deletes nothing,
  reports a failed action and asks for a larger cap.
- The same guard covers every kind, and is checked again after the cache was scanned and before every batch of 50 units or 1 GB
  (a lease or a tool that started meanwhile stops the eviction there): nothing is deleted while an admit lease is held or a process that uses that cache is
  running (compile and package tools; an idle dotnet build server does not count; the bare sccache server is not a build); a
  process list that cannot be read defers. Each run writes a summary line, a line per unit of 100 MB or more, and a detail file
  `<state>/heal/cache-<name>-<time>.txt` with every unit.
- `stile heal` runs a reclaim step only when a `[disks]` entry is below its `warn_gb`, on both placements, and only
  acts on items that sit on a disk still below it. It works in this order and stops acting on a disk once what it
  has freed lifts that disk above `warn_gb`:
  1. Delete stale temp entries: direct children of the user's temp folder (`/tmp`, `%TEMP%`) that nothing changed for
     `disk_reclaim.temp_age_hours` (default 24) and that no live process holds (working directory, executable, mapped
     or open file, or a path on its command line). Never another user's file, a link, a folder with a socket, pipe or
     device in it, or a folder holding a `.git` (only the worktree remover deletes those). `claude-*` folders are
     opened and their children judged one by one, and a session that is alive keeps its project folder. Windows has no
     `/proc`: the folder is renamed beside itself first, which fails while a process has anything in it open, and process
     command lines are checked; if they cannot be listed, nothing is deleted. Until the step has been run on a real
     Windows machine it is report-only there: it lists what it would delete and deletes nothing. It looks only at the
     current user's own `%TEMP%` inside their profile (never `C:\Windows\Temp` or another profile).
  2. Remove clean, landed worktrees idle for `disk_reclaim.worktree_idle_hours` (default 24) through the one remover and
     its verdict ([ADR 0009](0009-the-verdict-is-safety-callers-own-policy.md)). Heal adds only the choice of which
     worktrees to ask about; it never passes `--force`, `--rescue` or `allow`, and the branch is kept.
- Temp details: age is the newer of mtime and ctime, so an extracted archive with old mtimes is not stale. Entries under 10 MB
  go only when deleting everything stale could still lift the disk to `warn_gb`. A process that cannot be read (another user's, non-dumpable; kernel threads do not count) does not stop the sweep, but while one exists an entry is
  deleted only if the newest mtime or ctime anywhere in its tree is older than 24 h, whatever `temp_age_hours` says: on Linux
  unlinking does not break a process's open files, so the risk is a process still using the path, and a tree idle for a day shows
  none. A missing process list deletes nothing. A disk is
  identified by its device, so a mount not in `[disks]` (a tmpfs `/tmp`) is never counted against one. Links and junctions are
  never walked. Cache eviction (the sccache trim included) is also deferred while an admit lease is held, is checked again after the server stops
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
- Cache eviction on Windows is report-only, like the temp sweep: it lists what it would delete in the detail file and deletes nothing.
  Deleting a NuGet version folder that a process holds one file of fails part way and leaves a folder NuGet treats as restored but
  corrupt; going live needs a rename-beside-itself probe like `delete_entry` and a real Windows test first.
