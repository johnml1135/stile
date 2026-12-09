# 0005. A read-only bridge links the placements, and each owns its branches

Status: accepted

## Context
Windows and WSL each hold a clone of the same repo. A worktree registered from the wrong side breaks on the other
(`core.autocrlf`, `core.symlinks`, a `core.excludesFile` inside the other worktree's admin dir). Two writers to one set
of refs is how work is lost.

## Decision
- Each placement runs a read-only, localhost-only `git daemon` (the bridge; `stile/install.py` `daemon_argv`,
  `stile/templates/stile-bridge.service`). The other placement fetches; nothing ever pushes over it.
- `stile fetch-other` is the only code that writes `refs/remotes/<other>/*` (`stile/fetch.py`).
- A placement clone registers only worktrees on its own placement. `stile worktree adopt` moves a registration into
  this placement's clone without touching files, index, HEAD or branch.
- Each repo has one merge placement (`merge` in `machine.toml`) that owns main; `stile land` only fast-forwards it to
  a reviewed branch. `direct` repos use origin as the route and are never landed.
- `stile twin` makes detached worktrees at one commit on both sides, and rolls both back on failure.

## Consequences
- Branches are never written from two sides, so there is nothing to reconcile.
- A down bridge degrades: `worktree new` and `land` follow origin/main as a fast-forward and say so; heal restarts it.
- Moving work across placements is a fetch and a new worktree, not a copy.
