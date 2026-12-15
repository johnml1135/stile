"""stile run: run a command on the other placement and return its exit code, stdout and stderr (issue 20).

WSL to Windows uses WSL interop: WSL execs the Windows python (the machine's windows.python, seen as /mnt/<drive>/...)
directly with a small -c stub, and the stub starts the command with an argv list. No shell (cmd.exe, powershell) re-parses
an argument and no herdr, bridge or scheduled task is involved. Windows to WSL uses `wsl.exe -d <distro> --cd DIR --exec`.
See docs/run.md.
"""
from __future__ import annotations

import argparse
import os
import subprocess
from collections.abc import Callable

from . import cli, metrics, runclass, spawn
from .errors import Refused, Unreachable, Usage
from .machine import PLACEMENTS, Machine, Placement
from .paths import paths_for
from .placement import WSL_INTEROP, _wsl_view

TIMEOUT_EXIT = 124
NOT_FOUND_EXIT = 127

# argv[1] cwd ("-" for none), argv[2] timeout seconds ("0" for none), argv[3:] the command. Exit 124 on timeout, 127 when
# the program does not exist, otherwise the command's own code.
_STUB = (
    "import subprocess, sys\n"
    "cwd, t, cmd = sys.argv[1], float(sys.argv[2]), sys.argv[3:]\n"
    "try:\n"
    "    p = subprocess.Popen(cmd, cwd=None if cwd == '-' else cwd)\n"
    "except (FileNotFoundError, NotADirectoryError) as e:\n"
    "    sys.stderr.write('stile run: %s\\n' % e); sys.exit(127)\n"
    "try:\n"
    "    sys.exit(p.wait(timeout=t or None))\n"
    "except subprocess.TimeoutExpired:\n"
    "    try:\n"
    "        subprocess.run(['taskkill', '/F', '/T', '/PID', str(p.pid)], capture_output=True)\n"
    "    except OSError:\n"
    "        pass\n"
    "    p.kill(); p.wait()\n"
    "    sys.stderr.write('stile run: timed out after %s s\\n' % t); sys.exit(124)\n"
)

INTEROP_HINT = ("WSL interop is off or the Windows side is not reachable. Set `[interop] enabled=true` in /etc/wsl.conf, "
                "run `wsl.exe --shutdown` from Windows, reopen WSL, and check that /mnt/c is mounted")

PYTHON_HINT = ("the Windows python named by placements.windows.python in the machine file was not found; fix that path "
               "(WSL sees it under /mnt/<drive>/)")

Runner = Callable[..., "subprocess.CompletedProcess"]


def _real(argv: list[str], *, cwd: str | None, timeout: float | None, capture: bool) -> "subprocess.CompletedProcess":
    kw = dict(capture_output=True, text=True, encoding="utf-8", errors="replace") if capture else {}
    return subprocess.run(argv, cwd=cwd, timeout=timeout, stdin=subprocess.DEVNULL, check=False, **kw, **spawn.kw())


def _launch_dir(cwd: str | None) -> str | None:
    """WSL starts the Windows process in its own cwd; a Linux-only directory makes Windows warn about UNC paths, so start in
    the drive directory when the command's cwd is one, else in /mnt/c."""
    if cwd and len(cwd) > 1 and cwd[1] == ":":
        return _wsl_view(cwd.replace("/", "\\") if cwd[2:3] not in ("\\", "/") else cwd)
    return "/mnt/c" if os.path.isdir("/mnt/c") else None


def build(m: Machine, p: Placement, target: Placement, cmd: list[str], cwd: str | None, timeout: float | None,
          interop: str = WSL_INTEROP, exists: Callable[[str], bool] = os.path.exists) -> tuple[list[str], str | None]:
    """(argv, process cwd) that runs `cmd` on `target` from placement `p`."""
    if not cmd:
        raise Usage("give the command after --, e.g. stile run --placement windows -- git --version")
    if target == p:
        return list(cmd), cwd
    secs = "0" if not timeout else repr(float(timeout))
    if p == "wsl":  # W target
        win = m.placements.get("windows")
        if win is None:
            raise Refused("this machine has no windows placement")
        if not os.path.exists(interop):
            raise Unreachable(f"{INTEROP_HINT} ({interop} is missing)")
        py = _wsl_view(win.python)
        if not exists(py):
            raise Unreachable(f"{PYTHON_HINT}: {py} is missing")
        return [py, "-c", _STUB, cwd or "-", secs, *cmd], _launch_dir(cwd)
    wsl = m.placements.get("wsl")
    if wsl is None:
        raise Refused("this machine has no wsl placement")
    argv = ["wsl.exe", "-d", wsl.distro, *(["--cd", cwd] if cwd else []), "--exec", *cmd]
    return argv, None


def run_on(m: Machine, p: Placement, target: Placement, cmd: list[str], *, cwd: str | None = None,
           timeout: float | None = None, capture: bool = True, runner: Runner | None = None,
           interop: str = WSL_INTEROP, exists: Callable[[str], bool] = os.path.exists) -> "subprocess.CompletedProcess[str]":
    """Run `cmd` (an argv list) on `target`; return the CompletedProcess (stdout and stderr are text when `capture`).
    Raises Unreachable, with a fix hint, when the other side cannot be started. The outer timeout adds a grace period so the
    in-process timeout (exit 124) answers first. A timeout kills the command's whole process tree through `taskkill /T` on
    the Windows side; see docs/run.md for what the outer timeout does and does not reach."""
    argv, where = build(m, p, target, cmd, cwd, timeout, interop, exists)
    outer = timeout + 15 if timeout and target != p else timeout
    try:
        return (runner or _real)(argv, cwd=where, timeout=outer, capture=capture)
    except subprocess.TimeoutExpired as e:
        raise Unreachable(f"stile run: timed out after {timeout} s on {target}") from e
    except OSError as e:
        hint = INTEROP_HINT if p == "wsl" else "check that wsl.exe works (wsl.exe -l) and the distro is installed"
        raise Unreachable(f"cannot start a process on {target} ({type(e).__name__}: {e}). {hint}") from e


def _configure(p: argparse.ArgumentParser) -> None:
    p.description = ("Run a command on the other placement and return its exit code, stdout and stderr. WSL to Windows goes "
                     "through WSL interop; no herdr is needed.")
    p.add_argument("--placement", choices=PLACEMENTS, help="where to run the command (or give --class)")
    p.add_argument("--class", dest="klass", choices=runclass.CLASSES,
                   help="run on this placement in a priority class: a systemd user scope under stile-<class>.slice, admitted "
                        "first, with an exit record in the metrics textfile (docs/run-class.md)")
    p.add_argument("--jobs", type=int, default=1, help="with --class: build jobs to admit (default 1)")
    p.add_argument("--name", help="with --class: a short label for the unit name and the metrics kind")
    p.add_argument("--memory-max", dest="memory_max", metavar="SIZE",
                   help="with --class: cap the command's memory (K, M or G suffix, e.g. 8G): systemd MemoryMax on Linux, a job "
                        "memory limit on Windows (default: none)")
    p.add_argument("--cwd", help="working directory (with --class: where the command runs and what names its repo, on this placement, e.g. a drive path such as 'C:\\src\\example-app' on windows)")
    p.add_argument("--timeout", type=float, help="kill the command after this many seconds (exit 124)")
    p.add_argument("cmd", nargs=argparse.REMAINDER, help="-- <command and arguments>")


def cmd_run(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    cmd = list(args.cmd)
    if cmd[:1] == ["--"]:
        cmd = cmd[1:]
    if getattr(args, "memory_max", None) and not args.klass:
        raise Usage("--memory-max needs --class (it caps the classed run)")
    if args.klass:
        return _cmd_classed(m, p, args, cmd)
    if not args.placement:
        raise Usage("give --placement (run on the other placement) or --class (run here in a priority class)")
    r = run_on(m, p, args.placement, cmd, cwd=args.cwd, timeout=args.timeout, capture=args.json)
    if args.json:
        return {"exit_code": r.returncode, "stdout": r.stdout, "stderr": r.stderr, "_exit": r.returncode}
    return {"_exit": r.returncode}


def _cmd_classed(m: Machine, p: Placement, args: argparse.Namespace, cmd: list[str]) -> dict:
    if args.placement and args.placement != p:
        raise Usage("--class runs on this placement; run `stile run --class` there instead of combining it with --placement")
    if args.timeout:
        raise Usage("--timeout belongs to --placement runs; with --class use the shell's `timeout`")
    if args.cwd:
        try:
            os.chdir(args.cwd)
        except OSError as e:
            raise Usage(f"--cwd {args.cwd}: {e}") from e
    memory_max = runclass.parse_size(args.memory_max) if getattr(args, "memory_max", None) else None
    paths = paths_for(p, os.environ)
    lay = metrics.layout(paths)
    code, info = runclass.run_classed(m, p, args.klass, cmd, jobs=args.jobs, label=args.name, memory_max=memory_max,
                                      state_dir=os.path.join(paths.state, "run-class"), textfile_dir=lay.textfile)
    return {"exit_code": code, **info, "_exit": code} if args.json else {"_exit": code}


cli.register("run", _configure, cmd_run)
