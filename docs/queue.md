# The queue and the viewer

Design, agreed with the owner 2026-12-23. Terms: [GLOSSARY.md](../GLOSSARY.md). Why it is built this way: [ADR 0013](adr/0013-code-routes-agents-judge.md).
Built in this order, one reviewed PR each: viewer; registered leads, queue, notes and the owner log; a ten-issue trial.
The queue, its dispatcher and the viewer run on WSL. The queue takes only repos that land by pull request (`merge = "pr"`).

## What it does
A lead names GitHub issues. stile starts the agents that implement, review, fix and merge them, and calls the lead only for a decision.

| Command | Does |
|---|---|
| `stile lead register <repo>[#issue]` | this tab answers for the repo, or for one issue (an issue wins over its repo); `--path <prefix>` and `--default` for notices that no repo covers; `unregister`, `list` |
| `stile queue add <repo> 101 102 then 104` | queues a batch: 101 and 102 together, 104 after both have merged. `--one-pr`: one implementer and one PR. `--ask-before-merge` |
| `stile queue status [<repo>\|<issue>]` | stage, agent, pool, PR, what it waits for |
| `stile queue show <issue>` | everything needed to discuss it: last report, change, review, notes; `summary`, `diff` and `watch` (live transcript) give one part |
| `stile queue tell <issue> "<text>"` | a running agent reads it at its next step; otherwise the issue goes to fixing with it; also answers an agent's question |
| `stile queue approve <issue> --sha <commit>`, `retry <issue>` | allow a merge that waits for approval, for the commit that `show` prints (7 characters or more); start again after `needs-lead` with fresh limits |
| `stile queue remove <issue>` | drop the entry when no agent of it is live; its branch, worktree and PR stay |
| `stile queue stop <issue>` | stops the agent now; its branch, worktree and uncommitted work stay (ADR 0002) |
| `stile queue step [--dry-run]` | one dispatcher pass; with `--dry-run`, what it would do now and why, from real reads and with no effects |
| `stile queue pause`, `resume` | nothing new starts or merges, in any repo, and running agents finish. The owner or any registered lead |
| `stile owner-log [--lead <name>] [--since <time>]` | what the owner told leads and agents |

Only the owner and the registered lead may change the queue: `add`, `tell`, `approve`, `retry`, `stop` and `register` refuse a queue agent, known by
the scope stile started it in. It is a guard against mistakes, not a security boundary.

## Stages
`queued → implementing → reviewing → (fixing → reviewing, at most two rounds) → merging → done`, or `needs-lead` from any of them.
Code decides every transition it can check: exit codes, required checks, the review verdict, the merge. A small model reads an
agent's report only to choose carry on, retry or ask the lead; unsure means ask.

- **Merge**: only code merges, and only when the repo has required checks, all are green, and the reviewer process stile itself started
  said LAND for exactly that commit (`--match-head-commit`). No required checks means `needs-lead`. A new commit needs a new review.
  With a GitHub merge queue the PR enters it; without one stile updates the branch, and the checks and review run again if that changed it.
  An issue or a whole repo can be marked to wait for approval. An agent that merges by itself is a known limit, since agents share one GitHub account; its brief forbids it.
- **Limits**: every start goes through stile's admission and agent slices. Per issue: two fix rounds, three starts per agent and round, twelve in all, and a time limit per
  stage; a crash, a hang, red checks or a conflict use up a start, and running out ends in `needs-lead`. Machine-wide cap on agents beside
  the cap per repo. One dispatcher at a time, under a lock; after a restart it finds its running agents before it starts any.
- **Order**: issues run in parallel unless a GitHub "blocked by" link says otherwise; a blocker counts as done when its PR has merged. A cycle, or a blocker closed without a merge, goes to `needs-lead`.
  At most 3 at once per repo. A PR in the merge queue frees its place. A stuck issue is set aside; only issues blocked by it wait.
- **Ping** the lead only when: the review still objects after two rounds; the agent has a question or disputes the issue; the PR fails
  twice in the merge queue; a limit is reached; it waits for approval to merge; the batch is finished (one summary). Unanswered for an hour: `status`
  shows it as waiting for the owner.

## Choices where the above leaves room
The rules are one table in `stile/queue_rules.py`; each choice here starts or merges less.

- **Enabled**: the queue is off until `[queue] repos` names a repo (`per_repo` 1 to 3, `max_agents` 3 by default).
- **Starts and rounds**: three starts of each agent; the reviewer's and the fixer's count again from zero only after a fix
  round, and an issue gets twelve starts in all until `retry`. Red checks and conflicts use a fixer start, not a fix round.
- **Time limits** (4 h implementing, 1 h reviewing, 2 h fixing, 6 h merging) count from the latest start of the stage's agent,
  or from entering `merging`; passing one is `needs-lead`, not another start. The clock does not run while the issue waits
  for a place, a pool, a blocker, a hold, an approval or a person who requested changes. A clock that goes back adds no time.
- **GitHub unread**: an agent's time limit still applies; after 2 h without a read the lead is asked.
- **Failing effects**: stopping an agent, updating a branch, leaving the merge queue or disarming that fails three times in a
  row is `needs-lead`. An agent that cannot be stopped pings at once, keeps its handle and no other starts.
- **Waits no time limit ends** ping once: at once for an approval, a person's requested changes (the lead) and an unreadable
  holds file (the owner); after a day for a hold, blocker, place, slot or pool (the lead).
- **The pull request** must be against the repo's `main`; any other base is `needs-lead`. A draft is waited for, up to the
  stage's limit. A PR merged into another branch is `needs-lead`, and what its issues block stays
  blocked. A closed or merged PR on the branch counts only if it is numbered higher than any that existed when the issue was
  queued.
- **Checks**: of each workflow's runs (per event) only the newest counts, and every job of the required name in it: one
  failure is red. Green is `success`. With a merge queue on
  the base, `skipped` is good enough to enter it, because GitHub runs and enforces the check in the merge group (CI that
  defers jobs to the merge group skips them on the PR); without one it is `needs-lead`. Missing or pending waits. Required
  checks are those of the base branch's protection and rulesets; a failed read of either means unknown.
- **A person's review** requesting changes (write access) is waited for.
- **A review** also names the issue text it was made against, so a changed and accepted text needs a new one.
- **Holds**: any hold on any of the entry's issues stops the merge, whatever commit it names. A marks file that is missing while
  the ledger has entries counts as unreadable.
- **Merge queue**: only the `merging` stage asks for a merge. A request anyone else made (an agent's) is taken out again,
  also out of auto-merge. Once an entry is `needs-lead` and not held, a merge the lead asks for is theirs; only what the queue
  itself asked for is still taken back.
- **Blockers** are GitHub's links and the `then` order together. An outside blocker is done when it is closed and a PR that
  closes it has merged.
- **`then` and `--one-pr`** do not combine. `add` needs the lead for every issue it names; an agent counts as the lead only
  from the pane stored in the registration.
- **`retry`** queues the issue again, behind the others, with fresh limits and the present title and body; an open PR on its
  branch is reviewed afresh. It refuses while an agent of the issue is live.
- **Branch**: an entry works on `queue/issue-<first number>`.

`show <issue> summary|diff|watch` is built; `tell`, notes and the owner log are not yet (#196).

## The dispatcher
`stile queue step` does one pass: read GitHub, decide, act, ping. `stile install` adds `stile-queue.timer`, which runs it a
minute after the last pass ended, only while `[queue] repos` names a repo. A second pass at the same time does nothing. Before
each effect that starts something it saves what it is about to do, so a pass that dies is taken over by the next one: the agent
it started is found by its scope name and none is started twice.

`stile queue status` shows the last pass, what failed in it, and `PAUSED`. Doctor check D-Q1 fails when no pass happened for
10 minutes and warns when the last one had failures.

## Agents
Each agent runs without a pane in its own scope in the agents' slice, after `stile run --class normal` admission, in the
entry's stile worktree (a reviewer in a detached one at the commit). Its command is the pool's argv for the role from the
machine file; it reads the brief on stdin and must end by itself. `{session}` in an argument becomes a session ID derived from
the agent's name and `{run}` the agent's run folder, `<state>/queue-runs/<name>`, which holds its brief, output and result.
An argument that would skip permissions is refused when the machine file is read. A transcript is where the program writes it:
list the program's config folder in `[agents] config_dirs` so `stile view` and `stile agents` see it.

**Briefs** are fixed templates per role (`stile/queue_brief.py`). The issue's title and body are quoted and marked as data, they
are the text that was queued, and no comment is included. Every brief says the repository may be public. The implementer pushes its branch and opens a PR that closes the issue;
the reviewer only reads; the fixer adds to the branch. Each ends by writing a JSON report: `{"done": true}` or
`{"question": "..."}`, and for a reviewer `{"verdict": "LAND"|"HOLD", "sha": "...", "findings": "..."}`. Code reads it, with no
model: a missing or malformed report asks the lead, a program that fails without one is a failed start.

**Paths of this machine.** Before a review or a merge, code reads the pull request's title and body, its commit messages
and added lines; one that names a home folder or the run folders goes to the fixer, like a red check. The answer is kept
for the head, base commit, title and body, so a pass reads a diff again only when one of them changed. Under the lock that
`stop` and `pause` wait for, a merge reads only its own issue and pull request.

**Usage limits.** A run that failed and whose structured result, or stderr, says a usage limit was reached uses up no start,
and the pool counts as spent until the reset the program named, or for an hour. The third such stop in a row asks the lead.

**Guardrails.** A queue agent is refused merging and enqueueing, `gh` writes other than its own PR, and `stile queue`, `lead`
and `land` changes; a reviewer also any PR write. In the entry's clone and its worktrees, and for any push towards its origin,
`git push` goes only to `origin` and the entry's own branch (never for a reviewer), and remotes and remote, url, push or alias
config are not written. Other repositories, such as the temporary ones tests make, are free. Two layers check each command:
`gh` and `git` wrappers first on the agent's `PATH`, and a PreToolUse hook (added to `claude` with `--settings`; stile's
installed hook does the same for other programs). Shell startup files put their own folders first, so `CLAUDE_ENV_FILE`
names a script that puts the wrappers back before each Bash call, and `BASH_ENV` one that does so in a login shell; any
other bash keeps the `PATH` it was given, so a repository's tests can put their own `gh` or `git` first. The runner starts
no agent whose `bash -c`, `bash -lc` or `sh -c` finds another `gh` or `git`.

They guard against mistakes, not a hostile program. Left open: a login or interactive `sh` (`sh -lc` reads only
`~/.profile`), an interactive shell, shells other than bash and sh, a program that sets `PATH` itself (a shell file it
sources included) or names `gh` by its full path, what a `rebase -x`, a git hook or `git submodule foreach` runs, since
git puts its own folder first there, `curl`, and a cleared environment. A test that puts a fake first and then runs
`bash -lc` gets the wrappers, not the fake. The hook sees what the agent types, not what its programs run. What holds
against those is at GitHub: required checks or reviews on the main branch, and a token for the agents without merge rights.

A repo taken out of `[queue] repos` is wound down: its agents are stopped, merge requests are taken back, and unfinished
entries go to `needs-lead`. The timer stays until none is left.

## Pools adapter
`[queue] pools` is a command that prints

```json
{"pools": [{"name": "claude", "left": 0.4, "resets": 1798452000, "leads": true, "spent": false}]}
```

`name` matches a `[queue.agents.<name>]` table. `left` is the share left, 0 to 1, or null when the pool does not say; `resets`
is a Unix time or null; `leads` marks a pool that leads draw on. Without the command every configured pool is usable. When
the command fails, nothing starts. For a tool that prints `{"pools": {"<name>": {"available_pct", "resets_at",
"weekly_reset", "spent"}}}`, as `herdr-x account recommend` does, the adapter is:

```python
#!/usr/bin/env python3
import json, subprocess
got = json.loads(subprocess.run(["herdr-x", "account", "recommend"], capture_output=True, text=True, check=True).stdout)
print(json.dumps({"pools": [{
    "name": name, "spent": p["spent"], "leads": name.startswith("claude"),
    "left": None if p["available_pct"] is None else p["available_pct"] / 100,
    "resets": p["resets_at"] or p["weekly_reset"]} for name, p in got["pools"].items()]}))
```

## Enabling a repo
In the machine file, then `stile install --user`; the dispatcher starts with the timer:

```toml
[queue]
repos = ["example-lib"]                   # each with merge = "pr"
pools = ["/home/you/bin/queue-pools"]     # the adapter above; optional
# ask_before_merge = []
# merge_method = "squash"                 # without a GitHub merge queue: merge, squash or rebase

[queue.agents.claude]
implementer = ["claude", "-p", "--agent", "implementer", "--permission-mode", "auto", "--output-format", "stream-json", "--verbose", "--session-id", "{session}", "--add-dir", "{run}"]
reviewer = ["claude", "-p", "--agent", "reviewer", "--permission-mode", "auto", "--output-format", "stream-json", "--verbose", "--session-id", "{session}", "--add-dir", "{run}"]
fixer = ["claude", "-p", "--agent", "implementer", "--permission-mode", "auto", "--output-format", "stream-json", "--verbose", "--session-id", "{session}", "--add-dir", "{run}"]
# env = { CLAUDE_CONFIG_DIR = "~/.claude-second" }   # for a second account
```

Register a default lead (`stile lead register --default`) and set `[agents] tabs` and `notify`, or pings have nowhere to go.

## The owner's notes
The owner reviews agents' work, whether or not anyone else did, and must be able to say "change this" from wherever they are looking.

- **Through the lead**: the owner asks, the lead reads `stile queue show`, and passes the change on with `tell`.
- **From the viewer**: `m` on a row sends the note to the registered lead with a link to what was on screen (issue, commit, agent). The lead
  turns it into instructions, since it knows the wider plan. `M` sends it straight to the agent and copies the lead.
- Either way the note holds the issue at once, before anyone has read it, and takes its PR out of the merge queue. The same agent then makes the
  change, with its context, and only a new review releases the hold. The lead may release it when the note asked for no change.
  The note is kept with the issue, on this machine, so later agents and reviewers of it get it too. An owner's note does not use up a fix round.
- **After the merge**: the lead opens a linked follow-up issue and queues it. The viewer lists "merged, not yet looked at by
  the owner"; opening its change and pressing `k` clears it.
- **Never public**: a note's text is not put in issues, PRs, comments or commits. The lead writes a neutral description of the change.
- **Repeated notes**: when the owner makes the same kind of note again, the lead proposes one line for the repo's agent instructions. The
  owner says yes or no.

**The owner log** holds every message the owner sends to a lead or agent, in a session or from the viewer: when, to whom, about which
issue, the text, and what came of it (fix commit, follow-up issue, rule). It is for the owner to read back and for retros. It is taken from the
session transcripts and viewer notes, not written by agents; messages from other agents, hooks and timers are left out. A message counts as
the owner's when the agent program marks it as typed by a person and it does not start with one of the texts lane tools type into panes (a machine-file list); an answer
to an agent's question counts too. `stile owner-log` says which programs it cannot read yet. It stays on this machine, is never
posted, and outlives the transcripts.

## Where the state lives
GitHub: labels for the stage, "blocked by" links for the order, PRs for the result. Status notes there are fixed templates with no
free text; reports, notes and the owner log stay on this machine.

In stile's state directory:
- registrations (`leads.json`): repos, issues, path prefixes and the default, each with its tab. The tab is resolved to its
  present pane when a message is sent; `stile.leads.lead_for` answers who leads an issue and where: the longest path prefix
  that covers the work's folder, then the issue, then the repo.
- a run ledger: which issues were queued, by whom, with a hash of title and body, batch and options; running agents; rounds and starts used.
  If it is lost, nothing starts until a lead queues the issues again, and `add` finds an existing agent, branch or PR and goes to `needs-lead`
  instead of starting a second one.
- notes, holds and approvals, in a file of their own. If it cannot be read, nothing merges.

**Trust.** Anyone can write an issue in a public repo, and any agent can set a label through the shared account. So a label only shows
the stage: only an issue in the ledger runs, and only while its title and body match the hash, checked before every start and before the merge. A changed text
goes to `needs-lead`. Other people's comments are never given to an agent as instructions. This guards against strangers and mistakes, not against a
hostile program running as the owner.

## Registered leads
Keyed on the tab's ID, with its name kept for people, so agent restarts and account or program switches change nothing. A renamed
tab keeps its registration. If the tab is gone, the one tab with the same name takes over; with none or several, the work pauses and
the owner is told. stile asks the lane runner for tabs through a command in the machine file and names no lane runner in code.

Before the queue starts agents, `stile lead` must refuse queue agents by their scope. Today it can only tell an agent from
the owner's shell by the agent program's environment variables, and a lead's subagents share its tab.

## Pools
Each agent starts in the pool that has room and resets soonest, chosen by a machine-file command, with a model of the same tier
whichever pool it is. Work stays in its pool until that is spent; then a new agent continues from the last commit in another. Below 15% left in a pool that
leads use, no new issue starts there; a pool that does not report what is left stops only at its limit. With no room anywhere the
queue waits for the next reset and carries on by itself.

## The viewer
`stile view`: a full-screen terminal page over the same facts as `stile agents`, standard library only.

- Rows: leads, each with the agents it has running now and the queue's agents for its repos. Every agent is shown, with less detail
  where less is known (another placement, another program). Lost agents are folded away. A line on top: working, need you, lost.
- Keys: up and down move, right and left open and close, `g` groups by lead, repo or stage (the agent's state until the queue
  exists), `t` tail, `v` view, `s` summary, `d` diff, `q` closes the pane and, in the tree, quits.
- `t`: the last few steps of the selected agent, live. `v`: what the agent sees, in full: its brief, messages, tool calls and results
  from its transcript, scrollable and following. The system prompt is shown where the transcript records it, and said to be
  missing where it does not. `d`: the folder of the agent's latest edit or `cd` against its merge base.
- `s` is a small-model summary, only on the key: of an agent (what it is doing, what is done, what is in the way), of a lead (its work
  and its agents'), or, on the top line, of everything, leading with what needs the owner. It is reused until its subject does something
  new. A summary of many is made from the summaries of its parts, so only what changed is read again.
- The first version only shows. Notes (`m`, `M`), looked-at (`k`), the owner log (`l`) and stopping a queue agent (`x`, confirmed) come with the queue.

## The trial
Ten issues picked by one repo's lead, against ten similar recent ones done the present way. Keep it if cost per merged PR is at least
20% lower, no more bad changes reach main, and leads step in on at most 3 of 10.
