# Build seeds and `stile follow-main`

The one design record for warm build seeds. The command reference stays in `README.md` ("Following main"); decisions live here.

## What a seed is
A seed is compile output only. Tests that read files at run time (AGENTS/CLAUDE/CONTEXT.md, docs/adr, docs/formats) read them from the worktree and need no fresh seed, so a repo's CI "docs-only" list is not the `ignore_paths` list.
A seed is the build output of one commit of main (compiled objects and binaries, plus a manifest naming the commit, the
toolchain and a key over what steers a build), saved by the repo's own scripts under the clone's git common dir. A new
worktree restores one (`.stile/on-worktree-new`) so it compiles only what its branch changed. `stile follow-main <repo>`
keeps a persistent detached worktree (`<repo>.worktrees/seed-main`, nobody's working tree) at the tip of main, runs the
repo's producer command there and so produces the seed for each new tip.

## Producer contract
stile runs the `[seed]` producer (its `[build.modes]` command in `.stile/manifest.toml`) with `STILE_SEED_PRODUCER=1` and `STILE_SEED_PREV_SHA=<last seeded sha>` (empty when
none) in the environment (the value is exactly `1`; example-app reads unset/empty/`0` as off and throws on anything else), under nice and ionice, after `stile admit`. A repo script entering its lean seed mode must:
- build incrementally in the persistent worktree (never clean first);
- compile everything a restored worktree will use, test projects included;
- skip non-compile gates that CI already runs on main (hygiene, formatting, goldens);
- never modify the tree (a seed is saved only from a clean tree at origin/main);
- print per-step timings (example-app's format: `seed-step <slug> <seconds>`, `seed-step <slug> skipped`, `seed-step total <seconds>`; follow-main does not parse them, the unit journal keeps the lines and status `timings` holds only sync/admit/build);
- exit non-zero on failure (follow-main records it, alerts once, waits for the next move; no silent fallback).
`producer_admits = true` is for scripts that admit each heavy step themselves; exit 30 then means "admission timed out, retry".

Admission: a `stile admit` run by the producer gets the seed treatment follow-main gives `seed_priority` repos: exempt from the
30-job count, the 2x load ceiling through the repo's one seed slot (grant interval kept); memory, disk and load floors still
apply. It applies only when `STILE_SEED_PRODUCER` is `1` (unset/empty/`0` off, anything else an error), the repo's `follow_main`
has `producer_admits` (a `seed_priority`-only repo is admitted by follow-main itself, which holds the seed slot), and the cwd is inside that repo's follow_main worktree; the variable set anywhere else
changes nothing. The reason names it (`seed producer <repo>`, `job cap exempt: n/30`) and the `--json` payload carries
`seed_producer` and `seed_elevated`. Producers need no change: they already inherit the variable.

## Restore rules
Both repos pick the seed for HEAD (exact), else the newest ancestor within 50 commits with the same key/toolchain (ancestor).
A miss is a normal outcome: one line, cold worktree.
- example-app (`tools/ExampleAppBuildSeed.psm1`): an ancestor restore is refused when any file that differs matches a structural
  pattern (`*.csproj/props/targets/sln`, `nuget.config`, `global.json`, `.editorconfig`, lock files); otherwise every
  differing file is touched so MSBuild recompiles exactly what it reaches. Files no project reads recompile nothing.
- example-lib (`rust/tools/build-seed.ps1`): restore stamps the recorded mtime on every tracked file identical between the seed's
  commit and HEAD; changed files keep their checkout mtime and rebuild with their dependents. Unread files recompile nothing.
- Consequence: an ignored-only bump restores from the older seed with no recompile, but a streak of more than 50 ignored
  commits leaves the seed out of range (cold) until the next real bump.

## Follow-main scheduling
- `ignore_paths` (per repo, default none): globs; only `*`, `?` (both stay in a folder) and `**` (crosses folders) work, `*.md` is root only. Bare `**`/`*`, `[..]`, `{..}` and a leading `/` are rejected when the config loads. When every file changed between the last seeded sha and the new tip matches, no build runs: the round records
  `skipped: no build input changed (<n> files)` (status `last_result`, `skipped_sha`; the unit journal logs it) and
  `last_seeded_sha` stays. An unknown last sha, a non-ancestor, an unreadable diff, or a seed more than 40 commits behind the tip (the restore window is 50) builds, even when ignored-only. `--now` never skips. D-F3 treats
  such a tip as seeded (status `skipped_sha`, judged against `skipped_base`). The list must hold only paths no build, test compile or include reads.
  example-app: `docs/**`, `*.md`, `.github/**`, `.claude/**/*.md` (not `**/*.md`: `src/Example.App.Help/Content/**/*.md` is a build input).
  example-lib: `.github/**`, `reports/**`, `.codex/**`, `*.md` (not `docs/**`: pg-cli tests `include_str!` `docs/formats/screen.md`,
  `docs/divergences/evidence/**` and a schema; crates carry `include_str!`'d `.md` goldens).
- `quiet_seconds` (default 0 = build at once) and `max_stale_seconds` (default 4 x quiet): after the tip moves, wait until it has
  been still for `quiet_seconds` (re-read every 15 s), but never past `max_stale_seconds` after the first unseeded tip. The latest
  tip is always the one built. Not applied to `--now` or a deferred (`pending_tip`) retry. Meanwhile status state is `quiet` and the tip is held as `pending_tip` (`last_tip` stays), so a restart builds it at once instead of losing it.
- `seed_priority` and admit deferral are unchanged: see README "Following main".

## Onboarding a new repo
1. Write the producer script honouring the contract above; make it print timings and fail loudly.
2. Write save and restore (exact, then ancestor within 50 commits, refusing structural diffs); call restore from `.stile/on-worktree-new`.
3. Add `[build.modes]`, `[seed]` and `[[tools]]` to the repo's `.stile/manifest.toml` (docs/adr/0007) and land it; run `stile manifest refresh <repo>`, then `stile install --user`, then `stile follow-main <repo> --now`.
4. Set `ignore_paths` only after confirming by grep that nothing in the build, test compile or `include_*` reads those paths and that
   restore from an ancestor with only those files changed recompiles nothing. Otherwise leave it empty.
5. Choose `quiet_seconds`/`max_stale_seconds` from the repo's merge rate; `stile doctor` D-F1..D-F5 must be green.

## Measured (2026-12-08)
- example-app: 37 rounds, median 270 s `dotnet build` of a ~4.6 min round, 760-1180 CPU-s; 34 of 36 bumps touch Commands/Contract and rebuild
  ~10-21 projects; the no-op round is 99 s, 90% of it hygiene gates; about 25% of rounds touch only tests/docs/pins.
- example-lib: median 235 s per round (cargo 44 s), 12 of 36 rounds rebuilt 14-28 of 29 crates; about 30% of main commits touch no Rust.

## Decisions (2026-12-08, owner-approved)
- Skip bumps that change no build input (`ignore_paths`), keeping the last seeded sha; restore from the ancestor seed.
- Debounce with `quiet_seconds`/`max_stale_seconds`; example-app and example-lib run 300/1200.
- stile sets `STILE_SEED_PRODUCER=1` and `STILE_SEED_PREV_SHA` for producers; the repos' lean modes are their own changes.
- `ignore_paths` is conservative and per repo; `**/*.md` and example-lib `docs/**` were rejected as build inputs.
- Errors stay loud: no fallback to a full build when the diff, the ancestor check or the producer fails (an unreadable diff builds, it does not skip).
