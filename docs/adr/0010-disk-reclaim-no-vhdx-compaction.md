# 0010. Caches are capped by deleting; stile never compacts the WSL disk image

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
- A low disk frees nothing by itself. `stile heal` had a reclaim step for disks below `warn_gb` (stale temp folders, then
  landed idle worktrees); it was deleted because in 7 days of runs it removed nothing. The worktree cleanup timer
  (`docs/worktrees.md`) and the operating system's temp-file expiry cover both on Linux, and doctor D-W9 and D-L9 still warn.
- Scratch folders of ended Claude sessions are deleted by age, whatever the disk holds (owner, 2026-12-23): they filled
  40 GB of a system disk, and the operating system's temp expiry did not keep up. Opt-in per machine
  (`[placements.wsl.scratch]`), 48 hours quiet by default, and every check that cannot answer keeps the folder. A folder
  holding a git repository is left to a person unless each checkout has no local work beyond deletions
  ([#213](https://github.com/johnml1135/stile/issues/213), [docs/scratch.md](../scratch.md)).

## Consequences
- A full disk of live data only warns: it needs a person, a bigger disk or less data.
- `tests/test_single_owner.py` lists each deletion with the reason it is not a worktree or branch.
- The disk image never shrinks.
- Cache eviction on Windows is report-only: it lists what it would delete in the detail file and deletes nothing. Deleting a
  NuGet version folder that a process holds one file of fails part way and leaves a folder NuGet treats as restored but
  corrupt; going live needs a rename-beside-itself probe and a real Windows test first.
