# 0002. One module decides deletion; some blockers no flag overrides

Status: accepted

## Context
Deciding whether a worktree may be deleted was spread over the remover, adopt, heal and several sweepers. Each had its
own rules (clean, pushed, merged or squash-merged, held by a process, keep markers), so a fix in one missed the others:
squash-merge handling and the submodule fix reached some and not others (epic #1).

## Decision
- `stile/worktree_state.py` is the single owner. `survey` gathers facts and decides nothing; `verdict` turns facts into
  blockers; `remove` surveys again right before acting and raises `RemovalRefused` when the verdict says no.
- A fact stile could not learn is `None` and fails closed: it blocks (`unknown-*`).
- Every blocker has a stable code and says whether `--force` overrides it. `--force` never overrides `busy`, `keep`,
  `locked`, `main-checkout`, `unregistered`, `other-placement`, `unknown-registration`, `detached-unique`,
  `unknown-detached`, `worktree-refs` and `unknown-refs`. `--force` does override `dirty`, `unknown-dirty`, the `submodule-*` blockers and
  `unknown-submodules`, `ignored-files`, `nested-repo-*` and `unknown-ignored`: a person who forces accepts losing that work. `--rescue` resolves `detached-unique` by
  writing `refs/stile/rescue/<name>-<sha12>` first, and `worktree-refs` by copying each per-worktree ref (`refs/bisect`,
  `refs/worktree`, `refs/rewritten`) under `refs/stile/rescue/<name>-refs/` first. Branch blockers (`branch-unmerged`, `branch-elsewhere`,
  `default-branch`, `unknown-landing`, `no-branch`) are never overridden; `verdict()` holds the full list.
- Callers add schedule and policy only. External sweepers read the same verdict from
  `stile worktree state --json` (schema 1, `docs/worktree-state.md`).
- Ignored files: git deletes them unasked, and some are work (a local `.env`, a database). Chosen: an allowlist of
  disposable directory names, file names and suffixes (`DISPOSABLE_DIRS`, `DISPOSABLE_FILES`, `DISPOSABLE_SUFFIXES`: build
  dirs and tool caches); a directory counts only when git reports it wholly ignored, so a build-named parent never makes
  a child disposable; secrets (`.env*`, keys, credentials, tokens) are never disposable; an ignored nested git repo is
  judged like a worktree (clean, no stash, no ignored work of its own, every commit pushed or held by the machine's own
  clone of the same origin: disposable; else `nested-repo-dirty`, `-stash`, `-unpushed` or `-ignored`); any other
  ignored path blocks as `ignored-files`. Why this way round: a denylist of "precious" patterns would miss the file
  nobody predicted, and a wrongly blocked removal costs one `--force` or a move, while a wrongly deleted secret cannot
  be undone. `--force` overrides these, like other uncommitted work. The state JSON gives a count and the first 20 paths.
- Per-worktree refs (`refs/bisect`, `refs/worktree`, `refs/rewritten`) can hold the only pointer to a commit and go with
  the admin dir: they block and `--rescue` keeps them (create-only, sha in the name, so a rescue never overwrites an
  earlier one); `--force` does not override. Refs that cannot be read (reftable, no admin dir) block as `unknown-refs`.
  The worktree's HEAD reflog is not kept.
- Removal locks the worktree, fingerprints its files, surveys again, then renames the tree aside (atomic), fingerprints
  it again and deletes only if nothing changed; otherwise it renames back and refuses. Stile deletes the tree and the
  admin dir itself, so the check-and-delete has no gap for a write by path, and git's own `worktree remove` is no longer the last guard.
  A process holding a file open from before can still write until the delete. Detail in `docs/worktree-removal.md`.
- Changes to deletion run `docs/review.md` and `tests/test_no_loss.py`.

## Consequences
- A fix to deletion safety lands once and reaches every caller.
- Verdict tests run on real fixture repos, not mocks.
- Open gaps (#9 to #12): twin remove, follow-main seed, adopt, heal and reap still need to move onto the module, and a
  test must fail when deletion appears outside it.
- Until #11 lands the "one owner" rule is a convention, not an enforced test.
