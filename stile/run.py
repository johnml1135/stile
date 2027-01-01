"""stile run: run a command on the other placement and return its exit code, stdout and stderr (issue 20).

WSL to Windows uses WSL interop: WSL execs the Windows python (the machine's windows.python, seen as /mnt/<drive>/...)
directly with a small -c stub, and the stub starts the command with an argv list. No shell (cmd.exe, powershell) re-parses
an argument and no herdr, bridge or scheduled task is involved. Windows to WSL uses `wsl.exe -d <distro> --cd DIR --exec`.
See docs/run.md.
"""
from __future__ import annotations

import argparse
import contextlib
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable

from . import admit, cli, detached, metrics, results, runclass, spawn
from .errors import Refused, Unreachable, Usage
from .machine import PLACEMENTS, Machine, Placement, load
from .paths import paths_for
from .placement import WSL_INTEROP, _wsl_view, detect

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
    p.description = ("Run a command in a priority class (--class) on this placement, or on the other placement "
                     "(--placement) and return its exit code, stdout and stderr. WSL to Windows goes through WSL "
                     "interop; no herdr is needed.")
    p.add_argument("--placement", choices=PLACEMENTS, help="where to run the command (or give --class)")
    p.add_argument("--class", dest="klass", choices=runclass.CLASSES,
                   help="run on this placement in a priority class: a systemd user scope under stile-<class>.slice, admitted "
                        "first, with an exit record in the metrics textfile (docs/run-class.md)")
    p.add_argument("--name", help="with --class: a short label for the unit name and the metrics kind")
    p.add_argument("--memory-max", dest="memory_max", metavar="SIZE",
                   help="with --class: cap the command's memory (K, M or G suffix, e.g. 8G): a hard cap (no swap) on Linux: systemd MemoryMax and MemorySwapMax=0, a job "
                        "memory limit on Windows. 'none' or 'off': no cap "
                        "(default: the machine file's background_memory_max, 8G, for background; none for the other classes)")
    p.add_argument("--key", help="with --class: a name for these exact inputs, computed by the caller (stile never guesses it); "
                                 "the result is recorded for `stile result` (1 to 200 of A-Z a-z 0-9 . _ : / = -)")
    p.add_argument("--reuse-pass", dest="reuse_pass", metavar="TTL",
                   help="with --key: exit 0 without running when the same key and command in this repo passed less than TTL ago "
                        "(e.g. 30m, 24h; at most 7d), or wait for one that is running. For checks only: a reused pass makes no "
                        "build output. Leave --key out when any input is unknown. Off when CI or STILE_NO_REUSE is set")
    p.add_argument("--detach", action="store_true",
                   help="with --class, Linux only: run as its own systemd user unit that outlives this session, print the run id "
                        "and return; read it with `stile result`")
    p.add_argument("--cwd", help="working directory (with --class: where the command runs and what names its repo, on this placement, e.g. a drive path such as 'C:\\src\\example-app' on windows)")
    p.add_argument("--timeout", type=float, help="kill the command after this many seconds (exit 124)")
    p.add_argument("cmd", nargs=argparse.REMAINDER, help="-- <command and arguments>")


def cmd_run(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    cmd = list(args.cmd)
    if cmd[:1] == ["--"]:
        cmd = cmd[1:]
    if getattr(args, "memory_max", None) is not None and not args.klass:
        raise Usage("--memory-max needs --class (it caps the classed run)")
    if args.klass:
        return _cmd_classed(m, p, args, cmd)
    if args.key is not None or args.reuse_pass is not None or args.detach:
        raise Usage("--key, --reuse-pass and --detach need --class")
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
    text = getattr(args, "memory_max", None)  # None: not given (the class's default); 0: "none", no cap
    memory_max = None if text is None else 0 if text.strip().lower() in ("none", "off") else runclass.parse_size(text)
    given = vars(args)
    raw_key, raw_ttl, detach = given.get("key"), given.get("reuse_pass"), given.get("detach")
    key = None if raw_key is None else results.check_key(raw_key)
    ttl = None
    if raw_ttl is not None:
        if key is None:
            raise Usage("--reuse-pass needs --key")
        ttl = results.parse_ttl(raw_ttl)
    if not cmd:
        raise Usage("give the command after --, e.g. stile run --class background -- cargo build")
    state_dir, textfile_dir = _dirs(p)
    if not (key or detach):
        code, info = runclass.run_classed(m, p, args.klass, cmd, label=args.name, memory_max=memory_max,
                                          state_dir=state_dir, textfile_dir=textfile_dir)
        return {"exit_code": code, **info, "_exit": code} if args.json else {"_exit": code}
    detached.sweep(state_dir, os.environ)
    cwd = admit.safe_cwd()
    job = {"argv": cmd, "klass": args.klass, "label": args.name, "memory_max": memory_max, "key": key, "ttl": ttl,
           "repo": admit.repo_of(cwd), "cwd": cwd, "textfile_dir": textfile_dir}
    if detach:
        rid = detached.launch(state_dir, job, environ=os.environ)
        return {"id": rid} if args.json else {"text": rid}
    code, info = execute(m, p, job, state_dir)
    return {"exit_code": code, **info, "_exit": code} if args.json else {"_exit": code}


def _dirs(p: Placement) -> tuple[str, str]:
    paths = paths_for(p, os.environ)
    return os.path.join(paths.state, "run-class"), metrics.layout(paths).textfile


def execute(m: Machine, p: Placement, job: dict, state_dir: str, *, rid: str | None = None,
            admit_wait_fn: Callable | None = None) -> tuple[int, dict]:
    """A keyed or detached classed run: reuse, join or run it (results.keyed)."""
    key, klass = job["key"], job["klass"]
    info: dict = {"class": klass}

    def run(run_id: str | None) -> int:
        env = dict(os.environ)
        if run_id:
            env[results.JOINS_ENV] = ",".join(filter(None, (env.get(results.JOINS_ENV), run_id)))
            env[results.VOID_ENV] = results.void_path(state_dir, run_id)
        # without a record the command still gets a void path, so `touch "$STILE_RUN_VOID"` works; an outer run's is
        # kept, so touching it voids that run
        needs_void = not run_id and results.VOID_ENV not in env
        with tempfile.TemporaryDirectory(prefix="stile-void-") if needs_void else contextlib.nullcontext() as spare:
            if spare:
                env[results.VOID_ENV] = os.path.join(spare, "void")
            code, more = runclass.run_classed(m, p, klass, job["argv"], label=job["label"], memory_max=job["memory_max"],
                                              state_dir=state_dir, textfile_dir=job["textfile_dir"], environ=env,
                                              run_id=run_id, admit_wait_fn=admit_wait_fn)
        info.update(more)
        return code

    def note(how: str, rec: dict) -> None:
        what, at = ("reused pass", rec["ended"]) if how == "reused" else ("joined", rec["created"])
        print(f"stile run: {what} key={key} at={results.stamp(at)} log={rec['log']}", file=sys.stderr)

    code, how, run_id = results.keyed(state_dir, key=key, argv=job["argv"], repo=job["repo"],
                                      top=results.worktree_top(job["cwd"]), ttl=job["ttl"], run=run, environ=os.environ,
                                      rid=rid, note=note)
    if how != "run":
        try:
            repo = runclass.labels(m, p, job["argv"], job["cwd"])[0]  # the metric only; job["repo"] is the reuse scope
            runclass.record_reuse(state_dir, job["textfile_dir"], klass, repo,
                                  runclass.kind_of(job["label"], job["argv"]), how)
        except Exception as e:  # noqa: BLE001 - a count is never a reason to change the exit code
            print(f"stile run: {how} call not counted: {e}", file=sys.stderr)
        info[how] = True
    if run_id:
        info["id"] = run_id
    return code, info


def execute_detached(job: dict) -> int:
    """The body of a detached unit (stile.detached.main)."""
    p = detect()
    return execute(load(), p, job, job["state_dir"], rid=job["id"])[0]


# `stile result` exit codes
RESULT_NONE, RESULT_PENDING, RESULT_LOST = 1, 10, 11


def _configure_result(p: argparse.ArgumentParser) -> None:
    p.description = ("Show the state, exit code, times and log of a keyed or detached run. Exit code: 0 a finished result "
                     f"was found (whatever the command returned), {RESULT_PENDING} still waiting or running, "
                     f"{RESULT_LOST} lost (ended without a result), {RESULT_NONE} no record.")
    p.add_argument("what", metavar="ID_OR_KEY", help="a run id, or a key (its newest run)")


def cmd_result(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    state_dir = _dirs(p)[0]
    detached.sweep(state_dir, os.environ)
    with results.locked(state_dir):
        rec = results.find(state_dir, args.what)
    if not rec:
        raise Refused(f"no result recorded for {args.what}")
    state = results.state_of(rec, now=time.time())
    if state in ("finished", "lost") and not rec.get("read"):
        results.update(state_dir, rec["id"], read=True)
    out = {"id": rec["id"], "key": rec.get("key"), "state": state,
           "command_exit_code": rec["exit_code"] if state == "finished" else None,
           "reusable": rec["reusable"] and not results.voided(state_dir, rec["id"]) if state == "finished" else None, "started": rec.get("started"), "ended": rec.get("ended"), "log": rec["log"]}
    code = {"finished": 0, "lost": RESULT_LOST}.get(state, RESULT_PENDING)
    if args.json:
        return {**out, "_exit": code}
    shown = {**out, "started": results.stamp(out["started"]), "ended": results.stamp(out["ended"])}
    return {"text": "\n".join(f"{k}: {'-' if v is None else v}" for k, v in shown.items()), "_exit": code}


cli.register("run", _configure, cmd_run,
             help="Run a command in a priority class or on the other placement.")
cli.register("result", _configure_result, cmd_result,
             help="Show the result of a keyed or detached run.")
