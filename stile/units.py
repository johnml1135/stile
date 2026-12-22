"""The declared list of machine units (ADR 0008): what a unit is, how a contributed entry is read from the drop-in
folder, where a unit's file lives, and what a task's last result means.

`stile install` converges the list (install.py), `stile doctor` checks it (doctor_hosts.py D-U1) and `stile heal`
repairs it (heal.py). stile's own entries come from `install.builtin_units`; other tools drop `*.toml` files in
`Paths.units_dir`. Nothing here names a particular tool.
"""
from __future__ import annotations

import ntpath
import os
import posixpath
import re
import tomllib
from collections.abc import Callable
from dataclasses import dataclass

from .errors import StileError

PLACEMENTS = ("wsl-user", "wsl-system", "windows-task")
PROBES = ("present", "enabled", "active", "task")
BUILTIN_OWNER = "stile"
_KEYS = {"name", "owner", "placement", "enabled", "template", "probe"}
_UNIT_NAME = re.compile(r"^[A-Za-z0-9:_.\\@-]+\.(service|timer|socket|path|target|slice)$")
_TASK_NAME = re.compile(r"^\\[A-Za-z0-9_. -]+(\\[A-Za-z0-9_. -]+)+$")
_OWNER = re.compile(r"^[A-Za-z0-9._-]+$")
_PLACEHOLDER = re.compile(r"@@([A-Za-z0-9_]*)@@")
VARIABLES = ("STILE", "HOME", "USER", "STATE", "BIN", "APP")


class UnitError(StileError):
    """A unit declaration that cannot be used. The message names the file and the key."""
    kind = "machine"
    exit_code = 3


@dataclass(frozen=True, slots=True)
class Unit:
    name: str
    owner: str
    placement: str
    text: str  # the rendered template
    enabled: bool = True
    probe: str = ""  # "" = the default for the placement and `enabled`
    enc: str = "utf-8"
    extra: tuple[tuple[str, str, int | None], ...] = ()  # companion files (path, text, mode); built-in entries only
    source: str = BUILTIN_OWNER  # the file that declared it, or "built in"

    @property
    def scope(self) -> str:
        return "system" if self.placement == "wsl-system" else "user"

    @property
    def is_task(self) -> bool:
        return self.placement == "windows-task"

    @property
    def how(self) -> str:
        """What doctor and heal expect of the live unit."""
        if self.probe:
            return self.probe
        if self.is_task:
            return "task"
        return "active" if self.enabled else "present"

    @property
    def label(self) -> str:
        return f"{self.name} ({self.owner})"


def unit_path(u: Unit, paths) -> str:
    """Where the unit's file is written: the systemd folder, or for a task the XML kept in stile's state folder."""
    if u.placement == "wsl-user":
        return posixpath.join(paths.home, ".config", "systemd", "user", u.name)
    if u.placement == "wsl-system":
        return posixpath.join(paths.root, "etc", "systemd", "system", u.name)
    return ntpath.join(paths.state, task_file(u.name))


def task_file(name: str) -> str:
    """`\\stile\\heal` -> `stile-heal.xml`."""
    return name.strip("\\").replace("\\", "-").lower().replace(" ", "-") + ".xml"


def manifest_path(scope: str, paths, p: str) -> str:
    """The placement decides the separators, not the characters in paths.state: a WSL placement can be built from a host path."""
    if scope == "system":
        return posixpath.join(paths.root, "etc", "stile", "units.json")
    return (ntpath if p == "windows" else posixpath).join(paths.state, "units.json")


def variables(m, paths, p: str) -> dict[str, str]:
    win = p == "windows"  # the placement decides, not the separators in a path: a WSL placement can be built from a host path
    j = ntpath.join if win else posixpath.join
    user = ntpath.basename(paths.home.rstrip("\\/")) if win else (m.placements["wsl"].user or "")
    return {"STILE": j(paths.bin, "stile.cmd" if win else "stile"), "HOME": paths.home, "USER": user,
            "STATE": paths.state, "BIN": paths.bin, "APP": paths.app}


def render(text: str, vars_: dict[str, str], where: str) -> str:
    def sub(mo: re.Match) -> str:
        if mo.group(1) not in vars_:
            raise UnitError(f"{where}: unknown placeholder @@{mo.group(1)}@@ (known: {', '.join(VARIABLES)})")
        return vars_[mo.group(1)]
    return _PLACEHOLDER.sub(sub, text)


def _entry(raw, i: int, where: str, base: str, vars_: dict[str, str]) -> Unit:
    at = f"{where}: [[unit]] #{i + 1}"
    if not isinstance(raw, dict):
        raise UnitError(f"{at} must be a table")
    for k in raw:
        if k not in _KEYS:
            raise UnitError(f"{at}.{k}: unknown key (allowed: {', '.join(sorted(_KEYS))})")
    for k in ("name", "owner", "placement", "template"):
        if not isinstance(raw.get(k), str) or not raw[k]:
            raise UnitError(f"{at}.{k}: is required and must be a non-empty string")
    name, owner, placement = raw["name"], raw["owner"], raw["placement"]
    at = f"{where}: unit {name}"
    if placement not in PLACEMENTS:
        raise UnitError(f"{at}.placement: must be one of {', '.join(PLACEMENTS)}")
    if not _OWNER.match(owner):
        raise UnitError(f"{at}.owner: must be letters, digits, '.', '_' or '-'")
    if owner == BUILTIN_OWNER:
        raise UnitError(f"{at}.owner: {BUILTIN_OWNER!r} is reserved for stile's own units")
    if placement == "windows-task":
        if not _TASK_NAME.match(name):
            raise UnitError(f"{at}.name: a task is a path such as \\tool\\job")
    elif not _UNIT_NAME.match(name):
        raise UnitError(f"{at}.name: must be a systemd unit file name such as tool-job.timer")
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise UnitError(f"{at}.enabled: must be true or false")
    probe = raw.get("probe", "")
    if probe and probe not in PROBES:
        raise UnitError(f"{at}.probe: must be one of {', '.join(PROBES)}")
    if probe == "task" and placement != "windows-task" or placement == "windows-task" and probe not in ("", "task"):
        raise UnitError(f"{at}.probe: 'task' is for windows-task entries, and they take no other probe")
    tpl = os.path.normpath(os.path.join(base, raw["template"]))
    if os.path.isabs(raw["template"]) or os.path.relpath(tpl, base).startswith(".."):
        raise UnitError(f"{at}.template: must be a file beside the toml, not {raw['template']!r}")
    try:
        with open(tpl, "rb") as f:
            data = f.read()
    except OSError as e:
        raise UnitError(f"{at}.template: {tpl} cannot be read: {e.strerror or e}") from e
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as e:
        raise UnitError(f"{at}.template: {tpl} is not UTF-8") from e
    text = render(text, vars_, f"{at}.template")
    return Unit(name=name, owner=owner, placement=placement, text=text, enabled=enabled, probe=probe,
                enc="utf-16" if placement == "windows-task" else "utf-8", source=where)


def contributions(m, p: str, paths, expect: bool = False) -> tuple[list[Unit], list[str]]:
    """The entries other tools dropped in `paths.units_dir`, for this placement, in file then entry order, and the problems
    that kept some of them out. An entry for the other placement is ignored. A file that cannot be read or parsed, or holds a
    bad entry, contributes nothing and is a problem; so is a folder that cannot be listed. A folder that does not exist is no
    contributions, unless `expect` says the manifest records contributed units: then it vanished, which is a problem too.
    Whoever sees a problem must not read the list as complete (retiring a unit on it would delete a live one)."""
    d = paths.units_dir
    try:
        names = sorted(n for n in os.listdir(d) if n.endswith(".toml"))
    except FileNotFoundError:
        return [], ([f"{d}: the unit folder is gone, but the manifest records units it contributed"] if expect else [])
    except OSError as e:
        return [], [f"{d}: cannot be listed: {e}"]
    vars_ = variables(m, paths, p)
    mine = ("wsl-user", "wsl-system") if p == "wsl" else ("windows-task",)
    out: list[Unit] = []
    problems: list[str] = []
    for fn in names:
        where = os.path.join(d, fn)
        try:
            with open(where, "rb") as f:
                doc = tomllib.loads(f.read().decode("utf-8-sig"))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
            problems.append(f"{where}: cannot be read as TOML: {e}")
            continue
        try:
            for k in doc:
                if k != "unit":
                    raise UnitError(f"{where}: {k}: unknown key (a unit file holds only [[unit]] tables)")
            entries = doc.get("unit", [])
            if not isinstance(entries, list):
                raise UnitError(f"{where}: unit: must be an array of tables ([[unit]])")
            got = []
            for i, raw in enumerate(entries):
                if isinstance(raw, dict) and raw.get("placement") in PLACEMENTS and raw["placement"] not in mine:
                    continue
                got.append(_entry(raw, i, where, d, vars_))
        except UnitError as e:
            problems.append(str(e))
            continue
        out += got
    return out, problems


def contributed(m, p: str, paths) -> list[Unit]:
    """`contributions`, strict: the first problem is an error naming the file."""
    got, problems = contributions(m, p, paths)
    if problems:
        raise UnitError(problems[0])
    return got


def check_unique(units: list[Unit]) -> list[Unit]:
    seen: dict[tuple[str, str], Unit] = {}
    for u in units:
        key = (u.scope if not u.is_task else "task", u.name)
        if key in seen:
            raise UnitError(f"unit {u.name} is declared twice: by {seen[key].owner} ({seen[key].source}) and by "
                            f"{u.owner} ({u.source})")
        seen[key] = u
    return units


# ---- Windows task results (#28) -------------------------------------------------------------------------------

# LastTaskResult values that are not failures: 0 success; 0x41300 ready; 0x41301 the task is running now;
# 0x41303 the task has not run yet.
TASK_OK = {0: "succeeded", 0x41300: "ready", 0x41301: "running now", 0x41303: "ready, never run"}


def restarting_for_age(state: str, result: Callable[[], str]) -> bool:
    """A unit in the seconds of its `RuntimeMaxSec` restart: `activating` with Result `timeout`. A crash loop is `activating`
    too, with another result, and is still down. `result` asks `systemctl show -p Result --value`, only when needed."""
    return state.strip() == "activating" and result().strip() == "timeout"


def task_result_ok(code: int) -> bool:
    return (code & 0xFFFFFFFF) in TASK_OK


def task_result_text(code: int) -> str:
    code &= 0xFFFFFFFF
    return (f"{TASK_OK[code]} ({code})" if code in TASK_OK else f"{code} (0x{code:X})")
