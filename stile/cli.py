"""The argparse tree, the COMMANDS dispatch table, exit-code mapping and --json rendering (spec 4.4).

Later tasks add commands with register(). A handler is `def cmd_x(m, p, args) -> dict` returning the payload without
the common keys. It may include `_exit` (an exit code for a normal answer such as 10); main removes it.
"""
from __future__ import annotations

import argparse
import importlib
import json
import subprocess
import sys
from collections.abc import Callable
from typing import NoReturn

from . import __version__, spawn
from .errors import NotGone, Refused, StileError, Unreachable, Usage, MachineError, GitError
from .machine import PLACEMENTS, Machine, Placement, load
from .placement import detect, other_placement_argv

# Command modules register on import; later tasks append theirs here.
COMMAND_MODULES = ("clones", "fetch", "worktrees", "removal_log", "twin", "land", "buildenv", "notice", "profile", "doctor", "guard.hook", "install", "heal", "reap", "agents", "ram", "usage", "run", "manifest", "metrics", "cpureport", "claudeupdate", "trim", "sweep", "scratch", "agy_prune", "view", "leads", "queue_cmd", "scorecard")

Handler = Callable[[Machine, Placement, argparse.Namespace], dict]

COMMANDS: dict[str, Handler] = {}
_CONFIGURE: dict[str, Callable[[argparse.ArgumentParser], None]] = {}
_READ_ONLY: set[str] = set()
_HELP: dict[str, str] = {}
_DESCRIPTION: dict[str, str] = {}

GROUP_HELP: dict[str, str] = {
    "agy": "Manage Antigravity CLI state and retention on this placement.",
    "claude": "Manage Claude Code updates on this placement.",
    "cpu": "Report where CPU time went from the local metrics store.",
    "guard": "Inspect and manage guardrail rules and events.",
    "lead": "Register which tab leads a repo, issue, path prefix or default.",
    "metrics": "Check and query the local metrics store.",
    "notice": "Set or clear the temporary notice in the machine profile.",
    "queue": "Queue GitHub issues for headless agent implementation, review and merge.",
    "twin": "Create and remove paired twin worktrees across placements.",
    "worktree": "Create, inspect, trim, sweep and safely remove git worktrees.",
}

_KIND_EXIT = {c.kind: c.exit_code for c in (StileError, Refused, Usage, MachineError, GitError, Unreachable, NotGone)}
_OTHER_TIMEOUT_S = 60


def register(name: str, configure: Callable[[argparse.ArgumentParser], None], handler: Handler,
             *, read_only: bool = False, help: str | None = None, description: str | None = None) -> None:
    """Add a command. `name` may hold a group and subcommand ("worktree new"). A read-only command gets a
    --placement option and, when it names the other placement, is relayed there (spec 4.4.2).
    Pass `help=` to list a public command in --help; omit it for internal entry points."""
    COMMANDS[name] = handler
    _CONFIGURE[name] = configure
    if help is not None:
        _HELP[name] = help
    else:
        _HELP.pop(name, None)
    if description is not None:
        _DESCRIPTION[name] = description
    else:
        _DESCRIPTION.pop(name, None)
    if read_only:
        _READ_ONLY.add(name)
    else:
        _READ_ONLY.discard(name)


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise Usage(message)


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="stile", description="The kit for this Windows and WSL machine.")
    parser.add_argument("--version", action="version", version=f"stile {__version__}")
    top = parser.add_subparsers(dest="command", metavar="<command>")
    groups: dict[tuple[str, ...], argparse._SubParsersAction] = {(): top}
    for name in sorted(_CONFIGURE):
        configure = _CONFIGURE[name]
        parts = tuple(name.split())
        for depth in range(1, len(parts)):
            key = parts[:depth]
            if key not in groups:
                group_name = " ".join(key)
                group_help = GROUP_HELP.get(group_name)
                gkw = {"help": group_help, "description": group_help} if group_help is not None else {}
                group = groups[parts[:depth - 1]].add_parser(parts[depth - 1], **gkw)
                groups[key] = group.add_subparsers(dest=f"command{depth}", metavar="<subcommand>", required=True)
        leaf_help = _HELP.get(name)
        leaf_desc = _DESCRIPTION.get(name, leaf_help)
        lkw = {"help": leaf_help} if leaf_help is not None else {}
        if leaf_desc is not None:
            lkw["description"] = leaf_desc
        leaf = groups[parts[:-1]].add_parser(parts[-1], **lkw)
        leaf.set_defaults(_cmd=name)
        leaf.add_argument("--json", action="store_true", help="print one JSON object")
        configure(leaf)
        if name in _READ_ONLY and "--placement" not in leaf._option_string_actions:
            leaf.add_argument("--placement", choices=PLACEMENTS, help="run on this placement and relay its answer")
    return parser


def emit(payload: dict, *, p: Placement | None, json_mode: bool, raw: bool = False) -> None:
    """Print a payload. JSON mode (or raw, for hook output) prints exactly one object."""
    if raw:
        print(json.dumps(payload))
    elif json_mode:
        print(json.dumps({"ok": payload.get("ok", True), "placement": p, "stile": __version__, **payload}))
    elif isinstance(payload.get("text"), str):
        print(payload["text"], end="" if payload["text"].endswith("\n") else "\n")
    elif payload.get("ok") is False:
        print(f"stile: {payload['error']['message']}", file=sys.stderr)
    elif payload:
        print(json.dumps(payload, indent=2))


class Relayed(dict):
    """The other placement's JSON object, unchanged, plus the exit code it answered with."""

    def __init__(self, payload: dict, exit_code: int) -> None:
        super().__init__(payload)
        self.exit_code = exit_code


def run_other(argv: list[str]) -> dict:
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=_OTHER_TIMEOUT_S, stdin=subprocess.DEVNULL,
                              **spawn.kw())
    except subprocess.TimeoutExpired as e:
        raise Unreachable(f"the other placement was still running after {_OTHER_TIMEOUT_S} s and did not answer "
                          "(slow, not necessarily down)") from e
    except OSError as e:
        raise Unreachable(f"the other placement did not answer ({type(e).__name__}: {e})") from e
    try:
        result = json.loads(proc.stdout)
    except ValueError:
        result = None
    if not isinstance(result, dict):
        raise Unreachable(f"the other placement gave no JSON (exit {proc.returncode}): {proc.stderr.strip()[:300]}")
    return Relayed(result, proc.returncode)


def relay_other(m: Machine, p: Placement, argv: list[str], runner: Callable[[list[str]], dict] | None = None) -> dict:
    """Run the same read-only command on the other placement and return its JSON unchanged (spec 4.4.2)."""
    wanted = list(argv) if "--json" in argv else [*argv, "--json"]
    return (runner or run_other)(other_placement_argv(m, p, wanted))


def _fail(e: StileError, p: Placement | None, json_mode: bool) -> int:
    emit({"ok": False, "error": {"kind": e.kind, "message": str(e)}}, p=p, json_mode=json_mode)
    return e.exit_code


def _utf8_stdout() -> None:
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure is not None:  # Windows pipes default to cp1252
        reconfigure(encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    _utf8_stdout()
    json_mode = "--json" in argv
    p: Placement | None = None
    # Hook output follows Claude Code's contract: on any error exit 0 and print {} (profile --hook, hook
    # session-start) or nothing (hook pre-tool-use, spec 4.4.16).
    hook = argv[:1] == ["hook"]
    agy_fmt = "--format=agy" in argv or any(a == "--format" and b == "agy" for a, b in zip(argv, argv[1:]))
    silent = argv[:2] == ["hook", "pre-tool-use"] and not agy_fmt
    try:
        args = build_parser().parse_args(argv)
        if not hasattr(args, "_cmd"):
            raise Usage("a command is required (see stile --help)")
        json_mode = args.json
        hook = args._cmd.startswith("hook ") or bool(getattr(args, "hook", False))
        if args._cmd in ("hook session-start", "hook pre-tool-use", "hook pre-invocation"):
            return _run_hook(args)
        if args._cmd == "guard shim":  # fails open itself: it loads the machine only for the real git
            return COMMANDS[args._cmd](None, None, args) and 0  # type: ignore[arg-type]
        p = detect()
        m = load()
        name = args._cmd
        target = getattr(args, "placement", None)
        if name in _READ_ONLY and target in PLACEMENTS and target != p:
            payload = relay_other(m, p, argv)
            code = getattr(payload, "exit_code", None)
            if code is None:
                code = 0 if payload.get("ok", True) else _KIND_EXIT.get(payload.get("error", {}).get("kind"), 6)
            emit(payload, p=p, json_mode=json_mode, raw=json_mode)
            return code
        payload = COMMANDS[name](m, p, args)
        code = payload.pop("_exit", 0)
        emit(payload, p=p, json_mode=json_mode, raw=hook)
        return 0 if hook else code  # Claude Code reads the object, not the code
    except SystemExit as e:  # --help and --version
        if hook:
            if not silent and e.code not in (0, None):
                print("{}")
            return 0  # Claude Code reads exit 2 as a blocking error; agy expects a JSON object
        return e.code if isinstance(e.code, int) else 0
    except StileError as e:
        return _hook_empty(silent) if hook else _fail(e, p, json_mode)
    except Exception as e:  # noqa: BLE001 - the contract is exit 6 with a JSON error, never a traceback
        return _hook_empty(silent) if hook else _fail(StileError(f"{type(e).__name__}: {e}"), p, json_mode)


def _hook_empty(silent: bool = False) -> int:
    if not silent:
        print("{}")
    return 0


def _run_hook(args: argparse.Namespace) -> int:
    """`stile hook ...`: the handler loads the machine itself and fails open, so main loads nothing for it."""
    try:
        out = str(COMMANDS[args._cmd](None, None, args).get("_stdout") or "")  # type: ignore[arg-type]
    except Exception:  # noqa: BLE001 - the handlers log; a failure past them still must not reach Claude Code
        out = "" if args._cmd == "hook pre-tool-use" and getattr(args, "format", "claude") != "agy" else "{}"
    if out:
        print(out)
    return 0


def load_commands() -> None:
    for name in COMMAND_MODULES:
        importlib.import_module(f"{__package__}.{name}")


load_commands()
