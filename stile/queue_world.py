"""The effects of the queue on this machine and GitHub: `queue_effects.Effects`, whose docstring is the contract."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import replace

from . import agents, gitx, leads, queue_brief, queue_state, spawn, worktrees
from .agents import _write_json_atomic
from .errors import StileError
from .machine import Machine, Placement, PoolAgents
from .queue_agent import PACKAGE_ROOT, read_json
from .queue_github import GhReader, Reader
from .queue_rules import LEAK, Agent, Entry, Pool, Pull, Verdict
from .slices import AGENTS_SLICE
from .viewtext import one_line

LABEL = "stile:"
START_S = 15.0  # how long a new scope may take to appear
_RUNNING = {"active", "activating", "deactivating", "reloading"}
_GONE = {"inactive", "failed"}


def runs_dir(folder: str) -> str:
    return os.path.join(folder, "queue-runs")


def run_dir(folder: str, handle: str) -> str:
    return os.path.join(runs_dir(folder), handle.removesuffix(".scope"))


def session_of(handle: str) -> str:
    """The agent program's session ID, so its transcript can be found by the handle."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, handle))


class Systemd:
    """The scopes, through `systemctl --user`."""

    def _ctl(self, *args: str) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=120,
                                  check=False, stdin=subprocess.DEVNULL, **spawn.kw())
        except (OSError, subprocess.TimeoutExpired) as e:
            raise StileError(f"systemctl --user did not answer ({one_line(e, 100)})") from e

    def state(self, unit: str) -> str:
        """running, gone or unknown."""
        try:
            said = self._ctl("is-active", unit).stdout.strip()
        except StileError:
            return "unknown"
        return "running" if said in _RUNNING else "gone" if said in _GONE else "unknown"

    def stop(self, unit: str) -> None:
        self._ctl("stop", unit)

    def units(self, pattern: str) -> tuple[str, ...]:
        got = self._ctl("list-units", "--plain", "--no-legend", "--type=scope", pattern)
        if got.returncode:
            raise StileError(f"the running units were not listed: {one_line(got.stderr, 100)}")
        return tuple(line.split()[0] for line in got.stdout.splitlines() if line.strip())

    def spawn(self, unit: str, argv: list[str], log: str) -> None:
        """Start `argv` in the scope `unit` and return once the scope exists. It outlives this process."""
        command = ["systemd-run", "--user", "--scope", f"--slice={AGENTS_SLICE}", f"--unit={unit}", "--collect",
                   "--quiet", "--", *argv]
        with open(log, "ab") as out:
            child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True,
                                     env={**os.environ, "PYTHONPATH": PACKAGE_ROOT}, **spawn.kw())
        end = time.monotonic() + START_S
        while self.state(unit) != "running":
            if child.poll() is not None:
                if child.returncode:
                    raise StileError(f"the scope {unit} did not start; see {log}")
                return
            if time.monotonic() > end:
                child.kill()
                raise StileError(f"the scope {unit} did not appear in {START_S:g} s")
            time.sleep(0.05)


class World:
    def __init__(self, m: Machine, p: Placement, *, reader: Reader | None = None, folder: str | None = None,
                 system: Systemd | None = None, gh: Callable[..., object] | None = None):
        self.m, self.p = m, p
        gh_path = m.placements[p].gh or "gh"
        self.reader = reader or GhReader(gh_path)
        self.folder = folder or queue_state.state_dir(p)
        self.system = system or Systemd()
        api = GhReader(gh_path)
        self.api = gh or api._json  # `gh api <args>` as parsed JSON

    def _slug(self, repo: str) -> str:
        from .queue_cmd import slug
        return slug(self.m, repo)

    def _worktree(self, entry: Entry) -> str:
        root = self.m.repo(entry.repo).worktrees[self.p]
        return os.path.join(root, worktrees.worktree_name(entry.branch))

    # ---- GitHub's labels and links

    def label(self, repo: str, number: int, stage: str) -> None:
        base, want = f"repos/{self._slug(repo)}/issues/{number}/labels", LABEL + stage
        have = [x["name"] for x in self.api(f"{base}?per_page=100")]
        if want not in have:
            self.api("-X", "POST", base, "-f", f"labels[]={want}")
        for old in have:
            if old.startswith(LABEL) and old != want:
                self.api("-X", "DELETE", f"{base}/{old}")

    def link(self, repo: str, number: int, blocker: int) -> None:
        base = f"repos/{self._slug(repo)}/issues"
        have = self.api(f"{base}/{number}/dependencies/blocked_by?per_page=100")
        if not any(x["number"] == blocker for x in have):
            ident = self.api(f"{base}/{blocker}")["id"]
            self.api("-X", "POST", f"{base}/{number}/dependencies/blocked_by", "-F", f"issue_id={ident}")

    # ---- what is here already

    def live(self, repo: str, number: int) -> tuple[str, ...]:
        name = "".join(c if c.isalnum() else "_" for c in repo)
        return self.system.units(f"{leads.QUEUE_SCOPE}{name}-{number}-*.scope")

    def existing(self, repo: str, number: int) -> str:
        if found := self.live(repo, number):
            return f"the running agent {found[0]}"
        branch, facts = f"queue/issue-{number}", self.m.repo(repo)
        path = os.path.join(facts.worktrees[self.p], worktrees.worktree_name(branch))
        if os.path.exists(path):
            return f"the worktree {path}"
        clone = facts.clone(self.m, self.p)
        if os.path.isdir(clone) and worktrees._rev(self.m, self.p, clone, f"refs/heads/{branch}"):
            return f"the local branch {branch}"
        return ""

    def pools(self) -> tuple[Pool, ...] | None:
        cfg = self.m.queue
        names = [a.pool for a in cfg.agents]
        try:
            if not cfg.pools:
                found = tuple(Pool(n) for n in names)
            else:
                got = subprocess.run(cfg.pools, capture_output=True, text=True, timeout=60, check=True,
                                     stdin=subprocess.DEVNULL, **spawn.kw())
                found = tuple(p for p in (_pool(x) for x in json.loads(got.stdout)["pools"]) if p.name in names)
            spent = queue_state.spent_pools(self.folder, time.time())
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, StileError):
            return None
        return tuple(replace(p, spent=True, resets=spent[p.name]) if p.name in spent else p for p in found)

    # ---- agents

    def _commands(self, pool: str) -> PoolAgents:
        for a in self.m.queue.agents:
            if a.pool == pool:
                return a
        raise StileError(f"the machine file has no [queue.agents.{pool}] table")

    def start(self, entry: Entry, role: str, handle: str, pool: str) -> str:
        folder, path = run_dir(self.folder, handle), self._worktree(entry)
        if os.path.exists(os.path.join(folder, "spec.json")):
            return path
        cfg, slug = self._commands(pool), self._slug(entry.repo)
        issues = self.reader.issues(slug, entry.numbers)
        from .queue_cmd import text_hash
        if text_hash([issues[n] for n in entry.numbers]) != entry.text:
            raise StileError(f"the title or body of {entry.key} is not the queued text")
        os.makedirs(folder, mode=0o700, exist_ok=True)
        findings = os.path.join(runs_dir(self.folder), f"findings-{entry.repo}-{entry.numbers[0]}-{entry.batch}.md")
        report = os.path.join(folder, "report.json")
        main = self.m.repo(entry.repo).main
        found = ""
        if role == "fixer" and entry.verdict is not None and not entry.verdict.land and os.path.exists(findings):
            with open(findings, encoding="utf-8") as f:
                found = f.read()
        brief = queue_brief.build(role, slug=slug, issues=[issues[n] for n in entry.numbers], branch=entry.branch,
                                  main=main, report=report, sha=entry.start_sha,
                                  reason=entry.reason if role == "fixer" else "", findings=found)
        with open(os.path.join(folder, "brief.txt"), "w", encoding="utf-8") as f:
            f.write(brief)
        argv = [a.replace("{session}", session_of(handle)).replace("{run}", folder) for a in role_argv(cfg, role)]
        _write_json_atomic(os.path.join(folder, "spec.json"), {
            "handle": handle, "role": role, "repo": entry.repo, "branch": entry.branch, "main": main, "worktree": path,
            "sha": entry.start_sha, "pr": entry.pr, "text": entry.text, "report": report, "findings": findings, "pool": pool,
            "argv": argv, "env": dict(cfg.env), "scoped": True}, mode=0o600)
        self.system.spawn(handle, [sys.executable, "-m", "stile.queue_agent", folder],
                          os.path.join(folder, "runner.log"))
        return path

    def agent(self, handle: str) -> Agent:
        state = self.system.state(handle)
        if state != "gone":
            return Agent("running" if state == "running" else "unknown", handle=handle)
        path = os.path.join(run_dir(self.folder, handle), "result.json")
        try:
            got = read_json(path)
            v = got["verdict"]
            return Agent(got["state"], got["note"], v and Verdict(v["agent"], v["sha"], v["text"], v["land"]), handle)
        except FileNotFoundError:
            return Agent("failed", "it ended without a result", handle=handle)
        except (OSError, ValueError, KeyError, TypeError) as e:
            return Agent("ask", f"the agent's result cannot be read ({one_line(e, 100)})", handle=handle)

    def stop(self, handle: str) -> None:
        self.system.stop(handle)
        if self.system.state(handle) != "gone":
            raise StileError(f"the agent's scope {handle} still runs")

    # ---- the pull request

    def leak(self, entry: Entry, pull: Pull) -> str:
        """The answer is kept in `queue-leaks.json`, so the diff is read once for each head, base, title and body."""
        homes = {os.path.expanduser("~"), self.folder, *(os.path.expanduser(dict(a.env).get("HOME", "~"))
                                                         for a in self.m.queue.agents)}
        pattern = "(?:" + "|".join(re.escape(h.rstrip("/")) for h in sorted(homes)) + r")(?![\w-])"
        said = json.dumps([pull.title, pull.body, pattern])
        seen = [pull.number, pull.head, pull.base_sha, hashlib.sha256(said.encode()).hexdigest()]
        path = os.path.join(self.folder, "queue-leaks.json")
        if (got := _kept(path).get(entry.key)) and got[:-1] == seen:
            return got[-1]
        facts = self.m.repo(entry.repo)
        clone = facts.clone(self.m, self.p)
        try:
            base, head = f"refs/remotes/origin/{facts.main}", pull.head
            gitx.run_git(self.m, self.p, clone, "fetch", "origin", f"+refs/heads/{facts.main}:{base}",
                         f"+refs/heads/{entry.branch}:refs/remotes/origin/{entry.branch}")
            found = [pull.title, pull.body, gitx.run_git(self.m, self.p, clone, "log", "--format=%B", f"{base}..{head}").out]
            diff = gitx.run_git(self.m, self.p, clone, "diff", "--no-ext-diff", "--text", f"{base}...{head}").out
        except StileError as e:
            raise StileError(f"the text of pull request #{pull.number} was not read ({one_line(e, 100)})") from e
        found += [line[1:] for line in diff.splitlines() if line.startswith("+")]
        paths = re.compile(pattern)
        answer = LEAK if any(paths.search(t) for t in found) else ""
        os.makedirs(self.folder, mode=0o700, exist_ok=True)
        _write_json_atomic(path, {**_kept(path), entry.key: [*seen, answer]}, mode=0o600)
        return answer

    def _query(self, query: str) -> dict:
        got = self.api("graphql", "-f", f"query={query}")
        if got.get("errors"):
            raise StileError(f"GitHub refused: {one_line(json.dumps(got['errors']), 300)}")
        return got["data"]

    def _pull(self, entry: Entry) -> tuple[dict, bool]:
        """(the pull request now, its base has a merge queue)."""
        owner, name = self._slug(entry.repo).split("/", 1)
        main = self.m.repo(entry.repo).main
        got = self._query(
            f"query{{repository(owner:{json.dumps(owner)},name:{json.dumps(name)}){{mergeQueue(branch:{json.dumps(main)})"
            f"{{id}} pullRequest(number:{int(entry.pr or 0)}){{id state headRefOid isInMergeQueue "
            "autoMergeRequest{enabledAt}}}}")["repository"]
        return got["pullRequest"], got["mergeQueue"] is not None

    def _mutate(self, name: str, fields: str) -> None:
        self._query(f"mutation{{{name}(input:{{{fields}}}){{clientMutationId}}}}")

    def merge(self, entry: Entry, sha: str) -> None:
        pull, queued = self._pull(entry)
        if pull["headRefOid"] != sha:
            raise StileError(f"the head of {entry.key} is no longer {sha[:12]}")
        if queued:
            self._mutate("enqueuePullRequest",
                         f"pullRequestId:{json.dumps(pull['id'])},expectedHeadOid:{json.dumps(sha)}")
        else:
            self.api("-X", "PUT", f"repos/{self._slug(entry.repo)}/pulls/{entry.pr}/merge", "-f", f"sha={sha}",
                     "-f", f"merge_method={self.m.queue.merge_method}")
        after, _ = self._pull(entry)
        if not (after["state"] == "MERGED" or after["isInMergeQueue"]):
            raise StileError(f"GitHub shows {entry.key} neither merged nor in the merge queue")

    def update_branch(self, entry: Entry, sha: str) -> None:
        self.api("-X", "PUT", f"repos/{self._slug(entry.repo)}/pulls/{entry.pr}/update-branch",
                 "-f", f"expected_head_sha={sha}")

    def dequeue(self, entry: Entry) -> None:
        pull, _ = self._pull(entry)
        if pull["isInMergeQueue"]:
            self._mutate("dequeuePullRequest", f"id:{json.dumps(pull['id'])}")
        self.disarm(entry)
        if self._pull(entry)[0]["isInMergeQueue"]:
            raise StileError(f"{entry.key} is still in the merge queue")

    def disarm(self, entry: Entry) -> None:
        pull, _ = self._pull(entry)
        if pull["autoMergeRequest"] is not None:
            self._mutate("disablePullRequestAutoMerge", f"pullRequestId:{json.dumps(pull['id'])}")
            if self._pull(entry)[0]["autoMergeRequest"] is not None:
                raise StileError(f"auto-merge is still armed on {entry.key}")

    # ---- people

    def ping(self, entry: Entry | None, who: str, text: str) -> None:
        """Tell the registered lead, or the owner's default lead when `who` is the owner or the lead cannot be
        reached."""
        directory = leads.Directory(self.m, self.p, persist=True)
        lead = None
        if who == "lead" and entry is not None:
            lead = directory.for_issue(entry.repo, entry.numbers[0], entry.worktree or None)
        if lead is None or lead.problem or not lead.pane:
            if lead is not None:
                text = f"{text} (its lead {lead.name!r} cannot be reached: {lead.problem})"
            lead = directory.default()
        if lead is None or lead.problem or not lead.pane:
            raise StileError("nobody to tell: register a default lead (`stile lead register --default`)")
        if not self.m.agents.notify:
            raise StileError("nobody to tell: the machine file has no [agents] notify command")
        if why := agents._run_notify(agents._argv(self.m.agents.notify, lead.pane, text)):
            raise StileError(f"telling {lead.name!r} failed: {why}")


def _kept(path: str) -> dict:
    """The leak answers already found; an unreadable file only means they are found again."""
    try:
        got = read_json(path)
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def role_argv(cfg: PoolAgents, role: str) -> tuple[str, ...]:
    return {"implementer": cfg.implementer, "reviewer": cfg.reviewer, "fixer": cfg.fixer}[role]


def _pool(x: dict) -> Pool:
    """One pool as the machine file's command prints it: {name, left?, resets?, leads?, spent?}."""
    left, resets = x.get("left"), x.get("resets")
    if not (isinstance(x["name"], str) and all(v is None or isinstance(v, (int, float)) for v in (left, resets))):
        raise ValueError("a pool is not {name, left, resets, leads, spent}")
    return Pool(x["name"], left, resets, bool(x.get("leads")), bool(x.get("spent")))
