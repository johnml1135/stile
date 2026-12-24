"""The process that runs one queue agent, inside its scope: `python -m stile.queue_agent <run folder>`.

It waits for admission, makes the entry's worktree, runs the machine file's argv for the pool and role with the brief on
stdin and the guardrails on, and writes `result.json` before the scope ends (contract 4 in `queue_effects`)."""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import time

from . import cli  # noqa: F401 - first: it loads the modules in an order without cycles
from . import gitx, queue_guard, queue_state, runclass, spawn, worktrees
from .admit import _flock
from .agents import _write_json_atomic
from .guard.rules import norm0
from .machine import Machine, Placement, load
from .placement import detect
from .viewtext import one_line

PACKAGE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# the caller's session, pane and tool marks must not pass to a queue agent
_STRIP = ("CLAUDE", "HERDR_", "CODEX_", "ANTIGRAVITY_", "STILE_RUN", "STILE_QUEUE")
_LIMIT = re.compile(r"usage limit|hit your (?:[\w-]+ )?limit|RESOURCE_EXHAUSTED|quota (?:exceeded|reached|exhausted)",
                    re.IGNORECASE)
SHA = re.compile(r"[0-9a-f]{40}")


def read_json(path: str):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


# ---------------------------------------------------------------- the result

def read_report(path: str, role: str, sha: str, text: str, handle: str) -> dict | None:
    """The result the agent's report means, or None when it is missing or not of the role's shape."""
    try:
        got = read_json(path)
    except (OSError, ValueError):
        return None
    if not isinstance(got, dict):
        return None
    if role == "reviewer":
        if not (set(got) == {"verdict", "sha", "findings"} and got["verdict"] in ("LAND", "HOLD")
                and got["sha"] == sha and SHA.fullmatch(sha) and isinstance(got["findings"], str)):
            return None
        verdict = {"agent": handle, "sha": sha, "text": text, "land": got["verdict"] == "LAND"}
        return {"state": "done", "note": got["findings"], "verdict": verdict}
    if got == {"done": True}:
        return {"state": "done", "note": "", "verdict": None}
    if set(got) == {"question"} and isinstance(got["question"], str) and got["question"].strip():
        return {"state": "ask", "note": one_line(got["question"], 500), "verdict": None}
    return None


def usage_limit(stdout: str, stderr: str, code: int) -> tuple[bool, float | None]:
    """(the program stopped at the pool's usage limit, when the limit resets if it said)."""
    said, failed, rejected, resets = [], code != 0, False, None
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue  # prose may talk about limits
        if not isinstance(event, dict):
            continue
        info = event.get("rate_limit_info")
        if event.get("type") == "rate_limit_event" and isinstance(info, dict) and info.get("status") == "rejected":
            at = info.get("resetsAt")
            rejected, resets = True, float(at) if isinstance(at, (int, float)) else None
        if event.get("type") == "result" and event.get("is_error"):
            said.append(str(event.get("result") or ""))
            failed = True
    if not failed:
        return False, None
    if rejected:
        return True, resets
    text = "\n".join([*said, stderr])
    if not _LIMIT.search(text):
        return False, None
    stamp = re.search(r"limit reached\|(\d{9,})", text)
    return True, float(stamp.group(1)) if stamp else None


def judge(spec: dict, code: int, stdout: str, stderr: str) -> dict:
    """A valid report counts however the program ended; without one, the limit, a crash, or a question for the lead."""
    if report := read_report(spec["report"], spec["role"], spec["sha"], spec["text"], spec["handle"]):
        return report
    limited, resets = usage_limit(stdout, stderr, code)
    if limited:
        return {"state": "limit", "note": "usage limit", "verdict": None, "resets": resets}
    errored = any('"is_error":true' in line.replace(" ", "") for line in stdout.splitlines() if '"result"' in line)
    if code != 0 or errored:
        why = one_line(stderr.strip().splitlines()[-1], 200) if stderr.strip() else ""
        return {"state": "failed", "note": f"the program ended with {code}" + (f": {why}" if why else ""),
                "verdict": None}
    return {"state": "ask", "note": "the agent ended without a valid report", "verdict": None}


# ---------------------------------------------------------------- the worktree

def prepare(m: Machine, p: Placement, spec: dict) -> str:
    """The folder the agent works in: the entry's worktree on its branch, or for a reviewer a detached one at the
    commit."""
    facts = m.repo(spec["repo"])
    clone, branch, path = facts.clone(m, p), spec["branch"], spec["worktree"]

    def git(folder: str, *args: str, check: bool = True):
        return gitx.run_git(m, p, folder, *args, check=check)

    fetched = git(clone, "fetch", "origin", f"+refs/heads/{facts.main}:refs/remotes/origin/{facts.main}",
                  f"+refs/heads/{branch}*:refs/remotes/origin/{branch}*", check=False)
    if spec["role"] == "reviewer":
        path += "-review"
        git(clone, "fetch", "origin", spec["sha"], check=False)
        if os.path.isdir(path):
            git(path, "checkout", "--force", "--detach", spec["sha"])
        else:
            worktrees.new_worktree(m, p, facts, None, start=None, path=path, detach=spec["sha"])
        return path
    local = git(clone, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False).code == 0
    remote = fetched.code == 0 and git(
        clone, "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch}", check=False).code == 0
    if not os.path.isdir(path):
        if not local and remote:
            git(clone, "branch", "--no-track", branch, f"refs/remotes/origin/{branch}")
            local = True
        fresh = local and git(clone, "rev-list", "--count", f"refs/heads/{facts.main}..refs/heads/{branch}"
                              ).out.strip() == "0"
        worktrees.new_worktree(m, p, facts, branch, start=None, path=path, detach=None, reset_to_main=fresh)
    if remote:  # a commit GitHub added (an update from main); a diverged branch is the fixer's to sort out
        git(path, "merge", "--ff-only", f"refs/remotes/origin/{branch}", check=False)
    return path


# ---------------------------------------------------------------- the run

def scope(m: Machine, p: Placement, spec: dict) -> dict[str, str]:
    """What tells the guard which repository is the entry's. Read before the agent can change the clone's config."""
    facts = m.repo(spec["repo"])
    clone = facts.clone(m, p)
    common = gitx.run_git(m, p, clone, "rev-parse", "--path-format=absolute", "--git-common-dir").out.strip()
    urls = [facts.origin]
    for extra in ((), ("--push",)):
        urls += gitx.run_git(m, p, clone, "remote", "get-url", *extra, "--all", "origin", check=False).out.split()
    return {queue_guard.ENV_CLONE: common, queue_guard.ENV_ORIGIN: "\n".join(dict.fromkeys(urls))}


def shell_setup(rundir: str, wrappers: str, env: dict[str, str]) -> None:
    """Shell startup files put their own folders before what the agent's process was given, so the wrappers' folder is
    put first again: before each Bash call of Claude (CLAUDE_ENV_FILE), and in a bash whose PATH startup files have set
    (BASH_ENV in a login shell, or after the caller's own BASH_ENV changed it). Another bash keeps the PATH it was given,
    so a repository's tests can put their own `gh` or `git` first."""
    first = f'PATH={shlex.quote(wrappers)}:"$PATH"\nexport PATH\nhash -r 2>/dev/null\n'
    before = env.get("BASH_ENV")
    login = "shopt -q login_shell"
    if before:
        login = f'stile_path=$PATH\n. {shlex.quote(before)}\n{login} || [ "$PATH" != "$stile_path" ]'
    for name, text in (("env.sh", first), ("bash-env.sh", f"if {login}; then\n{first}fi\n")):
        with open(os.path.join(rundir, name), "w", encoding="utf-8") as f:
            f.write(text)
    # a `bash -c` with a socket for stdin and no SHLVL takes itself for a remote shell: .bashrc, and no BASH_ENV
    env.update(BASH_ENV=os.path.join(rundir, "bash-env.sh"), CLAUDE_ENV_FILE=os.path.join(rundir, "env.sh"),
               SHLVL=env.get("SHLVL") or "1")


def unguarded(folder: str, env: dict[str, str], wrappers: str) -> str:
    """Why `gh` or `git` in a command shell of the agent would not be the wrapper, or "". A login or interactive `sh`
    reads only its own startup files, so it cannot be put right and is not asked."""
    for shell in (["bash", "-c"], ["bash", "-lc"], ["sh", "-c"]):
        for name in queue_guard.WRAPPED:
            if not os.path.exists(os.path.join(wrappers, name)):
                continue
            got = subprocess.run([*shell, f"command -v {name}"], cwd=folder, env=env, capture_output=True, text=True,
                                 check=False, timeout=30, stdin=subprocess.DEVNULL, **spawn.kw()).stdout.strip()
            if got != os.path.join(wrappers, name):
                return f"`{name}` in `{' '.join(shell)}` is {got or 'not found'}, not the guardrail wrapper"
    return ""


def environment(spec: dict, rundir: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(_STRIP)}
    env.update({k: os.path.expanduser(v) for k, v in spec["env"].items()})
    path = queue_guard.install(os.path.join(rundir, "bin"), PACKAGE_ROOT)
    shell_setup(rundir, path, env)
    env.update({"STILE_QUEUE_AGENT": spec["handle"], queue_guard.ENV_ROLE: spec["role"],
                queue_guard.ENV_PR: str(spec.get("pr") or ""),
                queue_guard.ENV_BRANCH: spec["branch"], queue_guard.ENV_MAIN: spec["main"],
                "PATH": path + os.pathsep + env.get("PATH", os.defpath)})
    return env


def command(spec: dict) -> list[str]:
    argv = list(spec["argv"])
    if norm0(argv[0]) == "claude":
        argv += ["--settings", queue_guard.hook_settings(PACKAGE_ROOT)]
    return argv


def run(m: Machine, p: Placement, rundir: str, spec: dict) -> dict:
    runclass.admit_wait(m, p, "normal", f"stile queue {spec['role']}")
    folder = prepare(m, p, spec)
    out, err = os.path.join(rundir, "stdout.log"), os.path.join(rundir, "stderr.log")
    env = {**environment(spec, rundir), **scope(m, p, spec)}
    if why := unguarded(folder, env, os.path.join(rundir, "bin")):
        return {"state": "failed", "note": f"not started: {why}", "verdict": None}
    with open(os.path.join(rundir, "brief.txt"), "rb") as brief, open(out, "wb") as o, open(err, "wb") as e:
        code = subprocess.run(command(spec), cwd=folder, env=env, stdin=brief, stdout=o,
                              stderr=e, check=False, **spawn.kw()).returncode

    def text(path: str) -> str:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()

    return judge(spec, code, text(out), text(err))


def finish(folder: str, rundir: str, spec: dict, result: dict) -> None:
    """Keep what later agents need, then write the result: its presence says the agent finished."""
    resets = result.pop("resets", None)
    if result["state"] == "limit":
        # its own lock: a dispatcher holding the ledger's must not cost the result. At least 5 min, so that a reset
        # time already past cannot make a refunded start repeat every pass
        with _flock(folder, "queue-spent.lock", 60):
            queue_state.mark_spent(folder, spec["pool"], max(resets or time.time() + 3600, time.time() + 300))
    if result["verdict"] is not None and not result["verdict"]["land"]:
        with open(spec["findings"], "w", encoding="utf-8") as f:
            f.write(result["note"])
    result["note"] = one_line(result["note"], 500)
    _write_json_atomic(os.path.join(rundir, "result.json"), result, mode=0o600)


def main(argv: list[str]) -> int:
    rundir = argv[0]
    spec = read_json(os.path.join(rundir, "spec.json"))
    folder = os.path.dirname(os.path.dirname(rundir))
    try:
        result = run(load(), detect(), rundir, spec)
    except Exception as e:  # noqa: BLE001 - every end must leave a result
        result = {"state": "failed", "note": f"{type(e).__name__}: {e}", "verdict": None}
    finish(folder, rundir, spec, result)
    if spec["scoped"]:  # a process the agent left behind would keep the scope, and so the agent, "running"
        subprocess.run(["systemctl", "--user", "stop", "--no-block", spec["handle"]], check=False, capture_output=True,
                       stdin=subprocess.DEVNULL, **spawn.kw())
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
