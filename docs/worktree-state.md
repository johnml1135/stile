# Worktree state for sweepers

`stile worktree state <path>... | --repo R | --all [--base REF] [--action remove|remove-branch] [--deep] [--json]` reports the facts about worktrees and whether each may be
removed. It changes nothing.

```
{"schema": 1, "worktrees": [{
  "path", "placement", "own_placement", "registered", "repo", "branch", "head", "main_checkout", "exists",
  "locked", "dirty", "submodules": [{"path", "dirty", "unpushed", "stash"}], "holders": [{"pid", "kind"}],
  "holders_waited_s", "keep", "last_activity", "detached_unique", "ignored_count", "ignored", "nested_repos", "worktree_refs",
  "registration_gone", "landing", "landing_base", "landing_unique", "default_branch", "branch_elsewhere",
  "verdict": {"may_remove": bool, "blockers": [{"code", "detail", "overridable"}]}}]}
```

`--json` wraps this in stile's usual `ok`, `placement` and `stile` keys. A fact stile could not learn is `null`, and the
verdict treats it as a blocker (`unknown-*`). `overridable` says whether `stile worktree remove --force` would override
that blocker; `--force` never overrides `busy`, `keep`, `locked`, `main-checkout`, `unregistered`, `other-placement` or
`detached-unique`, `worktree-refs` and `unknown-refs` (`--rescue` resolves `detached-unique` and `worktree-refs`).
`ignored_count` counts ignored paths that are not build output or cache and `ignored` lists the first 20 (`ignored-files` blocks on them; `--force` overrides); `nested_repos` lists ignored nested git repos that are work, as `[path, kind]` with kind `dirty`, `stash`, `unpushed`, `ignored` or `unknown` (`nested-repo-<kind>`);
`registration_gone` is true when git lists the worktree but its folder and admin dir are both proven gone (docs/worktree-removal.md); `worktree_refs` is `[ref, sha]` pairs from `refs/bisect`, `refs/worktree` and `refs/rewritten`. Without `--json` each worktree is one line: path, `may-remove` or
`blocked`, and the blocker codes.

`keep` is the first keep reason found: the repo's follow-main seed worktree (machine.toml `follow_main`), an `adopt_keep` entry, a `.herdr-keep-build` marker
at the root, or a `.keep` file in a build dir. A caller with its own policy (`twin remove`) may accept named overridable blockers through
`allow`; it never reaches `busy`, `keep`, `locked` or the refs blockers.

Golden documents for real fixture repos (clean, squash-merged, unpushed branch, dirty, keep marker, detached commits) are in
`tests/golden/state/`; a sweeper can pin to them, and a change to a code, its wording or its `overridable` flag fails
`tests/test_state_goldens.py`. Why the verdict is safety and callers own policy: ADR 0009.

## Landing

Landing facts are gathered only with `--base REF` or `--action remove-branch` (the base defaults to the repo's default
branch). `landing` says how HEAD reached `landing_base`: `at-base` (same commit), `merged` (an ancestor),
`squash-merged` (merging it would change nothing: the base already holds its content), `patch-merged` (`git cherry`
finds every commit's patch in the base: rebased, then merged), `pr-merged` (`patch-merged` is always on; only this gh check needs `--deep`, and it runs only when `gh` is
installed and reports a merged pull request for this branch at exactly this commit; `gh` is never required and a
failed lookup is simply "not merged"), `pushed-unmerged` or `unpushed` (not landed; the branch tip is on some remote ref, or on none). `patch-merged` and `squash-merged` need a branch with no merge commits (a merge commit can hold content no patch shows). A branch that is net-zero (a commit and its revert, or an empty commit) is `squash-merged`: no content is lost. With no `--base`, landing in the local default branch or in `origin/<default>` counts. `pr-merged` also needs the pull request's base to be the base branch and not to come from a fork. `landing_unique` counts commits the base lacks. `null` means it was
not asked or git could not tell. Results are cached per run by (repo, head, base).

`--action remove-branch` asks whether the worktree and its branch may both go. It adds blockers that `--force` never
overrides: `no-branch`, `default-branch`, `branch-elsewhere` (another worktree has it), `unknown-landing` (git failed or timed out) and
`branch-unmerged`. A branch is deleted only once landed, so a commit found nowhere else is never lost.
`stile worktree remove --delete-branch [--base REF] [--deep]` removes the worktree on its own `remove` verdict, then
deletes the branch exactly when this verdict's branch blockers are empty; otherwise it keeps the branch and says why.
Adding fields does not change `schema`.

Exit codes: 0 whenever states were computed (a "no" verdict is data, not a failure), 2 for a usage error, 1 when `--repo`
or `--all` cannot list a repo clone's worktrees.

## The promise

- The verdict is safety. If `may_remove` is true and nothing changes, `stile worktree remove` will not lose work that
  stile can see.
- The caller is policy. When to sweep, how long a worktree must be idle, whether it must be merged or its PR closed:
  those are the caller's rules, applied to these facts.
- Act through `stile worktree remove <path>`, never `git worktree remove` or deleting the folder. It surveys again,
  locks, and refuses if anything changed since you asked.

One run reads each repo's worktree list and refs once and /proc once, so `--all` costs about two git calls per worktree
(status, submodule status), not a full survey each.
