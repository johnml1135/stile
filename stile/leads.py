"""`stile lead`: who answers for a repo, one issue, a path prefix or everything else (docs/queue.md, "Registered leads").

A registration is keyed on a tab of the lane runner, so agent restarts and account or program switches change nothing.
The tabs come from the machine file's `[agents] tabs` command. The tab's ID decides and its name is refreshed; a tab
that is gone is replaced by the one tab with the same name; with none or several the lead is unresolved, with the reason,
never guessed. So is a lead whose registered pane has no agent in its tab: another agent's pane there is not the lead. A
tabs command that fails or lists nothing changes nothing.

The file `<state>/leads.json` maps a claim to {"tab", "name", "pane"} and, after a replacement by name, "was". A claim is `repo`, `repo#issue`, `path:<prefix>`
or `default:`. It is written under a lock, mode 0600; unreadable is an error, never "no registrations".

The queue's question, "who leads repo X, issue N, and in which pane now?", is `lead_for`."""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from collections.abc import Mapping
from dataclasses import asdict, dataclass

from . import cli, spawn
from .admit import LockBusy, _flock
from .errors import Refused, StileError, Usage
from .machine import Machine, Placement
from .paths import paths_for
from .viewtext import one_line

DEFAULT = "default:"
PATH = "path:"
LOCK_S = 30.0
AGENT_ENV = ("CLAUDECODE", "CLAUDE_PID", "CLAUDE_CODE_SESSION_ID")  # what marks a caller as an agent, not the owner
QUEUE_ENV = "STILE_QUEUE_AGENT"  # set for a queue agent; it survives `stile run`, which leaves the agent's scope
QUEUE_SCOPE = "stile-queue-"  # the prefix of the scope the queue starts an agent in
_ISSUE = re.compile(r"([^#]+)#([1-9][0-9]*)")


@dataclass(frozen=True, slots=True)
class Lead:
    claim: str
    tab: str  # the tab's ID now, or the registered one when unresolved
    name: str
    pane: str | None  # where to reach it now; None when `problem` says why
    there: bool | None  # is the tab there; None when the tabs could not be read
    problem: str = ""
    last_pane: str | None = None  # the registered pane, whether or not it can be reached now
    was: str = ""  # the tab ID this one replaced by having its name


# ---------------------------------------------------------------- tabs

def parse_tabs(text: str) -> list[dict]:
    """The tabs command's answer: a JSON list of {"tab", "name", "pane"?, "session"?, "program"?, "status"?}. Entries
    without a tab and a name are dropped; anything else is a ValueError."""
    data = json.loads(text)
    if not isinstance(data, list):
        raise ValueError("expected a JSON list of tabs")
    out = []
    for e in data:
        if not isinstance(e, dict):
            raise ValueError("expected every tab to be a JSON object")
        row = {k: one_line(e[k], 120) for k in ("tab", "name", "pane", "session", "program", "status")
               if isinstance(e.get(k), str) and e[k]}
        if "tab" in row and "name" in row:
            out.append(row)
    return out


def run_tabs(argv: tuple[str, ...]) -> tuple[list[dict], str]:
    """(tabs, "") or ([], why not)."""
    try:
        r = subprocess.run(list(argv), capture_output=True, timeout=10, stdin=subprocess.DEVNULL, **spawn.kw())
        if r.returncode:
            return [], f"tabs command: exit {r.returncode}"
        return parse_tabs(r.stdout.decode("utf-8", "replace")), ""
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        return [], f"tabs command: {one_line(e, 120)}"


def listing(m: Machine) -> tuple[list[dict], str]:
    """The tabs now, or ([], why they are unknown). An empty answer is unknown too: it must not read as "all gone"."""
    if not m.agents.tabs:
        return [], "the machine file has no [agents] tabs command"
    tabs, why = run_tabs(m.agents.tabs)
    return tabs, why or ("" if tabs else "the tabs command listed no tabs")


def by_id(tabs: list[dict]) -> dict[str, dict]:
    """{tab ID: {"name", "panes"}}; a tab with several agents is listed once per agent. A name that is the ID says the tab
    has no label, or none was read."""
    out: dict[str, dict] = {}
    for t in tabs:
        tab = out.setdefault(t["tab"], {"name": t["name"], "panes": []})
        if tab["name"] == t["tab"]:
            tab["name"] = t["name"]
        if "pane" in t and t["pane"] not in tab["panes"]:
            tab["panes"].append(t["pane"])
    return out


def resolve(claim: str, entry: Mapping, tabs: list[dict], why: str) -> tuple[Lead, dict]:
    """(the lead now, the entry as it should be stored). With the tabs unknown (`why`) the entry is returned as it was.
    A lone pane is taken only when none is stored or the tab was just replaced by name."""
    tab, name, kept, was = entry["tab"], entry["name"], entry.get("pane"), entry.get("was") or ""
    new = dict(entry)  # keys this version does not know are kept
    if why:
        return Lead(claim, tab, name, None, None, why, kept, was), new
    known = by_id(tabs)
    if tab not in known:
        same = [i for i, t in known.items() if t["name"] == name]
        if len(same) != 1:
            found = "no tab has its name" if not same else f"{len(same)} tabs have its name ({', '.join(sorted(same))})"
            return Lead(claim, tab, name, None, False, f"tab {name!r} ({tab}) is gone and {found}", kept, was), new
        was, tab, kept = tab, same[0], None  # the old pane belonged to the old tab
        new["was"] = was
    if known[tab]["name"] != tab:  # never store the ID over a real name: the name is what a replacement is found by
        name = known[tab]["name"]
    panes = known[tab]["panes"]
    pane, problem = None, ""
    if kept is not None:
        if kept in panes:
            pane = kept
        else:
            problem = (f"no agent is listed in pane {kept}, registered in tab {name!r}; "
                       "if the lead moved, register again from its pane")
    elif len(panes) == 1:
        pane = kept = panes[0]
    elif panes:
        problem = f"tab {name!r} has {len(panes)} agent panes and none is registered; register again from the lead's pane"
    else:
        problem = f"the tabs command lists no pane for tab {name!r}"
    new.update(tab=tab, name=name, pane=kept)
    return Lead(claim, tab, name, pane, True, problem, kept, was), new


# ---------------------------------------------------------------- queue agents

def queue_agent(env: Mapping[str, str], proc_cgroup: str = "/proc/self/cgroup") -> bool:
    """Whether the caller is an agent the queue started, by the scope it runs in or the variable it got. A guard against
    mistakes, not a security boundary."""
    if env.get(QUEUE_ENV):
        return True
    try:
        with open(proc_cgroup, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return False
    return any(seg.startswith(QUEUE_SCOPE) and seg.endswith(".scope")
               for line in text.splitlines() for seg in line.split("/"))


# ---------------------------------------------------------------- the file

def state_file(p: Placement) -> str:
    return os.path.join(paths_for(p, os.environ).state, "leads.json")


def load(path: str) -> dict[str, dict]:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise StileError(f"the lead registrations {path} cannot be read ({e}); fix or delete the file") from e
    if not (isinstance(data, dict) and all(
            isinstance(v, dict) and isinstance(v.get("tab"), str) and isinstance(v.get("name"), str)
            and isinstance(v.get("pane"), str | None) for v in data.values())):
        raise StileError(f"the lead registrations {path} are not {{claim: {{tab, name, pane}}}}; fix or delete the file")
    return data


def _save(path: str, entries: dict) -> None:
    from .agents import _write_json_atomic  # agents imports this module
    _write_json_atomic(path, entries, mode=0o600)


def _locked(path: str):
    folder = os.path.dirname(path)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    lock = os.path.join(folder, "leads.lock")
    os.close(os.open(lock, os.O_CREAT | os.O_WRONLY, 0o600))
    return _flock(folder, "leads.lock", LOCK_S)


def _refreshed(entries: dict, tabs: list[dict], why: str) -> tuple[dict[str, Lead], dict[str, dict]]:
    got = {claim: resolve(claim, e, tabs, why) for claim, e in entries.items()}
    return {c: lead for c, (lead, _) in got.items()}, {c: e for c, (_, e) in got.items()}


class Directory:
    """Every registration, resolved against one reading of the tabs. With `persist` a refreshed name or a replaced tab is
    written back. The tabs command runs only when something is registered; `tabs` is a reading the caller already has."""

    def __init__(self, m: Machine, p: Placement, *, persist: bool = False, tabs: tuple[list[dict], str] | None = None):
        path = state_file(p)
        entries = load(path)
        self.leads: dict[str, Lead] = {}
        if not entries:
            return
        if not persist:
            self.leads, _ = _refreshed(entries, *(tabs or listing(m)))
            return
        with _locked(path):  # the tabs are read under the lock, so they are never older than a registration
            entries = load(path)
            self.leads, new = _refreshed(entries, *(tabs or listing(m)))
            if new != entries:
                _save(path, new)

    def for_path(self, path: str, home: str) -> tuple[str, Lead] | None:
        """(prefix, lead) of the longest registered path prefix that covers `path`. A prefix covers its folder and what
        is under it; one that ends in `-` or `_` covers every name that starts with it, folders made later too."""
        real, best = os.path.realpath(path), None
        for claim, lead in self.leads.items():
            if not claim.startswith(PATH):
                continue
            prefix = claim[len(PATH):]
            full = os.path.realpath(home + prefix[1:] if prefix.startswith("~/") else prefix)
            partial = full.endswith(("-", "_"))
            if (real == full or real.startswith(full if partial else full.rstrip("/") + "/")) \
                    and (best is None or len(full) > best[0]):
                best = (len(full), prefix, lead)
        return best and best[1:]

    def for_issue(self, repo: str, issue: int | None = None, path: str | None = None) -> Lead | None:
        """A path prefix that covers the work's folder wins, then an issue's own registration, then its repo's; each
        also when it is unresolved."""
        if path is not None and (claimed := self.for_path(path, os.environ.get("HOME", ""))) is not None:
            return claimed[1]
        if issue is not None and (own := self.leads.get(f"{repo}#{issue}")) is not None:
            return own
        return self.leads.get(repo)

    def default(self) -> Lead | None:
        return self.leads.get(DEFAULT)

    def by_tab(self) -> list[tuple[Lead, list[str]]]:
        """One (lead, claims) per tab, by name; claims of one tab that resolve differently are listed apart."""
        out: dict[tuple, tuple[Lead, list[str]]] = {}
        for claim in sorted(self.leads):
            lead = self.leads[claim]
            out.setdefault((lead.tab, lead.last_pane, lead.problem, lead.was), (lead, []))[1].append(claim)
        return sorted(out.values(), key=lambda x: (x[0].name, x[0].tab))


def lead_for(m: Machine, p: Placement, repo: str, issue: int | None = None, path: str | None = None) -> Lead | None:
    """Who leads this repo (or this issue of it, or the folder `path` the work is in), and in which pane now. None: nobody
    is registered. A Lead with a
    `problem` cannot be reached now; its work waits and the owner is told."""
    return Directory(m, p, persist=True).for_issue(repo, issue, path)


def keep_current(m: Machine, p: Placement) -> str:
    """Write refreshed names and replaced tabs back, so a later lookup still finds them. "" or why it could not: a
    notice must go out either way."""
    try:
        Directory(m, p, persist=True)
    except (StileError, OSError, LockBusy) as e:
        return f"the lead registrations could not be updated: {one_line(e, 200)}"
    return ""


def show(claim: str) -> str:
    return "default" if claim == DEFAULT else claim


# ---------------------------------------------------------------- the commands

def claim_of(m: Machine, args: argparse.Namespace, *, declared: bool) -> str:
    given = [x for x in (args.target, args.path, args.default or None) if x is not None]
    if len(given) != 1:
        raise Usage("give exactly one of <repo>[#issue], --path <prefix> and --default")
    if args.default:
        return DEFAULT
    if args.path is not None:
        path = os.path.expanduser(args.path)
        if not os.path.isabs(path):
            raise Usage("--path needs an absolute path or one that starts with ~/")
        return PATH + os.path.normpath(path)
    repo, issue = args.target, None
    if "#" in repo:
        found = _ISSUE.fullmatch(repo)
        if not found:
            raise Usage(f"{repo!r} is not <repo> or <repo>#<issue number>")
        repo, issue = found.group(1), found.group(2)
    if declared:  # a registration of a repo the machine file dropped can still be removed
        m.repo(repo)
    return repo if issue is None else f"{repo}#{issue}"


def _calling(m: Machine, tabs: list[dict], env: Mapping[str, str]) -> tuple[str | None, str | None]:
    """(tab ID, pane) of the caller, from the machine file's pane variable."""
    pane = next((env[k] for k in m.agents.pane_env if env.get(k)), None)
    return next((t["tab"] for t in tabs if pane and t.get("pane") == pane), None), pane


def _find(tabs: list[dict], spec: str) -> str:
    known = by_id(tabs)
    if spec in known:
        return spec
    same = sorted(i for i, t in known.items() if t["name"] == spec)
    if len(same) != 1:
        raise Refused(f"no tab has the ID or name {spec!r}" if not same else
                      f"{len(same)} tabs are named {spec!r} ({', '.join(same)}); give the ID")
    return same[0]


def _guard(env: Mapping[str, str], caller: str | None, others: bool, entries: dict) -> None:
    """An agent may register its own tab. To act on another tab it must lead something. The owner's shell may do both.
    A guard against mistakes only: a lead's subagents share its tab, and an agent of a program that sets none of
    AGENT_ENV looks like the owner."""
    if queue_agent(env):
        raise Refused("an agent of the queue cannot change the registrations")
    if not any(env.get(k) for k in AGENT_ENV):
        return
    if caller is None:
        raise Refused("an agent that is in no tab cannot change the registrations")
    if others and not any(e["tab"] == caller for e in entries.values()):
        raise Refused("an agent that leads nothing may only register or unregister its own tab; "
                      "ask a registered lead, or run this in a plain shell")


def _taken(claim: str, old: Lead, take_over: bool) -> None:
    """Refuse to take `claim` from a tab that is there (or may be: several have its name) without --take-over."""
    live = old.there or old.there is False and "tabs have its name" in old.problem
    if (live or old.there is None) and not take_over:
        raise Refused(f"{show(claim)} is led by {old.name!r} (tab {old.tab}); --take-over takes it from them")


def register(m: Machine, p: Placement, claim: str, *, tab: str | None, take_over: bool,
             env: Mapping[str, str]) -> tuple[Lead, Lead | None]:
    """(the new lead, the one it replaced)."""
    path = state_file(p)
    with _locked(path):
        entries = load(path)
        tabs, why = listing(m)
        if why:
            raise StileError(f"cannot register without the tabs: {why}")
        leads, entries = _refreshed(entries, tabs, why)
        caller, pane = _calling(m, tabs, env)
        if tab is not None:
            target = _find(tabs, tab)
        elif caller is not None:
            target = caller
        else:
            raise Refused(("this process is in no tab (no " + " or ".join(m.agents.pane_env) + " is set)" if not pane
                           else f"the tabs command lists no tab with pane {pane}") + "; give --tab <id or name>")
        old = leads.get(claim)
        _guard(env, caller, target != caller, entries)
        if old is not None and old.tab != target:
            _taken(claim, old, take_over)
        else:
            old = None
        found = by_id(tabs)[target]
        own = pane if target == caller else (found["panes"][0] if len(found["panes"]) == 1 else None)
        lead, entries[claim] = resolve(claim, {"tab": target, "name": found["name"], "pane": own}, tabs, "")
        _save(path, entries)
    return lead, old


def unregister(m: Machine, p: Placement, claim: str, *, take_over: bool, env: Mapping[str, str]) -> Lead:
    path = state_file(p)
    with _locked(path):
        entries = load(path)
        if claim not in entries:
            raise Refused(f"nobody is registered for {show(claim)}")
        tabs, why = listing(m)
        leads, entries = _refreshed(entries, tabs, why)
        caller, _ = _calling(m, tabs, env)
        old = leads[claim]
        _guard(env, caller, old.tab != caller, entries)
        # with the tabs unknown nothing says the other tab is live, and the owner must be able to remove it
        if old.tab != caller and old.there is not None:
            _taken(claim, old, take_over)
        del entries[claim]
        _save(path, entries)
    return old


def _wsl(p: Placement) -> None:
    if p != "wsl":
        raise Usage("stile lead works on WSL only (the registrations and the queue live there)")


def cmd_register(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    _wsl(p)
    claim = claim_of(m, args, declared=True)
    lead, old = register(m, p, claim, tab=args.tab, take_over=args.take_over, env=os.environ)
    text = f"{lead.name} (tab {lead.tab}, pane {lead.pane or '?'}) leads {show(claim)}"
    if old is not None:
        text += f"; taken from {old.name!r} (tab {old.tab}{', which was gone' if old.there is False else ''})"
    if lead.problem:
        text += f"\nwarning: {lead.problem}"
    return {"claim": show(claim), "lead": asdict(lead), "replaced": old and asdict(old), "text": text + "\n"}


def cmd_unregister(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    _wsl(p)
    claim = claim_of(m, args, declared=False)
    old = unregister(m, p, claim, take_over=args.take_over, env=os.environ)
    return {"claim": show(claim), "removed": asdict(old),
            "text": f"{old.name!r} (tab {old.tab}) no longer leads {show(claim)}\n"}


def cmd_list(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    _wsl(p)
    rows, lines = [], []
    for lead, claims in Directory(m, p, persist=True).by_tab():
        claims = [show(c) for c in claims]
        rows.append({"name": lead.name, "tab": lead.tab, "pane": lead.pane, "leads": claims, "there": lead.there,
                     "problem": lead.problem, "replaced_tab": lead.was})
        state = "there" if lead.there else "gone" if lead.there is False else "unknown"
        lines.append(f"{lead.name}  tab {lead.tab} ({state})  pane {lead.pane or '-'}  leads {', '.join(claims)}")
        if lead.was:
            lines.append(f"  took over from tab {lead.was} by having its name; register again to confirm")
        if lead.problem:
            lines.append(f"  unresolved: {lead.problem}")
    return {"leads": rows, "text": "\n".join(lines or ["no lead is registered"]) + "\n"}


def _claim_args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("target", nargs="?", metavar="<repo>[#issue]")
    sub.add_argument("--path", metavar="PREFIX", help="work under this folder that `stile agents` reports")
    sub.add_argument("--default", action="store_true", help="what no other registration covers")
    sub.add_argument("--take-over", action="store_true", help="also when another live tab leads it")


def _register_args(sub: argparse.ArgumentParser) -> None:
    _claim_args(sub)
    sub.add_argument("--tab", metavar="ID_OR_NAME", help="register this tab, not the calling one")


cli.register("lead register", _register_args, cmd_register)
cli.register("lead unregister", _claim_args, cmd_unregister)
cli.register("lead list", lambda sub: None, cmd_list)
