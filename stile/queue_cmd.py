"""`stile queue add|status|show|approve|retry|stop|remove|step|pause|resume` (docs/queue.md).

The commands write stile's own files and read GitHub; `step` is the dispatcher (`queue_dispatch`), and everything done to
the world goes through `queue_effects.Effects`."""
from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import os
import re
import time
from collections.abc import Callable, Collection, Mapping, Sequence

from . import cli, leads, queue_dispatch, queue_effects, queue_state
from .errors import Refused, StileError, Usage
from .machine import Machine, Placement
from .queue_github import GhReader, Issue, ReadFailed, Reader, Want
from .queue_rules import (DONE, FINAL, MERGING, NEEDS_LEAD, QUEUED, Action, Blocker, Entry, Facts, Limits, Pool,
                          advance, cycles, plan, short)
from .viewtext import one_line

_SLUG = re.compile(r"github\.com[:/]+([A-Za-z0-9._-]+/[A-Za-z0-9._-]+?)(?:\.git)?/?$")


def reader(m: Machine, p: Placement) -> Reader:
    facts = m.placements[p]
    return GhReader(facts.gh or "gh")


def effects(m: Machine, p: Placement) -> queue_effects.Effects:
    from .queue_world import World  # it imports agents, which imports this module
    return World(m, p)


def limits(m: Machine) -> Limits:
    q = m.queue
    return Limits(q.per_repo, q.max_agents, {"implementing": q.implement_hours, "reviewing": q.review_hours,
                                              "fixing": q.fix_hours, "merging": q.merge_hours})


def slug(m: Machine, repo: str) -> str:
    origin = m.repo(repo).origin
    found = _SLUG.search(origin)
    if not found:
        raise StileError(f"the origin of {repo} is not a GitHub repository: {origin}")
    return found.group(1)


def text_hash(issues: Sequence[Issue]) -> str:
    return hashlib.sha256(json.dumps([[i.title, i.body] for i in issues]).encode()).hexdigest()


def _issue_ref(repo_slug: str, n: int) -> str:
    return f"{repo_slug}#{n}".lower()


# ---------------------------------------------------------------- facts

def gather(m: Machine, entries: Sequence[Entry], gh: Reader, world: queue_effects.Effects, marks: dict | None,
           now: float, *, paused: bool = False, only: Collection[str] | None = None) -> dict[str, Facts]:
    """The facts of every entry, with one batch of reads per repo. A done entry is not read, nor one that `only`, when
    given, does not name."""
    out: dict[str, Facts] = {}
    repos: dict[str, list[Entry]] = {}
    for e in entries:
        holds, approved = queue_state.holds_and_approvals(marks, e)
        agent = None
        wanted = only is None or e.key in only
        if e.agent and wanted:  # a final report that is already saved is not asked for again
            saved = e.report
            agent = saved if saved and saved.handle == e.agent and saved.state in FINAL else world.agent(e.agent)
        known = next((r for r in m.repos if r.name == e.repo), None)
        out[e.key] = Facts(now, e.repo in m.queue.repos, holds=holds, approved=approved,
                           ask_repo=e.repo in m.queue.ask_before_merge, main=known.main if known else "", agent=agent,
                           paused=paused)
        # a repo taken out of [queue] is still read while the queue may hold something of it
        if wanted and e.stage != DONE and known is not None and (out[e.key].enabled or queue_state.unfinished(e)):
            repos.setdefault(e.repo, []).append(e)
    done = {_issue_ref(slug(m, e.repo), n) for e in entries if e.stage == DONE and e.repo in m.queue.repos
            for n in e.numbers}
    stray = {_issue_ref(slug(m, e.repo), n) for e in entries if e.stray and e.repo in m.queue.repos for n in e.numbers}
    nodes: dict[str, str] = {}  # issue ref -> the entry key
    blockers: dict[str, dict[str, str]] = {}

    def read(repo: str, mine: Sequence[Entry]) -> None:
        here = slug(m, repo)
        after = [int(a.rsplit("#", 1)[1]) for e in mine for a in e.after]
        got = gh.issues(here, [n for e in mine for n in e.numbers] + after)
        pulls = gh.pulls(here, [Want(e.key, e.pr, e.branch, e.past) for e in mine if e.branch or e.pr])
        for e in mine:
            pull = pulls.get(e.key)
            if pull is not None and pull.state == "open":
                pull = dataclasses.replace(pull, leak=world.leak(e, pull))
            issues = [got[n] for n in e.numbers]
            own = {_issue_ref(here, n) for n in e.numbers}
            found: dict[str, str] = {}
            for a in e.after:
                x = got[int(a.rsplit("#", 1)[1])]
                found[a.lower()] = "open" if x.open else "merged" if x.merged else "closed"
            for b in (b for i in issues for b in i.blockers):
                found[_issue_ref(b.slug, b.number)] = "open" if b.open else "merged" if b.merged else "closed"
            for ref in own:
                found.pop(ref, None)
                nodes[ref] = e.key
            blockers[e.key] = {ref: "merged" if ref in done else state for ref, state in found.items()}
            out[e.key] = dataclasses.replace(
                out[e.key], unknown="", open=all(i.open for i in issues), text=text_hash(issues), pull=pull)

    for repo, mine in repos.items():
        try:
            read(repo, mine)
        except (StileError, KeyError):
            for e in mine:  # one by one, so one issue GitHub no longer answers for does not stop the repo's others
                try:
                    read(repo, [e])
                except (StileError, KeyError) as error:
                    out[e.key] = dataclasses.replace(out[e.key],
                                                     unknown=f"GitHub could not be read: {one_line(error, 200)}")
    # a cycle among queued issues; one through an issue that is not queued shows as a wait for that blocker
    for e in entries:  # merged into a wrong branch this step, before `stray` is saved
        f = out[e.key]
        if f.pull is not None and f.pull.state == "merged" and f.pull.base != f.main:
            stray |= {_issue_ref(slug(m, e.repo), n) for n in e.numbers}
    for found in blockers.values():
        found.update({ref: "open" for ref in stray & found.keys()})
    for key in blockers:
        out[key] = dataclasses.replace(out[key], blockers=tuple(Blocker(*b) for b in sorted(blockers[key].items())))
    on_cycle = cycles({key: [nodes.get(ref, ref) for ref, state in found.items() if state != "merged"]
                       for key, found in blockers.items()})
    return {k: dataclasses.replace(f, cycle=k in on_cycle) for k, f in out.items()}


def _marks(folder: str) -> dict | None:
    try:
        return queue_state.load_marks(folder)
    except StileError:
        return None


def evaluate(m: Machine, p: Placement, entries: Sequence[Entry], folder: str, pools: tuple[Pool, ...] | None):
    """[(entry, action, facts)] as the dispatcher would see them now. Writes nothing."""
    facts = gather(m, entries, reader(m, p), effects(m, p), _marks(folder), time.time(),
                   paused=queue_state.paused(folder))
    return [(e, a, facts[e.key]) for e, a in plan(entries, facts, limits(m), pools)]


def _dry_pools(m: Machine, p: Placement) -> tuple[tuple[Pool, ...], str]:
    got = effects(m, p).pools()
    if got is not None:
        return got, ""
    return (Pool("unread"),), "pool headroom could not be read: starts are shown as if one pool had room"


# ---------------------------------------------------------------- callers

def _wsl(p: Placement) -> None:
    if p != "wsl":
        raise Usage("stile queue works on WSL only")


def _agent_env(m: Machine) -> tuple[str, ...]:
    return tuple({*leads.AGENT_ENV, *m.guardrails.agent_env})


def authorise(m: Machine, p: Placement, issues: Sequence[tuple[str, int, str | None]], env: Mapping[str, str]) -> str:
    """Who is calling, when it may change the queue for every (repo, issue, work folder): the owner's plain shell, or
    the registered lead from its registered pane. A queue agent never may."""
    if leads.queue_agent(env):
        raise Refused("an agent of the queue cannot change the queue")
    if not any(env.get(k) for k in _agent_env(m)):
        return "owner"
    tabs, why = leads.listing(m)
    if why:
        raise Refused(f"cannot tell which tab this is: {why}")
    directory = leads.Directory(m, p, tabs=(tabs, why))
    stored = leads.load(leads.state_file(p))
    tab, pane = leads._calling(m, tabs, env)
    who = ""
    for repo, number, path in issues:
        lead = directory.for_issue(repo, number, path or None)
        if lead is None:
            raise Refused(f"no lead is registered for {repo}#{number}; `stile lead register {repo}` first")
        registered = stored.get(lead.claim, {})
        if tab is None or lead.tab != tab or registered.get("pane") != pane:
            raise Refused(f"only the owner and the registered lead of {repo}#{number} ({lead.name!r}, tab {lead.tab}, "
                          f"pane {registered.get('pane') or '?'}) may change its queue")
        who = f"{lead.name} (tab {lead.tab})"
    return who


def _find(m: Machine, ledger: queue_state.Ledger, spec: str) -> Entry:
    """The entry `repo#n`, or `n` when one repo's queue has it."""
    repo, _, number = spec.rpartition("#")
    if not number.isdigit():
        raise Usage(f"{spec!r} is not <issue> or <repo>#<issue>")
    found = [e for e in ledger.entries.values() if int(number) in e.numbers and repo in ("", e.repo)]
    if len(found) != 1:
        raise Refused(f"{spec} is not queued" if not found else
                      f"{spec} is queued in {', '.join(sorted(e.repo for e in found))}; give <repo>#{number}")
    return found[0]


# ---------------------------------------------------------------- add

def parse_issues(words: Sequence[str]) -> list[list[int]]:
    """`101 102 then 104` as [[101, 102], [104]]."""
    groups: list[list[int]] = [[]]
    for word in words:
        if word == "then":
            groups.append([])
            continue
        number = word.removeprefix("#")
        if not number.isdigit() or int(number) == 0:
            raise Usage(f"{word!r} is neither an issue number nor `then`")
        groups[-1].append(int(number))
    flat = [n for g in groups for n in g]
    if not all(groups):
        raise Usage("give at least one issue on each side of `then`")
    if len(set(flat)) != len(flat):
        raise Usage("an issue is named twice")
    return groups


def add(m: Machine, p: Placement, repo: str, words: Sequence[str], *, one_pr: bool, ask: bool,
        env: Mapping[str, str]) -> tuple[list[Entry], list[str]]:
    """(the new entries, what was not done)."""
    if leads.queue_agent(env):
        raise Refused("an agent of the queue cannot change the queue")
    declared = m.repo(repo)
    if declared.merge != "pr":
        raise Refused(f'the queue takes only repos with merge = "pr"; {repo} has merge = "{declared.merge}"')
    if repo not in m.queue.repos:
        raise Refused(f"the queue is not enabled for {repo}: add it to [queue] repos in the machine file")
    groups = parse_issues(words)
    if one_pr and len(groups) > 1:
        raise Usage("--one-pr is one pull request, so it cannot take `then`")
    numbers = [n for g in groups for n in g]
    who = authorise(m, p, [(repo, n, None) for n in numbers], env)
    gh, world, here = reader(m, p), effects(m, p), slug(m, repo)
    issues = gh.issues(here, numbers)
    if closed := [n for n in numbers if not issues[n].open]:
        raise Refused(f"{', '.join(f'#{n}' for n in closed)} is closed")
    units = [groups[0]] if one_pr else [[n] for n in numbers]
    found = {tuple(u): _existing(gh, world, repo, here, u, issues) for u in units}
    past = {tuple(u): gh.last_pull(here, f"queue/issue-{u[0]}") for u in units}
    folder = queue_state.state_dir(p)
    with queue_state.locked(folder):
        ledger = queue_state.load_ledger(folder)
        for n in numbers:
            if (old := ledger.covering(repo, n)) is not None and old.stage != DONE:
                raise Refused(f"{repo}#{n} is already queued ({old.stage}); see `stile queue show {repo}#{n}`")
        queue_state.create_marks(folder)
        ledger.batches += 1
        now, new = time.time(), []
        for unit in units:
            group = next(i for i, g in enumerate(groups) if unit[0] in g)
            after = tuple(_issue_ref(here, n) for n in groups[group - 1]) if group else ()
            why = found[tuple(unit)]
            entry = Entry(repo, tuple(unit), who, now, text_hash([issues[n] for n in unit]), ledger.batches,
                          ask_before_merge=ask, after=after, branch=f"queue/issue-{unit[0]}",
                          past=past[tuple(unit)], stage=NEEDS_LEAD if why else QUEUED, seen=now, reason=why)
            ledger.entries = {k: e for k, e in ledger.entries.items()
                              if not (e.repo == repo and set(e.numbers) & set(unit))}
            ledger.put(entry)
            new.append(entry)
        queue_state.save_ledger(folder, ledger)
    return new, _write_github(world, repo, new, groups)


def _existing(gh: Reader, world: queue_effects.Effects, repo: str, here: str, unit: Sequence[int],
              issues: Mapping[int, Issue]) -> str:
    """Why this unit must not get a new implementer unasked, or ""."""
    if pulls := sorted({n for i in unit for n in issues[i].open_pulls}):
        return f"found open pull request {', '.join(f'#{n}' for n in pulls)} for it"
    if gh.branch_exists(here, f"queue/issue-{unit[0]}"):
        return f"found the branch queue/issue-{unit[0]}"
    return next((f"found {what}" for n in unit if (what := world.existing(repo, n))), "")


def _write_github(world: queue_effects.Effects, repo: str, new: Sequence[Entry], groups) -> list[str]:
    """Labels and "blocked by" links. The ledger already holds both, so a failure only leaves GitHub not showing them."""
    missed: dict[str, None] = {}
    calls: list[Callable[[], None]] = []
    for e in new:
        calls += [lambda e=e, n=n: world.label(repo, n, e.stage) for n in e.numbers]
    for before, after in zip(groups, groups[1:]):
        calls += [lambda a=a, b=b: world.link(repo, a, b) for a in after for b in before]
    for call in calls:
        try:
            call()
        except StileError as error:
            missed[str(error)] = None
    return list(missed)


# ---------------------------------------------------------------- what the commands print

def _row(entry: Entry, action: Action | None, facts: Facts | None) -> dict:
    pull = facts.pull if facts else None
    if action is None:
        waits = ""
    elif action.kind in ("wait", "needs-lead"):
        waits = action.reason
    else:
        waits = f"the dispatcher: {action.reason}"
    return {"issue": entry.key, "issues": list(entry.numbers), "stage": entry.stage, "agent": entry.agent or None,
            "pool": entry.pool or None, "pr": pull.number if pull else entry.pr, "rounds": entry.rounds,
            "starts": dict(entry.starts), "waits": waits, "on": action.on if action and action.on else None}


def _line(row: dict) -> str:
    also = f" (+{', '.join(f'#{n}' for n in row['issues'][1:])})" if len(row["issues"]) > 1 else ""
    return (f"{row['issue']}{also}  {row['stage']}  agent {row['agent'] or '-'}  pool {row['pool'] or '-'}  "
            f"PR {row['pr'] or '-'}  {row['waits']}"
            + (f"  waiting for the owner" if row.get("owner") else "")
            + (f"  failed: {row['failed']}" if row.get("failed") else "")).rstrip()


def cmd_status(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    _wsl(p)
    folder = queue_state.state_dir(p)
    ledger = queue_state.load_ledger(folder)
    seen = evaluate(m, p, list(ledger.entries.values()), folder, _dry_pools(m, p)[0])
    wanted = args.target
    if wanted and wanted.rpartition("#")[2].isdigit():
        only = _find(m, ledger, wanted).key
        seen = [x for x in seen if x[0].key == only]
    elif wanted:
        m.repo(wanted)
        seen = [x for x in seen if x[0].repo == wanted]
    rows = [_row(*x) for x in seen]
    state = queue_dispatch.load_state(folder)
    now = time.time()
    for row, (entry, _, _) in zip(rows, seen):
        row["failed"] = state["errors"].get(entry.key)
        told = state["told"].get(entry.key)
        row["owner"] = bool(entry.stage == NEEDS_LEAD and told and now - told > queue_dispatch.UNANSWERED_S)
    lines = [_line(r) for r in rows] or ["nothing is queued"]
    head = []
    if queue_state.paused(folder):
        head.append("PAUSED: nothing new starts or merges (`stile queue resume`)")
    if m.queue.repos:
        last = state["last"]
        head.append("dispatcher: " + (f"last pass {now - last:.0f} s ago" if last else "has never passed"))
    head += [f"dispatcher failed: {v}" for k, v in state["errors"].items() if not k]
    return {"queue": rows, "paused": queue_state.paused(folder), "last_pass": state["last"],
            "errors": state["errors"], "text": "\n".join(head + lines) + "\n"}


def cmd_show(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    _wsl(p)
    folder = queue_state.state_dir(p)
    ledger = queue_state.load_ledger(folder)
    entry = _find(m, ledger, args.issue)
    if part := getattr(args, "part", None):
        from .queue_view import show_part
        return show_part(m, p, folder, entry, part)
    seen = evaluate(m, p, list(ledger.entries.values()), folder, _dry_pools(m, p)[0])
    _, action, facts = next(x for x in seen if x[0].key == entry.key)
    marks = _marks(folder)
    lead = leads.Directory(m, p).for_issue(entry.repo, entry.numbers[0], entry.worktree or None)
    here = slug(m, entry.repo)
    data = {
        "entry": queue_state.entry_dict(entry), "now": _row(entry, action, facts),
        "urls": [f"https://github.com/{here}/issues/{n}" for n in entry.numbers],
        "pull": facts.pull and dataclasses.asdict(facts.pull),
        "marks": marks and {f"{entry.repo}#{n}": marks["issues"].get(f"{entry.repo}#{n}", {}) for n in entry.numbers},
        "lead": lead and dataclasses.asdict(lead),
    }
    lines = [_line(data["now"]), *data["urls"], f"queued by {entry.queued_by}, batch {entry.batch}, branch {entry.branch}",
             f"rounds {entry.rounds}, starts {dict(entry.starts)}"]
    if entry.reason:
        lines.append(f"last: {entry.reason}")
    if entry.after:
        lines.append(f"after {', '.join(entry.after)}")
    if facts.pull:
        checks = ", ".join(f"{c.name}={c.state}" for c in facts.pull.checks or ()) or \
            ("not read" if facts.pull.checks is None else "none required")
        lines.append(f"PR https://github.com/{here}/pull/{facts.pull.number} at {facts.pull.head}; checks: {checks}")
    if entry.report:
        lines.append(f"last report (the agent's own text, {entry.report.handle}): {entry.report.state} {entry.report.note}".rstrip())
    if entry.verdict:
        lines.append(f"review of {entry.verdict.sha}: {'LAND' if entry.verdict.land else 'objects'}")
        if entry.stage == MERGING and entry.verdict.land:
            lines.append(f"to approve it: stile queue approve {entry.key} --sha {entry.verdict.sha}")
    lines.append("holds and approvals: unreadable" if marks is None else f"holds and approvals: {data['marks']}")
    if lead is not None:
        lines.append(f"lead: {lead.name} (tab {lead.tab})" + (f"; {lead.problem}" if lead.problem else ""))
    return {**data, "text": "\n".join(lines) + "\n"}


def cmd_approve(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    _wsl(p)
    folder = queue_state.state_dir(p)
    with queue_state.locked(folder):
        ledger = queue_state.load_ledger(folder)
        entry = _find(m, ledger, args.issue)
        authorise(m, p, [(entry.repo, n, entry.worktree) for n in entry.numbers], os.environ)
        v, sha = entry.verdict, args.sha.lower()
        if entry.stage != MERGING or v is None or not v.land:
            raise Refused(f"{entry.key} is {entry.stage}; only a reviewed commit that waits to merge can be approved")
        if len(sha) < 7 or not v.sha.startswith(sha):
            raise Refused(f"{args.sha} is not the reviewed commit {v.sha} (give at least 7 of its characters); "
                          f"see `stile queue show {entry.key}`")
        marks = queue_state.load_marks(folder)
        queue_state.approve(marks, entry, v.sha)
        queue_state.save_marks(folder, marks)
        ledger.put(dataclasses.replace(entry, spent=0.0, seen=time.time()))  # the merge's clock starts at the approval
        queue_state.save_ledger(folder, ledger)
    return {"issue": entry.key, "approved": v.sha, "text": f"{entry.key}: approved to merge {v.sha}\n"}


def cmd_retry(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    _wsl(p)
    folder = queue_state.state_dir(p)
    with queue_state.locked(folder):
        ledger = queue_state.load_ledger(folder)
        entry = _find(m, ledger, args.issue)
        authorise(m, p, [(entry.repo, n, entry.worktree) for n in entry.numbers], os.environ)
        if entry.stage != NEEDS_LEAD:
            raise Refused(f"{entry.key} is {entry.stage}; retry is for needs-lead")
        world = effects(m, p)
        if entry.agent:
            world.stop(entry.agent)
        _no_live_agent(world, entry)  # a lost ledger may have left one running that it has no handle for
        gh, here = reader(m, p), slug(m, entry.repo)
        issues = gh.issues(here, entry.numbers)
        if not all(issues[n].open for n in entry.numbers):
            raise Refused(f"{entry.key} is closed")
        text = text_hash([issues[n] for n in entry.numbers])
        changed = text != entry.text
        # queued again, behind the others, so it waits for a place like any other; an open pull request is reviewed
        # afresh, and a merge the queue asked for stays its own (`enqueued`)
        now = time.time()
        ledger.put(dataclasses.replace(
            entry, stage=QUEUED, text=text, queued_at=now, spent=0.0, seen=now, unread=None, rounds=0, starts={},
            total=0, agent="", pr=None, past=gh.last_pull(here, entry.branch), head="", verdict=None, merge_sha="",
            updated_sha="", queue_failures=0, report=None, pinged="", waiting="", waited=0.0, failures={}, stray="",
            reason="", fix=""))
        queue_state.save_ledger(folder, ledger)
    note = "; its title or body had changed and the new text is now the queued one" if changed else ""
    return {"issue": entry.key, "text_changed": changed, "text": f"{entry.key}: queued again{note}\n"}


def cmd_stop(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    _wsl(p)
    folder = queue_state.state_dir(p)
    with queue_state.locked(folder):
        ledger = queue_state.load_ledger(folder)
        entry = _find(m, ledger, args.issue)
        who = authorise(m, p, [(entry.repo, n, entry.worktree) for n in entry.numbers], os.environ)
        if entry.stage == DONE:
            raise Refused(f"{entry.key} is done")
        agent, failed = entry.agent, ""
        if agent:
            try:
                effects(m, p).stop(agent)
                agent = ""
            except StileError as error:
                failed = f"the agent {agent} was not stopped: {error}"
        ledger.put(dataclasses.replace(entry, stage=NEEDS_LEAD, reason=f"stopped by {who}", agent=agent,
                                       spent=0.0, seen=time.time()))
        queue_state.save_ledger(folder, ledger)
    return {"issue": entry.key, "not_done": failed or None, "text": f"{entry.key}: stopped{'; ' + failed if failed else ''}\n"}


def _no_live_agent(world: queue_effects.Effects, entry: Entry) -> None:
    if live := [h for n in entry.numbers for h in world.live(entry.repo, n)]:
        raise Refused(f"an agent still runs for {entry.key}: {', '.join(live)}; stop it first")


def cmd_remove(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    _wsl(p)
    folder = queue_state.state_dir(p)
    with queue_state.locked(folder):
        ledger = queue_state.load_ledger(folder)
        entry = _find(m, ledger, args.issue)
        authorise(m, p, [(entry.repo, n, entry.worktree) for n in entry.numbers], os.environ)
        if entry.agent:
            raise Refused(f"the agent {entry.agent} of {entry.key} is not known to be gone; `stile queue stop` first")
        _no_live_agent(effects(m, p), entry)
        if entry.enqueued:
            raise Refused(f"the queue asked GitHub to merge {entry.key}; `stile queue stop` first and let the "
                          "dispatcher take it back")
        try:  # an approval must not outlive the entry; holds stay, and apply if it is queued again
            marks = queue_state.load_marks(folder)
        except StileError:
            marks = None
        if marks is not None:
            for n in entry.numbers:
                marks["issues"].get(f"{entry.repo}#{n}", {}).pop("approvals", None)
            queue_state.save_marks(folder, marks)
        del ledger.entries[entry.key]
        queue_state.save_ledger(folder, ledger)
    return {"issue": entry.key, "text": f"{entry.key}: removed; its branch, worktree and pull request stay\n"}


def cmd_add(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    _wsl(p)
    new, missed = add(m, p, args.repo, args.issues, one_pr=args.one_pr, ask=args.ask_before_merge, env=os.environ)
    lines = [f"{e.key}: {e.stage}" + (f" ({e.reason})" if e.reason else "") for e in new]
    lines += [f"not written to GitHub: {why}" for why in missed]
    return {"queued": [queue_state.entry_dict(e) for e in new], "not_written": missed, "text": "\n".join(lines) + "\n"}


def cmd_step(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    _wsl(p)
    if not args.dry_run:
        if leads.queue_agent(os.environ):
            raise Refused("an agent of the queue cannot run the dispatcher")
        did = queue_dispatch.Dispatcher(m, p, reader(m, p), effects(m, p), queue_state.state_dir(p)).step()
        return {"dry_run": False, "did": did, "text": "\n".join(did or ["nothing to do"]) + "\n"}
    folder = queue_state.state_dir(p)
    entries = list(queue_state.load_ledger(folder).entries.values())
    pools, note = _dry_pools(m, p)
    steps, lines = [], [note] if note else []
    for e, a, facts in evaluate(m, p, entries, folder, pools):
        if a.kind == "done" and e.stage == DONE:
            continue
        stage = advance(e, a, facts).stage
        steps.append({"issue": e.key, "stage": e.stage, "action": a.kind, "role": a.role or None,
                      "to": stage, "sha": a.sha or None, "reason": a.reason})
        what = {"start": f"start {a.role} ({a.pool}, {a.handle})", "enter": f"go to {a.to}",
                "merge": f"merge {short(a.sha)}"}.get(a.kind, a.kind)
        lines.append(f"{e.key}  {e.stage}: {what}: {a.reason}")
    if not steps:
        lines.append("nothing to do")
    return {"dry_run": True, "note": note or None, "steps": steps, "text": "\n".join(lines) + "\n"}


def any_lead(m: Machine, p: Placement, env: Mapping[str, str]) -> str:
    """Who is calling, when it is the owner or any registered lead in its registered pane."""
    if leads.queue_agent(env):
        raise Refused("an agent of the queue cannot change the queue")
    if not any(env.get(k) for k in _agent_env(m)):
        return "owner"
    tabs, why = leads.listing(m)
    if why:
        raise Refused(f"cannot tell which tab this is: {why}")
    tab, pane = leads._calling(m, tabs, env)
    for claim, got in leads.load(leads.state_file(p)).items():
        if tab is not None and got["tab"] == tab and got.get("pane") == pane:
            return f"{got['name']} (tab {tab})"
    raise Refused("only the owner and a registered lead may pause or resume the queue")


def cmd_pause(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    return _set_pause(m, p, True)


def cmd_resume(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    return _set_pause(m, p, False)


def _set_pause(m: Machine, p: Placement, on: bool) -> dict:
    _wsl(p)
    who = any_lead(m, p, os.environ)
    folder = queue_state.state_dir(p)
    with queue_state.locked(folder):
        queue_state.set_paused(folder, who if on else None)
    said = "paused: nothing new starts or merges; running agents finish" if on else "resumed"
    return {"paused": on, "by": who, "text": f"the queue is {said}\n"}


def _add_args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("repo")
    sub.add_argument("issues", nargs="+", metavar="<issue>|then")
    sub.add_argument("--one-pr", action="store_true", help="one implementer and one pull request for all of them")
    sub.add_argument("--ask-before-merge", action="store_true", help="each merge waits for `stile queue approve`")


def _issue_arg(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("issue", metavar="[<repo>#]<issue>")


cli.register("queue add", _add_args, cmd_add)
cli.register("queue status", lambda sub: sub.add_argument("target", nargs="?", metavar="<repo>|<issue>"), cmd_status)
def _show_args(sub: argparse.ArgumentParser) -> None:
    _issue_arg(sub)
    sub.add_argument("part", nargs="?", choices=("diff", "summary", "watch"))


cli.register("queue show", _show_args, cmd_show)
def _approve_args(sub: argparse.ArgumentParser) -> None:
    _issue_arg(sub)
    sub.add_argument("--sha", required=True, help="the commit you looked at, as `queue show` prints it (7 or more)")


cli.register("queue approve", _approve_args, cmd_approve)
cli.register("queue retry", _issue_arg, cmd_retry)
cli.register("queue stop", _issue_arg, cmd_stop)
cli.register("queue remove", _issue_arg, cmd_remove)
cli.register("queue step", lambda sub: sub.add_argument("--dry-run", action="store_true",
                                                       help="print what the dispatcher would do, and do nothing"), cmd_step)
cli.register("queue pause", lambda sub: None, cmd_pause)
cli.register("queue resume", lambda sub: None, cmd_resume)
