# The queue and the viewer

Design, agreed with the owner 2026-12-23. Terms: [GLOSSARY.md](../GLOSSARY.md). Why it is built this way: [ADR 0013](adr/0013-code-routes-agents-judge.md).
Built in this order, one reviewed PR each: viewer, registered leads and queue, a ten-issue trial, steering from the viewer.

## What it does
A lead names GitHub issues. stile starts the agents that implement, review, fix and merge them, and calls the lead only for a decision.

| Command | Does |
|---|---|
| `stile lead register <repo>[#issue]` | this tab answers for the repo, or for one issue (an issue wins over its repo); `unregister`, `list` |
| `stile queue add <repo> 101 102 then 104` | queues a batch: 101 and 102 together, 104 after both have merged. `--one-pr`: one implementer and one PR. `--ask-before-merge` |
| `stile queue status [<repo>\|<issue>]` | stage, agent, pool, PR, what it waits for |
| `stile queue summary <issue>`, `diff <issue>`, `watch <issue>` | last reports; the code change; the live transcript |
| `stile queue tell <issue> "<text>"` | the agent reads it at its next step |
| `stile queue stop <issue>` | stops the agent now and keeps its branch |

## Stages
`queued → implementing → reviewing → (fixing → reviewing, at most two rounds) → merging → done`, or `needs-lead` from any of them.
Code decides every transition it can check: exit codes, required checks, the review verdict, the merge. A small model reads an
agent's report only to choose carry on, retry or ask the lead; unsure means ask.

- **Merge**: every required check green and an independent review of that exact commit says so. `--ask-before-merge` waits for the lead.
- **Order**: issues run in parallel unless a GitHub "blocked by" link says otherwise; a blocker counts as done when its PR has merged.
  At most 3 at once per repo. A PR in the merge queue frees its place. A stuck issue is set aside; only issues blocked by it wait.
- **Ping** the lead only when: the review still objects after two rounds; the agent has a question or disputes the issue; the PR fails
  twice in the merge queue; it waits for approval to merge; the batch is finished (one summary). Unanswered for an hour: `status`
  shows it as waiting for the owner.

## Where the state lives
GitHub: labels for the stage, "blocked by" links for the order, PRs for the result. Only short status notes are posted; full
reports stay on this machine. Registrations are the one local store, in stile's state directory; they replace `[agents] owners`.

**Trust.** Anyone can write an issue in a public repo. A queued label counts only when the owner's GitHub account applied it. An
issue text edited by someone else after that goes to `needs-lead`, and other people's comments are never given to an agent as instructions.

## Registered leads
Keyed on the tab's ID, with its name kept for people, so agent restarts and account or program switches change nothing. A renamed
tab keeps its registration. If the tab is gone, the one tab with the same name takes over; with none or several, the work pauses and
the owner is told. stile asks the lane runner for tabs through a command in the machine file and names no lane runner in code.

## Pools
Each agent starts in the pool that has room and resets soonest, chosen by a machine-file command, with a model of the same tier
whichever pool it is. Work stays in its pool until that is spent; then a new agent continues from the last commit in another. Below 15% left in a pool that
leads use, no new issue starts there; a pool that does not report what is left stops only at its limit. With no room anywhere the
queue waits for the next reset and carries on by itself.

## The viewer
`stile view`: a full-screen terminal page over the same facts as `stile agents`, standard library only.

- Rows: leads, each with the agents it has running now and the queue's agents for its repos. Every agent is shown, with less detail
  where less is known (another placement, another program). Lost agents are folded away. A line on top: working, need you, lost.
- Keys: up and down move, right and left open and close, `g` groups by lead, repo or stage, `t` tail, `v` view, `s` summary, `d` diff, `q` quit.
- `t`: the last few steps of the selected agent, live. `v`: what the agent sees, in full: its brief, messages, tool calls and results
  from its transcript, scrollable and following; what the transcript does not hold (the system prompt) is said to be missing.
- `s` is a small-model summary, only on the key: of an agent (what it is doing, what is done, what is in the way), of a lead (its work
  and its agents'), or, on the top line, of everything, leading with what needs the owner. It is reused until its subject does something
  new. A summary of many is made from the summaries of its parts, so only what changed is read again.
- It only shows. Messaging (`m`) and stopping a queue agent (`x`, confirmed) come after the trial.

## The trial
Ten issues picked by one repo's lead, against ten similar recent ones done the present way. Keep it if cost per merged PR is at least
20% lower, no more bad changes reach main, and leads step in on at most 3 of 10.
