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
| `stile queue step --dry-run` | what the dispatcher would do now for each issue, and why, from real reads and with no effects |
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
  holds file (the owner); after a day for a hold, blocker, place, slot or pool (the lead) and a disabled repo (the owner).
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

Built so far: the ledger, the commands, the decisions and the reads. Starting agents, labels, links, merging and pings are behind
`stile/queue_effects.py` and not switched on, so `step` runs only with `--dry-run`, and pools are not read.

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
