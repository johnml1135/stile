"""What the queue reads from GitHub. Reads only: GraphQL queries and REST GETs through `gh api`.

A call that gets no answer, or one that is not complete, raises `ReadFailed`; the caller then knows nothing and starts and
merges nothing. A call GitHub answers with a refusal, a write included, raises `GitHubRefused` with GitHub's message."""
from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import Protocol
from urllib.parse import quote

from . import spawn
from .errors import Refused, StileError
from .queue_rules import Check, Pull
from .viewtext import one_line

BATCH = 25
MAX_CHECK_PAGES = 5


class ReadFailed(StileError):
    kind = "unreachable"
    exit_code = 5


class GitHubRefused(Refused):
    pass


@dataclass(frozen=True, slots=True)
class BlockedBy:
    slug: str  # owner/name
    number: int
    open: bool
    merged: bool  # a pull request that closes it has merged

    @property
    def ref(self) -> str:
        return f"{self.slug}#{self.number}"


@dataclass(frozen=True, slots=True)
class Issue:
    number: int
    title: str
    body: str
    open: bool
    merged: bool = False
    open_pulls: tuple[int, ...] = ()  # open pull requests that would close it
    blockers: tuple[BlockedBy, ...] = ()


@dataclass(frozen=True, slots=True)
class Want:
    key: str
    number: int | None  # the pull request, once known
    branch: str
    past: int = 0  # a closed or merged pull request on the branch counts only with a higher number


class Reader(Protocol):
    def issues(self, slug: str, numbers: Sequence[int]) -> dict[int, Issue]: ...

    def pulls(self, slug: str, wants: Sequence[Want]) -> dict[str, Pull | None]: ...

    def branch_exists(self, slug: str, branch: str) -> bool: ...

    def last_pull(self, slug: str, branch: str) -> int:
        """The highest number of a pull request, open or not, from this repository's branch; 0 for none."""


# ---------------------------------------------------------------- checks

def _context_state(c: dict) -> str:
    if c.get("__typename") == "CheckRun":
        if c.get("status") != "COMPLETED" or c.get("conclusion") in (None, "STALE"):
            return "pending"
        return {"SUCCESS": "green", "SKIPPED": "skipped", "NEUTRAL": "skipped"}.get(c["conclusion"], "red")
    return {"SUCCESS": "green", "PENDING": "pending", "EXPECTED": "pending"}.get(c.get("state"), "red")


def _suite(c: dict) -> tuple[tuple, int]:
    """(which workflow and event a run belongs to, its check suite)."""
    suite = c.get("checkSuite") or {}
    run = suite.get("workflowRun") or {}
    key = (c.get("__typename"), (suite.get("app") or {}).get("databaseId"),
           (run.get("workflow") or {}).get("id"), run.get("event"))
    return key, suite.get("databaseId") or 0


def _latest(runs: Sequence[dict]) -> list[dict]:
    """The runs that count: every job of the newest check suite of each workflow and event, so a suite that was cancelled
    or replaced is not judged and one failure among the jobs of a name is. Commit statuses come one per context."""
    groups: dict[object, dict[int, list[dict]]] = {}
    for c in runs:
        key, suite = _suite(c)
        groups.setdefault(key, {}).setdefault(suite, []).append(c)
    return [c for suites in groups.values() for c in suites[max(suites)]]


def check_states(required: Sequence[tuple[str, int | None]], contexts: Sequence[dict]) -> tuple[Check, ...]:
    """Each required check against what is registered for the commit: missing when nothing is; green only when the
    newest suite of every workflow with that name (and app, when one is required) succeeded, and no newer suite of
    that workflow still runs: it has not created its job of the name yet."""
    unfinished: dict[tuple, int] = {}
    for c in contexts:
        if _context_state(c) == "pending":
            key, suite = _suite(c)
            unfinished[key] = max(unfinished.get(key, 0), suite)
    out = []
    for name, app in required:
        latest = _latest([
            c for c in contexts if (c.get("name") or c.get("context")) == name
            and (app is None or ((c.get("checkSuite") or {}).get("app") or {}).get("databaseId") == app)])
        found = [_context_state(c) for c in latest]
        if any(unfinished.get(_suite(c)[0], 0) > _suite(c)[1] for c in latest):
            found.append("pending")
        state = next((s for s in ("red", "pending", "skipped", "green") if s in found), "missing")
        out.append(Check(name, state))
    return tuple(out)


def required_names(branch: dict, rules: list) -> tuple[tuple[str, int | None], ...]:
    """The required status checks of a base branch, from its protection and from the rulesets that cover it."""
    out: set[tuple[str, int | None]] = set()
    if branch.get("protected"):
        rsc = (branch.get("protection") or {}).get("required_status_checks")
        if rsc is None:
            raise ReadFailed("the branch is protected but its required checks were not given")
        if rsc.get("enforcement_level") != "off":
            listed = rsc.get("checks") or [{"context": c} for c in rsc.get("contexts") or ()]
            out.update((c["context"], c.get("app_id") if (c.get("app_id") or 0) > 0 else None) for c in listed)
    for rule in rules:
        if rule.get("type") == "required_status_checks":
            out.update((c["context"], c.get("integration_id"))
                       for c in rule["parameters"]["required_status_checks"])
    return tuple(sorted(out, key=lambda c: (c[0], c[1] or 0)))


# ---------------------------------------------------------------- gh

def run_gh(argv: list[str]) -> str:
    try:
        r = subprocess.run(argv, capture_output=True, timeout=60, stdin=subprocess.DEVNULL, **spawn.kw())
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ReadFailed(f"gh did not answer ({one_line(e, 200)})") from e
    if r.returncode:
        err = r.stderr.decode("utf-8", "replace")
        if said := _refusal(r.stdout.decode("utf-8", "replace"), err):
            raise GitHubRefused(f"GitHub refused: {one_line(said, 200)}")
        raise ReadFailed(f"gh api failed: {one_line(err, 200)}")
    return r.stdout.decode("utf-8", "replace")


def _refusal(out: str, err: str) -> str:
    """GitHub's words when it answered and said no (HTTP 4xx, or a GraphQL error); "" when it did not answer."""
    try:
        got = json.loads(out)
    except ValueError:
        got = None
    got = got if isinstance(got, dict) else {}
    status = re.search(r"\(HTTP 4\d\d\)", err)
    if not status and re.search(r"\(HTTP \d{3}\)", err):
        return ""  # a server error
    errors = got.get("errors") if isinstance(got.get("errors"), list) else []
    said = [str(e.get("message") or "") if isinstance(e, dict) else str(e) for e in errors]
    if status:
        said.insert(0, str(got.get("message") or err))
    return "; ".join(dict.fromkeys(x for x in said if x)) + (f" {status.group(0)}" if status else "")


_PULL = ("number state title body headRefName headRefOid baseRefName baseRefOid isCrossRepository isInMergeQueue mergeable isDraft "
         "autoMergeRequest{enabledAt} latestOpinionatedReviews(first:50,writersOnly:true){pageInfo{hasNextPage} "
         "nodes{state author{__typename login}}}")
_CONTEXTS = ("pageInfo{hasNextPage endCursor} nodes{__typename ... on CheckRun{name status conclusion "
             "checkSuite{databaseId app{databaseId} workflowRun{event workflow{id}}}} ... on StatusContext{context state}}")


def _complete(connection: dict, what: str) -> list:
    if connection["pageInfo"]["hasNextPage"]:
        raise ReadFailed(f"more {what} than one read holds")
    return connection["nodes"]


class GhReader:
    def __init__(self, gh: str, run: Callable[[list[str]], str] = run_gh):
        self.gh, self.run = gh, run

    def _json(self, *args: str):
        try:
            return json.loads(self.run([self.gh, "api", *args]))
        except ValueError as e:
            raise ReadFailed(f"gh api gave no JSON ({one_line(e, 100)})") from e

    def _repo(self, slug: str, body: str) -> dict:
        owner, name = slug.split("/", 1)
        query = f"query{{repository(owner:{json.dumps(owner)},name:{json.dumps(name)}){{{body}}}}}"
        got = self._json("graphql", "-f", f"query={query}")
        if not isinstance(got, dict) or got.get("errors") or not (got.get("data") or {}).get("repository"):
            raise ReadFailed(f"GitHub did not answer for {slug}")
        return got["data"]["repository"]

    def issues(self, slug, numbers):
        out: dict[int, Issue] = {}
        closers = "closedByPullRequestsReferences(first:30,includeClosedPrs:true){pageInfo{hasNextPage} nodes{number state}}"
        fields = (f"number title body state {closers} blockedBy(first:30){{pageInfo{{hasNextPage}} "
                  f"nodes{{number state repository{{nameWithOwner}} {closers}}}}}")
        todo = sorted(set(numbers))
        try:
            for i in range(0, len(todo), BATCH):
                got = self._repo(slug, " ".join(f"i{n}:issue(number:{int(n)}){{{fields}}}" for n in todo[i:i + BATCH]))
                for n in todo[i:i + BATCH]:
                    x = got[f"i{n}"]
                    pulls = _complete(x["closedByPullRequestsReferences"], "closing pull requests")
                    out[n] = Issue(
                        n, x["title"], x["body"], x["state"] == "OPEN", any(p["state"] == "MERGED" for p in pulls),
                        tuple(p["number"] for p in pulls if p["state"] == "OPEN"),
                        tuple(BlockedBy(b["repository"]["nameWithOwner"], b["number"], b["state"] == "OPEN",
                                        any(p["state"] == "MERGED" for p in
                                            _complete(b["closedByPullRequestsReferences"], "closing pull requests")))
                              for b in _complete(x["blockedBy"], "blockers")))
        except (KeyError, TypeError) as e:
            raise ReadFailed(f"GitHub's answer for {slug} is incomplete ({one_line(e, 100)})") from e
        return out

    def pulls(self, slug, wants):
        out: dict[str, Pull | None] = {}
        bases: dict[str, tuple] = {}
        try:
            for i in range(0, len(wants), BATCH):
                chunk = wants[i:i + BATCH]
                got = self._repo(slug, " ".join(
                    f"p{k}:pullRequest(number:{int(w.number)}){{{_PULL}}}" if w.number else
                    f"p{k}:pullRequests(headRefName:{json.dumps(w.branch)},first:20,"
                    f"orderBy:{{field:CREATED_AT,direction:DESC}}){{nodes{{{_PULL}}}}}"
                    for k, w in enumerate(chunk)))
                for k, w in enumerate(chunk):
                    node = got[f"p{k}"] if w.number else _pick(got[f"p{k}"]["nodes"], w.past)
                    out[w.key] = node and self._pull(slug, node, bases)
        except (KeyError, TypeError, AttributeError) as e:
            raise ReadFailed(f"GitHub's answer for {slug} is incomplete ({one_line(e, 100)})") from e
        return out

    def _pull(self, slug: str, x: dict, bases: dict) -> Pull:
        pull = Pull(x["number"], x["headRefOid"], {"OPEN": "open", "MERGED": "merged"}.get(x["state"], "closed"),
                    {"CONFLICTING": True, "MERGEABLE": False}.get(x["mergeable"]), in_queue=x["isInMergeQueue"],
                    base=x["baseRefName"], title=x["title"], body=x["body"] or "",
                    base_sha=x["baseRefOid"] or "", draft=x["isDraft"], auto=x["autoMergeRequest"] is not None,
                    objectors=tuple(sorted(
                        r["author"]["login"] for r in _complete(x["latestOpinionatedReviews"], "reviews")
                        if r["state"] == "CHANGES_REQUESTED" and (r["author"] or {}).get("__typename") == "User")))
        if pull.state != "open":
            return pull
        base = x["baseRefName"]
        if base not in bases:
            path = quote(base, safe="/")
            rules = self._json(f"repos/{slug}/rules/branches/{path}?per_page=100")
            if not isinstance(rules, list) or len(rules) >= 100:
                raise ReadFailed(f"the rules of {base} were not read")
            required = required_names(self._json(f"repos/{slug}/branches/{path}"), rules)
            queue = self._repo(slug, f"mergeQueue(branch:{json.dumps(base)}){{id}}")["mergeQueue"] is not None
            bases[base] = required, queue
        required, queue = bases[base]
        behind = self._json(f"repos/{slug}/compare/{quote(base, safe='/')}...{pull.head}?per_page=1")["behind_by"]
        checks = check_states(required, self._contexts(slug, pull.head)) if required else ()
        return replace(pull, merge_queue=queue, behind=behind > 0, checks=checks)

    def _contexts(self, slug: str, sha: str) -> list:
        out, after = [], ""
        for _ in range(MAX_CHECK_PAGES):
            commit = self._repo(slug, f"object(oid:{json.dumps(sha)}){{... on Commit{{statusCheckRollup{{contexts("
                                      f"first:100{after}){{{_CONTEXTS}}}}}}}}}")["object"]
            rollup = commit["statusCheckRollup"]
            if rollup is None:  # nothing is registered for the commit: every required check is missing
                return out
            out += rollup["contexts"]["nodes"]
            page = rollup["contexts"]["pageInfo"]
            if not page["hasNextPage"]:
                return out
            after = f",after:{json.dumps(page['endCursor'])}"
        raise ReadFailed(f"{sha[:12]} has more checks than stile reads")

    def last_pull(self, slug, branch):
        try:
            nodes = self._repo(slug, f"pullRequests(headRefName:{json.dumps(branch)},first:20,"
                                     "orderBy:{field:CREATED_AT,direction:DESC}){nodes{number isCrossRepository}}"
                               )["pullRequests"]["nodes"]
            return max((n["number"] for n in nodes if not n["isCrossRepository"]), default=0)
        except (KeyError, TypeError) as e:
            raise ReadFailed(f"GitHub's answer for {slug} is incomplete ({one_line(e, 100)})") from e

    def branch_exists(self, slug, branch):
        refs = self._json(f"repos/{slug}/git/matching-refs/heads/{quote(branch, safe='/')}")
        if not isinstance(refs, list):
            raise ReadFailed("the branches were not listed")
        return any(r.get("ref") == f"refs/heads/{branch}" for r in refs)


def _pick(nodes: list, past: int) -> dict | None:
    """The pull request of a queue branch: the newest open one of this repository, else the newest one opened after the
    issue was queued. Numbers, not clocks: this machine's time may differ from GitHub's."""
    own = [n for n in nodes if not n["isCrossRepository"]]
    return next((n for n in own if n["state"] == "OPEN"), None) or next(
        (n for n in own if n["number"] > past), None)
