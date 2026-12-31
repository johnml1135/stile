"""`stile run --detach` (issue 140): the run is a systemd user service of its own, outside the caller's scope and process group,
so it ends neither with the caller nor with the session. In the unit `python -m stile.detached JOB` does what a foreground
`stile run --class` does (admission, class scope, memory limit, exit record). The job file carries the argv and environment,
so neither shows in the unit or passes through systemd's `$` expansion. It is in XDG_RUNTIME_DIR (memory, never disk), mode
0600, removed as soon as it is read or when anything fails, and swept when its record is dead.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable, Mapping

from . import results, runclass, spawn
from .errors import Refused

UNSTARTED_S = 3600.0  # how long the job file of a unit that has not started is kept


def jobs_dir(state_dir: str, environ: Mapping[str, str]) -> str:
    """Where this state dir's job files are. Refused without XDG_RUNTIME_DIR: an environment is not written to disk."""
    runtime = environ.get("XDG_RUNTIME_DIR")
    if not runtime:
        raise Refused("--detach needs XDG_RUNTIME_DIR for its job file, which holds the environment; it is not set")
    return os.path.join(runtime, "stile-run-jobs", hashlib.sha256(state_dir.encode("utf-8", "surrogateescape")).hexdigest()[:12])


def sweep(state_dir: str, environ: Mapping[str, str]) -> None:
    """Remove the job files whose record is gone, finished or lost: no unit will read them."""
    try:
        folder = jobs_dir(state_dir, environ)
        names = os.listdir(folder)
    except (Refused, OSError):
        return
    for n in names:
        rec = results.load(state_dir, n.removesuffix(".job"))
        path = os.path.join(folder, n)
        if rec and rec["pid"] is None and rec["state"] == "waiting":  # a slow unit still has to read it
            with contextlib.suppress(OSError):
                if time.time() - os.path.getmtime(path) < UNSTARTED_S:
                    continue
        if not rec or results.state_of(rec) in ("finished", "lost"):
            results.remove(path)


def unit_argv(rid: str, job: str, entry: list[str]) -> list[str]:
    dollar = chr(36)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return ["systemd-run", "--user", "--collect", "--quiet", f"--unit=stile-detached-{rid}.service",
            "--property=StandardOutput=null", "--property=StandardError=null", f"--setenv=PYTHONPATH={root}", "--",
            *(a.replace(dollar, dollar * 2) for a in (*entry, job))]


def launch(state_dir: str, job: dict, *, environ: Mapping[str, str], entry: list[str] | None = None,
           run: Callable = subprocess.run) -> str:
    """Record the run, start its unit and return the run id. `job`: argv, klass, label, memory_max, key, ttl, repo, cwd,
    textfile_dir."""
    if runclass.is_windows() or not runclass.systemd_available(environ=environ):
        raise Refused("--detach needs Linux with a systemd user manager")
    if environ.get(results.VOID_ENV):  # it could end, and void, after the run around it had passed
        raise Refused("--detach is refused inside a keyed run: the detached run could end after that run has passed")
    key, ttl = job["key"], job["ttl"]
    folder = jobs_dir(state_dir, environ)
    sweep(state_dir, environ)
    with results.locked(state_dir):
        # claimed at once unless it may still turn out to reuse or join: a second starter then joins it
        rec = results.create(state_dir, key=key, identity=results.identity_of(key, job["argv"], job["repo"]) if key else None,
                             claimed=ttl is None, top=results.worktree_top(job["cwd"]), detached=True, now=time.time(),
                             pid=None)
    rid = rec["id"]
    path = os.path.join(folder, f"{rid}.job")
    env = {k: v for k, v in environ.items() if k not in (runclass.SCOPE_ENV, results.JOINS_ENV)}
    try:
        os.makedirs(folder, mode=0o700, exist_ok=True)
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
            json.dump({**job, "id": rid, "state_dir": state_dir, "environ": env}, f)
        r = run(unit_argv(rid, path, entry or [sys.executable, "-m", "stile.detached"]), capture_output=True, text=True,
                timeout=30, check=False, stdin=subprocess.DEVNULL, **spawn.kw())
        why = None if r.returncode == 0 else r.stderr.strip() or f"exit {r.returncode}"
    except (OSError, subprocess.SubprocessError) as e:
        why = str(e)
    except BaseException:  # interrupted: the unit may have started, so the record stays; the job file does not
        results.remove(path)
        raise
    if why:
        results.remove(path)
        results.remove(results.record_path(state_dir, rid) or "")
        raise Refused(f"--detach: the unit did not start: {why}")
    return rid


def main(argv: list[str], *, execute: Callable | None = None) -> int:
    """Run the job file argv[0] inside the detached unit."""
    try:
        with open(argv[0], encoding="utf-8") as f:
            job = json.load(f)
    finally:
        results.remove(argv[0])
    state_dir, rid = job["state_dir"], job["id"]
    results.update(state_dir, rid, pid=os.getpid())
    try:
        os.environ.clear()
        os.environ.update(job["environ"])
        os.chdir(job["cwd"])
        if execute is None:
            from .run import execute_detached as execute
        return execute(job)
    except Exception as e:  # noqa: BLE001 - the unit's own output goes nowhere; the log says why there is no result
        with open(results.log_path(state_dir, rid), "a", encoding="utf-8", opener=results.private) as f:
            f.write(f"stile run: {e}\n")
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
