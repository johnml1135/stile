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
  `locked`, `main-checkout`, `unregistered`, `other-placement`, `unknown-registration`, `detached-unique` or
  `unknown-detached`. `--force` does override `dirty`, `unknown-dirty`, the `submodule-*` blockers and
  `unknown-submodules`: a person who forces accepts losing that work. `--rescue` resolves `detached-unique` by
  writing `refs/stile/rescue/<name>-<sha12>` first. Branch blockers (`branch-unmerged`, `branch-elsewhere`,
  `default-branch`, `unknown-landing`, `no-branch`) are never overridden; `verdict()` holds the full list.
- Callers add schedule and policy only. External sweepers read the same verdict from
  `stile worktree state --json` (schema 1, `docs/worktree-state.md`).
- Removal locks the worktree and re-checks HEAD and work. The remaining window is documented in
  `docs/worktree-removal.md`.
- Changes to deletion run `docs/review.md` and `tests/test_no_loss.py`.

## Consequences
- A fix to deletion safety lands once and reaches every caller.
- Verdict tests run on real fixture repos, not mocks.
- Open gaps (#9 to #12): twin remove, follow-main seed, adopt, heal and reap still need to move onto the module, and a
  test must fail when deletion appears outside it.
- Known gap (#23): ignored files and per-worktree refs are deleted unchecked (git's non-force `worktree remove`
  does this).
- Known gap (#22): with `--force`, or with submodules, a write landing after the last check and before git deletes
  the files is lost (`docs/worktree-removal.md`).
- Until #11 lands the "one owner" rule is a convention, not an enforced test.
