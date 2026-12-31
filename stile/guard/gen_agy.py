"""The Antigravity CLI (agy) hooks.json merge: stile's named bundle in ~/.gemini/config/hooks.json, nothing else touched."""
from __future__ import annotations

import json
import ntpath
import os
import shutil
from typing import TYPE_CHECKING

from ..errors import Refused

if TYPE_CHECKING:
    from ..machine import Placement
    from ..paths import Paths

HOOK_NAME = "stile"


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
                "matcher": "run_command",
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
