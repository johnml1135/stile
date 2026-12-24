"""Everything the queue does to the world. The decisions (queue_rules) never call it; commands and the dispatcher do.

`NotSwitchedOn` is what stile has now: it writes nothing, starts nothing, and says so.

The contract of the dispatcher that drives these, safe after a crash at any line:

1. One dispatcher at a time, under a lock of its own. Each step reads the ledger, gathers facts, plans, and saves
   `queue_rules.advance(entry, action, facts)` for EVERY action, waits included (the clocks live there). Each save is
   made under `queue_state.locked` after reading the ledger again; an entry a command changed meanwhile is left alone
   until the next step.
2. `start`: save the entry, which names the handle, BEFORE `start`, and hold `queue_state.locked` from that save until
   `start` returns, so `queue stop` cannot find no unit and then see the agent appear. `start` therefore returns as soon
   as the scope exists; admission is waited for by the process inside the scope, never by `start`. Then save the
   worktree. A crash in between leaves a handle with no unit and no report, which `agent` answers `failed`: one start is
   used, none is doubled.
3. `start` is idempotent per handle: called again it starts nothing and returns the existing worktree. The agent runs in
   the scope named `handle` with STILE_QUEUE_AGENT set to it.
4. `agent` tells "finished and gone" from "never started" by a report that the process running the agent writes to disk
   before its scope ends: unit running is `running`; no unit with a report is what the report says; no unit and no report
   is `failed`; anything it cannot tell is `unknown`. `done` only for a clean carry-on; an unsure report is `ask`. A
   reviewer's `done` carries Verdict(handle, sha reviewed, the entry.text given in its brief, land).
5. `stop` succeeds on an agent that finished or never started, and returns only when no unit of that name runs. Call it
   before saving an entry that drops or replaces its handle; when it raises, save `failed(entry, "stop", facts)` instead,
   which keeps the handle.
6. `merge`: take `queue_state.locked`, read again the entry, the marks, the issue text and the pull request's head, and
   run `decide` on them; go on only if it still answers `merge` with the same sha. Still under that lock, save `merge_sha`
   and `enqueued` BEFORE the call, so no request to GitHub is ever untracked, then call `merge`: a `queue stop` or a new
   hold cannot slip in between. With a merge queue use `enqueuePullRequest` with `expectedHeadOid`, else merge only if the
   head is the sha. NEVER arm auto-merge (`gh pr merge` does while checks are pending, and it outlives a hold). Return
   only once GitHub shows the pull request merged or in the queue; raise otherwise (the rules count it on the next step).
7. `update_branch`: save `updated_sha` AFTER it succeeds, so a failed or crashed update is asked for again (the expected
   head makes a repeat harmless). `dequeue`: take it out of the merge queue AND disable auto-merge; `disarm`: disable
   auto-merge. Both succeed when there is nothing to undo, return only once GitHub shows it undone, and are saved after
   success. When any of the three raises, save `failed(entry, kind, facts)`.
8. After each save, `due_ping(entry)` says who to tell and what: `lead` is `lead_for(..., path=worktree)`, and tell the
   owner when that lead has a problem. `ping` it, then save `pinged` = what, AFTER success: a crash pings twice rather
   than never. Also ping once when a batch is finished.
9. An agent's guardrails refuse `gh pr merge` and the enqueue mutation. The rules take back a request the queue did not
   make, but with green checks GitHub may merge it before the next step.
10. `label` after the save; labels and links are idempotent and never decide anything.
"""
from __future__ import annotations

from typing import Protocol

from .errors import Refused
from .queue_rules import Agent, Entry, Pool


class NotOn(Refused):
    pass


class Effects(Protocol):
    def label(self, repo: str, number: int, stage: str) -> None:
        """Set the issue's stage label (fixed names, no free text)."""

    def link(self, repo: str, number: int, blocker: int) -> None:
        """Add the GitHub "blocked by" link."""

    def existing(self, repo: str, number: int) -> str:
        """What this machine already has for the issue (an agent, a local branch or worktree), or ""."""

    def live(self, repo: str, number: int) -> tuple[str, ...]:
        """The handles of queue agents of the issue that run now, whatever the ledger says."""

    def pools(self) -> tuple[Pool, ...] | None:
        """The pools now; None when they cannot be read."""

    def start(self, entry: Entry, role: str, handle: str, pool: str) -> str:
        """Start the agent (contract 2 and 3); its worktree."""

    def agent(self, handle: str) -> Agent:
        """What became of the agent in that scope (contract 4)."""

    def stop(self, handle: str) -> None:
        """Stop it (contract 5). Its branch and worktree stay."""

    def merge(self, entry: Entry, sha: str) -> None:
        """Merge, or enter the merge queue, only if the head is `sha` (contract 6)."""

    def update_branch(self, entry: Entry, sha: str) -> None:
        """Bring the branch up to its base, only if the head is `sha`."""

    def dequeue(self, entry: Entry) -> None:
        """Take the pull request out of the merge queue and disarm auto-merge."""

    def disarm(self, entry: Entry) -> None:
        """Disable auto-merge."""

    def ping(self, entry: Entry, reason: str) -> None:
        """Tell the registered lead."""


class NotSwitchedOn:
    """Writes raise NotOn; reads answer "nothing" or "unknown"."""

    def _off(self, what: str):
        raise NotOn(f"{what} is not switched on yet")

    def label(self, repo, number, stage):
        self._off("writing labels")

    def link(self, repo, number, blocker):
        self._off('writing "blocked by" links')

    def existing(self, repo, number):
        return ""  # nothing was ever started

    def live(self, repo, number):
        return ()

    def pools(self):
        return None

    def start(self, entry, role, handle, pool):
        self._off("starting agents")

    def agent(self, handle):
        return Agent("unknown")

    def stop(self, handle):
        self._off("stopping agents")

    def merge(self, entry, sha):
        self._off("merging")

    def update_branch(self, entry, sha):
        self._off("updating branches")

    def dequeue(self, entry):
        self._off("leaving the merge queue")

    def disarm(self, entry):
        self._off("disarming auto-merge")

    def ping(self, entry, reason):
        self._off("pinging leads")
