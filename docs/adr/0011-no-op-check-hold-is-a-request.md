# 0011. A failing no-op check requests a hold; it does not hold a seed

Status: withdrawn (stile#170). The no-op check, the held list and `STILE_SEED_HELD` are deleted. The text below is the record.

## Context
The no-op check (the build-seeds note (deleted with stile#170)) judges each seed. The owner wants a seed that fails kept
away from agents while the previous passing seed stays in use. The seed store is each repo's own code (ADR 0003): stile
does not know its layout or how a restore picks a seed.

## Decision
- A `fail` writes the sha to a stile-owned held list and sets `STILE_SEED_HELD` for `.stile/on-worktree-new`. The repo's restore script is the only thing that can skip it.
- Until a repo says `[build.incremental] honours_hold = true`, everything stile prints says "hold requested", never "held back".
- Infrastructure failures (`error`) and a check that could not run (`not_run`) never write the list.
- Later fix, not built: stile keeps its own last-passing seed (a reflink copy of the seed store entry, made on a pass) and points restores at it, so no repo cooperation is needed.

## Consequences
- Until repos honour the variable, a failing seed is still restored; the log and doctor say so honestly.
- Each repo adds a few lines to its restore script and then the manifest flag.
