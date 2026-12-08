"""The systemd user units behind `stile follow-main`: which instances a machine wants, and what systemd says of them.

`stile install --user` converges the units (install.py), `stile doctor` checks them (doctor.py) and `stile heal`
repairs them (heal.py); all three read the same facts from here.
"""
from __future__ import annotations

import json
import posixpath
import re

from .machine import Machine, Placement, RepoFacts

TEMPLATE = "stile-follow-main@.service"
_INSTANCE = re.compile(r"^stile-follow-main@([^.\s@]+)\.service$")


def unit_name(repo: str) -> str:
    return f"stile-follow-main@{repo}.service"


def unit_dir(home: str) -> str:
    return posixpath.join(home, ".config", "systemd", "user")


def wanted(m: Machine, p: Placement) -> list[RepoFacts]:
    """The repos whose seed this placement keeps: follow_main set and the placement listed (WSL only)."""
    return [r for r in m.repos if r.follow_main is not None and p in r.placements and p == "wsl"]


def instances(text: str) -> set[str]:
    """Repo names of the stile-follow-main@<repo>.service instances named in `systemctl list-*` output."""
    found = set()
    for line in text.splitlines():
        for tok in line.split()[:2]:
            m = _INSTANCE.match(tok)
            if m:
                found.add(m.group(1))
                break
    return found


def pause_file(state: str, repo: str) -> str:
    """The marker `stile follow-main pause` writes; install, heal and doctor read it. A mask is not a pause."""
    return posixpath.join(state, "follow-main", f"{repo}.paused")


def parse_pause(raw: bytes | None) -> dict | None:
    """None when the repo is not paused; else {"reason", "at"} (a marker nobody can read still pauses)."""
    if raw is None:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def resume_hint(repo: str) -> str:
    return f"stile follow-main resume {repo}"
