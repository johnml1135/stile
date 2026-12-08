"""stile notice: a message the profile shows until a deadline, kept on both placements (spec 4.4.17)."""
from __future__ import annotations

import argparse
import json
import os
import re
import time
from dataclasses import asdict, dataclass

from . import cli
from .cli import run_other
from .errors import Refused, Unreachable, Usage
from .machine import Machine, Placement
from .paths import Paths, paths_for
from .placement import other_placement_argv

_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


@dataclass(frozen=True, slots=True)
class Notice:
    text: str
    until: float

    def to_json(self) -> dict:
        return asdict(self)


def _file(paths: Paths) -> str:
    return os.path.join(paths.state, "notice.json")


def read(paths: Paths, now: float) -> Notice | None:
    try:
        with open(_file(paths), encoding="utf-8") as f:
            raw = json.load(f)
        n = Notice(str(raw["text"]), float(raw["until"]))
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return n if n.until > now else None


def write(paths: Paths, text: str, until: float) -> Notice:
    os.makedirs(paths.state, exist_ok=True)
    n = Notice(text, until)
    tmp = _file(paths) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(n.to_json(), f)
    os.replace(tmp, _file(paths))
    return n


def clear(paths: Paths) -> None:
    try:
        os.remove(_file(paths))
    except FileNotFoundError:
        pass


def parse_duration(text: str) -> int:
    m = re.fullmatch(r"(\d+)([smhd])", text.strip())
    if not m or int(m.group(1)) == 0:
        raise Usage(f"bad duration {text!r}: use a number and s, m, h or d (for example 2h)")
    return int(m.group(1)) * _UNITS[m.group(2)]


def _paths(p: Placement) -> Paths:
    return paths_for(p, os.environ)


def _both(m: Machine, p: Placement, argv: list[str], args: argparse.Namespace) -> None:
    if args.this_only:
        return
    try:
        result = run_other(other_placement_argv(m, p, [*argv, "--this-only", "--json"]))
    except Unreachable as e:
        raise Unreachable(f"done here, but the other placement did not answer: {e}") from e
    if result.get("ok") is False:
        raise Refused(f"done here, but the other placement refused: {result.get('error', {}).get('message')}")


def _common(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("--this-only", action="store_true", help=argparse.SUPPRESS)


def _set_args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("--text", required=True)
    sub.add_argument("--for", dest="duration", metavar="DURATION", help="for example 90m, 2h or 1d")
    sub.add_argument("--until", type=float, help=argparse.SUPPRESS)
    _common(sub)


def rerender(m: Machine, p: Placement) -> None:
    """Re-render the Codex AGENTS.md through the guard-mode hook (spec 7.7); a failure never fails the notice."""
    try:
        from .guard import hook
        from .guard.state import load as load_state
        hook.on_mode_change(m, p, load_state(_paths(p)).mode)
    except Exception:  # noqa: BLE001 - the notice itself is already written
        pass


def cmd_notice_set(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    if (args.duration is None) == (args.until is None):
        raise Usage("give --for DURATION")
    until = args.until if args.until is not None else time.time() + parse_duration(args.duration)
    n = write(_paths(p), args.text, until)
    rerender(m, p)
    _both(m, p, ["notice", "set", f"--text={n.text}", f"--until={n.until!r}"], args)
    return n.to_json()


def cmd_notice_clear(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    clear(_paths(p))
    rerender(m, p)
    _both(m, p, ["notice", "clear"], args)
    return {}


cli.register("notice set", _set_args, cmd_notice_set)
cli.register("notice clear", _common, cmd_notice_clear)
