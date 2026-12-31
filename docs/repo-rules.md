# Repo refusal rules

A repo declares commands and whole-file writes it refuses in `.stile/manifest.toml`
([ADR 0007](adr/0007-repo-manifest.md)). stile's guard hook refuses them in Claude Code and in the Antigravity CLI alike, wherever the session started. The rules are data:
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

## Write rules

A write rule refuses replacing a large existing file in one call, which can silently drop what the file held. It covers
Claude's `Write` and agy's `write_file`; Claude's `Edit`, agy's `edit_file` and an agy `write_file` with `Append` change
a part and pass.

```toml
[[guard.write_rules]]
id = "G-LARGE-WRITE"
max_lines = 500
use = "edit the part that changes, or split the file"
why = "Rewriting a large file in one call silently drops code."
paths = ["src/**"]
```

| Key | Meaning |
|---|---|
| `id` | as above; command rules and write rules share one set of ids |
| `max_lines` | required, at least 1; an existing regular file with more lines is not replaced |
| `use`, `why` | required, as above |
| `paths` | globs from the root of the clone or worktree, as [`[worktree] keep`](worktree-state.md) reads them; default every file |
| `allow_env`, `blocks`, `placements` | as above |

The repo is the one whose clone or worktrees folder holds the file the write would change: a relative path starts at the
session's folder, `..` is resolved and a symbolic link is followed. A new file, a file at or under the limit and a file
that cannot be read pass. Lines are counted only until the limit is passed, in at most 4 MiB.

While no repo declares a write rule, the WSL pre-filter starts no Python for a write. On Windows every call runs the
guard.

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

Update stile on every placement before a manifest uses a new key such as `write_rules` or `value_options`: an older stile
ignores the whole manifest, with its command rules, tools, build modes and `[worktree]` settings, until it is updated.

## What gets past

This catches honest mistakes, not a determined caller.

- An option value without `/`, `\`, `.` or `=` ends the stepping over unless `value_options` lists the option:
  `cargo --color never test` is not `["cargo", "test"]` without it.
- A write rule sees only the programs' whole-file write tools: a shell redirection, a script or a part edit of every
  line is not one.
- A path held in a variable, or printed by a substitution, names no repo (`$PWD` is followed).
- A script, alias, `make` target or program that runs the command is not opened.
- `stile run --placement <other>` is judged by neither side's repo rules.
- The git shim and Codex rules do not carry repo rules.
- A repo cloned after the last refresh has no rules until the next one.
