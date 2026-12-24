"""What an agent of the queue may not do (docs/queue.md, "Guardrails"). Active from the first start, in two places:

* `gh` and `git` wrappers first on the agent's PATH (`install`), which see the real argv however the command was written;
* a PreToolUse hook (`hook`) that parses the command line, for a program called by its full path.

`gh` is an allow list: reads, and for an implementer or fixer `pr create|edit|ready`. `git push` only to the entry's own
branch, and never for a reviewer. It guards against mistakes, not against a hostile program running as the owner."""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence

from . import spawn
from .guard.decide import Call
from .guard.rules import norm0, simple_commands

ENV_ROLE, ENV_BRANCH, ENV_MAIN = "STILE_QUEUE_ROLE", "STILE_QUEUE_BRANCH", "STILE_QUEUE_MAIN"
WRAPPED = ("gh", "git")
_GH_READS = {"pr": {"view", "list", "diff", "checks", "status", "checkout"}, "issue": {"view", "list", "status"},
             "run": {"view", "list", "watch"}, "repo": {"view"}, "label": {"list"}, "workflow": {"view", "list"},
             "release": {"view", "list"}, "auth": {"status"}}
_GH_WRITES = {"pr": {"create", "edit", "ready"}}
_PUSH_FLAGS = {"-u", "--set-upstream", "-f", "--force", "--force-with-lease", "--force-if-includes", "-q", "--quiet", "-v",
               "--verbose", "--porcelain", "--progress"}
_GIT_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env"}


def _options(args: Sequence[str], *names: str) -> list[str]:
    """The values given to any of these options, in the `-x v`, `-xv`, `--long v` and `--long=v` forms."""
    out = []
    for i, a in enumerate(args):
        for n in names:
            if a == n and i + 1 < len(args):
                out.append(args[i + 1])
            elif n.startswith("--") and a.startswith(n + "="):
                out.append(a[len(n) + 1:])
            elif len(n) == 2 and a.startswith(n) and len(a) > 2:
                out.append(a[2:].removeprefix("="))
    return out


def _gh(args: Sequence[str], role: str, branch: str, main: str) -> str:
    words, i = [], 0
    while i < len(args):
        if args[i] in ("-R", "--repo", "--hostname"):
            i += 2
            continue
        if not args[i].startswith("-"):
            words.append(args[i])
        if words[:1] == ["api"] or len(words) == 2:
            break
        i += 1
    if not words or words[0] in ("help", "version", "search"):
        return ""
    group, sub = words[0], words[1] if len(words) > 1 else ""
    rest = list(args[i + 1:])
    if group == "api":
        fields = _options(rest, "-f", "-F", "--field", "--raw-field")
        method = (_options(rest, "-X", "--method") or ["POST" if fields or _options(rest, "--input") else "GET"])[-1]
        if "graphql" in rest:
            unseen = _options(rest, "--input") or any(f.startswith("query=@") for f in fields)
            return "a GraphQL mutation, or a query this check cannot read" \
                if unseen or any(re.search(r"\bmutation\b", f, re.IGNORECASE) for f in fields) else ""
        return "" if method.upper() == "GET" else f"`gh api` with method {method.upper()}"
    if sub in _GH_READS.get(group, ()) or (not sub and group in _GH_READS):
        return ""
    if role != "reviewer" and sub in _GH_WRITES.get(group, ()):
        if sub == "create":
            if any(a in ("-d", "--draft") for a in rest):
                return "a draft pull request"
            if any(b != main for b in _options(rest, "-B", "--base")):
                return f"a pull request against another base than {main}"
            if any(h.rpartition(":")[2] != branch for h in _options(rest, "-H", "--head")):
                return f"a pull request from another branch than {branch}"
        elif any(b != main for b in _options(rest, "-B", "--base")):
            return f"a pull request against another base than {main}"
        return ""
    return f"`gh {group} {sub}`".replace(" `", "`")


def _git(args: Sequence[str], role: str, branch: str, alias: Callable[[str], str]) -> str:
    i = 0
    while i < len(args) and args[i].startswith("-"):
        if args[i] == "-c" and i + 1 < len(args) and args[i + 1].lower().startswith("alias."):
            return "a git alias on the command line"
        i += 2 if args[i] in _GIT_VALUE else 1
    if i >= len(args):
        return ""
    sub, rest = args[i], list(args[i + 1:])
    if sub in ("send-pack", "http-push"):
        return f"`git {sub}`"
    if sub != "push":
        value = alias(sub)
        return f"the git alias {sub!r}, which can push" if value.startswith("!") or "push" in value else ""
    if role == "reviewer":
        return "a reviewer only reads: `git push`"
    how = f"push only your branch: `git push -u origin {branch}`"
    if bad := next((a for a in rest if a.startswith("-") and a.split("=")[0] not in _PUSH_FLAGS), None):
        return f"`git push {bad}`; {how}"
    positional = [a for a in rest if not a.startswith("-")]
    if len(positional) < 2 or positional[0] != "origin":
        return f"`git push` without naming origin and the branch; {how}"
    for spec in positional[1:]:
        source, colon, target = spec.removeprefix("+").partition(":")
        if (colon and not source) or (target if colon else source).removeprefix("refs/heads/") != branch or not branch:
            return f"`git push` to {spec!r}; {how}"
    return ""


def _stile(args: Sequence[str]) -> str:
    words = [a for a in args if not a.startswith("-")]
    group, sub = (words + ["", ""])[:2]
    if group == "queue" and not (sub in ("status", "show") or (sub == "step" and "--dry-run" in args)):
        return f"`stile queue {sub}`"
    if group == "lead" and sub != "list":
        return f"`stile lead {sub}`"
    return "`stile land`" if group == "land" else ""


def refusal(argv: Sequence[str], role: str, branch: str, main: str, alias: Callable[[str], str] = lambda _: "") -> str:
    """Why an agent of the queue may not run this command (program first), or ""."""
    if not argv:
        return ""
    name, args = norm0(argv[0]), [str(a) for a in argv[1:]]
    if name.startswith("python") and "-m" in args and args[args.index("-m") + 1:][:1] == ["stile"]:
        name, args = "stile", args[args.index("-m") + 2:]
    if name == "gh":
        return _gh(args, role, branch, main)
    if name == "git":
        return _git(args, role, branch, alias)
    return _stile(args) if name == "stile" else ""


def _facts(env: Mapping[str, str]) -> tuple[str, str, str]:
    """(role, branch, main); without them the strictest: a reviewer with no branch."""
    return env.get(ENV_ROLE) or "reviewer", env.get(ENV_BRANCH, ""), env.get(ENV_MAIN) or "main"


def message(why: str) -> str:
    return f"stile queue: an agent of the queue may not do this: {why}. Say so in your report if the task needs it."


def check_command(command: str, env: Mapping[str, str]) -> str:
    """The refusal message for a shell command line, or ""."""
    call = Call(enforcer="claude", placement="wsl", argv=None, command=command, cwd=None, env=env, session=None)
    found = simple_commands(call)
    texts = [command] if found is None else list(found.raw)
    for text in texts:
        if re.search(r"\b(gh|push|stile)\b", text):
            return message("a command line that cannot be parsed and names gh, push or stile")
    for s in found or ():
        if why := refusal(s.argv, *_facts(env)):
            return message(why)
    return ""


def install(folder: str, root: str) -> str:
    """Write the wrappers into `folder`; `root` holds the stile package. The PATH entry to put first."""
    os.makedirs(folder, mode=0o700, exist_ok=True)
    search = os.pathsep.join(p for p in os.environ.get("PATH", "").split(os.pathsep) if p and p != folder)
    for name in WRAPPED:
        real = shutil.which(name, path=search)
        if not real:
            continue
        code = f"import sys; sys.path.insert(0, {root!r}); from stile.queue_guard import main; sys.exit(main(sys.argv[1:]))"
        path = os.path.join(folder, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(f"#!/bin/sh\nexec {shlex.join([sys.executable, '-c', code, 'exec', real])} \"$@\"\n")
        os.chmod(path, 0o700)
    return folder


def hook_settings(root: str) -> str:
    """`claude --settings` JSON that runs this module's hook on every Bash call."""
    code = f"import sys; sys.path.insert(0, {root!r}); from stile.queue_guard import main; sys.exit(main(['hook']))"
    return json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
        {"type": "command", "command": shlex.join([sys.executable, "-c", code]), "timeout": 20}]}]}})


def deny(reason: str) -> str:
    return json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                              "permissionDecisionReason": reason}})


def main(argv: Sequence[str]) -> int:
    if argv[:1] == ["hook"]:
        try:
            command = json.loads(sys.stdin.read())["tool_input"]["command"]
            why = check_command(command, os.environ)
        except Exception as e:  # noqa: BLE001 - a guardrail that cannot read the call refuses it
            why = message(f"the guardrail could not read the command ({type(e).__name__})")
        if why:
            print(deny(why))
        return 0
    real, args = argv[1], list(argv[2:])

    def alias(name: str) -> str:
        got = subprocess.run([real, "config", "--get", f"alias.{name}"], capture_output=True, text=True, check=False, **spawn.kw())
        return got.stdout.strip()

    if why := refusal([real, *args], *_facts(os.environ), alias=alias):
        print(message(why), file=sys.stderr)
        return 1
    os.execv(real, [real, *args])
