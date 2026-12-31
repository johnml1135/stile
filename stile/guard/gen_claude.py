"""The Claude settings merge (spec 4.6.4): stile's hook groups into settings.json, nothing else touched."""
from __future__ import annotations

import json
import ntpath
import os
import re
import shutil
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..errors import Refused

if TYPE_CHECKING:
    from ..machine import Placement
    from ..paths import Paths

SESSION_MATCHER = "startup|resume|clear|compact"
# A hook is stile's when its program is stile itself (`stile`, `stile.cmd` or `stile.exe`, bare or with a path,
# quoted or not; or python running the `stile` module) and the next word is `hook`. A group is claimed hook by hook:
# a group that mixes stile's hooks with foreign ones keeps the foreign ones.
_PROG = re.compile(r'^\s*(?:"([^"]*)"|(\S+))(.*)$', re.DOTALL)
_PY = re.compile(r"^python[0-9.]*(\.exe)?$|^py(\.exe)?$", re.IGNORECASE)
_MODULE = re.compile(r"^\s+-m\s+stile(\.\w+)*\s+hook\s")


def is_stile_command(command: str) -> bool:
    m = _PROG.match(command or "")
    if not m:
        return False
    prog = (m.group(1) if m.group(1) is not None else m.group(2)).replace("\\", "/").rsplit("/", 1)[-1]
    rest = m.group(3) + " "
    if prog.lower() in ("stile", "stile.cmd", "stile.exe"):
        return rest[:6] == " hook " or bool(re.match(r"^\s+hook\s", rest))
    return bool(_PY.match(prog) and _MODULE.match(rest))


@dataclass(frozen=True, slots=True)
class HookEntry:
    event: str
    matcher: str
    command: str
    timeout: int = 10


def entries_for(p: Placement, paths: Paths) -> list[HookEntry]:
    """The PreToolUse and SessionStart groups for this placement (the commands doctor D-W10 and D-L10 expect)."""
    def cmd(kind: str) -> str:
        if p == "windows":
            return f'"{ntpath.join(paths.bin, "stile.cmd")}" {kind}'
        return f"/usr/local/bin/stile {kind}"
    shells = "Bash|PowerShell" if p == "windows" else "Bash"
    return [HookEntry("PreToolUse", f"{shells}|Write", cmd("hook pre-tool-use")),
            HookEntry("SessionStart", SESSION_MATCHER, cmd("hook session-start"))]


def _is_own_hook(h: object) -> bool:
    return isinstance(h, dict) and is_stile_command(str(h.get("command", "")))


def _group(e: HookEntry) -> dict:
    return {"matcher": e.matcher, "hooks": [{"type": "command", "timeout": e.timeout, "command": e.command}]}


def merge(settings_path: str, entries: list[HookEntry]) -> bool:
    """Replace stile's groups with `entries`, keep every other group and key. Idempotent; backs the original up once
    to `<settings>.stile-bak`. Returns True when the file changed. Unreadable JSON is refused, never overwritten."""
    existed = os.path.exists(settings_path)
    doc: dict = {}
    if existed:
        try:
            with open(settings_path, "rb") as f:
                raw = f.read().decode("utf-8-sig")
            doc = json.loads(raw) if raw.strip() else {}
        except (OSError, ValueError) as e:
            raise Refused(f"{settings_path} is not readable JSON ({e}); stile left it alone") from e
        if not isinstance(doc, dict):
            raise Refused(f"{settings_path} is not a JSON object; stile left it alone")
    before = json.dumps(doc, sort_keys=True)
    hooks = doc.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise Refused(f"{settings_path}: 'hooks' is not an object; stile left it alone")
    events = list(hooks)
    for e in entries:
        if e.event not in events:
            events.append(e.event)
    for event in events:
        groups = hooks.get(event, [])
        if not isinstance(groups, list):
            raise Refused(f"{settings_path}: hooks.{event} is not a list; stile left it alone")
        mine = [_group(e) for e in entries if e.event == event]
        rest: list = []
        at: int | None = None
        for g in groups:
            hs = g.get("hooks") if isinstance(g, dict) else None
            if not isinstance(hs, list) or not any(_is_own_hook(h) for h in hs):
                rest.append(g)
                continue
            if at is None:
                at = len(rest)
            kept = [h for h in hs if not _is_own_hook(h)]
            if kept:
                rest.append({**g, "hooks": kept})
        at = len(rest) if at is None else at
        merged = rest[:at] + mine + rest[at:]
        if merged:
            hooks[event] = merged
        else:
            hooks.pop(event, None)
    if json.dumps(doc, sort_keys=True) == before and existed:
        return False
    os.makedirs(os.path.dirname(settings_path) or ".", exist_ok=True)
    backup = settings_path + ".stile-bak"
    if existed and not os.path.exists(backup):
        shutil.copyfile(settings_path, backup)
    settings_path = os.path.realpath(settings_path)  # a symlinked settings.json stays a link
    tmp = settings_path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(doc, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, settings_path)
    return True
