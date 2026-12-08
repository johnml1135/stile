"""Spawn flags shared by every subprocess in stile.

pythonw.exe (the scheduled `stile heal`, `stile bridge-serve`) owns no console, so each console child it starts (git.exe,
tasklist, powershell) makes Windows Terminal open a fresh window. CREATE_NO_WINDOW gives the child a hidden console
instead. DETACHED_PROCESS is wrong here: it leaves the child with no console at all, so its own children each open one.
Under a console the child simply inherits it. Every spawn passes `**spawn.kw()`; the source scan in tests/test_spawn.py fails any that does not.
"""
from __future__ import annotations

import os

CREATE_NO_WINDOW = 0x08000000


_has_console: bool | None = None


def has_console() -> bool:
    """True when this Windows process is attached to a console (cached: it cannot change under us)."""
    global _has_console
    if _has_console is None:
        try:
            import ctypes
            _has_console = bool(ctypes.windll.kernel32.GetConsoleWindow())
        except (AttributeError, OSError, ImportError):
            _has_console = False
    return _has_console


def kw() -> dict:
    """Extra subprocess keyword arguments: creationflags=CREATE_NO_WINDOW on Windows when this process has no console
    (pythonw), else nothing, so a child started from a real terminal shares it (Ctrl+C, editors, pagers)."""
    if os.name == "nt" and not has_console():
        return {"creationflags": CREATE_NO_WINDOW}
    return {}
