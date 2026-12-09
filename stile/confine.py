"""Whether this stile process runs confined: inside a lane jail or an agent's sandbox.

There the machine's services, the bridge, systemd, gh and stile's own state are hidden or read-only, so `stile heal`
cannot repair anything and `stile doctor`'s machine checks report the jail, not the machine. Both say so instead.
"""
from __future__ import annotations

import os
from collections.abc import Mapping

from .paths import paths_for

HINT = ("its timer runs it every 30 minutes outside the jail; if a stile command refused you, send your lead the "
        "exact message")


def confined(p: str, env: Mapping[str, str] | None = None, state: str | None = None,
             lane_env: str | None = None) -> str | None:
    """Why this process is confined, or None. A lane jail exports the variable the machine file names (`[lanes] env`), whose
    value names the lane; Codex's sandbox sets CODEX_SANDBOX; any other confinement shows as stile's state folder being
    read-only."""
    env = os.environ if env is None else env
    if lane_env and env.get(lane_env):
        return f"inside the lane jail of {env[lane_env]}"
    if env.get("CODEX_SANDBOX"):
        return "inside a Codex sandbox"
    try:
        state = state or paths_for(p, env).state
    except Exception:  # noqa: BLE001 - an unknown layout is not evidence of confinement
        return None
    if os.path.isdir(state) and not os.access(state, os.W_OK):
        return "stile's state folder is read-only here (a jail or sandbox)"
    return None
