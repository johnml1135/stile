"""What the dispatcher does next, decided from facts (docs/queue.md, "Stages", "Where the state lives", "Pools").

Pure: no file, process, network or clock is read here. `plan` takes the ledger entries and one `Facts` per entry and
answers one `Action` each; `advance` is the entry as it is once an action has been carried out. A fact that could not be
learned is None (or `Facts.unknown`) and never leads to a start or a merge."""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace

QUEUED, IMPLEMENTING, REVIEWING, FIXING, MERGING, DONE, NEEDS_LEAD = (
    "queued", "implementing", "reviewing", "fixing", "merging", "done", "needs-lead")
STAGES = (QUEUED, IMPLEMENTING, REVIEWING, FIXING, MERGING, DONE, NEEDS_LEAD)
ACTIVE = (IMPLEMENTING, REVIEWING, FIXING, MERGING)  # the stages that hold one of a repo's places
ROLES = {IMPLEMENTING: "implementer", REVIEWING: "reviewer", FIXING: "fixer"}
MAX_ROUNDS = 2  # fix rounds after a review that objects
MAX_STARTS = 3  # agent starts per stage, over the issue's whole time in the queue
MAX_QUEUE_FAILURES = 2  # merge attempts that may fail before the lead is asked
LOW_POOL = 0.15  # below this share left in a pool that leads use, no new issue starts there


@dataclass(frozen=True, slots=True)
class Verdict:
    agent: str  # the handle of the reviewer stile started
    sha: str  # the commit it reviewed
    text: str  # the hash of the issue text it reviewed against
    land: bool


@dataclass(frozen=True, slots=True)
class Entry:
    """One queued unit of work: one issue, or with --one-pr the whole batch."""
    repo: str  # the machine file's name
    numbers: tuple[int, ...]
    queued_by: str
    queued_at: float
    text: str  # hash of title and body of every number
    batch: int
    ask_before_merge: bool = False
    after: tuple[str, ...] = ()  # "owner/name#n" this entry waits for (`then`)
    branch: str = ""
    stage: str = QUEUED
    since: float = 0.0  # when the stage was entered or its latest agent started
    rounds: int = 0
    starts: Mapping[str, int] = field(default_factory=dict)
    serial: int = 0  # agents ever started for this entry; never reset, so handles are unique
    agent: str = ""  # handle of the agent now running, else ""
    worktree: str = ""
    pool: str = ""
    pr: int | None = None
    head: str = ""
    start_sha: str = ""  # the head when the current agent was started
    verdict: Verdict | None = None
    merge_sha: str = ""  # the commit a merge was asked for
    updated_sha: str = ""  # the commit a branch update was asked for
    queue_failures: int = 0
    reason: str = ""  # why it needs the lead, or the last failure
    extra: Mapping[str, object] = field(default_factory=dict)  # keys this version does not know

    @property
    def key(self) -> str:
        return f"{self.repo}#{self.numbers[0]}"


@dataclass(frozen=True, slots=True)
class Check:
    name: str
    state: str  # green, red, pending, skipped or missing


@dataclass(frozen=True, slots=True)
class Pull:
    number: int
    head: str
    state: str  # open, merged or closed
    conflicting: bool | None = None
    behind: bool | None = None
    in_queue: bool | None = None
    merge_queue: bool | None = None  # the base branch has a GitHub merge queue
    checks: tuple[Check, ...] | None = None  # the required checks only; () means none are configured


@dataclass(frozen=True, slots=True)
class Agent:
    state: str  # running, done, failed, hung, ask or unknown
    note: str = ""
    verdict: Verdict | None = None


@dataclass(frozen=True, slots=True)
class Blocker:
    ref: str
    state: str  # merged, open, closed (without a merge) or unknown


@dataclass(frozen=True, slots=True)
class Pool:
    name: str
    left: float | None = None  # share left, 0..1; None: the pool does not say
    resets: float | None = None
    leads: bool = False  # leads draw on it
    spent: bool = False


@dataclass(frozen=True, slots=True)
class Facts:
    now: float
    enabled: bool = True
    unknown: str = ""  # why GitHub could not be read; "" when it was
    open: bool = True  # every issue of the entry is open
    text: str = ""  # the hash of the issues' title and body now
    blockers: tuple[Blocker, ...] = ()
    cycle: bool = False  # the entry is on a cycle of "blocked by"
    pull: Pull | None = None
    agent: Agent | None = None  # about entry.agent
    holds: int | None = 0  # None: the holds file cannot be read
    approved: frozenset[str] = frozenset()  # commits approved for merge
    ask_repo: bool = False  # the machine file wants approval for this repo


@dataclass(frozen=True, slots=True)
class Limits:
    per_repo: int = 3
    max_agents: int = 3
    hours: Mapping[str, float] = field(default_factory=lambda: {
        IMPLEMENTING: 4.0, REVIEWING: 1.0, FIXING: 2.0, MERGING: 6.0})


@dataclass(frozen=True, slots=True)
class Room:
    places: int = 0  # the repo's issues in progress
    repo_agents: int = 0
    machine_agents: int = 0
    pools: tuple[Pool, ...] | None = None


@dataclass(frozen=True, slots=True)
class Action:
    """kind: wait, start, enter, merge, update-branch, dequeue, stop-agent, needs-lead or done."""
    kind: str
    reason: str = ""
    to: str = ""  # the stage, for start and enter
    role: str = ""
    pool: str = ""
    handle: str = ""  # the name the new agent must get
    sha: str = ""  # the commit to merge or update
    verdict: Verdict | None = None
    new_round: bool = False
    merge_failed: bool = False


def _wait(reason: str) -> Action:
    return Action("wait", reason)


def _ask(reason: str) -> Action:
    return Action("needs-lead", reason)


def _enter(to: str, reason: str, **more) -> Action:
    return Action("enter", reason, to=to, **more)


def short(sha: str) -> str:
    return sha[:12] or "?"


def _numbers(entry: Entry) -> str:
    return ", ".join(f"#{n}" for n in entry.numbers)


def handle_for(entry: Entry, role: str) -> str:
    """The unit name the next agent of this entry runs in. Known before the start, so after a crash the dispatcher finds
    the agent by it instead of starting a second one. `leads.queue_agent` knows queue agents by the prefix."""
    repo = re.sub(r"[^A-Za-z0-9]", "_", entry.repo)
    return f"stile-queue-{repo}-{entry.numbers[0]}-{entry.batch}-{role}-{entry.serial + 1}.scope"


def cycles(graph: Mapping[str, Sequence[str]]) -> set[str]:
    """The nodes from which a path of edges leads back to themselves."""
    out = set()
    for start in graph:
        seen, todo = set(), list(graph[start])
        while todo:
            node = todo.pop()
            if node == start:
                out.add(start)
                break
            if node not in seen:
                seen.add(node)
                todo.extend(graph.get(node, ()))
    return out


def choose_pool(pools: Sequence[Pool] | None, current: str, new_issue: bool) -> tuple[str, str]:
    """(pool, "") or ("", why the start waits). Work stays in its pool until that is spent; otherwise the pool with room
    that resets soonest. An unknown left share stops only at the limit (`spent`)."""
    if not pools:
        return "", "pool headroom is unknown"
    usable = [p for p in pools if not p.spent and (p.left is None or p.left > 0)]
    if any(p.name == current for p in usable):
        return current, ""
    open_ = [p for p in usable if not (new_issue and p.leads and p.left is not None and p.left < LOW_POOL)]
    if not open_:
        resets = [p.resets for p in pools if p.resets is not None]
        return "", "no pool has room" + (f"; the next reset is at {min(resets):.0f}" if resets else "")
    return min(open_, key=lambda p: (p.resets is None, p.resets or 0.0, p.name)).name, ""


# ---------------------------------------------------------------- guards shared by starts and merges

def _order(facts: Facts) -> Action | None:
    if facts.cycle:
        return _ask('its "blocked by" links form a cycle')
    for b in facts.blockers:
        if b.state == "closed":
            return _ask(f"blocker {b.ref} was closed without a merge")
    waiting = [b.ref for b in facts.blockers if b.state != "merged"]
    return _wait(f"blocked by {', '.join(waiting)}") if waiting else None


def _approval_missing(entry: Entry, facts: Facts) -> bool:
    return (entry.ask_before_merge or facts.ask_repo) and (facts.pull is None or facts.pull.head not in facts.approved)


def _start(entry: Entry, facts: Facts, room: Room, limits: Limits, stage: str) -> Action:
    if (blocked := _order(facts)) is not None:
        return blocked
    if entry.starts.get(stage, 0) >= MAX_STARTS:
        last = f" (last: {entry.reason})" if entry.reason else ""
        return _ask(f"{stage}: all {MAX_STARTS} starts are used{last}")
    if room.repo_agents >= limits.per_repo:
        return _wait(f"{limits.per_repo} agents already run for {entry.repo}")
    if room.machine_agents >= limits.max_agents:
        return _wait(f"{limits.max_agents} agents already run on this machine")
    pool, why = choose_pool(room.pools, entry.pool, entry.stage == QUEUED)
    if why:
        return _wait(why)
    return Action("start", f"start the {ROLES[stage]}", to=stage, role=ROLES[stage], pool=pool,
                  handle=handle_for(entry, ROLES[stage]))


# ---------------------------------------------------------------- stages

def _queued(entry: Entry, facts: Facts, room: Room, limits: Limits) -> Action:
    if (blocked := _order(facts)) is not None:
        return blocked
    if room.places >= limits.per_repo:
        return _wait(f"{limits.per_repo} issues of {entry.repo} are already in progress")
    if facts.pull is not None and facts.pull.state == "open":
        return _enter(REVIEWING, f"pull request #{facts.pull.number} is open on its branch")
    return _start(entry, facts, room, limits, IMPLEMENTING)


def _agent_at_work(entry: Entry, facts: Facts) -> Action | None:
    """What an agent that has not finished calls for; None when it is done."""
    a = facts.agent
    if a is not None:
        if a.state == "running":
            return _wait(f"the {ROLES.get(entry.stage, 'agent')} is running")
        if a.state in ("failed", "hung"):
            return _enter(entry.stage, f"the agent {'hung' if a.state == 'hung' else 'failed'}"
                          + (f": {a.note}" if a.note else ""))
        if a.state == "ask":
            return _ask(f"the agent asks: {a.note or '(no text)'}")
        if a.state == "done":
            return None
    return _wait(f"cannot tell whether {entry.agent} is running")


def _implementing(entry: Entry, facts: Facts, room: Room, limits: Limits) -> Action:
    if not entry.agent:
        return _start(entry, facts, room, limits, IMPLEMENTING)
    if (busy := _agent_at_work(entry, facts)) is not None:
        return busy
    if facts.pull is None or facts.pull.state != "open":
        return _enter(IMPLEMENTING, "the implementer ended without a pull request")
    return _enter(REVIEWING, "the implementer opened the pull request")


def _broken(pull: Pull) -> str:
    """Why the commit needs a fixer before anything else, or ""."""
    if pull.conflicting:
        return "the branch conflicts with its base"
    red = [c.name for c in pull.checks or () if c.state == "red"]
    return f"required checks failed: {', '.join(red)}" if red else ""


def _reviewing(entry: Entry, facts: Facts, room: Room, limits: Limits) -> Action:
    pull = facts.pull
    if pull is None:
        return _ask("there is no open pull request to review")
    if not entry.agent:
        if why := _broken(pull):
            return _enter(FIXING, why)
        return _start(entry, facts, room, limits, REVIEWING)
    if (busy := _agent_at_work(entry, facts)) is not None:
        return busy
    v = facts.agent.verdict
    if v is None or v.agent != entry.agent:
        return _enter(REVIEWING, "the reviewer ended without a verdict")
    if v.sha != pull.head or v.text != entry.text:
        return _enter(REVIEWING, f"the reviewer judged {short(v.sha)}, the head is {short(pull.head)}")
    if v.land:
        return _enter(MERGING, f"the reviewer said LAND for {short(v.sha)}", verdict=v)
    if entry.rounds >= MAX_ROUNDS:
        return _ask(f"the review still objects after {MAX_ROUNDS} fix rounds")
    return _enter(FIXING, "the review objects", verdict=v, new_round=True)


def _fixing(entry: Entry, facts: Facts, room: Room, limits: Limits) -> Action:
    if not entry.agent:
        return _start(entry, facts, room, limits, FIXING)
    if (busy := _agent_at_work(entry, facts)) is not None:
        return busy
    if facts.pull is None or facts.pull.head == entry.start_sha:
        return _enter(FIXING, "the fixer ended without a new commit")
    return _enter(REVIEWING, f"the fixer pushed {short(facts.pull.head)}")


def _merging(entry: Entry, facts: Facts, room: Room, limits: Limits) -> Action:
    """The only rules that answer "merge": every line above that answer is a condition of it."""
    pull, v = facts.pull, entry.verdict
    if pull is None:
        return _ask("there is no pull request to merge")
    if pull.in_queue is None:
        return _wait("cannot tell whether the pull request is in the merge queue")
    reviewed = v is not None and v.land and v.sha == pull.head and v.text == entry.text
    if pull.in_queue:
        if facts.holds is None or facts.holds or not reviewed or _approval_missing(entry, facts):
            return Action("dequeue", "it may not merge now")
        return _wait("in the merge queue")
    if not reviewed:
        return _enter(REVIEWING, f"{short(pull.head)} has no LAND review")
    if entry.merge_sha == pull.head:
        if entry.queue_failures + 1 >= MAX_QUEUE_FAILURES:
            return _ask(f"the merge of {short(pull.head)} failed {MAX_QUEUE_FAILURES} times")
        return _enter(MERGING, "the merge did not go through", merge_failed=True)
    if facts.holds is None:
        return _wait("the holds and approvals file cannot be read, so nothing merges")
    if facts.holds:
        return _wait("held")
    if (blocked := _order(facts)) is not None:
        return blocked
    if pull.checks is None:
        return _wait("the required checks could not be read")
    if not pull.checks:
        return _ask("the base branch has no required checks, so stile cannot merge")
    if why := _broken(pull):
        return _enter(FIXING, why)
    if skipped := [c.name for c in pull.checks if c.state == "skipped"]:
        return _ask(f"required checks were skipped: {', '.join(skipped)}")
    if waiting := [c for c in pull.checks if c.state != "green"]:
        return _wait("required checks are not green yet: " + ", ".join(f"{c.name} ({c.state})" for c in waiting))
    if pull.conflicting is None:
        return _wait("GitHub has not said whether the branch merges")
    if _approval_missing(entry, facts):
        return _wait(f"waits for approval to merge {short(pull.head)}")
    if pull.merge_queue is None:
        return _wait("cannot tell whether the base branch has a merge queue")
    if not pull.merge_queue:
        if pull.behind is None:
            return _wait("cannot tell whether the branch is behind its base")
        if pull.behind:
            if entry.updated_sha == pull.head:
                return _wait("the branch update has not arrived")
            return Action("update-branch", "the branch is behind its base", sha=pull.head)
    return Action("merge", f"merge {short(pull.head)}", sha=pull.head)


_STAGE_RULES = {QUEUED: _queued, IMPLEMENTING: _implementing, REVIEWING: _reviewing, FIXING: _fixing,
                MERGING: _merging}


# ---------------------------------------------------------------- the rules before the stage's own, in order

def _finished(entry, facts, limits):
    if entry.stage not in (DONE, NEEDS_LEAD):
        return None
    if entry.agent:
        return Action("stop-agent", f"the issue is {entry.stage}")
    return Action("done", "merged") if entry.stage == DONE else _ask(entry.reason or "needs the lead")


def _disabled(entry, facts, limits):
    return None if facts.enabled else _wait(f"the queue is not enabled for {entry.repo}")


def _unread(entry, facts, limits):
    return _wait(facts.unknown) if facts.unknown else None


def _merged(entry, facts, limits):
    if facts.pull is None or facts.pull.state != "merged":
        return None
    how = "merged" if entry.merge_sha == facts.pull.head else "merged outside the queue"
    return Action("done", f"pull request #{facts.pull.number} {how}")


def _changed_text(entry, facts, limits):
    if facts.text == entry.text:
        return None
    return _ask(f"the title or body of {_numbers(entry)} changed since it was queued") if facts.text else \
        _wait("the issue text could not be read")


def _closed(entry, facts, limits):
    if not facts.open:
        return _ask(f"{_numbers(entry)} was closed without a merged pull request of the queue")
    if facts.pull is not None and facts.pull.state == "closed":
        return _ask(f"pull request #{facts.pull.number} was closed without a merge")
    return None


def _out_of_time(entry, facts, limits):
    """A stage's clock runs while its agent does, and while a merge is under way; never while waiting for a place, a
    pool, a blocker, a hold or an approval."""
    hours = limits.hours.get(entry.stage)
    if hours is None or facts.now - entry.since <= hours * 3600:
        return None
    if entry.stage == MERGING:
        if facts.holds != 0 or _approval_missing(entry, facts) or _order(facts) is not None:
            return None
    elif not entry.agent or (facts.agent is not None and facts.agent.state == "done"):
        return None
    return _ask(f"{entry.stage} took more than {hours:g} h")


def _queued_unasked(entry, facts, limits):
    """Only the merging stage may have the pull request in GitHub's merge queue."""
    if entry.stage == MERGING or facts.pull is None or not facts.pull.in_queue:
        return None
    return Action("dequeue", "the queue did not ask for this merge")


_GUARDS = (_finished, _disabled, _unread, _merged, _changed_text, _closed, _queued_unasked, _out_of_time)


def decide(entry: Entry, facts: Facts, room: Room, limits: Limits) -> Action:
    for guard in _GUARDS:
        if (action := guard(entry, facts, limits)) is not None:
            break
    else:
        rule = _STAGE_RULES.get(entry.stage)
        action = rule(entry, facts, room, limits) if rule else _wait(f"unknown stage {entry.stage!r}")
    if action.kind == "needs-lead" and facts.pull is not None and facts.pull.in_queue:
        return Action("dequeue", action.reason)  # out of GitHub's queue first; the next step asks the lead
    return action


def plan(entries: Sequence[Entry], facts: Mapping[str, Facts], limits: Limits,
         pools: tuple[Pool, ...] | None) -> list[tuple[Entry, Action]]:
    """One action per entry, the starts counted against the caps as they are given out: work in progress first, then
    queued issues in the order they were queued."""
    places: dict[str, int] = {}
    agents: dict[str, int] = {}
    for e in entries:
        pull = facts[e.key].pull
        if e.stage in ACTIVE and not (pull is not None and pull.in_queue):
            places[e.repo] = places.get(e.repo, 0) + 1
        if e.agent:
            agents[e.repo] = agents.get(e.repo, 0) + 1
    total = sum(agents.values())
    out = []
    for e in sorted(entries, key=lambda e: (e.stage == QUEUED, e.queued_at, e.batch, e.numbers[0])):
        room = Room(places.get(e.repo, 0), agents.get(e.repo, 0), total, pools)
        action = decide(e, facts[e.key], room, limits)
        if action.kind == "start":
            agents[e.repo] = agents.get(e.repo, 0) + 1
            total += 1
        if e.stage == QUEUED and action.kind in ("start", "enter"):
            places[e.repo] = places.get(e.repo, 0) + 1
        out.append((e, action))
    return out


def advance(entry: Entry, action: Action, facts: Facts) -> Entry:
    """The entry once `action` has been carried out. A start is recorded before the agent is started."""
    changes: dict = {}
    if facts.pull is not None and not facts.unknown:
        changes.update(pr=facts.pull.number, head=facts.pull.head)
    if action.kind == "start":
        changes.update(stage=action.to, since=facts.now, agent=action.handle, pool=action.pool, serial=entry.serial + 1,
                       starts={**entry.starts, action.to: entry.starts.get(action.to, 0) + 1},
                       start_sha=facts.pull.head if facts.pull else "")
    elif action.kind == "enter":
        changes.update(stage=action.to, agent="", reason=action.reason)
        if action.to != entry.stage:
            changes["since"] = facts.now
        if action.verdict is not None:
            changes["verdict"] = action.verdict
        elif action.to == REVIEWING:
            changes["verdict"] = None
        if action.new_round:
            changes["rounds"] = entry.rounds + 1
        if action.merge_failed:
            changes.update(queue_failures=entry.queue_failures + 1, merge_sha="")
    elif action.kind == "merge":
        changes["merge_sha"] = action.sha
    elif action.kind == "update-branch":
        changes["updated_sha"] = action.sha
    elif action.kind == "dequeue":
        changes["merge_sha"] = ""
    elif action.kind == "stop-agent":
        changes["agent"] = ""
    elif action.kind == "needs-lead":
        changes.update(stage=NEEDS_LEAD, reason=action.reason, agent="")
    elif action.kind == "done":
        changes.update(stage=DONE, reason=action.reason, agent="")
    return replace(entry, **changes)
