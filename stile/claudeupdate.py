"""Claude Code updates, managed by stile (issue 130).

Every running Claude process updates itself and writes about 0.6 GiB per release (a 313 MB download to
`~/.cache/claude/staging`, then a copy into `~/.local/share/claude/versions`). With a dozen processes that is gigabytes a
release. stile turns the self-updater off (`env.DISABLE_AUTOUPDATER = "1"` in every Claude settings.json) and runs one
`claude update` a day (`stile-claude-update.timer`, WSL), then prunes old versions. The same settings merge sets the other
env values of `ENV`.

Three parts, each pure where it can be so a test needs no Claude:
  - `with_env` / `step_settings` / `check_settings`: the settings.json merge, install step and doctor check;
  - `plan_prune` / `in_use_versions`: which version files may go. Kept: the version the launcher points to, the one before
    it, any newer one, and any version a running process has as its exe or mapped in /proc/<pid>/maps;
  - `run_update` and the `stile claude update` command: flock, `claude update`, prune, textfile metrics.
"""
from __future__ import annotations

import argparse
import json
import os
import posixpath
import re
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass

from . import cli, spawn, textfile
from .errors import Refused
from .machine import Machine, Placement
from .paths import Paths, paths_for

UPDATER = "DISABLE_AUTOUPDATER"
# env values stile sets in every Claude settings.json: name -> (value, placements). The updater is not turned off on
# Windows, which has no daily update task yet (issue 131).
ENV: dict[str, tuple[str, tuple[Placement, ...]]] = {
    UPDATER: ("1", ("wsl",)),
    "CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS": ("100000", ("wsl", "windows")),
}
BACKUP = ".stile-env-bak"  # one copy, replaced on each change
SERVICE = "stile-claude-update.service"
TIMER = "stile-claude-update.timer"
METRICS = "stile_claude_update"
UPDATE_TIMEOUT_S = 900


# ---------------------------------------------------------------- settings.json

def wanted(p: Placement) -> dict[str, str]:
    return {name: value for name, (value, placements) in ENV.items() if p in placements}


def with_env(text: str, want: dict[str, str], where: str = "settings.json") -> str | None:
    """`text` with each of `want` under env, every other key and the key order kept; None when they already are.
    Unreadable JSON (or one that is not an object) is refused, never overwritten."""
    try:
        doc = json.loads(text.lstrip("﻿")) if text.strip() else {}
    except ValueError as e:
        raise Refused(f"{where} is not readable JSON ({e}); stile left it alone") from e
    if not isinstance(doc, dict):
        raise Refused(f"{where} is not a JSON object; stile left it alone")
    env = doc.get("env", {})
    if not isinstance(env, dict):
        raise Refused(f"{where}: 'env' is not an object; stile left it alone")
    if all(env.get(name) == value for name, value in want.items()):
        return None
    env.update(want)
    doc["env"] = env
    return json.dumps(doc, indent=2, ensure_ascii=False) + "\n"


def _atomic_write(path: str, text: str, mode: int | None = None) -> None:
    real = os.path.realpath(path)  # a symlinked settings.json stays a link
    tmp = f"{real}.stile-tmp.{os.getpid()}"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        if mode is not None and os.name != "nt":
            os.chmod(tmp, mode)  # the new file keeps the old file's mode (a settings file can hold tokens)
        os.replace(tmp, real)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def _read_settings(path: str) -> tuple[str, bytes | None]:
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        return "", None
    return raw.decode("utf-8"), raw


def converge_file(path: str, want: dict[str, str], dry: bool) -> tuple[bool, str]:
    """Make one settings.json right. (changed, line). An account with no config dir is skipped (nothing is created for it);
    an unchanged file is not touched; a change keeps one backup of the file as it was, in the file's own mode. The file is
    re-read just before the replace: when Claude wrote it meanwhile the merge is redone once, and then skipped with a warning
    line rather than overwriting that write."""
    if not os.path.isdir(os.path.dirname(path)):
        return False, ""
    values = ", ".join(f"env.{name} = {value!r}" for name, value in want.items())
    for attempt in (1, 2):
        old, raw = _read_settings(path)
        new = with_env(old, want, path)
        if new is None:
            return False, ""
        if dry:
            return True, f"write {path} ({values})"
        real = os.path.realpath(path)
        mode = os.stat(real).st_mode & 0o777 if raw is not None else None
        if _read_settings(path)[1] != raw:  # changed under us
            continue
        if old:
            bak = real + BACKUP
            fd = os.open(bak, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode or 0o600)
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                f.write(old)
            if mode is not None and os.name != "nt":
                os.chmod(bak, mode)
        _guard_hook(path)  # a test seam: a write that lands here is the race
        if _read_settings(path)[1] != raw:
            continue
        _atomic_write(path, new, mode)
        return True, f"wrote {path} ({values})"
    return False, f"WARNING {path} changed while stile was merging it twice; left it alone, the next install retries"


def _guard_hook(path: str) -> None:
    """Called after the backup and before the final re-read; does nothing (tests replace it)."""


def step_settings(m: Machine, p: Placement, dry: bool, paths: Paths, run=subprocess.run) -> dict:
    changed, lines = False, []
    for path in paths.claude_settings:
        c, line = converge_file(path, wanted(p), dry)
        changed = changed or c
        if line:
            lines.append(line)
    return {"id": "claude_env", "changed": changed, "detail": "\n".join(lines) if lines else "unchanged"}


def check_settings(texts: dict[str, str | None], want: dict[str, str]) -> tuple[list[str], list[str]]:
    """(problems, accounts checked) from {settings path: its text, or None when the file does not exist}. A missing file is
    an account stile does not manage here, so it is not a problem."""
    problems, seen = [], []
    for path, text in texts.items():
        if text is None:
            continue
        seen.append(path)
        try:
            doc = json.loads(text.lstrip("﻿")) if text.strip() else {}
        except ValueError:
            problems.append(f"{path} is not readable JSON")
            continue
        env = doc.get("env") if isinstance(doc, dict) else None
        env = env if isinstance(env, dict) else {}
        problems += [f"{path}: env.{name} is {env.get(name)!r}, want {value!r}"
                     for name, value in want.items() if env.get(name) != value]
    return problems, seen


WARN_AGE_S = 3 * 86400
FAIL_AGE_S = 7 * 86400


def staleness(state_text: str | None, now: float) -> tuple[str, str]:
    """(status, summary) for D-L19 from the text of <state>/claude-update.json: ok within 3 days of the last success, warn
    after 3 days or when no run has succeeded yet, fail after 7 days."""
    try:
        last = float(json.loads(state_text)["last_success"]) if state_text else None
    except (ValueError, KeyError, TypeError):
        last = None
    if last is None:
        return "warn", "no successful stile claude update is recorded yet (the daily timer runs it)"
    days = (now - last) / 86400
    if now - last > FAIL_AGE_S:
        return "fail", f"the last successful claude update was {days:.1f} days ago; Claude is frozen while its self-updater is off"
    if now - last > WARN_AGE_S:
        return "warn", f"the last successful claude update was {days:.1f} days ago"
    return "ok", f"the last successful claude update was {days:.1f} days ago"


# ---------------------------------------------------------------- pruning

_VERSION = re.compile(r"^\d+(\.\d+)+$")


def version_key(name: str) -> tuple[int, ...]:
    return tuple(int(x) for x in name.split("."))


def plan_prune(names: list[str], current: str | None, in_use: set[str]) -> tuple[list[str], list[str]]:
    """(keep, delete) over the version file names. Kept: `current`, the newest version before it, every version after it, and
    anything in use. With no `current` nothing is deleted (the launcher could not be read, so no version is known to be spare)."""
    odd = sorted(n for n in names if not _VERSION.match(n))  # not a plain dotted-numeric version: never ours to prune
    ordered = sorted((n for n in names if _VERSION.match(n)), key=version_key)
    if current is None or current not in ordered:
        return odd + ordered, []
    at = ordered.index(current)
    keep = set(ordered[max(at - 1, 0):]) | (set(ordered) & in_use)
    return odd + [n for n in ordered if n in keep], [n for n in ordered if n not in keep]


def in_use_versions(versions_dir: str, proc_root: str = "/proc") -> set[str]:
    """Names of files under `versions_dir` that a running process has as its exe or mapped. A process that vanishes or is
    another user's is skipped (its maps cannot be read, and then it cannot be ours)."""
    prefix = versions_dir.rstrip("/") + "/"
    used: set[str] = set()

    def note(path: str) -> None:
        path = path.removesuffix(" (deleted)")
        if path.startswith(prefix):
            used.add(path[len(prefix):].split("/", 1)[0])

    try:
        pids = [n for n in os.listdir(proc_root) if n.isdigit()]
    except OSError:
        return used
    for pid in pids:
        try:
            note(os.readlink(os.path.join(proc_root, pid, "exe")))
        except OSError:
            pass
        try:
            with open(os.path.join(proc_root, pid, "maps"), encoding="utf-8", errors="replace") as f:
                for line in f:
                    parts = line.split(None, 5)
                    if len(parts) == 6:
                        note(parts[5].rstrip("\n"))
        except OSError:
            pass
    return used


@dataclass
class Pruned:
    kept: list[str]
    removed: list[str]
    bytes: int
    skipped: list[str]  # in use at the moment of deleting, or refused by the OS


def prune(versions_dir: str, launcher: str, proc_root: str = "/proc") -> Pruned:
    try:
        names = [n for n in os.listdir(versions_dir) if os.path.isfile(os.path.join(versions_dir, n))]
    except OSError:
        return Pruned([], [], 0, [])
    target = os.path.realpath(launcher)
    current = os.path.basename(target) if os.path.dirname(target) == os.path.realpath(versions_dir) else None
    keep, doomed = plan_prune(names, current, in_use_versions(os.path.realpath(versions_dir), proc_root))
    freed, removed, skipped = 0, [], []
    for n in doomed:
        path = os.path.join(versions_dir, n)
        if n in in_use_versions(os.path.realpath(versions_dir), proc_root):  # a process may have started since the plan
            skipped.append(n)
            continue
        try:
            size = os.path.getsize(path)
            os.remove(path)
        except OSError:
            skipped.append(n)
            continue
        freed += size
        removed.append(n)
    return Pruned(keep, removed, freed, skipped)


# ---------------------------------------------------------------- the daily run

def _state_file(paths: Paths) -> str:
    return posixpath.join(paths.state, "claude-update.json")


def _read_total(path: str) -> int:
    try:
        with open(path, encoding="utf-8") as f:
            return int(json.load(f).get("pruned_bytes_total", 0))
    except (OSError, ValueError, AttributeError):
        return 0


def metric_lines(version: str, now: float, total_bytes: int) -> list[str]:
    return [*textfile.family("stile_claude_update_last_success_timestamp_seconds", "gauge",
                             "Unix time of the last successful stile claude update run", [(None, int(now))]),
            *textfile.family("stile_claude_version_info", "gauge", "The Claude Code version the launcher points to",
                             [({"version": version}, 1)]),
            *textfile.family("stile_claude_versions_pruned_bytes_total", "counter",
                             "Bytes of old Claude Code versions removed", [(None, total_bytes)])]


def run_update(paths: Paths, *, run: Callable = subprocess.run, now: Callable[[], float] = time.time,
               proc_root: str = "/proc", home: str | None = None) -> dict:
    """One locked `claude update`, then the prune and the metrics. A run that finds another one holding the lock does nothing.
    `claude update` runs with an empty private config dir and no DISABLE_AUTOUPDATER, so no settings file can turn the update
    off for the one run that is meant to do it."""
    import fcntl  # POSIX only: the run is WSL-only, and this module is imported on Windows too
    home = home or paths.home
    launcher = posixpath.join(home, ".local", "bin", "claude")
    versions = posixpath.join(home, ".local", "share", "claude", "versions")
    if not os.path.exists(launcher):
        raise Refused(f"{launcher} does not exist: no native Claude install to update")
    os.makedirs(paths.state, exist_ok=True)
    with open(posixpath.join(paths.state, "claude-update.lock"), "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"ran": False, "why": "another claude update run holds the lock"}
        cfg = posixpath.join(paths.state, "claude-update-config")
        os.makedirs(cfg, exist_ok=True)
        env = {k: v for k, v in os.environ.items() if k != UPDATER}
        env["CLAUDE_CONFIG_DIR"] = cfg
        r = run([launcher, "update"], capture_output=True, text=True, timeout=UPDATE_TIMEOUT_S, env=env,
                stdin=subprocess.DEVNULL, check=False, **spawn.kw())
        out = ((r.stdout or "") + (r.stderr or "")).strip()
        if r.returncode != 0:
            raise Refused(f"claude update exited {r.returncode}: {out[-300:]}")
        pruned = prune(versions, launcher, proc_root)
        state = _state_file(paths)
        total = _read_total(state) + pruned.bytes
        version = os.path.basename(os.path.realpath(launcher))
        t = now()
        tmp = state + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"pruned_bytes_total": total, "last_success": int(t), "version": version}, f)
        os.replace(tmp, state)
        wrote = textfile.write_metrics(METRICS, metric_lines(version, t, total), directory=textfile.dir_for(paths.state))
    return {"ran": True, "version": version, "update_output": out, "kept": pruned.kept, "removed": pruned.removed,
            "freed_bytes": pruned.bytes, "skipped": pruned.skipped, "metrics_written": wrote}


def cmd_update(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    if p != "wsl":
        raise Refused("stile claude update runs on WSL only for now (the Windows task is a follow-up)")
    return run_update(paths_for(p, os.environ))


def _args(sub: argparse.ArgumentParser) -> None:
    pass


cli.register("claude update", _args, cmd_update)
