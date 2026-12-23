# 0003. Per-commit build seeds at the main tip

Status: withdrawn (stile#170). stile builds nothing: `follow-main`, its units and the seed worktree rules are deleted. A repo's
own build script may still save seeds and restore one from `.stile/on-worktree-new`. The text below is the record.

## Context
A fresh worktree of a large repo compiles everything. Measured on 2026-12-08 (a note deleted with stile#170): rounds of about
4.6 minutes, 760 to 1180 CPU-seconds in one repo, 235 s per round in another. Most main commits change only part of
the build.

## Decision
- A seed is the compile output of one commit of main, saved by the repo's own scripts under the clone's git common
  dir, with a manifest naming the commit, toolchain and a key over what steers a build.
- `stile follow-main <repo>` keeps a persistent detached worktree (`<repo>.worktrees/seed-main`, nobody's working
  tree) at the tip of main and runs the repo's producer there after `stile admit`. A new worktree restores the seed
  from `.stile/on-worktree-new`: exact commit, else the newest ancestor within 50 commits with the same key (that rule is in each repo's restore
  script, not in stile; see `docs/build-seeds.md`).
- Restores use the filesystem's copy-on-write where the repo's script supports it; the profile reports whether the
  work disk is reflink-capable (`stile/profile.py`).
- stile sets `STILE_SEED_PRODUCER=1` and `STILE_SEED_PREV_SHA`; the repos' lean modes are their own code.
- Bumps that change no build input are skipped (`ignore_paths`); `quiet_seconds` and `max_stale_seconds` debounce.
- Errors stay loud: a failed producer is recorded and alerted once through a profile notice, with no fallback to a full build.

## Consequences
- A miss is a normal outcome: one line, cold worktree. More than 50 ignored-only commits in a row leaves the seed out
  of range until the next real bump.
- The seed worktree is protected by a `.stile-keep` marker; no commit guard enforces "nobody works there".
- Each opted-in repo owns a producer script, save and restore (`docs/build-seeds.md`, "Onboarding").
