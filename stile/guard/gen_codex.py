"""Generators for Codex (spec 4.6.5 and 4.5.4): the stile block in rules/default.rules, and the wholly generated
AGENTS.md. Both are rewritten by `stile install` and again whenever the guard mode or the notice changes."""
from __future__ import annotations

import dataclasses
import ntpath
import os
import posixpath
from typing import TYPE_CHECKING

from .. import __version__
from . import rules as rules_mod
from .gen_shim import END_LINE, _write, begin_line, managed_block, template
from .state import GuardMode, GuardState, load as load_state

if TYPE_CHECKING:
    from ..machine import Machine, Placement
    from ..paths import Paths


def _starlark(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ") + '"'


def _rule_lines(m: Machine, p: Placement) -> list[str]:
    out: list[str] = []
    seen: set[tuple[str, ...]] = set()
    for rule in m.guardrails.rules:
        if "codex" not in rule.enforcers or p not in rule.placements or not rule.blocks:
            continue
        for pre in rules_mod.codex_prefixes(rule):
            if pre in seen:
                continue
            seen.add(pre)
            pattern = ", ".join(_starlark(t) for t in pre)
            why = f"stile: blocked [{rule.id}] {rule.why} Use: {rule.use}"
            out.append(f'prefix_rule(pattern=[{pattern}], decision="forbidden", justification={_starlark(why)})')
    return out


def render_rules(m: Machine, p: Placement, mode: GuardMode) -> str:
    """The managed block. In warn mode it is empty: Codex rules cannot warn, and a prompt would stall unattended runs."""
    body = _rule_lines(m, p) if mode == "block" else []
    return "\n".join([begin_line(m), *body, END_LINE]) + "\n"


def render_agents(m: Machine, p: Placement, *, guard: GuardState | None = None) -> str:
    """~/.codex/AGENTS.md: a header, the rendered profile with its live fields as pointers, one line to the repo."""
    from .. import profile
    guard = guard or GuardState()
    text = profile.render_profile(m, p, notice=None, guard=guard, now=0.0, live=False)
    return (template("agents.md").replace("@@VERSION@@", __version__).replace("@@DIGEST@@", m.digest[:8])
            .replace("@@PROFILE@@", text.rstrip("\n")))


def _join(p: Placement):
    return ntpath.join if p == "windows" else posixpath.join


def rules_path(p: Placement, paths: Paths) -> str:
    return _join(p)(paths.codex_home, "rules", "default.rules")


def agents_path(p: Placement, paths: Paths) -> str:
    return _join(p)(paths.codex_home, "AGENTS.md")


def write_rules(m: Machine, p: Placement, mode: GuardMode, paths: Paths) -> bool:
    """Put the block into default.rules (created if absent), keeping every other line. True when the file changed."""
    path = rules_path(p, paths)
    try:
        with open(path, "rb") as f:
            old = f.read().decode("utf-8")
    except FileNotFoundError:
        old = ""
    lines = render_rules(m, p, mode).rstrip("\n").split("\n")
    new = managed_block(old, lines[0], lines[-1], "\n".join(lines[1:-1]))
    return new != old and _write(path, new)


def write_agents(m: Machine, p: Placement, paths: Paths) -> bool:
    guard = load_state(paths)
    return _write(agents_path(p, paths), render_agents(m, p, guard=guard))


def refresh(m: Machine, p: Placement, mode: GuardMode, paths: Paths | None = None) -> None:
    """Regenerate both Codex files for `mode` on this placement (the `on_mode_change` hook, spec 4.6.5 and 7.7)."""
    from ..paths import paths_for
    paths = paths or paths_for(p, os.environ)
    write_rules(m, p, mode, paths)
    guard = dataclasses.replace(load_state(paths), mode=mode)
    _write(agents_path(p, paths), render_agents(m, p, guard=guard))
