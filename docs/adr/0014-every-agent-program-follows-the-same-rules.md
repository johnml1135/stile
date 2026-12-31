# 0014. Every agent program follows the same rules

Status: accepted, by the owner 2026-12-31 ("claude and agy should act the same"). Extends [0004](0004-guard-is-shim-and-hooks.md) and
[0007](0007-repo-manifest.md).

## Context
Claude Code and the Antigravity CLI (`agy`) work side by side in the same repos. The machine guard already gives both the same refusals.
Rules kept elsewhere do not reach both:
- A repo's refusal hook wired in `.claude/settings.json` runs only in Claude, and only in a session started in that repo. On 2026-12-30 one
  agy lead started 201 builds that its repo forbids, using 21.5 CPU hours, and the repo's own run log showed none of them.
- Repo skills in `.claude/skills` and rules written only in `CLAUDE.md` are not read by agy.
- Global instructions and helper definitions are written once per program and drift apart.
- A guard warning is shown to Claude but not to agy.

## Decision
- **A rule names the work, never the program.** Whatever Claude is refused, told or given, agy is too, and the reverse.
- **One source per rule.** Per-program files are generated from it or only point to it. An adapter translates the program's input and
  output format and decides nothing.
- **A repo declares its refusals in `.stile/manifest.toml`**, and stile's user-level hook enforces them in every program. The repo is the
  one the command acts on (its working directory, or a path such as `--manifest-path`), not the one the session started in. The rules are
  patterns with a message; stile runs no code that a repo supplies.
- **Repo instructions live in `AGENTS.md`, and repo skills in one folder that both programs read.** For skills kept in `.claude/skills`, a
  tracked `.agents/skills.json` that names that folder is enough. `CLAUDE.md` only points to `AGENTS.md`.
- **Only these may differ:** the permission system, model names and tiers, tool names, and an event one program lacks. Each difference is
  listed where the adapter is, with its reason and the nearest equivalent used instead.
- **A test holds it.** One table of commands runs through every format and must give the same decision. `stile doctor` warns when a
  program lacks a hook the other has, or a repo wires a refusal for one program only.

Considered: each repo wires the same script for both programs (two registrations to keep equal, and neither runs in a session started
outside the repo); dropping one program (both are needed for capacity).

## Consequences
- A new agent program needs one adapter and must pass the table before it is used for work.
- Repos move existing Claude-only hooks and rules over once; there is no period with both
  ([0006](0006-no-compat-shims-or-migrations.md)).
- The guard still fails open and is still a safety net, not a security boundary.
