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
| `id` | required; `G-` then capitals, digits and `-`; unique in the manifest. A rule with an id `machine.toml` has is left out, and doctor D-M1 warns |
| `match` | required; only `argv`, `argv_any`, `flags_any`, `flags_none` and `regex`, as in `machine.toml` except as [below](#how-a-rule-meets-a-command) |
| `use`, `why` | required; what to run instead and why, one line each |
| `allow_env` | the rule is off when the hook's own environment has this variable set to `1`; setting it in the command does nothing |
| `blocks` | default true; false only ever warns |
| `placements` | default both |
| `value_options` | options whose next word is stepped over with them, such as `["--color", "-Z"]`; needs `argv` or `argv_any` ([below](#how-a-rule-meets-a-command)) |

Events and messages call the rule `<repo>:<id>`; `stile guard fix <repo>:<id>` is not supported, so use `allow_env` or
change the manifest and refresh. A manifest that cannot be read gives no rules, and doctor D-M1 says why.

A rule needs `argv`, `argv_any` or a `regex` with three literal characters in a row. The hook's pre-filter cannot narrow
anything else, and such a manifest is refused.

## How a rule meets a command

Every field must hold on one command of the line that acts on the repo.

- `argv`, `argv_any`: between the program and the next word, words starting with `-` or `+` are stepped over, and one word
  straight after such a word when it contains `/`, `\`, `.` or `=`. So `["cargo", "test"]` refuses `cargo +nightly test`,
  `cargo --locked test` and `cargo --manifest-path a/Cargo.toml test`. An option listed in `value_options` takes the next
  word with it, whatever that holds: with `["--color"]`, `cargo --color always test` is refused too.
- `regex`: matched from the start of the command's words joined by one space, the program as its bare name in lower case,
  wrappers removed. `cargo (build|test)` refuses `/usr/bin/cargo test`, not `grep "cargo test" notes.md` or a commit
  message. A line that cannot be parsed meets no repo rule. In `machine.toml` a `regex` searches the whole line.
  A `regex` does not step over options as `argv` does: `cargo test` does not meet `cargo +nightly test`. Doctor D-M1
  warns for a `regex` that can never match: one that starts with `./`, with an option, or with a capital in the
  program's name.

## Which repo a command acts on

Each command in the line is judged by the folder it runs in (following `cd`, `env -C` and `stile run --cwd`) and by the
paths among its arguments (`-C DIR`, `--manifest-path P`, `--manifest-path=P`, any word with a `/`). A path in a repo's
clone or worktrees folder is that repo's. A command that touches two repos meets the rules of both. This is told from the
paths alone; the hook starts no process for it. `stile run -- <command>`, `env`, `timeout` and `bash -c` are seen through.
A path to data counts too: `tool --fixtures <repo>/testdata` acts on that repo.

`stile run` started outside every declared repo takes its repo and worktree label from the same paths, when they all
name one repo.

## When it takes effect

At the next `stile manifest refresh`, `stile heal` or `stile install` after the clone fetches the merged manifest. These
also rebuild the WSL pre-filter ([ADR 0004](adr/0004-guard-is-shim-and-hooks.md)).

## What gets past

This catches honest mistakes, not a determined caller.

- An option value without `/`, `\`, `.` or `=` ends the stepping over unless `value_options` lists the option:
  `cargo --color never test` is not `["cargo", "test"]` without it.
- A path held in a variable, or printed by a substitution, names no repo (`$PWD` is followed).
- A script, alias, `make` target or program that runs the command is not opened.
- `stile run --placement <other>` is judged by neither side's repo rules.
- The git shim and Codex rules do not carry repo rules.
- A repo cloned after the last refresh has no rules until the next one.
