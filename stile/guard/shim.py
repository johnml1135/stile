"""The git shim's Python half (spec 4.6.3): evaluate one git call, then exec the real git, or refuse.

Run as `python -m stile.guard.shim --real <git> -- <git args...>` by the generated sh shim. Any failure inside the
guard is logged to guard/errors.log and the real git runs anyway (fail open). Standard library plus stile only.
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from typing import NoReturn, TextIO

from ..machine import Machine, Placement, load
from ..paths import Paths, paths_for
from ..placement import detect
from .. import spawn
from . import state
from .decide import Call, evaluate
from .rules import GitFacts

Execv = Callable[[str, list[str]], None]


def default_execv(real: str, argv: list[str]) -> NoReturn:
    """Replace this process with git. Windows has no true exec (os.execv spawns and returns at once), so run it and
    relay its exit code there."""
    if os.name == "nt":
        sys.stdout.flush()
        sys.exit(subprocess.run(argv, **spawn.kw()).returncode)
    os.execv(real, argv)
    raise SystemExit(127)  # unreachable


def _split(argv: list[str]) -> tuple[str | None, list[str]]:
    """`--real <git> -- <args...>` into (real, args)."""
    real: str | None = None
    rest = list(argv)
    while rest:
        a = rest[0]
        if a == "--":
            rest = rest[1:]
            break
        if a == "--real" and len(rest) > 1:
            real, rest = rest[1], rest[2:]
            continue
        break
    return real, rest


def _decide(real: str, args: list[str], *, m: Machine | None, p: Placement | None, paths: Paths | None,
            env: Mapping[str, str], cwd: str, now: float, stderr: TextIO) -> int | None:
    """Evaluate the call. Returns 1 to refuse, or None to run git. Raises on an internal failure."""
    if p is None:
        p = detect()
    if paths is None:
        paths = paths_for(p, os.environ)
    try:
        if m is None:
            m = load()
        guard = m.guardrails
        call = Call(enforcer="shim", placement=p, argv=("git", *args), command=None, cwd=cwd, env=env, session=None)
        s = state.load(paths)
        verdict = evaluate(call, guard.rules, s, facts=GitFacts(m, p), agent_env=guard.agent_env)
    except Exception as e:  # noqa: BLE001 - fail open, but say why
        state.log_error(paths, f"shim: {type(e).__name__}: {e}", now)
        return None
    try:  # bookkeeping never changes the verdict
        state.record_call(paths, call, now, idle_gap_s=guard.idle_gap_s, agent_env=guard.agent_env,
                          ppid=os.getppid())
        if verdict.action != "pass":
            state.record_verdict(paths, call, verdict, now, agent_env=guard.agent_env)
    except Exception as e:  # noqa: BLE001
        state.log_error(paths, f"shim bookkeeping: {type(e).__name__}: {e}", now)
    if verdict.action == "block":
        print(verdict.message, file=stderr)
        return 1
    if verdict.action in ("warn", "allow") and verdict.message:
        print(verdict.message, file=stderr)
    return None


def main(argv: list[str], *, execv: Execv | None = None, m: Machine | None = None, p: Placement | None = None,
         paths: Paths | None = None, env: Mapping[str, str] | None = None, cwd: str | None = None,
         stderr: TextIO | None = None, now: float | None = None) -> NoReturn:
    err = sys.stderr if stderr is None else stderr
    real, args = _split(argv)
    if real is None:
        print("stile shim: --real <git> is required, so there is no git to run", file=err)
        sys.exit(127)
    try:
        refused: int | None = None
        try:
            refused = _decide(real, args, m=m, p=p, paths=paths, env=os.environ if env is None else env,
                              cwd=os.getcwd() if cwd is None else cwd, now=time.time() if now is None else now,
                              stderr=err)
        except Exception as e:  # noqa: BLE001 - not even the paths could be found: nowhere to log, still fail open
            try:
                if paths is not None:
                    state.log_error(paths, f"shim: {type(e).__name__}: {e}")
            except Exception:  # noqa: BLE001
                pass
        if refused is not None:
            sys.exit(refused)
        try:
            (execv or default_execv)(real, [real, *args])
        except OSError as e:
            print(f"stile shim: cannot run {real}: {e}", file=err)
            sys.exit(127)
    except KeyboardInterrupt:
        sys.exit(130)
    sys.exit(0)  # a test's execv may return


if __name__ == "__main__":
    main(sys.argv[1:])
