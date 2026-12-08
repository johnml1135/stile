# Removing a worktree

`stile worktree remove` asks `stile/worktree_state.py` whether the worktree may go. It surveys the facts, then locks the
worktree with git, surveys again (HEAD must be unchanged and the work still clean, unless `--force`), and unlocks.

One window remains. After the lock is released and before git deletes the files, an edit can still land. Without
`--force`, `git worktree remove` makes its own clean and untracked check at that moment, so such an edit is refused
rather than deleted. With `--force`, or when the worktree holds submodules (the earlier checks have already proved
them clean), git is given `--force` and a write inside that last window is lost. Ignored files are not inspected by
either check.
