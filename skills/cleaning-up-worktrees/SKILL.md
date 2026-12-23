---
name: cleaning-up-worktrees
description: Use when git worktrees have piled up, a drive is filling, you want to reclaim disk from forgotten checkouts, or you are asked to remove, evict, sweep or clean up a worktree or its branch on a machine that runs stile. Covers `stile worktree state`, `stile worktree remove`, --rescue, --delete-branch, keep markers; never `git worktree remove`, `git worktree prune` or deleting the folder.
allowed-tools: Read Bash Glob Grep
---

# Cleaning up worktrees

Each worktree is a full checkout plus its build output, so forgotten ones cost tens of gigabytes. stile reports the
facts about every worktree and refuses to remove one that would lose work. You apply the policy (how stale, merged or
not); stile applies the safety.

**Announce at start:** "I'm using the cleaning-up-worktrees skill to reclaim stale worktrees."

## Rules

- Remove only with `stile worktree remove <path>`. Never `git worktree remove`, `git worktree prune`, `rm -rf` of a
  worktree folder, or `git branch -D`. Prune drops registrations whose folders only look missing (another placement's
  worktrees look missing from here). The guardrails block `git worktree prune` (G-PRUNE), `git worktree remove` on any
  placement (G-WT-REMOVE) and `rm`, `rmdir` or `Remove-Item` of a worktree root, a clone, a worktrees folder or the
  repos root (G-RM-WORKTREE). A build dir inside a worktree may still be deleted by hand.
- Never pass `--force` to get past a blocker you have not read. Read the blocker, decide, then act.
- Each placement (Windows, WSL) removes its own worktrees. A worktree owned by the other side reports
  `other-placement`: leave it, or run the command from the owning placement.

## Steps

1. **Survey, changing nothing.**

   ```
   stile worktree state --all --json            # every worktree of every repo cloned on this placement
   stile worktree state --repo example-app      # one repo, one line per worktree: path, may-remove|blocked, codes
   stile worktree state --all --action remove-branch --deep --json   # also: may the branch go (landing facts)
   ```

   Read `verdict.may_remove` and `verdict.blockers[]` (`code`, `detail`, `overridable`). A fact stile could not learn is
   `null` and becomes an `unknown-*` blocker. Exit 0 means "computed", a "no" verdict is data.

2. **Apply your policy to the facts.** Typical: `last_activity` older than 3 days, not `main_checkout`, no `keep`, and
   either `landing` is `merged`, `squash-merged`, `patch-merged` or `pr-merged`, or you know the branch is abandoned.
   `last_activity` is the later of the HEAD commit date and any uncommitted file's mtime, so live edits on an old commit
   still count as active. Skip anything you did not create unless the owner asked.

3. **Remove, one path at a time.**

   ```
   stile worktree remove <path>                      # worktree only; the branch stays
   stile worktree remove <path> --delete-branch      # also the branch, only if it has landed in the base
   stile worktree remove <path> --delete-branch --deep   # also accept a merged pull request found through gh
   ```

   stile surveys, locks the worktree, surveys again and refuses if anything changed. With `--delete-branch` it keeps the
   branch and says why when the branch has not landed; that is correct, do not work around it.

4. **Report** what went, what stayed and why, in one list.

## Reading blockers

| Code | Meaning and what to do |
|---|---|
| `dirty`, submodule codes | Uncommitted or unpushed work. Ask the owner, or commit or push it yourself if it is yours, then re-survey. `--force` overrides only some (see `overridable`). |
| `detached-unique` | Commits on a detached HEAD that no branch, tag or remote holds. Add `--rescue`: stile saves them under `refs/stile/rescue/<name>-<sha12>` first. |
| `keep` | A `.stile-keep` file at the worktree root or a `.keep` file inside a build directory: its build output is meant to stay (a warm build). Never override. Delete the marker only when the owner says the build is no longer wanted, then re-survey. |
| `busy` | A process holds the worktree. Wait, or ask who. Never override. |
| `locked`, `main-checkout`, `unregistered`, `other-placement` | Never overridden. Leave it, and say so. |
| `branch-unmerged`, `no-branch`, `default-branch`, `branch-elsewhere`, `unknown-landing` | Only with `--delete-branch`: the worktree may go but the branch is kept. Not a failure. |

A worktree whose only blocker is overridable and whose work you have read and judged disposable may take `--force`. A
write that lands in the instant between the last check and git's own deletion is the one thing `--force` can lose
(see `docs/worktree-removal.md`); without `--force` git refuses it instead.

## What is safe

A branch ref survives `stile worktree remove`, so the work that could be lost is uncommitted files and unreferenced
detached HEADs; both are blockers until resolved. A clean, stale, landed worktree is always removable. Discarded
uncommitted files are not recoverable; everything else is. To bring a removed worktree back, `git worktree add <path>
<branch>`.

## Common mistakes

- Reading `blocked` as a failure. It is the safety working; report it and move on.
- Pruning "missing" registrations. They may belong to the other placement.
- Deleting a branch by hand because `--delete-branch` kept it. It kept it because the commits are in no base.
- Sweeping a folder of clones by hand. `stile worktree state --all` already covers every configured repo.
