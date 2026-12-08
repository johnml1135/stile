"""Which placement this process runs on, and how to reach the other one (spec 4.3)."""
from __future__ import annotations

import ntpath
import os
import posixpath
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING

from .errors import MachineError, Refused

if TYPE_CHECKING:
    from .machine import Machine, Placement

WSL_INTEROP = "/proc/sys/fs/binfmt_misc/WSLInterop"
_UNC_WSL = re.compile(r"^[\\/]{2}wsl(\.localhost|\$)[\\/]", re.IGNORECASE)
_DRIVE = re.compile(r"^[A-Za-z]:[\\/]")
_MNT_DRIVE = re.compile(r"^/mnt/[A-Za-z](/|$)")


def detect(*, os_name: str | None = None, env: Mapping[str, str] | None = None,
           interop: str = WSL_INTEROP) -> Placement:
    os_name = os.name if os_name is None else os_name
    env = os.environ if env is None else env
    if os_name == "nt":
        return "windows"
    if env.get("WSL_DISTRO_NAME") or os.path.exists(interop):
        return "wsl"
    raise MachineError("placement", "detect", "this is neither Windows nor WSL")


def other(p: Placement) -> Placement:
    return "wsl" if p == "windows" else "windows"


def own_fs(path: str, p: Placement) -> bool:
    if p == "windows":
        return bool(_DRIVE.match(path)) and not _UNC_WSL.match(path)
    return posixpath.isabs(path) and not _MNT_DRIVE.match(path)


def other_placement_argv(m: Machine, p: Placement, argv: list[str]) -> list[str]:
    if p == "windows":
        wsl = m.placements.get("wsl")
        if wsl is None:
            raise Refused("this machine has no wsl placement")
        return ["wsl.exe", "-d", wsl.distro, "--exec", "/usr/local/bin/stile", *argv]
    # L -> W: run the Windows python directly. No cmd.exe and no .cmd, so no shell re-parses an argument; the WSL
    # interop layer quotes argv for CreateProcess. The -c stub does what stile.cmd does: put the app copy on the path.
    win = m.placements.get("windows")
    if win is None:
        raise Refused("this machine has no windows placement")
    return [_wsl_view(win.python), "-c", _W_STUB, *argv]


_W_STUB = ("import os, sys; sys.path.insert(0, os.path.join(os.environ['LOCALAPPDATA'], 'stile', 'app', 'current')); "
           "from stile.cli import main; sys.exit(main(sys.argv[1:]))")


def _wsl_view(path: str) -> str:
    """A Windows drive path as WSL can exec it: a path under /mnt/<drive>/."""
    d = _DRIVE.match(path)
    if not d:
        raise Refused(f"{path} is not a drive path, so WSL cannot run it")
    return f"/mnt/{path[0].lower()}/" + path[3:].replace("\\", "/")
