"""The Antigravity CLI (agy) hooks.json merge: stile's named bundle in ~/.gemini/config/hooks.json, nothing else touched."""
from __future__ import annotations

import json
import ntpath
import os
import shutil
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from ..errors import Refused

if TYPE_CHECKING:
    from ..machine import Placement
    from ..paths import Paths

HOOK_NAME = "stile"


@dataclass(frozen=True, slots=True)
class Difference:
    """One way the programs are allowed to differ (ADR 0014)."""
    kind: Literal["event", "message", "input", "answer"]
    name: str  # the hook event, the rule whose message differs, or what differs
    reason: str
    instead: str  # the nearest equivalent used


# The whole list. tests/test_repo_rules.py holds both programs to it, and doctor D-X13 reads the events.
DIFFERENCES = (
    Difference("event", "PreInvocation", "agy's answer to a tool call cannot carry a warning without also deciding it",
               "Claude's model reads the warning as additionalContext in the PreToolUse answer"),
    Difference("event", "SessionEnd", "agy has no such event", "nothing: stile wires it for neither program"),
    Difference("event", "UserPromptSubmit", "agy has no such event",
               "PreInvocation with invocationNum 0, which carries lastUserInput; stile wires no prompt hook in Claude"),
    Difference("message", "G-POLL", "the programs start a background command with different tool arguments",
               "each message names its own program's way"),
    Difference("input", "tool names", "Claude runs a command with Bash or PowerShell, agy with run_command",
               "the shell of agy's command is taken from the placement"),
    Difference("input", "background commands", "Claude says run_in_background, agy says IsDaemon",
               "either one is exempt from the polling rule"),
    Difference("answer", "a call that passes or only warns", "an \"allow\" from agy's hook can approve a risky command",
               "Claude is answered with nothing or a warning without a decision, agy with {}"),
)


def _cmd(p: Placement, paths: Paths, kind: str) -> str:
    if p == "windows":
        return f'"{ntpath.join(paths.bin, "stile.cmd")}" {kind}'
    return f"/usr/local/bin/stile {kind}"


def hook_spec(p: Placement, paths: Paths) -> dict:
    """The named `stile` hook bundle for Antigravity CLI (~/.gemini/config/hooks.json)."""
    return {
        "SessionStart": [
            {"type": "command", "command": _cmd(p, paths, "hook session-start --format agy"), "timeout": 10},
        ],
        "PreToolUse": [
            {
                "matcher": "run_command|write_file",
                "hooks": [
                    {"type": "command", "command": _cmd(p, paths, "hook pre-tool-use --format agy"), "timeout": 10},
                ],
            },
        ],
        # before every model call: shows the warnings of the calls since the last one (stile#222)
        "PreInvocation": [
            {"type": "command", "command": _cmd(p, paths, "hook pre-invocation --format agy"), "timeout": 10},
        ],
    }


def merge(hooks_path: str, spec: dict) -> bool:
    """Replace only the `stile` top-level bundle in `hooks_path`, keeping every other named bundle intact. Idempotent;
    backs the original up once to `<hooks_path>.stile-bak`. Returns True when the file changed. Unreadable or non-object
    JSON is refused, never overwritten."""
    existed = os.path.exists(hooks_path)
    doc: dict = {}
    if existed:
        try:
            with open(hooks_path, "rb") as f:
                raw = f.read().decode("utf-8-sig")
            doc = json.loads(raw) if raw.strip() else {}
        except (OSError, ValueError) as e:
            raise Refused(f"{hooks_path} is not readable JSON ({e}); stile left it alone") from e
        if not isinstance(doc, dict):
            raise Refused(f"{hooks_path} is not a JSON object; stile left it alone")
    before = json.dumps(doc, sort_keys=True)
    doc[HOOK_NAME] = spec
    if json.dumps(doc, sort_keys=True) == before and existed:
        return False
    os.makedirs(os.path.dirname(hooks_path) or ".", exist_ok=True)
    backup = hooks_path + ".stile-bak"
    if existed and not os.path.exists(backup):
        shutil.copyfile(hooks_path, backup)
    hooks_path = os.path.realpath(hooks_path)  # a symlinked hooks.json stays a link
    tmp = hooks_path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(doc, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, hooks_path)
    return True
