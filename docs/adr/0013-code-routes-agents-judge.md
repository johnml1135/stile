# 0013. Code routes queued issues; agents only do and judge the work

Status: accepted, by the owner 2026-12-23.

## Context
Leads were agents that also passed work from implementer to reviewer to merge. About half of their cost was turns started by an agent's
report or a finished command. Existing issue-driven runners start an agent per issue, but leave review and merge to the agent's
prompt, have no lead to call, and would bypass stile's worktrees and admission.

## Decision
- stile gets a queue. Code owns every step it can check; a model is asked only where a report must be understood, and may only
  carry on, retry or ask the lead.
- GitHub is the store for stage, order and result. stile keeps what GitHub cannot be trusted with or does not know: which tab leads what,
  which issues were really queued (every agent shares one GitHub account, so a label proves nothing), running agents and limits used.
- The owner's notes go to the lead first, with the same agent doing the change, so that lead and owner never disagree about the plan.
- A registration is keyed on the lane's tab, not the session, account or program, all of which change under a running lead.
- An independent review stays mandatory; the lead's approval before merge is opt-in per issue.
- The lane runner, the pool picker and the agent programs are reached through machine-file commands; stile names none in code.

Considered: adopting an existing runner (no review or merge steps, no lead, bypasses admission); a full local database (two truths to
reconcile); leads keep routing (what we pay for now).

## Consequences
- stile starts agents, which it did not do before, so a bug can now spend quota: caps per repo, per machine and per issue bound it.
- The queue needs GitHub; without it nothing new starts and running agents finish.
- `[agents] owners` in the machine file goes away once registrations exist.
