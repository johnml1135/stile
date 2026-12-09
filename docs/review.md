# Reviewing a change that can delete

Use this for any change that can remove a worktree, a branch, a file, a ref or a folder: `stile/worktree_state.py`,
`stile/worktrees.py`, the landing and reap code, sweepers, and anything that calls `git worktree remove`, `branch -D`,
`rm`, `clean` or `reset --hard`. Two bugs (#7 keep markers under nested build dirs, #8 content hidden in a merge commit)
were found only because a reviewer built scratch repos by hand. The suite in `tests/test_no_loss.py` now holds those
cases; the reviewer runs it and adds to it.

## The rule

**The verdict is safety.** A "yes" (`may_remove`, `branch_deleted`, an exit code 0) must mean no commit and no file
content is lost. A fact stile could not learn is a "no", never a "yes". `--force` speaks only for uncommitted files in
the tree; it never speaks for commits, locks, keep markers, busy holders or a detached HEAD.

## Checklist

1. Run `python3 tests/run.py tests.test_no_loss` and then the whole suite (`python3 tests/run.py; echo $?`). Both pass.
   An `expectedFailure` is a known loss with an issue; a new one needs a new issue and the author's say-so.
2. Every new way to delete has a test in `tests/test_no_loss.py` that goes through the public interface
   (`stile worktree remove`, `--delete-branch`, `--rescue`, `--force`, `worktree state --action remove-branch`) and
   asserts the content survived: either the command refused, or a branch, `refs/stile/rescue/` ref or the default
   branch still holds it.
3. The test fails without the change (red) and passes with it (green).
4. Walk the adversarial cases against the change. For each, say refused or preserved:
   - content only in a merge commit after a squash merge
   - squash, then one more commit on the branch
   - partial squash (the base took some files, not all)
   - landed only on `origin`, then a local commit
   - pushed but not merged
   - nested keep markers (`bin/.keep`, `obj/.keep`, `build/foo/bin/.keep`), and the `node_modules` / `.venv` exception
   - a lock taken between the first survey and the removal
   - an edit after the last survey, without and with `--force`
   - untracked files, and ignored files that are precious (`ignored-files`) and per-worktree refs (`worktree-refs`)
   - a submodule with uncommitted changes, untracked files or unpushed commits
   - a detached HEAD holding commits on no branch (`--rescue` keeps them under a ref; `--force` does not override)
   - the branch checked out in another worktree
   - git failing or timing out (unknown is a blocker)
5. The order is survey, lock, survey again, act. A change that acts on facts older than the lock needs a reason.
6. A deletion of a branch is judged on the commit that was surveyed and re-checks the tip before `branch -D`.
7. Messages say what was kept and why, and where a rescued commit went.
8. Docs agree: `docs/worktree-removal.md` and `docs/worktree-state.md` describe the new behaviour, including any window
   that remains.

9. `python3 tests/run.py tests.test_single_owner` passes: no new deletion outside `stile/worktree_state.py`, or a new
   `ALLOWED` entry whose reason you accept (ADR 0009).

## Verdict

HOLD if any case above loses work, if a "no" became a "yes" without a test, or if the suite was not run. LAND only when
the no-loss suite is green and the reviewer can say which case would catch each way the change could delete.
