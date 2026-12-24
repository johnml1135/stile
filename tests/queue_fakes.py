"""Fakes for the queue's two outside parts: GitHub (reads) and the effects (writes are only recorded)."""
from __future__ import annotations

from stile.errors import Refused
from stile.queue_github import Issue, ReadFailed
from stile.queue_rules import Agent


class FakeReader:
    def __init__(self):
        self.fail = False
        self.numbers: dict[tuple[str, int], Issue] = {}
        self.pull_of: dict[str, object] = {}  # branch -> Pull
        self.branches: set[str] = set()
        self.last: dict[str, int] = {}
        self.calls: list[str] = []

    def issue(self, slug, number, title="t", body="b", open=True, **more):
        self.numbers[slug, number] = Issue(number, title, body, open, **more)

    def _call(self, what):
        self.calls.append(what)
        if self.fail:
            raise ReadFailed("no network")

    def issues(self, slug, numbers):
        self._call(f"issues {slug}")
        try:
            return {n: self.numbers[slug, n] for n in numbers}
        except KeyError as e:
            raise ReadFailed(f"no issue {e}") from e

    def pulls(self, slug, wants):
        self._call(f"pulls {slug}")
        return {w.key: self.pull_of.get(w.branch) for w in wants}

    def last_pull(self, slug, branch):
        self._call(f"last {slug}")
        return self.last.get(branch, 0)

    def branch_exists(self, slug, branch):
        self._call(f"branch {slug}")
        return branch in self.branches


class FakeEffects:
    def __init__(self, on: bool = True):
        self.on, self.writes, self.agents, self.found, self.pool_list = on, [], {}, "", None
        self.running: tuple[str, ...] = ()

    def _write(self, *what):
        if not self.on:
            raise Refused(f"{what[0]} is not switched on yet")
        self.writes.append(what)

    def leak(self, entry, pull):
        return ""

    def label(self, repo, number, stage):
        self._write("label", repo, number, stage)

    def link(self, repo, number, blocker):
        self._write("link", repo, number, blocker)

    def existing(self, repo, number):
        return self.found

    def live(self, repo, number):
        return self.running

    def pools(self):
        return self.pool_list

    def agent(self, handle):
        return self.agents.get(handle, Agent("unknown"))

    def stop(self, handle):
        self._write("stop", handle)
