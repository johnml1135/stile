# Architecture decision records

Short records of decisions that shape stile (Context, Decision, Consequences). One decision per file; a new decision
that replaces an old one is a new file that names it.

| ADR | Decision |
|---|---|
| [0001](0001-machine-file-and-repo-rules.md) | The machine file holds machine facts; repos declare their own rules in `.stile/` |
| [0002](0002-single-owner-of-worktree-deletion.md) | One module decides worktree deletion; some blockers no flag overrides |
| [0003](0003-build-seeds-at-main-tip.md) | Per-commit build seeds kept at the main tip (withdrawn) |
| [0004](0004-guard-is-shim-and-hooks.md) | The guard is a git shim plus hooks, not permissions |
| [0005](0005-read-only-bridge.md) | A read-only bridge links the placements, and each owns its branches |
| [0006](0006-no-compat-shims-or-migrations.md) | No compatibility shims and no migrations |
| [0007](0007-repo-manifest.md) | Repos may declare build modes, seed producer and tools in `.stile/manifest.toml`, read from origin/main; `merge` stays in machine.toml |
| [0008](0008-one-declared-list-of-machine-units.md) | One declared list of machine units drives install, doctor and heal |
| [0009](0009-the-verdict-is-safety-callers-own-policy.md) | The verdict is safety, callers own policy, and a test keeps one owner |
| [0010](0010-disk-reclaim-no-vhdx-compaction.md) | Caches are capped by deleting; a low disk only warns; stile never compacts the WSL disk image |
| [0011](0011-no-op-check-hold-is-a-request.md) | A failing no-op check requests a hold; only a restore script that honours it makes it a hold (withdrawn) |
| [0012](0012-required-metrics-and-priority-classes.md) | A required metrics stack and three CPU priority classes (slices, no caps) show and order the machine's CPU use |
| [0013](0013-code-routes-agents-judge.md) | Code routes queued issues through implement, review and merge; agents do and judge the work; GitHub is the store |
| [0014](0014-every-agent-program-follows-the-same-rules.md) | Claude and agy follow the same rules: one source per rule, repo refusals in the manifest, a test that compares them |

Terms: [GLOSSARY.md](../../GLOSSARY.md). Design notes: [worktree-state](../worktree-state.md), [worktree-removal](../worktree-removal.md).
