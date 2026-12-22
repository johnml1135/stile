"""The sccache server as a stile user unit on WSL (issue 157). A server a client starts stays in that client's cgroup:
every cache-miss compile then runs at that cgroup's CPU weight and dies with it. The unit runs the server in the
foreground in stile-normal.slice.

The unit is declared enabled=False, so the units step only writes it and never restarts it (a restart kills the compiles
in flight). `takeover` alone enables-and-starts it, for install and heal, and stops another server on the port only when
no build runs. `stop` and `start` are how heal restarts the server once the unit is installed.
"""
from __future__ import annotations

import os
import posixpath
import socket
import time

from .units import BUILTIN_OWNER, Unit

NAME = "stile-sccache.service"
SLICE = "stile-normal.slice"
WAIT_S = 10.0


def exe_path(home: str) -> str:
    return posixpath.join(home, ".local", "bin", "sccache")


def unit_path(home: str) -> str:
    return posixpath.join(home, ".config", "systemd", "user", NAME)


def installed(p: str, env) -> bool:
    """The unit file is on disk, so the server is started and stopped through it."""
    return p == "wsl" and bool(env.get("HOME")) and os.path.isfile(unit_path(env["HOME"]))


def _quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'


def unit_env(m, home: str) -> dict:
    from . import buildenv, doctor_hosts as dh
    build = buildenv.build_env(m, "wsl")["env"]
    env = {"HOME": home, "CARGO_HOME": posixpath.join(home, ".cargo"), "RUSTUP_HOME": posixpath.join(home, ".rustup"),
           "PATH": ":".join([posixpath.join(home, ".cargo", "bin"), posixpath.join(home, ".local", "bin"),
                             "/usr/local/bin", "/usr/bin", "/bin"])}
    env.update({k: v for k, v in build.items() if k.startswith("SCCACHE_") or k in ("CARGO_HOME", "RUSTUP_HOME")})
    env.update(dh.sccache_client_env(m, "wsl"))
    env.update(SCCACHE_START_SERVER="1", SCCACHE_NO_DAEMON="1", SCCACHE_IDLE_TIMEOUT="0")
    return env


def unit_text(m, home: str) -> str:
    build = m.placements["wsl"].build
    port = build.sccache_port
    priority = ((f"Nice={build.nice}\n" if build.nice is not None else "")
                + (f"IOSchedulingClass={build.ionice_class}\n" if build.ionice_class is not None else ""))
    exe = exe_path(home)
    environment = "".join(f"Environment={_quote(f'{k}={v}')}\n" for k, v in unit_env(m, home).items())
    return ("# managed by stile (issue 157): the sccache server, so compiles run at normal weight and outlive any pane\n"
            "[Unit]\n"
            f"Description=stile sccache server (port {port})\n"
            f"ConditionFileIsExecutable={exe}\n"
            "StartLimitIntervalSec=300\n"
            "StartLimitBurst=5\n\n"
            "[Service]\n"
            "Type=simple\n"
            f"Slice={SLICE}\n"
            f"{priority}"
            "# every build's rustc runs under this one server; a user unit's default soft limit is 1024\n"
            "LimitNOFILE=65536\n"
            f"{environment}"
            "# another server on the port: skip the start (no restart, no failure), `stile heal` takes over later\n"
            f"ExecCondition=/bin/bash -c '! {{ : </dev/tcp/127.0.0.1/{port}; }} 2>/dev/null'\n"
            f"ExecStart={exe}\n"
            "Restart=on-failure\n"
            "RestartSec=30\n"
            "# one compile killed for memory must not take the server and every other compile with it\n"
            "OOMPolicy=continue\n\n"
            "[Install]\n"
            "WantedBy=default.target\n")


def units(m, p: str, home: str) -> list[Unit]:
    """Declared while the executable is there. A unit already written stays declared without it, so a missing binary
    never retires (and so stops) a running server."""
    if p != "wsl" or not (os.access(exe_path(home), os.X_OK) or os.path.isfile(unit_path(home))):
        return []
    return [Unit(NAME, BUILTIN_OWNER, "wsl-user", unit_text(m, home), enabled=False)]


# ---- the live server ------------------------------------------------------------------------------------------
# `run(argv, timeout_s, env=None) -> Proc` as in doctor._run; `uenv` is the environment that reaches the user manager.

def listening(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            return True
    except OSError:
        return False


def _wait(port: int, up: bool) -> bool:
    end = time.monotonic() + WAIT_S
    while listening(port) != up:
        if time.monotonic() >= end:
            return False
        time.sleep(0.1)
    return True


def _sc(run, uenv, *args: str):
    return run(["systemctl", "--user", *args], 60.0, env=uenv)


def active(run, uenv) -> bool:
    return _sc(run, uenv, "is-active", NAME).code == 0


def stop(run, uenv, exe: str, cenv: dict, port: int) -> None:
    """Stop the unit, then whatever server still holds the port (one a client started)."""
    _sc(run, uenv, "stop", NAME)
    if listening(port):
        run([exe, "--stop-server"], 60.0, env=cenv)
        _wait(port, False)


def start(run, uenv, port: int) -> str | None:
    """Start the unit and wait for its server. None when it serves, else why not."""
    _sc(run, uenv, "reset-failed", NAME)
    got = _sc(run, uenv, "start", NAME)
    if got.code != 0:
        return f"systemctl --user start {NAME} exits {got.code}: {(got.err or got.out).strip()[:160]}"
    if not (_wait(port, True) and active(run, uenv)):
        return f"{NAME} did not come up (journalctl --user -u {NAME})"
    return None


def takeover(m, run, uenv, home: str, dry: bool) -> tuple[str, str] | None:
    """Make the unit's server the one on the port. None when it already is; else (status, detail) with status
    'fixed', 'would', 'skipped' (deferred) or 'failed'."""
    from . import cache_cap, doctor_hosts as dh
    if active(run, uenv):
        return None
    if _sc(run, uenv, "show", "-p", "LoadState", "--value", NAME).out.strip() != "loaded":
        return "failed", f"the user manager has not loaded {NAME} (or cannot be reached); nothing was stopped"
    port = m.placements["wsl"].build.sccache_port
    held = listening(port)
    if held:
        busy = cache_cap.running("sccache", "wsl", run)
        if busy is None or busy:
            why = "cannot tell whether builds are running" if busy is None else "builds are running"
            return "skipped", (f"deferred: {why}. A server outside {NAME} holds port {port}; it was not stopped and the unit "
                               "was not started. A later `stile install` or `stile heal` with no build running takes over")
    exe = exe_path(home)
    if dry:
        return "would", (f"stop the server outside the unit on port {port}, then start {NAME}" if held else f"start {NAME}")
    if held:
        run([exe, "--stop-server"], 60.0, env=dh.sccache_client_env(m, "wsl"))
        if not _wait(port, False):
            return "failed", f"port {port} is still held after `sccache --stop-server` (not an sccache server?); {NAME} not started"
    if (why := start(run, uenv, port)):
        return "failed", why
    return "fixed", f"started {NAME}" + (f", replacing the server outside it on port {port}" if held else "")
