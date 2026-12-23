# 0009. The verdict is safety, callers own policy, and a test keeps it so

Status: accepted

## Context
ADR 0002 made `stile/worktree_state.py` the single owner of the question "may this worktree go". The twin remover,
the follow-main seed, adopt, heal and reap still carried their own pieces: a blanket `force`, a marker file, a `/proc`
scan, a list of lock files. "One owner" was a convention (epic #1, issues #9 to #11).

## Decision
- The verdict is safety: a "yes" means no commit and no file content is lost; a fact stile could not learn is a "no".
  Callers add schedule and policy only (when to look, whom to ask, which named blockers they accept) and never reimplement a
  check.
- A caller with its own policy passes `allow=` codes to `verdict`/`remove` (`twin remove` accepts `ignored-files`, build
  output not on the disposable-name list; an unreadable nested repo is `nested-repo-unknown` and is never accepted). `allow` reaches only blockers `--force` could override; `busy`, `keep`, `locked`, refs and branch
  blockers stay out of its reach.
- Keep reasons come from one place: `adopt_keep` (machine config; the seed-worktree reason went with stile#170), then marker
  files. Process and lock facts (`ProcSnapshot`, `git_locks`) are read by adopt, heal and reap from the same module.
- `tests/test_single_owner.py` fails when any other module removes a worktree folder, runs `git worktree remove` or
  `prune`, `git branch -D`, or `git update-ref -d`. A deletion that is not of a worktree (a staging folder, a stile ref)
  is listed there with the reason it is safe, so it takes a reviewed change to add one. The scan is a tripwire (it resolves
  import aliases and argv built from lists, but not every way to spell a deletion); review still has to back it up.
- External sweepers pin to the golden `worktree state --json` documents in `tests/golden/state/` (schema 1,
  `docs/worktree-state.md`).

## Content is never forced (#44)
- Every blocker that `--force` overrode was about file content, so `--force` alone now overrides none. `dirty`,
  `ignored-files`, `unknown-dirty` and `unknown-ignored` give way only to `--rescue --force`, which saves every work file
  in a verified commit first (a caller with its own policy passes `rescue_work`, as the twin remover does). Busy, keep,
  locked, refs and branch blockers were never overridable and still are not.
- Never overridable, with or without any flag: `rescue-incomplete` (a work file over the size limit, unreadable, an
  unreadable directory, or a git listing that failed), `nested-repo-work`, `nested-repo-unknown` and the `submodule-*`
  blockers (a nested repo's work is not saved by a rescue), `busy`, `keep`, `locked`, refs and branch blockers.
- Build output is a short built-in list plus the repo's `[build] outputs`; data files are never build output wherever they sit, except under
  fetched package trees (`node_modules`, `.venv`, and NuGet package version dirs, which are not entered). A name is data when it contains `.sqlite`, `.sqlite3`, `.db`, `.fwdata`,
  `.fwbackup`, `.motif.db` or `.mdb` followed by any tail or none (`x.fwbackup.1`, `p.fwdata.2026-12-09`, `x.sqlite-wal`, `x.fwdata~`, `x.sqlite.gz`), or ends `-wal`, `-shm` or `-journal`,
  or matches `[build] data` as written, case-insensitive, unless its final extension is a code, binary or package type (`dll exe pdb so dylib a lib o obj nupkg nuspec sha512 metadata targets props cs fs vb rs py ts js deps runtimeconfig resx`; exports and dumps such as `.json`, `.xml`, `.txt`, `.cache` stay data): a deny-list, because a missed backup suffix is data loss while a missed code suffix is only a refusal. So `Microsoft.Data.Sqlite.dll` is not data.
  Package content is proven by the package, never by a directory's shape: a data-named file in `.nuget/packages/<pkg>/<ver>/` is package content only if that dir's `.nupkg` holds an entry at the same relative
  path with the same bytes (size, then zip CRC32, then SHA-256), and a data-named regular file (never a symlink) in a build directory is disposable only if it is byte-identical to an entry of a `.nupkg` in a NuGet cache
  (`**/.nuget/packages` in the worktree, or `$NUGET_PACKAGES`, else `~/.nuget/packages`; the zip directories are read lazily, the user's once per process). A doc-comment `Foo.xml` beside a regular `Foo.dll` is not data. A forged
  version dir (an empty `.nuspec` beside a live database) excuses nothing, and a modified template still blocks.
- Project data blocks every removal (`project-data`, never overridable, not by `--force`, not by `--rescue`, not for a
  twin). Any file matching a data pattern (the suffix rule above), untracked, ignored, or tracked and different from HEAD, anywhere in the tree
  except `node_modules` and `.venv` (not entered), blocks the removal, and so does the directory holding it. The refusal names every file and its size and says to
  move or back up the project first. The one way past is `--delete-data <path>` for each file; that file then goes unsaved.
  A tracked file equal to its HEAD blob, or to what checkout would write for it (`cat-file --filters`: eol, attributes, smudge), is in the commit and does not block; a file hidden by assume-unchanged or skip-worktree is judged by its bytes only. A rescue also commits a differing index first (as `git stash` does) and makes that the rescue commit's first parent, so staged-then-reverted content stays reachable. A nested repo inside a build directory is judged like one anywhere else. A rescue never stores project data, so the git objects stay small and the project stays where its lane expects it.
- Ordinary test and lint caches (`__pycache__`, `.pytest_cache`, `.hypothesis`, `.mypy_cache`, `.ruff_cache`, `.turbo`) count as build output at any depth.
  Every other build directory name (`bin`, `obj`, `target`, `node_modules`, `.gradle`, `.tox`, `.nox`) counts only at the worktree root or in a directory that holds a project file (`*.csproj`, `*.sln`,
  `Cargo.toml`, `package.json`, `pyproject.toml`, `setup.py`, `CMakeLists.txt`, `build.gradle*`, `go.mod`), and `.parcel-cache` and `.next` only beside `package.json` (even at the root), so
  `local/bin/helper.sh` and `notes/.tox` are work. Data patterns still win inside a cache. `.cache` is not a build name (people keep hand-made files there): only a self-ignoring directory with a CACHEDIR.TAG counts, under any name. `gradle.properties` and `*.netrc` are secret names like `credentials*`.
- Trust decision (A, not B): the `[build] outputs` of a repo's reviewed manifest on origin/main are trusted to name build
  output, so whoever can land on origin/main can name directories stile may delete without a copy. The checks that still
  bind inside them: data patterns win, and a single file over the rescue limit inside a declared (non-default) output blocks.
- The removal's fingerprint covers everything that will be deleted except the default and declared build directories, on
  every path (plain, forced, twin); those directories are scanned again after the tree is moved aside, and a data or secret
  file that is not in the rescue commit stops the removal. No list that decides what is deleted is ever cut short.
- Every status stile reads for a safety decision comes from one argument set (`gitx.STATUS_ALL`), which overrides config
  that hides files (`status.showUntrackedFiles`, submodule ignore settings). Blob ids are computed from the bytes, never
  read back from a path git parsed. One rescue holds at most 2 GB (`STILE_RESCUE_MAX_TOTAL_BYTES`), else it refuses.

## Keep and clean globs in the manifest (#77)
- A repo may declare `[worktree] keep` and `clean` globs in its manifest (`docs/worktree-state.md`). Precedence: keep, then clean, then the built-in lists; a path matching none still blocks.
- `keep` is a blocker of its own (`manifest-keep`), overridable only by `--rescue --force`, which saves the path. `clean` makes an ignored or untracked path disposable.
- The data deny-list still wins over `clean`: a data-named or secret file matched only by `clean` stays a blocker, and the state names the rule. Data loss beats convenience.
- `.gitignore` is never a clean list (ignored files include `.env` and local notes). A refused manifest that declares `[worktree]` (or cannot be read) blocks every removal (`manifest-error`) rather than dropping its keep rules.

## Merged and stale (epic #21)
- `merged` (`ancestor` | `patch-id` | `squash` | `no` | `unknown`) is a fact in every state, so a sweeper need not keep its
  own merge check. It is the landing the branch-delete verdict already used, in one word, with a cost bound (no patch-id
  pass when the branch is more than 2000 base commits or 500 own commits from the fork; that is `unknown`) and a cache keyed
  by (repo, branch sha, base sha) that survives between runs.
- `patch-id` and `squash` count the same as `ancestor`, because the rule is the one above: no unique work lost. A squash
  counts only when merging the branch into the base changes nothing (the base holds its tree), so a partial squash, or a
  branch with any content the base lacks, is `no`; a branch with a merge commit is never `patch-id` or `squash` (a merge
  commit can hold content no patch shows). Patch ids are verbatim (git's default ignores whitespace, and indentation can be the work).
  Known limit: `patch-id` and `squash` speak of history, so work the base later reverted still reads as merged, as git's ancestry
  does for a reverted merge; the branch itself survives a worktree removal. A fact git could not learn is `unknown`, which blocks like `no`.
- `stale` is a keep-or-remove reason from the machine file's `[lanes] stale_days`, not a verdict. The one safety rule it
  adds: a stale worktree whose `merged` is `no` or `unknown` is refused without `--rescue` (`stale-unrescued`, beyond
  `--force`), and with it the HEAD is saved under `refs/stile/rescue/` first. A merged stale worktree has no unique work and
  needs none. Survey reads run `git status` with `GIT_OPTIONAL_LOCKS=0`, so reading never refreshes the index and resets the idle
  clock; idle time is also read before that status, and the rescue holds if either survey of a removal saw it stale.

## Consequences
- A deletion-safety fix lands once and reaches every caller; a new deleter cannot slip in unseen.
- The allowlist is the place a reviewer looks first (`docs/review.md`).
