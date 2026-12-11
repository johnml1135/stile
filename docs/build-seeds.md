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

## No-op check
A seed that restores but still rebuilds is worse than none, and nothing used to measure it (2026-12-11: seeded worktrees
re-restored 13-16 projects on every build and a 5-file change recompiled 35 of 37). Once a round has built and **published** the
seed (status `last_seeded_sha` advanced, repo lock released), follow-main runs the check in state `checking`. It is outside the
round, so a long check never delays the next seed and never counts against D-F3's round limit; it has its own timeout
(`timeout_seconds`, default 1800 s):
1. Wait for `stile admit` (unless the repo's `producer_admits` says its script admits; it polls like the producer: 30 s doubling to 10 min, gives up after 2 h and logs `not_run`). The build and the restore hook run under nice and ionice.
2. Create a scratch worktree `<repo>.worktrees/seed-check-<sha12>` detached at the seed's commit with the ordinary `stile worktree new` path, so `.stile/on-worktree-new` restores the seed exactly as an agent's worktree does.
3. Run the declared build there and count work. The build is `[build.incremental] command`, else the `build` mode in `[build.modes]`; a repo with neither has no check and logs nothing. It must be the ordinary build, never the seed producer's lean mode (the check sets no `STILE_SEED_PRODUCER`). Where it can tell the flag is welcome stile adds it: `-v:d` to `dotnet build|msbuild|test|publish` for `msbuild-corecompile` (unless `-v`, `-bl` or `log` is given), `--message-format=json` to `cargo` for `cargo-fresh`. A repo script is run as declared, so it must pass the verbosity itself.
4. Remove the scratch worktree with `stile worktree remove --force`, the one remover. Ignored files that are not build output still block it.

Work, by `counter`:
- `files` (default): files under `[build] outputs` and the built-in output directories (`bin`, `obj`, `target`, `dist`, `build`, `.gradle`, at any depth) whose mtime or size changed, plus files that appeared or vanished, between the end of the restore and the end of the build.
- `msbuild-corecompile`: executions of the CoreCompile target in a detailed log (`-v:d`) on the build's output, or in the file `log` names (a `.binlog` is replayed with `dotnet msbuild x.binlog -noconlog -flp:logfile=...;verbosity=detailed`). A project built for two target frameworks counts twice.
- `cargo-fresh`: `compiler-artifact` lines with `"fresh": false`.

**Results.** `pass` needs evidence: zero work and a counter that saw something (output files existed; CoreCompile lines appeared; compiler-artifact JSON appeared). A counter that saw nothing is an `error` (no evidence, no pass). `fail` is work done, or the build itself exiting non-zero. `error` is infrastructure: a timeout (exit 124), a failed scratch checkout, a failed restore hook, a scratch worktree that cannot be removed, a counter that could not run. `not_run` is admit never saying start. Only `fail` requests a hold; `error` and `not_run` never do, and none of them fails the round or alerts. `last_seeded_sha` still advances on every result, so a seed is not rebuilt until main moves; the status file carries `seed_check`.

**Hold requested, not yet held.** A failing seed's sha goes to `<state>/builds/held/<repo>` (the last 20), and `stile worktree new` sets `STILE_SEED_HELD=<sha>,<sha>` for `.stile/on-worktree-new`. stile does not own the seed store, so the hold works only if the repo's restore script skips those shas and falls back to the previous seed. Until a repo's manifest says `[build.incremental] honours_hold = true`, stile and doctor say "hold requested" and never claim "held back". A later pass of the same sha releases it. See [ADR 0010](adr/0010-no-op-check-hold-is-a-request.md).

One log, no alerts: every result is a line in `<state>/builds/checks.jsonl`, rotated at 1 MiB and kept to 3 files. No issue, toast, notice or pane message is sent. Fields: `time`, `repo`, `seed`, `check` (`noop`), `result` (`pass`, `fail`, `error`, `not_run`), `pass` (true, false or null), `work` (count or null), `duration` (s), `reason`, and on a `fail` `hold` (`requested` or `honoured`).

`stile builds [--json]` prints per repo the last result, the pass/fail streak (errors and not-run neither extend nor break it), the last 7 days and the seed in use (the newest passing one) against main. `--json` gives `{"repos": {<repo>: {"last": <log entry or null>, "streak": {"pass": bool, "count": n} or null, "week": {"pass", "fail", "not_run"} (errors count as not_run), "passing_seed": sha or null, "seed": sha or null, "seed_checked": bool, "main": sha or null, "behind": commits seed is behind main or null, "held": [shas]}}, "text": ...}`. Doctor D-F6 warns when a repo's latest judged check failed (wording by `hold`) or errored. The CoW/stile lead reads it at check-ins and takes real regressions to the owning lead.

## Onboarding a new repo
1. Write the producer script honouring the contract above; make it print timings and fail loudly.
2. Write save and restore (exact, then ancestor within 50 commits, refusing structural diffs); call restore from `.stile/on-worktree-new`.
3. Add `[build.modes]`, `[seed]` and `[[tools]]` to the repo's `.stile/manifest.toml` (docs/adr/0007) and land it; run `stile manifest refresh <repo>`, then `stile install --user`, then `stile follow-main <repo> --now`.
4. Set `ignore_paths` only after confirming by grep that nothing in the build, test compile or `include_*` reads those paths and that
   restore from an ancestor with only those files changed recompiles nothing. Otherwise leave it empty.
5. Choose `quiet_seconds`/`max_stale_seconds` from the repo's merge rate; `stile doctor` D-F1..D-F6 must be green. Declare `[build.incremental]` (or a `build` mode) so the no-op check runs, and make the restore script skip `STILE_SEED_HELD` shas.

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
