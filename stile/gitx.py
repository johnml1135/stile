"""Real git, bypassing the shim, and a runner that returns a GitResult (spec 4.3)."""
from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from . import spawn
from .errors import GitError

if TYPE_CHECKING:
    from .machine import Machine, Placement

_REAP_S = 5.0


@dataclass(frozen=True, slots=True)
class GitResult:
    argv: tuple[str, ...]
    code: int
    out: str
    err: str
    timed_out: bool
    raw: bytes = b""  # the stdout bytes, kept only when run_git(raw=True)

    def to_json(self) -> dict:
        return {"argv": list(self.argv), "code": self.code, "out": self.out, "err": self.err,
                "timed_out": self.timed_out}


# The one status every safety decision reads. User config can hide files from a plain `git status`
# (status.showUntrackedFiles=no, a submodule's ignore setting), so each hiding knob is overridden here and the same
# arguments are used by every caller. Ignored files are listed separately (`ls-files --others --ignored`).
# Every safety read also ignores a daemon's or a cache's view of the tree.
SAFETY = ("-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false")
STATUS_ALL = (*SAFETY, "-c", "status.showUntrackedFiles=all", "-c", "status.submoduleSummary=false", "status",
              "--porcelain=v1", "-z", "--untracked-files=all", "--ignore-submodules=none")


def real_git(m: Machine, p: Placement) -> str:
    """The git named in machine.toml, never a PATH lookup. Only tests set STILE_TEST_GIT."""
    return os.environ.get("STILE_TEST_GIT") or m.placements[p].git


def run_git(m: Machine, p: Placement, repo: str, *args: str, timeout_s: float = 120,
            env: Mapping[str, str] | None = None, check: bool = True, stdin: bytes | None = None, raw: bool = False) -> GitResult:
    argv = (real_git(m, p), "-C", repo, *args)
    full_env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", **(env or {})}
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=full_env, **spawn.kw())
    except OSError as e:
        result = GitResult(argv, 127, "", str(e), False)
    else:
        timed_out = False
        try:
            out, err = proc.communicate(stdin, timeout=timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            proc.kill()
            try:
                out, err = proc.communicate(timeout=_REAP_S)
            except subprocess.TimeoutExpired:  # a grandchild still holds the pipes
                out, err = b"", b""
        result = GitResult(argv, -1 if timed_out else proc.returncode, out.decode("utf-8", "replace"),
                           err.decode("utf-8", "replace"), timed_out, out if raw else b"")
    if check and (result.code != 0 or result.timed_out):
        raise GitError(result)
    return result
