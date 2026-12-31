"""A repo's write rules ([[guard.write_rules]], docs/repo-rules.md): which repo holds the file a whole-file write would
replace, and whether that file is longer than a rule allows. Paths and file reads only: no process is started."""
from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from typing import TYPE_CHECKING

from ..machine import _within

if TYPE_CHECKING:
    from ..machine import Machine, Placement, RepoFacts

CHUNK = 64 * 1024
MAX_BYTES = 4 * 1024 * 1024  # of a file with very long lines, no more is read; past this it passes


def longer_than(path: str, limit: int) -> bool:
    """Whether `path` is a regular file with more than `limit` lines; False when that cannot be told."""
    try:
        if not stat.S_ISREG(os.stat(path).st_mode):  # opening a named pipe would hang the hook
            return False
        ends, read = 0, 0
        with open(path, "rb") as f:
            while read < MAX_BYTES and (chunk := f.read(CHUNK)):
                read += len(chunk)
                ends += chunk.count(b"\n")
                if ends + (not chunk.endswith(b"\n")) > limit:  # text after the last line end is a line too
                    return True
    except OSError:
        pass
    return False


def _linked_worktree(folder: str) -> bool:
    try:
        with open(os.path.join(folder, ".git"), "rb") as f:
            where = f.read(4096).replace(b"\\", b"/")
    except OSError:  # none, or a clone's or other repository's own folder
        return False
    return b"/worktrees/" in where and b"/modules/" not in where  # not a submodule's


def _root(target: str, base: str, worktrees: bool, p: Placement) -> str:
    """The root `target`'s path is told from: the nearest linked worktree under `base`, else `base` itself (the clone),
    or its first folder (the worktrees folder)."""
    folder = os.path.dirname(target)
    while _within(folder, base, p) and not _within(base, folder, p):
        if _linked_worktree(folder):
            return folder
        folder = os.path.dirname(folder)
    return os.path.join(base, os.path.relpath(target, base).split(os.sep)[0]) if worktrees else base


def holding(m: Machine, p: Placement, path: str, cwd: str) -> Iterator[tuple[RepoFacts, str, str]]:
    """(repo, path from its root with "/", the file) for the repo with write rules whose clone or worktrees folder holds
    the file a write to `path` would change: links followed, `..` resolved."""
    target = os.path.realpath(os.path.join(cwd, path))
    for r in m.repos:
        if p not in r.placements or not r.manifest or not r.manifest.write_rules:
            continue
        for folder, worktrees in ((r.clone(m, p), False), (r.worktrees[p], True)):
            base = os.path.realpath(folder)
            if _within(target, base, p) and not _within(base, target, p):
                rel = os.path.relpath(target, _root(target, base, worktrees, p))
                yield r, rel.replace(os.sep, "/"), target
                return
