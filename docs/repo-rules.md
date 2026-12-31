# Repo refusal rules

A repo declares commands it refuses in `.stile/manifest.toml` ([ADR 0007](adr/0007-repo-manifest.md)). stile's guard
hook refuses them in Claude Code and in the Antigravity CLI alike, wherever the session started. The rules are data:
stile runs nothing a repo supplies.

```toml
schema = 1

[[guard.rules]]
id = "G-CARGO"
match = { argv_any = [["cargo", "build"], ["cargo", "test"]] }
use = "pwsh -File ./build.ps1 -Mode test"
why = "Plain cargo builds use every core."
allow_env = "EXAMPLE_APP_ALLOW_CARGO"
```

| Key | Meaning |
|---|---|
| `id` | required; `G-` then capitals, digits and `-`; not an id of this manifest or of `machine.toml` |
| `match` | required; only `argv`, `argv_any`, `flags_any`, `flags_none` and `regex`, as in `machine.toml` |
| `use`, `why` | required; what to run instead and why, one line each |
| `allow_env` | the rule is off when the hook's own environment has this variable set to `1`; setting it in the command does nothing |
| `blocks` | default true; false only ever warns |
| `placements` | default both |

Events and messages call the rule `<repo>:<id>`. A manifest that does not parse gives no rules, and doctor D-M1 says why.

## Which repo a command acts on

Each command in the line is judged by the folder it runs in (following `cd`, `env -C` and `stile run --cwd`) and by the
paths among its arguments (`-C DIR`, `--manifest-path P`, `--manifest-path=P`, any word with a `/`). A path in a repo's
clone or worktrees folder is that repo's. A command that touches two repos meets the rules of both. This is told from the
paths alone; the hook starts no process for it. `stile run -- <command>`, `env`, `timeout` and `bash -c` are seen through.

`stile run` started outside every declared repo takes its repo and worktree label from the same paths, when they all
name one repo.

## When it takes effect

At the next `stile manifest refresh`, `stile heal` or `stile install` after the clone fetches the merged manifest. These
also rebuild the WSL pre-filter ([ADR 0004](adr/0004-guard-is-shim-and-hooks.md)). A rule with neither `argv` nor a
`regex` holding three literal characters makes every command on the machine start the guard.

## What gets past

This catches honest mistakes, not a determined caller.

- An `argv` prefix is contiguous: `cargo +nightly test` and `cargo --locked test` are not `["cargo", "test"]`.
- A path held in a variable, or printed by a substitution, names no repo (`$PWD` is followed).
- A script, alias, `make` target or program that runs the command is not opened.
- `stile run --placement <other>` is judged by neither side's repo rules.
- The git shim and Codex rules do not carry repo rules.
- A repo cloned after the last refresh has no rules until the next one.
