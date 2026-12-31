# 0004. The guard is a git shim plus hooks, not permissions

Status: accepted

## Context
Agents run under their own permission systems, which stile does not control and which differ by agent. Some of those
systems deny plain `kill` (README, "Killing processes"). stile still has to stop risky git and process actions on a
shared machine and point agents to the safe stile command.

## Decision
- One list of guardrail rules in `machine.toml` (a forbidden command and the stile command to use instead) generates
  every enforcer: the git shim (`stile/guard/gen_shim.py`, `shim.py`), the Claude hook (`gen_claude.py`, `hook.py`) and
  the Codex rules (`gen_codex.py`). `stile install` writes them for each placement.
- The shim is installed in the per-user bin as a real launcher (`git.exe` on Windows, a script on WSL) and evaluates each git call,
  then runs the real git or refuses with the replacement command.
- On WSL the launcher runs a filter before the Claude hook's Python (`gen_filter.py`, written by `stile install` from
  the same rules). It skips only a call that no rule can match by its text or working directory; a rule it cannot judge,
  input it cannot read, a changed `machine.toml` or a repo manifest cache newer than the filter runs the guard. Claude Code's own `if` filter cannot express the
  substring and working-directory rules. On Windows every call runs the guard.
- The guard fails open: an internal error is logged to `guard/errors.log` and the call goes through. The Claude hook
  always exits 0; the shim exits non-zero when it blocks a call.
- The guard blocks, also when its state file is absent, empty or corrupt (logged, and doctor D-X5 warns). `stile guard
  fix` returns a placement to warn mode until `stile guard block`.
- stile never edits an agent's permission settings. Where a permission denies something agents need, stile ships a
  narrow command to allow instead (`stile reap`).

## Consequences
- The guard is a safety net for honest agents, not a security boundary: a caller can run the real git directly.
- A broken guard cannot lock people out of git.
- Launchers run `python -P` so a stile checkout in the cwd is never imported in place of the installed app (#14).
