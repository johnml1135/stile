"""Errors that carry stile's exit codes (spec 4.12)."""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .gitx import GitResult


class StileError(Exception):
    exit_code = 6
    kind = "internal"


class Refused(StileError):
    exit_code = 1
    kind = "refused"


class NotGone(StileError):
    """A signalled process is still running (reap): distinct from a confinement refusal."""
    exit_code = 7
    kind = "not-gone"


class UnknownRepo(Refused):
    pass


class Usage(StileError):
    exit_code = 2
    kind = "usage"


class MachineError(StileError):
    exit_code = 3
    kind = "machine"

    def __init__(self, source: str, key: str, message: str) -> None:
        super().__init__(f"{source}: {key}: {message}")
        self.source = source
        self.key = key
        self.message = message


class GitError(StileError):
    exit_code = 4
    kind = "git"

    def __init__(self, result: "GitResult") -> None:
        what = "timed out" if result.timed_out else f"failed (exit {result.code})"
        detail = (result.err or result.out).strip()
        super().__init__(f"{' '.join(result.argv)} {what}" + (f": {detail}" if detail else ""))
        self.result = result


class Unreachable(StileError):
    exit_code = 5
    kind = "unreachable"
