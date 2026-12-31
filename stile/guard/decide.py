"""The guard decision: one call, the rules and the mode in, a Verdict out (spec 4.6 and 4.7). Pure: it writes nothing;
git state is read only through the injected GitFacts, and only after a rule's argv prefix matched."""
from __future__ import annotations

import dataclasses
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from .. import actson, pathglob
from . import rules as rules_mod, writes
from .rules import GitFacts

if TYPE_CHECKING:
    from ..machine import Machine, Placement, Rule
    from .state import GuardState

DEFAULT_AGENT_ENV = ("CLAUDECODE", "CODEX_THREAD_ID", "CODEX_SANDBOX", "PI_CODING_AGENT", "ANTIGRAVITY_AGENT")
OWNER_ONLY = "STILE_ALLOW is owner-only."
WARN_SUFFIX = "(this will be blocked after the warn period)"
# STILE_ALLOW=1 set in the command text: sh (`STILE_ALLOW=1 cmd`, `export STILE_ALLOW=1`) or PowerShell ($env:).
_ALLOW_TEXT = re.compile(r"(?<![\w$:])STILE_ALLOW=['\"]?1(?![\w])|\$env:STILE_ALLOW\s*=\s*['\"]?1(?![\w])",
                         re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class Call:
    enforcer: Literal["shim", "claude", "codex"]
    placement: Placement
    argv: tuple[str, ...] | None
    command: str | None
    cwd: str
    env: Mapping[str, str]
    session: str | None
    powershell: bool = False  # the Claude hook's PowerShell tool: tokenise as PowerShell, not sh


@dataclass(frozen=True, slots=True)
class Verdict:
    rule: str | None
    action: Literal["pass", "warn", "block", "allow"]
    message: str
    rules: tuple[str, ...] = ()  # every rule that fired, first = `rule`; G-ALLOW joins on a refused STILE_ALLOW
    stile_allow: bool | None = None  # None: not used; True: honoured (owner); False: refused (an agent set it)

    def to_json(self) -> dict:
        return {"rule": self.rule, "action": self.action, "message": self.message, "rules": list(self.rules),
                "stile_allow": self.stile_allow}


def is_agent(call: Call, agent_env: tuple[str, ...] = DEFAULT_AGENT_ENV) -> bool:
    """An agent's call: any agent_env name is set. A Claude tool call is always an agent's, whatever the hook's
    environment carries, so STILE_ALLOW can never be honoured through the Claude hook."""
    return call.enforcer == "claude" or any(name in call.env for name in agent_env)


def allow_requested(call: Call) -> bool:
    if call.env.get("STILE_ALLOW") == "1":
        return True
    return call.command is not None and bool(_ALLOW_TEXT.search(call.command))


def message(rule: Rule, action: str, *, owner_only: bool = False) -> str:
    why = f"{rule.why} {OWNER_ONLY}" if owner_only and OWNER_ONLY not in rule.why else rule.why
    if action == "block":
        return f"stile: blocked [{rule.id}] {why} Use: {rule.use}"
    if not rule.blocks:
        return f"stile: warning [{rule.id}] {why} Use: {rule.use}"
    return f"stile: warning [{rule.id}] {why} Use: {rule.use} {WARN_SUFFIX}"


def _repo_rules(m: Machine | None, call: Call, simples) -> Iterator[tuple[Rule, list]]:
    """Each manifest rule to try, named `repo:id`, with the simple commands that act on its repo. A line that does not
    parse has none, so no manifest rule fires on it."""
    if m is None or simples is None or call.enforcer != "claude" \
            or not any(r.manifest and r.manifest.rules for r in m.repos):
        return
    acted: dict[str, list] = {}
    for s in simples:
        for repo in actson.repos_of(m, s, call.placement, call.env):
            acted.setdefault(repo.name, []).append(s)
    for r in m.repos:
        if r.name in acted and r.manifest:
            for rule in r.manifest.rules:
                if not (rule.allow_env and call.env.get(rule.allow_env) == "1"):
                    yield dataclasses.replace(rule, id=f"{r.name}:{rule.id}"), acted[r.name]


def evaluate(call: Call, rules: tuple[Rule, ...], state: GuardState, *, facts: GitFacts | None = None,
             agent_env: tuple[str, ...] = DEFAULT_AGENT_ENV, machine: Machine | None = None) -> Verdict:
    """The verdict for `call`: pass, warn or block by the mode, or allow for the owner's STILE_ALLOW=1.

    The first rule that fires (in machine.toml order) names the verdict; in block mode the first blocking rule does,
    and a rule with blocks = false only ever warns. A rule that cannot be evaluated is skipped. With `machine`, the
    manifest rules of each repo the call acts on follow `rules` (the hook only).
    """
    facts = facts if facts is not None else GitFacts(None, call.placement)
    try:
        simples = rules_mod.simple_commands(call)
    except Exception:  # noqa: BLE001 - fail open to the raw-text rules
        simples = None
    fired: list[Rule] = []
    candidates = [(rule, simples, rules_mod.hits) for rule in rules]
    try:
        candidates += [(rule, meets, rules_mod.repo_hits) for rule, meets in _repo_rules(machine, call, simples)]
    except Exception:  # noqa: BLE001 - fail open
        pass
    for rule, meets, matches in candidates:
        if call.enforcer not in rule.enforcers or call.placement not in rule.placements:
            continue
        try:
            if matches(rule, call, meets, facts):
                fired.append(rule)
        except Exception:  # noqa: BLE001 - fail open
            continue
    return _verdict(call, fired, rules, state, agent_env)


def evaluate_write(call: Call, path: str, rules: tuple[Rule, ...], state: GuardState, *, machine: Machine,
                   agent_env: tuple[str, ...] = DEFAULT_AGENT_ENV) -> Verdict:
    """The verdict for a whole-file write of `path`: the write rules of the repo holding that file (never a machine rule;
    `rules` only says whether G-ALLOW exists)."""
    fired = []
    for repo, rel, target in writes.holding(machine, call.placement, path, call.cwd):
        for rule in repo.manifest.write_rules:
            if call.placement not in rule.placements or rule.allow_env and call.env.get(rule.allow_env) == "1":
                continue
            if rule.paths and not pathglob.Matcher(rule.paths, call.placement == "windows").match(rel):
                continue
            if writes.longer_than(target, rule.max_lines):
                fired.append(dataclasses.replace(rule, id=f"{repo.name}:{rule.id}"))
    return _verdict(call, fired, rules, state, agent_env)


def _verdict(call: Call, fired: list, rules: tuple[Rule, ...], state: GuardState, agent_env: tuple[str, ...]) -> Verdict:
    if not fired:
        return Verdict(None, "pass", "")
    first, ids = fired[0], [r.id for r in fired]
    refused = False
    if allow_requested(call):
        if not is_agent(call, agent_env):
            return Verdict(first.id, "allow", f"stile: allowed [{first.id}] by STILE_ALLOW (owner)", tuple(ids), True)
        refused = True
        if "G-ALLOW" not in ids and any(r.id == "G-ALLOW" for r in rules):
            ids.append("G-ALLOW")
    blocking = [r for r in fired if r.blocks] if state.mode == "block" else []
    if blocking:  # in block mode a blocking rule wins over an earlier warn-only one
        first = blocking[0]
        ids = [first.id] + [i for i in ids if i != first.id]
    action = "block" if blocking else "warn"
    return Verdict(first.id, action, message(first, action, owner_only=refused), tuple(ids),
                   False if refused else None)
