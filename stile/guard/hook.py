"""The Claude hook (spec 4.4.16) and the `stile guard` commands (4.4.15).

`hook session-start` and `hook pre-tool-use` print Claude Code's contract and always exit 0: an internal error is
logged to guard/errors.log and the call is let through (pre-tool-use prints nothing, session-start prints `{}`).
The guard commands read and write the guard state of both placements, going through `cli.run_other` for the other one.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Callable, Mapping
from datetime import datetime

from .. import cli
from ..errors import Refused, StileError, Unreachable, Usage
from ..machine import Machine, Placement, load
from ..paths import Paths, paths_for
from ..placement import detect, other, other_placement_argv
from . import polling, state
from .decide import Call, Verdict, evaluate
from .rules import GitFacts
from .state import GuardMode

HOOK_TOOLS = ("Bash", "PowerShell")


def _on_mode_change(m: Machine, p: Placement, mode: GuardMode) -> None:
    """Regenerate the Codex rules block and AGENTS.md for the new mode on this placement (spec 4.6.5)."""
    from .gen_codex import refresh
    refresh(m, p, mode)


on_mode_change: Callable[[Machine, Placement, GuardMode], None] = _on_mode_change


def read_stdin() -> str:
    buf = getattr(sys.stdin, "buffer", None)
    if buf is not None:
        return buf.read().decode("utf-8", errors="replace")
    return sys.stdin.read()


# ---------------------------------------------------------------- the hook

def _where(p: Placement | None, paths: Paths | None) -> tuple[Placement, Paths]:
    p = p or detect()
    return p, paths or paths_for(p, os.environ)


def session_start(stdin: str, *, m: Machine | None = None, p: Placement | None = None, paths: Paths | None = None,
                  now: float | None = None, fmt: str = "claude") -> str:
    """The profile in SessionStart hook form; `{}` (and a log line) on any error."""
    try:
        p, paths = _where(p, paths)
    except Exception:  # noqa: BLE001 - nowhere to log
        return "{}"
    try:
        from .. import profile
        from ..notice import read as read_notice
        now = time.time() if now is None else now
        m = m or load()
        cwd, source = None, "startup"
        try:  # the hook input is optional: without it the short profile still renders
            data = json.loads(stdin)
            if isinstance(data, dict):
                cwd = data.get("cwd") if isinstance(data.get("cwd"), str) else None
                source = data.get("source") if isinstance(data.get("source"), str) else "startup"
        except ValueError:
            pass
        text = profile.render_short(m, p, notice=read_notice(paths, now), guard=state.load(paths), now=now,
                                    cwd=cwd, source=source)
        if fmt == "agy":
            return json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": text}}]})
        return json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}})
    except Exception as e:  # noqa: BLE001 - fail open
        state.log_error(paths, f"hook session-start: {type(e).__name__}: {e}")
        return "{}"


def pre_tool_use(stdin: str, *, m: Machine | None = None, p: Placement | None = None, paths: Paths | None = None,
                 now: float | None = None, env: Mapping[str, str] | None = None, fmt: str = "claude") -> tuple[str, int]:
    """(stdout, exit code) for one PreToolUse event. Always exit 0; any internal error gives empty output."""
    empty = "{}" if fmt == "agy" else ""
    try:
        p, paths = _where(p, paths)
    except Exception:  # noqa: BLE001 - nowhere to log
        return empty, 0
    try:
        now = time.time() if now is None else now
        data = json.loads(stdin)
        if not isinstance(data, dict):
            raise ValueError("the hook input is not a JSON object")
        if fmt == "agy":
            tool_call = data.get("toolCall")
            if not isinstance(tool_call, dict):
                raise ValueError("the hook input has no toolCall")
            if tool_call.get("name") != "run_command":
                return empty, 0
            tool_args = tool_call.get("args")
            command = tool_args.get("CommandLine") if isinstance(tool_args, dict) else None
            if not isinstance(command, str):
                raise ValueError("the hook input has no toolCall.args.CommandLine")
            poll = tool_args.get("IsDaemon") is not True and polling.polls(command)
            session = data.get("conversationId")
            powershell = p == "windows"
        else:
            tool = data.get("tool_name")
            if tool not in HOOK_TOOLS:
                return empty, 0
            tool_input = data.get("tool_input")
            command = tool_input.get("command") if isinstance(tool_input, dict) else None
            if not isinstance(command, str):
                raise ValueError("the hook input has no tool_input.command")
            poll = tool_input.get("run_in_background") is not True and polling.polls(command)
            session = data.get("session_id")
            powershell = tool == "PowerShell"
        m = m or load()
        guard = m.guardrails
        call = Call(enforcer="claude", placement=p, argv=None, command=command,
                    cwd=data.get("cwd") if isinstance(data.get("cwd"), str) else os.getcwd(),
                    env=os.environ if env is None else env, session=session if isinstance(session, str) else None,
                    powershell=powershell)
        gstate = state.load(paths)
        verdict = evaluate(call, guard.rules, gstate, facts=GitFacts(m, p), agent_env=guard.agent_env)
        if poll:  # same mode and the same records as the machine.toml rules, so it can be counted and turned down
            action = "block" if gstate.mode == "block" else "warn"
            note = "" if action == "block" else " (this will be blocked after the warn period)"
            verdict = Verdict(polling.RULE_ID, action, polling.message(fmt) + note, (polling.RULE_ID,))
        try:  # bookkeeping never changes the verdict
            state.record_call(paths, call, now, idle_gap_s=guard.idle_gap_s, agent_env=guard.agent_env,
                              ppid=os.getppid())
            if verdict.action != "pass":
                state.record_verdict(paths, call, verdict, now, agent_env=guard.agent_env)
        except Exception as e:  # noqa: BLE001
            state.log_error(paths, f"hook pre-tool-use bookkeeping: {type(e).__name__}: {e}")
        if fmt == "agy":
            # In agy, returning {"decision": "allow"} can auto-approve risky commands (ADR 0004), so warn logs only.
            if verdict.action == "block":
                return json.dumps({"decision": "deny", "reason": verdict.message}), 0
            return empty, 0
        if verdict.action == "warn":
            return json.dumps({"systemMessage": verdict.message}), 0
        if verdict.action == "block":
            return json.dumps({"hookSpecificOutput": {
                "hookEventName": "PreToolUse", "permissionDecision": "deny",
                "permissionDecisionReason": verdict.message}}), 0
        return empty, 0
    except Exception as e:  # noqa: BLE001 - fail open
        state.log_error(paths, f"hook pre-tool-use: {type(e).__name__}: {e}")
        return empty, 0


def _read_logged(what: str) -> str | None:
    try:
        return read_stdin()
    except Exception as e:  # noqa: BLE001 - fail open, but say why
        try:
            _, paths = _where(None, None)
            state.log_error(paths, f"hook {what}: reading stdin: {type(e).__name__}: {e}")
        except Exception:  # noqa: BLE001
            pass
        return None


def cmd_hook_session_start(m, p, args) -> dict:
    text = _read_logged("session-start")
    fmt = getattr(args, "format", "claude")
    return {"_stdout": "{}" if text is None else session_start(text, fmt=fmt)}


def cmd_hook_pre_tool_use(m, p, args) -> dict:
    fmt = getattr(args, "format", "claude")
    text = _read_logged("pre-tool-use")
    if text is None:
        return {"_stdout": "{}" if fmt == "agy" else ""}
    out, code = pre_tool_use(text, fmt=fmt)
    return {"_stdout": out, "_exit": code}


# ---------------------------------------------------------------- helpers for the guard commands

def _paths(p: Placement) -> Paths:
    return paths_for(p, os.environ)


def _has_other(m: Machine, p: Placement) -> bool:
    return other(p) in m.placements


def _ask_other(m: Machine, p: Placement, argv: list[str], *, done_here: bool = False) -> dict:
    """Run `stile <argv> --this-only --json` on the other placement and return its JSON object."""
    result = cli.run_other(other_placement_argv(m, p, [*argv, "--this-only", "--json"]))
    if result.get("ok") is False:
        err = result.get("error") or {}
        text = f"the other placement answered: {err.get('message')}"
        if done_here:
            text = f"done here, but {text}"
        raise {"refused": Refused, "usage": Usage, "unreachable": Unreachable}.get(err.get("kind"), StileError)(text)
    return result


def _events(paths: Paths) -> list[dict]:
    gd = state.guard_dir(paths)
    rows = state.read_jsonl(os.path.join(gd, "events.1.jsonl")) + state.read_jsonl(os.path.join(gd, "events.jsonl"))
    rows = [r for r in rows if isinstance(r.get("at"), (int, float))]
    return sorted(rows, key=lambda r: r["at"])


def _last_fix(s: state.GuardState) -> float:
    return max((float(f.get("at") or 0) for f in s.fixes), default=0.0)


def _local_summary(m: Machine, p: Placement, now: float) -> dict:
    paths = _paths(p)
    s = state.load(paths)
    allows = state.read_jsonl(os.path.join(state.guard_dir(paths), "allow.jsonl"))
    refused = [a for a in allows if a.get("honoured") is False]
    week = now - 7 * state.DAY_S
    return {"placement": p, "mode": s.mode, "agent_seconds": s.agent_seconds,
            "agent_hours": round(s.agent_seconds / 3600, 3), "review_due": s.review_due,
            "reviewed_at": s.reviewed_at,
            "events_since_fix": sum(1 for e in _events(paths) if e["at"] >= _last_fix(s)),
            "allow": {"honoured": sum(1 for a in allows if a.get("honoured") is True), "refused": len(refused)},
            "unhonoured_7d": sum(1 for a in refused if isinstance(a.get("at"), (int, float)) and a["at"] >= week)}



def _strip(result: dict) -> dict:
    return {k: v for k, v in result.items() if k not in ("ok", "stile")}


# ---------------------------------------------------------------- status

def cmd_guard_status(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    now = time.time()
    paths = _paths(p)
    mine = _local_summary(m, p, now)
    if args.this_only:
        if args.set_review_due:
            state.set_review_due(paths, True)
            mine["review_due"] = True
        return mine
    per = {p: mine}
    if _has_other(m, p):
        per[other(p)] = _strip(_ask_other(m, p, ["guard", "status"]))
    total = sum(float(s.get("agent_seconds") or 0.0) for s in per.values())
    due = state.review_due(total, m.guardrails.warn_hours) or any(s.get("review_due") for s in per.values())
    if due:
        if not mine["review_due"]:
            state.set_review_due(paths, True)
            mine["review_due"] = True
        if _has_other(m, p) and not per[other(p)].get("review_due"):
            _ask_other(m, p, ["guard", "status", "--set-review-due"], done_here=True)
            per[other(p)]["review_due"] = True
    modes = {s.get("mode") for s in per.values()}
    return {"mode": modes.pop() if len(modes) == 1 else "mixed", "agent_hours": round(total / 3600, 3),
            "warn_hours": m.guardrails.warn_hours, "review_due": due,
            "events_since_fix": sum(int(s.get("events_since_fix") or 0) for s in per.values()),
            "per_placement": per}


# ---------------------------------------------------------------- events and review

def _timestamp(text: str) -> float:
    try:
        return float(text)
    except ValueError:
        pass
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is neither epoch seconds nor an ISO time") from None


def cmd_guard_events(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    rows = _events(_paths(p))
    if not args.this_only and _has_other(m, p):
        flags = [f"--limit={args.limit}"]
        if args.since is not None:
            flags.append(f"--since={args.since!r}")
        if args.rule:
            flags.append(f"--rule={args.rule}")
        theirs = _ask_other(m, p, ["guard", "events", *flags]).get("events")
        rows += [e for e in theirs or [] if isinstance(e, dict) and isinstance(e.get("at"), (int, float))]
    rows = [e for e in rows if (args.since is None or e["at"] >= args.since) and (not args.rule or e.get("rule") == args.rule)]
    rows.sort(key=lambda e: e["at"])
    if args.limit and args.limit > 0:
        rows = rows[-args.limit:]
    return {"events": rows}


_GIT_VALUE_OPTS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--config-env"}


def shape(event: dict) -> str:
    """A command's shape: `git <subcommand>` for git (global options and their values skipped, everything after the
    subcommand dropped), otherwise the program name."""
    argv = event.get("argv")
    words = [str(w) for w in argv] if argv else str(event.get("command") or "").split()
    base = [w.replace("\\", "/").rsplit("/", 1)[-1].removesuffix(".exe") for w in words]
    if "git" in base:
        rest = words[base.index("git") + 1:]
        skip = False
        for w in rest:
            if skip:
                skip = False
            elif w in _GIT_VALUE_OPTS:
                skip = True
            elif not w.startswith("-"):
                return f"git {w}"
        return "git"
    return base[0] if base else ""


def _command_text(event: dict) -> str:
    argv = event.get("argv")
    return " ".join(str(w) for w in argv) if argv else str(event.get("command") or "")


def _merge_groups(rows: list[dict]) -> list[dict]:
    merged: dict[tuple[str, str], dict] = {}
    for g in rows:
        key = (g["rule"], g.get("shape", ""))
        into = merged.setdefault(key, {"rule": g["rule"], "shape": g.get("shape", ""), "count": 0, "examples": []})
        into["count"] += int(g["count"])
        for ex in g.get("examples", []):
            if ex not in into["examples"] and len(into["examples"]) < 3:
                into["examples"].append(ex)
    return sorted(merged.values(), key=lambda g: (-g["count"], g["rule"], g["shape"]))


def cmd_guard_review(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    now = time.time()
    paths = _paths(p)
    s = state.load(paths)
    groups = _merge_groups([{"rule": e.get("rule", "?"), "shape": shape(e), "count": 1, "examples": [_command_text(e)]}
                            for e in _events(paths) if e["at"] >= _last_fix(s)])
    state.mark_reviewed(paths, now)
    if not args.this_only and _has_other(m, p):
        groups = _merge_groups(groups + list(_ask_other(m, p, ["guard", "review"], done_here=True).get("groups") or []))
    return {"groups": groups}


# ---------------------------------------------------------------- block and fix

def cmd_guard_block(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    state.block(_paths(p), time.time())
    on_mode_change(m, p, "block")
    if not args.this_only and _has_other(m, p):
        _ask_other(m, p, ["guard", "block"], done_here=True)
    return {"mode": "block"}


def cmd_guard_fix(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    if args.rule not in {r.id for r in m.guardrails.rules}:
        raise Usage(f"{args.rule} is not a rule in machine.toml")
    s = state.fix(_paths(p), args.rule, args.note, time.time())
    on_mode_change(m, p, "warn")
    if not args.this_only and _has_other(m, p):
        _ask_other(m, p, ["guard", "fix", args.rule, f"--note={args.note}"], done_here=True)
    return s.to_json()


# ---------------------------------------------------------------- check

def cmd_guard_check(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    if bool(args.argv) == bool(args.command):
        raise Usage("give either `-- <argv...>` or --command \"<text>\"")
    guard = m.guardrails
    call = Call(enforcer=args.enforcer or ("claude" if args.command else "shim"), placement=p,
                argv=tuple(args.argv) if args.argv else None, command=args.command or None, cwd=os.getcwd(),
                env=os.environ, session=None, powershell=args.powershell)
    verdict = evaluate(call, guard.rules, state.load(_paths(p)), facts=GitFacts(m, p), agent_env=guard.agent_env)
    text = f"verdict: {verdict.action}\n" + (verdict.message + "\n" if verdict.message else "")
    return {**verdict.to_json(), "text": text, "_exit": 10 if verdict.action == "block" else 0}


# ---------------------------------------------------------------- shim

def cmd_guard_shim(m, p, args) -> dict:
    """Hidden: `stile guard shim [--real GIT] -- <git args>`, the PowerShell function's way into the shim."""
    from . import shim
    real = args.real
    if not real:
        try:
            from .. import gitx
            real = gitx.real_git(load(), detect())
        except Exception as e:  # noqa: BLE001
            print(f"stile shim: no --real git and machine.toml is unreadable ({type(e).__name__}: {e})",
                  file=sys.stderr)
            raise SystemExit(127) from None
    shim.main(["--real", real, "--", *args.args])
    return {}  # unreachable: shim.main exits


# ---------------------------------------------------------------- registration

def _this_only(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("--this-only", action="store_true", help=argparse.SUPPRESS)


def _status_args(sub: argparse.ArgumentParser) -> None:
    _this_only(sub)
    sub.add_argument("--set-review-due", action="store_true", help=argparse.SUPPRESS)


def _events_args(sub: argparse.ArgumentParser) -> None:
    _this_only(sub)
    sub.add_argument("--since", type=_timestamp, help="epoch seconds or an ISO time")
    sub.add_argument("--rule")
    sub.add_argument("--limit", type=int, default=200)


def _fix_args(sub: argparse.ArgumentParser) -> None:
    _this_only(sub)
    sub.add_argument("rule")
    sub.add_argument("--note", required=True)


def _check_args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("--enforcer", choices=("shim", "claude", "codex"))
    sub.add_argument("--command", help="a command line, as the Claude hook sees it")
    sub.add_argument("--powershell", action="store_true", help="tokenise --command as PowerShell")
    sub.add_argument("argv", nargs="*", help="the argv to evaluate (after --)")


cli.register("guard status", _status_args, cmd_guard_status)
cli.register("guard events", _events_args, cmd_guard_events)
cli.register("guard review", _this_only, cmd_guard_review)
cli.register("guard block", _this_only, cmd_guard_block)
cli.register("guard fix", _fix_args, cmd_guard_fix)
cli.register("guard check", _check_args, cmd_guard_check, read_only=True)
def _shim_args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("--real", help="the real git to run")
    sub.add_argument("args", nargs="*", help="git's arguments (after --)")


def _hook_args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("--format", choices=("claude", "agy"), default="claude",
                     help="hook payload format (default: claude)")


cli.register("guard shim", _shim_args, cmd_guard_shim)
cli.register("hook session-start", _hook_args, cmd_hook_session_start)
cli.register("hook pre-tool-use", _hook_args, cmd_hook_pre_tool_use)
