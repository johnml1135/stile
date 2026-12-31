"""The repos a command acts on, told from paths alone (stile#220, #221): the folder each simple command runs in and the
paths among its arguments. No git and no other process is started: the hook runs this for every command."""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from .guard.rules import Simple, resolve

if TYPE_CHECKING:
    from .machine import Machine, Placement, RepoFacts

# options whose next word is a path even when it has no separator (`-C example-app`)
_DIR_OPTS = {"-C", "--manifest-path", "--project", "--directory"}
_PWD = re.compile(r"\$(\{PWD\}|PWD\b)")


def _path_words(argv: Sequence[str]) -> list[str]:
    """The arguments that may name a path: the value of a directory option or of any `--x=`, and every other word with
    a separator or a leading `~`. A word with a line break is text, not a path."""
    out, after_dir = [], False
    for w in argv[1:]:
        if w.startswith("-"):
            _, eq, value = w.partition("=")
            after_dir = w in _DIR_OPTS
        else:
            value = w if after_dir or "/" in w or "\\" in w or w.startswith("~") else ""
            after_dir = False
        if value and "\n" not in value:
            out.append(value)
    return out


def paths_of(s: Simple, p: Placement, env: Mapping[str, str]) -> list[str]:
    """The absolute paths among `s`'s arguments; one that cannot be known (a variable) is left out."""
    out = []
    for word in _path_words(s.argv):
        if s.cwd:
            word = _PWD.sub(lambda _: s.cwd, word)
        if path := resolve(s.cwd, word, p, env):
            out.append(path)
    return out


def repos_of(m: Machine, s: Simple, p: Placement, env: Mapping[str, str]) -> list[RepoFacts]:
    """The declared repos `s` acts on: those holding its folder or one of its path arguments."""
    found = {}
    for path in ([s.cwd] if s.cwd else []) + paths_of(s, p, env):
        if r := m.repo_at(path, p):
            found[r.name] = r
    return list(found.values())
