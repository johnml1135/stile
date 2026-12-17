"""Every user-file location stile reads or writes, in one object (spec 4.1 and 4.6.4).

Installers, generators and state writers take a Paths, so a test points them at a temp dir.
"""
from __future__ import annotations

import ntpath
import posixpath
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .errors import MachineError

if TYPE_CHECKING:
    from .machine import Placement


@dataclass(frozen=True, slots=True)
class Paths:
    home: str
    state: str
    app: str
    bin: str
    machine_file: str
    claude_settings: tuple[str, ...]
    claude_skills: tuple[str, ...]  # one skills folder per Claude config dir
    codex_home: str
    wslconfig: str | None
    pwsh_profile: str | None
    git_bash_bin: str | None
    root: str  # prefix for /usr/local/bin, /etc and /usr/local/sbin on L; "/" live
    units_dir: str = ""  # the drop-in folder of contributed unit declarations (*.toml), next to the machine file
    agy_hooks: str = ""  # Antigravity CLI global hooks.json (~/.gemini/config/hooks.json)
    agy_skills: str = ""  # Antigravity CLI global skills folder (~/.gemini/config/skills)


def _need(env: Mapping[str, str], name: str) -> str:
    value = env.get(name)
    if not value:
        raise MachineError("environment", name, "is not set, so stile cannot place its files")
    return value


def paths_for(p: Placement, env: Mapping[str, str], root: str = "/") -> Paths:
    if p == "windows":
        j = ntpath.join
        home = _need(env, "USERPROFILE")
        stile = j(_need(env, "LOCALAPPDATA"), "stile")
        return Paths(
            home=home, state=j(stile, "state"), app=j(stile, "app"), bin=j(stile, "bin"),
            machine_file=j(_need(env, "APPDATA"), "stile", "machine.toml"),
            claude_settings=(j(home, ".claude", "settings.json"), j(home, ".claude-personal", "settings.json")),
            claude_skills=(j(home, ".claude", "skills"), j(home, ".claude-personal", "skills")),
            codex_home=j(home, ".codex"), wslconfig=j(home, ".wslconfig"),
            pwsh_profile=j(home, "Documents", "PowerShell", "profile.ps1"),
            git_bash_bin=j(home, "bin"), root=root,
            units_dir=j(_need(env, "APPDATA"), "stile", "units.d"),
            agy_hooks=j(home, ".gemini", "config", "hooks.json"),
            agy_skills=j(home, ".gemini", "config", "skills"))
    j = posixpath.join
    home = _need(env, "HOME")
    share = j(home, ".local", "share", "stile")
    return Paths(
        home=home, state=j(home, ".local", "state", "stile"), app=j(share, "app"), bin=j(share, "bin"),
        machine_file=j(home, ".config", "stile", "machine.toml"),
        claude_settings=(j(home, ".claude", "settings.json"), j(home, ".claude-personal", "settings.json")),
        claude_skills=(j(home, ".claude", "skills"), j(home, ".claude-personal", "skills")),
        codex_home=j(home, ".codex"), wslconfig=None, pwsh_profile=None, git_bash_bin=None, root=root,
        units_dir=j(home, ".config", "stile", "units.d"),
        agy_hooks=j(home, ".gemini", "config", "hooks.json"),
        agy_skills=j(home, ".gemini", "config", "skills"))
