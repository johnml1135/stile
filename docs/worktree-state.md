# Worktree state for sweepers

`stile worktree state <path>... | --repo R | --all [--json]` reports the facts about worktrees and whether each may be
removed. It changes nothing.

```
{"schema": 1, "worktrees": [{
  "path", "placement", "own_placement", "registered", "repo", "branch", "head", "main_checkout", "exists",
  "locked", "dirty", "submodules": [{"path", "dirty", "unpushed", "stash"}], "holders": [{"pid", "kind"}],
  "holders_waited_s", "keep", "last_activity", "detached_unique",
  "verdict": {"may_remove": bool, "blockers": [{"code", "detail", "overridable"}]}}]}
```

`--json` wraps this in stile's usual `ok`, `placement` and `stile` keys. A fact stile could not learn is `null`, and the
verdict treats it as a blocker (`unknown-*`). `overridable` says whether `stile worktree remove --force` would override
that blocker; `--force` never overrides `busy`, `keep`, `locked`, `main-checkout`, `unregistered`, `other-placement` or
`detached-unique` (`--rescue` resolves the last). Without `--json` each worktree is one line: path, `may-remove` or
`blocked`, and the blocker codes.

Exit codes: 0 whenever states were computed (a "no" verdict is data, not a failure), 2 for a usage error, 1 when `--repo`
or `--all` cannot list a repo clone's worktrees. `--base` and `--action remove-branch` are refused until landing facts exist.

## The promise

- The verdict is safety. If `may_remove` is true and nothing changes, `stile worktree remove` will not lose work that
  stile can see.
- The caller is policy. When to sweep, how long a worktree must be idle, whether it must be merged or its PR closed:
  those are the caller's rules, applied to these facts.
- Act through `stile worktree remove <path>`, never `git worktree remove` or deleting the folder. It surveys again,
  locks, and refuses if anything changed since you asked.

One run reads each repo's worktree list and refs once and /proc once, so `--all` costs about two git calls per worktree
(status, submodule status), not a full survey each.
