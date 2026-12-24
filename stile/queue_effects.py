"""Everything the queue does to the world. The decisions (queue_rules) never call it; commands and the dispatcher do.

`NotSwitchedOn` is what stile has now: it writes nothing, starts nothing, and says so."""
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

    def pools(self) -> tuple[Pool, ...] | None:
        """The pools now; None when they cannot be read."""

    def start(self, entry: Entry, role: str, handle: str, pool: str) -> str:
        """Start the agent in the scope `handle`, through admission, with STILE_QUEUE_AGENT=handle; its worktree."""

    def agent(self, handle: str) -> Agent:
        """What became of the agent in that scope. No such agent is `failed`; unsure is `unknown`."""

    def stop(self, handle: str) -> None:
        """Stop it and return only when it is gone. Its branch and worktree stay."""

    def merge(self, entry: Entry, sha: str) -> None:
        """Merge, or enter the merge queue, only if the head is `sha` (--match-head-commit)."""

    def update_branch(self, entry: Entry, sha: str) -> None:
        """Bring the branch up to its base, only if the head is `sha`."""

    def dequeue(self, entry: Entry) -> None:
        """Take the pull request out of the merge queue."""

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

    def ping(self, entry, reason):
        self._off("pinging leads")
