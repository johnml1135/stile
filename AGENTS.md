# AGENTS.md

Pointers for agents working on stile itself. The command reference is in [README.md](README.md).

## Tests
- Run `python3 tests/run.py` from the repo root, in the foreground. It takes about 3 minutes.
- Report its exit code (`python3 tests/run.py; echo $?`). `-j N` sets concurrency; module names run only those.
- Enable the pre-push hook once per clone: `git config core.hooksPath scripts/hooks`. It runs the suite (about
  3 minutes) and refuses a push on failure. CI runs the same suite on Ubuntu and Windows.
- Never run `scripts/install-smoke.sh`, `install.sh` or `stile install` on a machine you use: they write system files.
  The smoke script runs only in GitHub Actions.
- Tests use `tests/data/machine.toml`, a fictional machine, and point every home directory at a temp dir.

## Public repo
- This repo is public. Never commit personal names, emails, home paths, machine names, tokens, or the names of
  private repos and projects. Use neutral names such as `example-app` and `example-lib`.

## Where things are
- Terms: [GLOSSARY.md](GLOSSARY.md).
- Decisions: [docs/adr/](docs/adr/README.md) (read before changing a design).
- Design notes: [docs/](docs/): build-seeds.md, worktree-state.md, worktree-removal.md.
- Example machine file: [examples/machine.example.toml](examples/machine.example.toml).
- Code: `stile/` (one standard-library package, Python 3.13+, no dependencies).

## Changes that delete
- Anything that deletes worktrees, branches, files or refs: follow [docs/review.md](docs/review.md) and run
  `tests/test_no_loss.py` (see [ADR 0002](docs/adr/0002-single-owner-of-worktree-deletion.md)).

## Style
- No compatibility shims or migrations ([ADR 0006](docs/adr/0006-no-compat-shims-or-migrations.md)).
- Commit one concern at a time; a sentence saying what is now true.
