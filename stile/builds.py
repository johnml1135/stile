"""The one reviewable log of build checks, and `stile builds` (docs/build-seeds.md, "No-op check").

`<state>/builds/checks.jsonl` holds one JSON line per check result: time, repo, seed sha, check, pass, work count,
duration, reason. It is append-only and rotates at a size (`stile/jsonlog.py`). Nothing here raises an alert, a toast or a
notice: the log is read by a person (`stile builds`) and by one doctor line (D-F6).

`<state>/builds/held/<repo>` lists the seed shas a failed check asked to hold back, one per line. `stile worktree new` passes them
to `.stile/on-worktree-new` as `STILE_SEED_HELD` (comma separated), and a restore script must skip them, so the previous
passing seed stays the one agents get.
"""
from __future__ import annotations

import argparse
import json
import os
import time

from . import cli, gitx, jsonlog, promfiles
from .machine import Machine, Placement
from .paths import Paths, paths_for

LOG_MAX_BYTES = 1024 * 1024
HELD_MAX = 20  # held shas remembered per repo; older ones fall off (their seeds age out of the store anyway)
WEEK_S = 7 * 86400
HELD_ENV = "STILE_SEED_HELD"
RESULTS = ("pass", "fail", "error", "not_run")


def dir_(state: str) -> str:
    return os.path.join(state, "builds")


def log_file(state: str) -> str:
    return os.path.join(dir_(state), "checks.jsonl")


def held_file(state: str, repo: str) -> str:
    return os.path.join(dir_(state), "held", repo)


def record(state: str, *, repo: str, seed: str, check: str, result: str, work: int | None, duration: float,
           reason: str, now: float | None = None, honours_hold: bool = False, max_bytes: int = LOG_MAX_BYTES) -> dict:
    """Append one check result. `result` is pass, fail, error (infrastructure: nothing was judged, never a hold) or not_run;
    `pass` is true/false for pass/fail and null otherwise. `hold` says what a fail did: "requested" (the held list was
    written) or "honoured" (the repo's manifest says its restore skips held seeds). Never raises."""
    if result not in RESULTS:
        raise ValueError(result)
    entry = {"time": round(time.time() if now is None else now, 1), "repo": repo, "seed": seed, "check": check,
             "result": result, "pass": True if result == "pass" else False if result == "fail" else None, "work": work,
             "duration": round(duration, 1), "reason": reason}
    if result == "fail":
        entry["hold"] = "honoured" if honours_hold else "requested"
    jsonlog.append(log_file(state), entry, max_bytes=max_bytes)
    promfiles.write_builds(state, entries(state))  # the textfile gauges (issue 101); never raises
    return entry


def entries(state: str) -> list[dict]:
    return [e for e in jsonlog.read(log_file(state)) if isinstance(e.get("repo"), str)]


def parse_lines(text: str) -> list[dict]:
    """Entries from the text of the live log file (doctor reads files through its context)."""
    out = []
    for line in text.splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if isinstance(d, dict) and isinstance(d.get("repo"), str):
            out.append(d)
    return out


# ---- held seeds ----

def held(state: str, repo: str) -> list[str]:
    try:
        with open(held_file(state, repo), encoding="utf-8") as f:
            return [x.strip() for x in f.read().splitlines() if x.strip()]
    except OSError:
        return []


def _write_held(state: str, repo: str, shas: list[str]) -> None:
    path = held_file(state, repo)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write("".join(s + "\n" for s in shas[-HELD_MAX:]))
    os.replace(tmp, path)


def hold(state: str, repo: str, sha: str) -> None:
    now = [s for s in held(state, repo) if s != sha]
    _write_held(state, repo, now + [sha])


def release(state: str, repo: str, sha: str) -> None:
    have = held(state, repo)
    if sha in have:
        _write_held(state, repo, [s for s in have if s != sha])


# ---- the summary ----

def summarize(rows: list[dict], now: float) -> dict:
    """One repo's view of its own entries (oldest first): last result, streak, 7-day counts, and the newest passing seed."""
    judged = [e for e in rows if e.get("pass") is not None]
    out: dict = {"last": rows[-1] if rows else None, "streak": None, "week": {"pass": 0, "fail": 0, "not_run": 0},
                 "passing_seed": None}
    if judged:
        last = judged[-1]["pass"]
        n = 0
        for e in reversed(judged):
            if e["pass"] != last:
                break
            n += 1
        out["streak"] = {"pass": bool(last), "count": n}
    for e in rows:
        if now - float(e.get("time") or 0) > WEEK_S:
            continue
        out["week"]["pass" if e.get("pass") is True else "fail" if e.get("pass") is False else "not_run"] += 1
    for e in reversed(rows):
        if e.get("pass") is True:
            out["passing_seed"] = e.get("seed")
            break
    return out


def _main_and_behind(m: Machine, p: Placement, repo, seed: str | None) -> tuple[str | None, int | None]:
    clone = repo.clone(m, p)
    if not os.path.isdir(clone):
        return None, None
    r = gitx.run_git(m, p, clone, "rev-parse", "--verify", "--quiet", f"refs/heads/{repo.main}^{{commit}}", check=False)
    main = r.out.strip() if r.code == 0 and r.out.strip() else None
    if not main or not seed:
        return main, None
    c = gitx.run_git(m, p, clone, "rev-list", "--count", f"{seed}..{main}", check=False)
    return main, int(c.out.strip()) if c.code == 0 and c.out.strip().isdigit() else None


def report(m: Machine, p: Placement, paths: Paths, now: float) -> dict:
    from . import follow
    rows = entries(paths.state)
    names = [r.name for r in m.repos if p in r.placements and (r.follow_main or any(e["repo"] == r.name for e in rows))]
    repos = {}
    for r in (m.repo(n) for n in names):
        mine = [e for e in rows if e["repo"] == r.name]
        s = summarize(mine, now)
        status = follow.read_status(paths, r.name)
        checked = s["passing_seed"]
        seed = checked or status.get("last_seeded_sha") or None
        main, behind = _main_and_behind(m, p, r, seed)
        s.update(seed=seed, seed_checked=bool(checked), main=main, behind=behind, held=held(paths.state, r.name))
        repos[r.name] = s
    return {"repos": repos}


def hold_words(entry: dict) -> str:
    """"held back" only when the repo's manifest says its restore skips held seeds; otherwise the hold is only requested."""
    return "held back" if entry.get("hold") == "honoured" else "hold requested (the repo's restore may not honour STILE_SEED_HELD)"


def _ago(secs: float) -> str:
    secs = max(0, int(secs))
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if secs >= size:
            return f"{secs // size}{unit} ago"
    return f"{secs}s ago"


def _short(sha: str | None) -> str:
    return sha[:9] if sha else "-"


def render(data: dict, now: float) -> str:
    if not data["repos"]:
        return "no build checks recorded and no repo follows main\n"
    head = ("repo", "last result", "streak", "7 days", "seed in use", "main")
    rows = []
    for name, s in data["repos"].items():
        last = s["last"]
        if last is None:
            res = "no check yet"
        else:
            verdict = {"pass": "pass", "fail": "FAIL", "error": "ERROR", "not_run": "not run"}.get(last.get("result"), "?")
            work = f", work {last['work']}" if last.get("work") is not None else ""
            res = f"{verdict} {_short(last['seed'])} {_ago(now - float(last['time']))} ({last['duration']:g}s{work})"
        streak = f"{s['streak']['count']} {'pass' if s['streak']['pass'] else 'fail'}" if s["streak"] else "-"
        w = s["week"]
        week = f"{w['pass']} pass / {w['fail']} fail" + (f" / {w['not_run']} not run" if w["not_run"] else "")
        seed = _short(s["seed"]) + ("" if s["seed_checked"] or not s["seed"] else " (unchecked)")
        main = _short(s["main"]) + (f" (seed {s['behind']} behind)" if s["behind"] else " (same)" if s["behind"] == 0 else "")
        rows.append((name, res, streak, week, seed, main))
    widths = [max(len(r[i]) for r in [head, *rows]) for i in range(len(head))]
    lines = ["  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip() for r in [head, *rows]]
    for name, s in data["repos"].items():
        last = s["last"]
        if last and last["pass"] is False:
            lines.append(f"{name}: {_short(last['seed'])} {hold_words(last)}: {last['reason']}")
        elif last and last.get("result") == "error":
            lines.append(f"{name}: {_short(last['seed'])} error (nothing judged, no hold): {last['reason']}")
    return "\n".join(lines) + "\n"


def _args(sub: argparse.ArgumentParser) -> None:
    pass


def cmd_builds(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    now = time.time()
    data = report(m, p, paths_for(p, os.environ), now)
    data["text"] = render(data, now)
    return data


cli.register("builds", _args, cmd_builds, read_only=True)
