# Worktree state for sweepers

`stile worktree state <path>... | --repo R | --all [--base REF] [--action remove|remove-branch] [--deep] [--json]` reports the facts about worktrees and whether each may be
removed. It changes nothing.

```
{"schema": 1, "worktrees": [{
  "path", "placement", "own_placement", "registered", "repo", "branch", "head", "main_checkout", "exists",
  "locked", "dirty", "submodules": [{"path", "dirty", "unpushed", "stash", "why"}], "holders": [{"pid", "kind"}],
  "holders_waited_s", "keep", "last_activity", "detached_unique", "ignored_count", "ignored", "nested_repos", "worktree_refs",
  "landing", "landing_base", "landing_unique", "default_branch", "branch_elsewhere", "merged", "stale",
  "rules": [{"path", "rule", "pattern", "effect"}],
  "verdict": {"may_remove": bool, "blockers": [{"code", "detail", "overridable"}]}}]}
```

`--json` wraps this in stile's usual `ok`, `placement` and `stile` keys. A fact stile could not learn is `null`, and the
verdict treats it as a blocker (`unknown-*`). `overridable` says whether `stile worktree remove --force` would override
that blocker; `--force` never overrides `busy`, `keep`, `locked`, `main-checkout`, `unregistered`, `other-placement` or
`detached-unique`, `worktree-refs` and `unknown-refs` (`--rescue` resolves `detached-unique` and `worktree-refs`).
A submodule's `unpushed` counts commits of its refs and worktree HEADs (not the stash or `refs/prefetch/*`) that no
remote branch holds and that are under no tag its `origin` lists with the same name and object id. A listing or the sweep cannot ask, so it does not count a
submodule's commit that only a local tag holds off every branch (the removal does). Only `stile worktree remove` counts tags; listings and the sweep
count them for nothing. It asks `origin` (15 s limit, once per removal) only when a local tag holds such a commit. If
`origin` cannot be asked, or is a local path inside the worktree or its git admin dir, `why` says so. An ignored nested
repo's `unpushed` follows the same tag rule, without a `why`.
`ignored_count` counts ignored paths that are not build output or cache and `ignored` lists the first 20 (`ignored-files` blocks on them; `--force` overrides); `nested_repos` lists ignored nested git repos that are work, as `[path, kind]` with kind `dirty`, `stash`, `unpushed`, `ignored` or `unknown` (`nested-repo-<kind>`);
`worktree_refs` is `[ref, sha]` pairs from `refs/bisect`, `refs/worktree` and `refs/rewritten`. Without `--json` each worktree is one line: path, `may-remove` or
`blocked`, and the blocker codes.

`rules` lists (first 20) the paths the repo's manifest `[worktree]` rules decided against removal; see "Manifest keep and clean" below. Without `--json`
a worktree's line carries one more tab-separated column per rule hit (`path: rule 'pattern' (effect)`).

`keep` is the first keep reason found: an `adopt_keep` entry, a `.stile-keep` or `[lanes] keep_markers` marker
at the root, or a `.keep` file in a build dir. A caller with its own policy (`twin remove`) may accept named overridable blockers through
`allow`; it never reaches `busy`, `keep`, `locked` or the refs blockers.

Golden documents for real fixture repos (clean, squash-merged, unpushed branch, dirty, keep marker, detached commits) are in
`tests/golden/state/`; a sweeper can pin to them, and a change to a code, its wording or its `overridable` flag fails
`tests/test_state_goldens.py`. Why the verdict is safety and callers own policy: ADR 0009.

## Manifest keep and clean

A repo declares which ignored or untracked paths are disposable and which must stay in `.stile/manifest.toml` (read from origin/main like `[build]`):

```
[worktree]
keep  = ["notes/**", "apps/web/local.settings.json"]
clean = ["**/.tsc/**", "out/"]
```

- Globs are repo-relative, "/" separated and gitignore style: `*` and `?` stay inside a folder, `**` crosses folders; a pattern with no `/` matches a name at
  any depth, one with a `/` is anchored at the repo root, a trailing `/` means a directory, and a path matches when the pattern matches it or a folder above it.
  No `[..]`, `{..}`, backslash, leading `/` or `!`, and no `..` component. A malformed glob fails the whole manifest (doctor D-M1), and a repo whose invalid manifest
  declares `[worktree]` (or is not readable TOML) blocks every removal with `manifest-error` (a dropped keep rule must not read as "keep nothing"); fix the file on origin/main, then `stile manifest refresh <repo>`.
- A manifest that is unconfirmed with no cached copy (origin/main unreadable) also blocks with `manifest-error`: the keep rules are unknown, not absent. Patterns that could never match
  (`./x`, `a//b`, `.`, surrounding spaces) are refused like any malformed glob. `keep` ignores case on Windows; `clean` is always exact, so a case slip fails closed.
  Both rules look only at ignored and untracked paths; a `keep` glob naming a tracked file does nothing (tracked changes already block as `dirty`). If a keep scan inside a disposable folder cannot run, the folder blocks.
- Precedence: `keep`, then `clean`, then the built-in lists; a path matching none still blocks as before. `.gitignore` is never read as a clean list.
- `keep` makes a matched path the blocker `manifest-keep` (also counted under `ignored-files` or `dirty`). Only `--rescue --force` overrides it, and saves the path first. Hits show in `rules` as
  `{"rule": "keep", "effect": "blocks"}`.
- `clean` makes a matched ignored or untracked path disposable (an untracked one no longer counts in `dirty` and is not saved by a rescue). Tracked changes are never touched. The data deny-list of ADR 0009 still
  wins: a data-named file (or secret) matched only by `clean` still blocks (`project-data`, `ignored-files`), and `rules` says so with `{"rule": "clean", "effect": "data-name-wins"}`.
- `[build] outputs` is a different, narrower list of plain folder names: such a name is build output at the worktree root or beside a project file (ADR 0009), by design, so
  `outputs = [".tsc"]` does not free `apps/web/.tsc` unless `apps/web` holds a `package.json` or another project file. Use `clean = ["**/.tsc/**"]` for any depth.
- The `rules` field is additive, so `schema` stays 1.

## Merged and stale

`merged` is always gathered, with no `--base` needed: how HEAD reached the base (`--base REF` when given, else the repo's default
branch, local or `origin/<default>`), in one word. `ancestor` (at the base or an ancestor of it), `patch-id` (rebased, then merged: every
commit's patch is in the base), `squash` (merging it would change nothing: the base already holds its tree; also a net-zero
branch, and a merged pull request found with `--deep`), `no` (not landed; commits are unique to it) or `unknown` (git could
not tell, or the branch is too far from the base to compare: more than 2000 commits on the base side or 500 on the branch
side since the fork, where the patch-id step is skipped rather than looped; a 2-commit branch far behind is therefore `unknown`, not `no`). All but `no` and `unknown` mean no unique work.
The answer for a landed (head, base) pair is cached in the state dir (`landed.json`, 5000 entries), so a sweep asks git once;
`patch-id` and `squash` are claims about history: the branch's patches are in the base's history, and a later revert on the base does not undo them (as with git's own ancestry for a reverted merge). `null` means it was not asked (a plain `remove` survey). It reuses the landing machinery below; `landing` itself still needs `--base`.

`stale` is `null` unless the machine file sets `[lanes] stale_days` (optionally `[lanes.repo_stale_days]` per repo, `0`
exempting one): then a linked worktree whose `last_activity` is that many days old reports a reason such as
`idle 21.3 days (limit 14)`. It is a fact, not a verdict, with one exception: a stale worktree on a branch whose `merged`
is `no` or `unknown` carries the `stale-unrescued` blocker, which `--force` never overrides and `--rescue` clears; the
removal then writes a rescue ref (`refs/stile/rescue/<name>-<sha>`) at its HEAD before deleting anything. Whether to remove
a stale worktree at all stays the caller's policy.

## Landing

Landing facts are gathered only with `--base REF` or `--action remove-branch` (the base defaults to the repo's default
branch). `landing` says how HEAD reached `landing_base`: `at-base` (same commit), `merged` (an ancestor),
`squash-merged` (merging it would change nothing: the base already holds its content), `patch-merged` (every commit's patch is in the base byte for byte, compared with verbatim patch ids: rebased, then merged; a change of indentation alone is not the same patch), `pr-merged` (`patch-merged` is always on; only this gh check needs `--deep`, and it runs only when `gh` is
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
  locks, and refuses if anything changed since you asked. The guard enforces it: G-WT-REMOVE blocks `git worktree
  remove` and G-RM-WORKTREE blocks `rm`, `rmdir`, `Remove-Item`, `find ... -delete` or `-exec rm`, `xargs rm` after an `echo` of a root, and `mv` of a worktree root, a clone, a worktrees folder or
  the repos root, each naming `stile worktree remove <path>`. Paths inside a worktree, and paths the guard cannot
  resolve, are allowed. stile deletes in process (`worktree_state._delete_tree`) and runs the real git by path, so the
  guard never sees its own removal.

One run reads each repo's worktree list and refs once and /proc once, so `--all` costs about two git calls per worktree
(status, submodule status), not a full survey each.
