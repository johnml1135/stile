# stile glossary

**stile**:
The kit for this Windows and WSL machine: one standard-library Python package on both placements that holds the machine's
facts, profile, guardrails, bridge and worktree commands. It serves every agent, however it was started.
_Avoid_: Herdr plugin, machine skill

**Machine profile**:
The short text (40–60 lines) that tells an agent, at startup, where it is and what this placement allows. It covers
machine-level actions only; repo work follows the repo's own AGENTS.md.
_Avoid_: MACHINE.md (that is its rendered name), system prompt

**Bridge**:
The read-only, localhost-only `git daemon` on each placement through which the other placement fetches. Nothing ever
pushes over it.
_Avoid_: Mirror, sync

**Placement clone**:
A repo's clone on one placement: on the Windows drive for Windows, under `/home/you/work` for WSL. It registers only worktrees on its
own placement.
_Avoid_: Mirror, copy, WSL repo

**Merge placement**:
The placement that runs `stile land` for a repo and owns its main. stile's `machine.toml` holds it (`merge` per repo).

**Direct route**:
A repo with `merge = "direct"` in `machine.toml`: agents on either placement commit on main (or fast-forward a branch
into it) and `git push origin main`; local main comes from origin, the guard does not block `git commit` on its main,
and `stile heal` fast-forwards main from origin but never resets away unpushed local commits. Nothing is landed with
`stile land`. An optional per-repo `note` (one line, at most 300 characters) is shown beside the repo in the profile.
_Avoid_: Merge placement (a direct repo has none)

**Land**:
Moving the merge placement's main forward to a reviewed branch with `stile land`, by fast-forward only: never a merge
commit, a rebase or a push.
_Avoid_: Merge (for this act), promote

**Guardrail rule**:
One entry of the rules list in `machine.toml`: a forbidden command and the stile command to use instead, from which the
git shim, the Claude hook and the Codex rules are generated.
_Avoid_: Policy, block list

**Reap**:
Killing a process with `stile reap <pid>`, which signals it only when the caller can prove ownership: a pid file in its
lane root, a descendant of its shell, or a cwd or absolute path argument (its own, never a parent's) inside its
lane root (its git top level, else the top-level folder under the work root holding its cwd). Sharing a session is not ownership.
_Avoid_: Kill (plain `kill` is for PIDs you started in this shell), pkill

**Warn period**:
The state in which guardrail rules only warn, after `stile guard fix`. The default is block; it ends when the
controller runs `stile guard block`.
_Avoid_: Soft mode, dry run

**Worktree state**:
The facts `stile/worktree_state.py` gathers about one worktree: registration, uncommitted work, submodules (dirty, unpushed,
stashed), processes holding it, keep reasons, last activity, and commits on a detached HEAD that no branch, tag, remote or
`refs/stile/` ref holds. Given a base, also its landing: whether HEAD is at, merged into, squash-merged into, patch-merged into the base (or, with gh, in a merged pull request). A fact git could not give is unknown, never assumed fine. `stile worktree state --json` publishes it (docs/worktree-state.md).
_Avoid_: Status (that is `git status`), health

**Removal verdict**:
The answer `verdict(state, "remove" or "remove-branch", force, rescue)` gives: may the worktree be removed, and the list of blockers if not.
`stile worktree remove` reads the facts again right before acting and refuses with the verdict when it says no.
_Avoid_: Check, safety check

**Blocker**:
One reason a worktree may not be removed, with a stable code (`dirty`, `submodule-dirty`, `submodule-unpushed`,
`submodule-stash`, `detached-unique`, `locked`, `busy`, `keep`, `unknown-*` and so on), a sentence naming it, and whether
`--force` overrides it. `--force` never overrides busy, keep, locked, an unregistered path or detached-unique;
Branch blockers (`branch-unmerged`, `branch-elsewhere`, `default-branch`, `unknown-landing`, `no-branch`) apply only to the `remove-branch` action and are never overridden. `--rescue` resolves detached-unique by writing `refs/stile/rescue/<name>-<sha12>` first.
_Avoid_: Warning, error

**Keep reason**:
Why a worktree's files must stay whole: machine config (an `adopt_keep` entry), a `.stile-keep` marker or a `[lanes] keep_markers` file at its root, or a `.keep` file inside a build
directory under it. It is a blocker that nothing overrides until the marker is deleted. The search never enters `node_modules` or `.venv` (markers there are not honoured),; everything else is searched to depth 6.
_Avoid_: Pin, lock (a git worktree lock is its own blocker)

**Cache cap**:
A size limit on a cache; stile evicts least-recently-used entries over it.
_Avoid_: Quota, cache limit

**Unit** (of a cache):
The tool's own whole entry in a cache (a package version, a crate, a browser build). Eviction takes whole units only.

**Priority class**:
One of `urgent`, `normal` or `background`: the CPU weight a unit of heavy work runs at, set by the systemd slice it lives in
(`stile-urgent.slice`, `stile-normal.slice`, `stile-background.slice`). A class orders work under contention; it never caps it.
_Avoid_: Priority level, nice level, quota

**Stile scope**:
The transient systemd user scope `stile run --class <c> -- cmd` starts for one piece of heavy work. Its unit name carries the class,
repo, worktree and pane, and its cgroup counts every process the work spawned, including ones that exited.
_Avoid_: Job, sandbox

**Burning pile**:
A named amount of CPU (or memory or disk write) the digest attributes to one thing: a command kind, pane, repo or class. The
digest lists the biggest piles so unneeded work can be found and removed.
_Avoid_: Hog, offender

**Digest**:
The report `stile cpu report [--since 24h]` prints and a daily timer writes under stile's state dir: utilisation against cores, stall
of urgent and normal work, the biggest piles, memory peaks, disk writes and waste detectors.
_Avoid_: Dashboard, summary

**Queue**:
The set of a repo's GitHub issues that stile is to have implemented, reviewed and merged by agents. GitHub holds it: labels give each
issue's stage, "blocked by" links give the order, and pull requests hold the result.
_Avoid_: Admission queue (that is `stile run` waiting for capacity), merge queue (GitHub's own), backlog

**Queued issue**:
An issue a registered lead or the owner has put in the queue with stile. A label shows its stage but never makes it one.
_Avoid_: Job, task, ticket

**Batch**:
The queued issues one `stile queue add` names together. Its lead gets one summary when the whole batch is finished.
_Avoid_: Epic, wave

**Registered lead**:
The lane that answers for a repo's queued issues, or for one issue, which wins over the repo. It gets the pings and may steer the work.
It is known by its tab, not by its agent session or account, so it outlives restarts and account switches.
A lead may also register for a path prefix, or as the default, for `stile agents` notices that no repo covers.
_Avoid_: Owner (that is the person), director, assignee

**Ping**:
A message to a registered lead that a queued issue needs a decision, or that a batch is finished. Progress is never a ping.
_Avoid_: Notification, alert

**Pool**:
One subscription that agents can draw on, with its own limit and reset time.
_Avoid_: Account (a pool may be one of several on the same account), licence

**Note**:
Something the owner says about a piece of work after looking at it. It goes to the registered lead, which has the same agent act on it.
_Avoid_: Comment (that is GitHub's), review (an agent's verdict)

**Owner log**:
The record, on this machine only, of every message the owner sent to a lead or agent and what came of it.
_Avoid_: History, transcript
