"""stile profile: the 40-to-60-line machine profile for one placement (spec 4.5 and 4.4.3).

The template is stile/templates/profile.md (string.Template fields, `@{windows}`/`@{wsl}` blocks). Each `$field` is
a pure function `f_<field>(m, p, ctx) -> str`. A field line that renders empty leaves no blank line.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from string import Template

from . import __version__, cli
from .machine import Machine, Placement, RepoFacts
from .notice import Notice, read as read_notice
from .paths import Paths, paths_for
from .guard.state import GuardState, load as load_guard_state
from .placement import other

SEE_LIVE = "see `stile profile`"

# The rules most relevant to agents, per placement: the right-hand sides are the spec's examples (4.5.2, 4.5.3),
# not the rules' `use` text.
GUARD_LINES: dict[Placement, tuple[str, ...]] = {
    "windows": (
        "- `git worktree prune` → `stile worktree remove <path>` for a finished worktree; never prune",
        "- `git worktree add` into a WSL path or clone → `stile worktree new <repo> <branch>` on WSL",
        "- `git commit` on main (except direct-route ones) → `stile worktree new <repo> <branch>`",
        "- commit on a `wsl/...` branch → `stile twin new <repo> wsl/<branch>` for a read-only copy",
        "- `wsl --shutdown` → owner only",
    ),
    "wsl": (
        "- `git worktree prune` → `stile worktree remove <path>` for a finished worktree; never prune",
        "- `git worktree add` into `/mnt/...` or a Windows clone → `stile worktree new <repo> <branch>`",
        "- builds under `/mnt/<drive>` → `stile worktree new <repo> <branch>` (builds land on the repos root, never `/mnt/<drive>`)",
        "- `git commit` on main (except direct-route ones) → `stile worktree new <repo> <branch>`",
        "- `pkill -f` → `stile reap <pid>`; plain `kill` only for PIDs you started in this shell",
    ),
}

# Owner, 2026-11-14 (WSL) and 2026-11-16 (both placements): a rebased branch may be rewritten with
# --force-with-lease, never a plain --force.
_PR_PUSH = ("push your branch (after a rebase, `git push --force-with-lease`; never a plain "
            "`--force`) and open a draft PR unless `gh pr list --head <branch>` shows one; never merge it.")
_PR = f"- `pr` repos ({{names}}): {_PR_PUSH}"
_PR_STYLE_LINES = {
    "batch": ("- `pr (batch)` repos ({names}): sole-maintainer; default to combined train PRs of 2-5 small/medium "
              "fixes (`Closes #a, Closes #b`) to cut CI/queue waits; isolate only large, risky, breaking, or "
              f"release changes; {_PR_PUSH}"),
    "single": f"- `pr (single)` repos ({{names}}): upstream; stay single-topic (one issue per PR); {_PR_PUSH}",
}
_LANDING: dict[Placement, dict[str, str]] = {
    "windows": {
        "windows": "- `windows` repos ({names}): the director lands them here with `stile land <repo> <branch>`; "
                   "to ask for a landing, file a GitHub issue (`gh issue create -R <owner/repo>`).",
        "wsl": "- `wsl` repos ({names}): landed on WSL with `stile land`; your Windows branch is fetched from WSL, "
               "never pushed there.",
        "pr": _PR,
        "direct": "- `direct` repos ({names}): work here on either placement; commit on main (or on a branch "
                  "fast-forwarded into main) and `git push origin main`; never force-push. Local main follows origin.",
    },
    "wsl": {
        "windows": "- `windows` repos ({names}): landed on Windows by the director with `stile land`; to ask for a "
                   "landing, file a GitHub issue (`gh issue create -R <owner/repo>`); your WSL branch is fetched "
                   "over the bridge, never pushed.",
        "wsl": "- `wsl` repos ({names}): land here with `stile land <repo> <branch>` (the director's or the owner's "
               "call).",
        "pr": _PR,
        "direct": "- `direct` repos ({names}): work here on either placement; commit on main (or on a branch "
                  "fast-forwarded into main) and `git push origin main`; never force-push. Local main follows origin.",
    },
}


def read_guard_state(paths: Paths) -> GuardState:
    """This placement's guard/state.json; block mode when it is absent or unreadable."""
    return load_guard_state(paths)


@dataclass(frozen=True, slots=True)
class ProfileCtx:
    notice: Notice | None
    guard: GuardState
    now: float
    free_gb: Callable = shutil.disk_usage
    live: bool = True  # False: Codex's AGENTS.md, whose live fields read "see `stile profile`"
    version: str = ""
    heal_problems: int = 0  # problems `stile heal` reported in the last day


def _g(x: float) -> str:
    return f"{x:g}"


# ---------------------------------------------------------------- fields

def f_machine(m, p, ctx): return m.machine
def f_placement(m, p, ctx): return p
def f_other(m, p, ctx): return other(p)
def f_version(m, p, ctx): return ctx.version
def f_digest8(m, p, ctx): return m.digest[:8]
def f_repos_root(m, p, ctx): return m.placements[p].repos_root
def f_sep(m, p, ctx): return "\\" if p == "windows" else "/"


def f_notice(m, p, ctx):
    if not ctx.live:
        return f"> **Notice:** {SEE_LIVE}"
    n = ctx.notice
    if n is None or n.until <= ctx.now:
        return ""
    return f"> **Notice (until {datetime.fromtimestamp(n.until):%H:%M}):** {n.text}"


def f_heal_note(m, p, ctx):
    if not ctx.live or not ctx.heal_problems:
        return ""
    return (f"> **stile heal:** {ctx.heal_problems} problem(s) it could not repair in the last 24 h; "
            "`stile heal --digest` lists them for the owner.")


def _repos(m: Machine, p: Placement) -> list[RepoFacts]:
    return [r for r in m.repos if p in r.placements]


def _lands_by(r: RepoFacts) -> str:
    return f"{r.merge} ({r.pr_style})" if r.pr_style else r.merge


def f_repo_rows(m, p, ctx):
    return "\n".join(f"| {r.name} | {_lands_by(r)} | {r.main_source(p)} |" for r in _repos(m, p))


def _route(r: RepoFacts) -> str:
    return r.merge


def f_landing_lines(m, p, ctx):
    repos = _repos(m, p)
    lines = []
    for route, text in _LANDING[p].items():
        if route == "pr":
            for style, style_text in _PR_STYLE_LINES.items():
                names = [r.name for r in repos if _route(r) == "pr" and r.pr_style == style]
                if names:
                    lines.append(style_text.format(names=", ".join(names)))
            names = [r.name for r in repos if _route(r) == "pr" and r.pr_style is None]
            if names:
                lines.append(text.format(names=", ".join(names)))
        else:
            names = [r.name for r in repos if _route(r) == route]
            if names:
                lines.append(text.format(names=", ".join(names)))
    lines += [f"- {r.name}: {r.note}" for r in repos if r.note]
    return "\n".join(lines)


def f_build_lines(m, p, ctx):
    b = m.placements[p].build
    lines = [f"- Build env: `stile build-env --shell` (max_build_jobs={b.max_build_jobs})."]
    if p == "wsl" and b.nice is not None:
        wrap = f"nice -n {b.nice}"
        if b.ionice_class is not None:
            wrap += f" ionice -c {b.ionice_class}"
        lines.append(f"- Wrap long builds: `{wrap} <cmd>`.")
    return "\n".join(lines)


def f_admit_line(m, p, ctx):
    a = m.placements[p].admit
    if p == "windows":  # no pressure counters there: no CPU gate and no queue
        return (f"reserve {_g(a.reserve_mem_gb)} GB RAM; admission checks only the memory and disk floors and spaces starts by the "
                f"grant interval, and the class sets the process priority (no CPU gate)")
    return f"reserve {_g(a.reserve_mem_gb)} GB RAM; admission waits on CPU pressure, memory and disk"


def _free(path: str, ctx: ProfileCtx) -> str:
    if not ctx.live:
        return SEE_LIVE
    try:
        return f"{round(ctx.free_gb(path).free / 1024 ** 3)} GB free"
    except (OSError, ValueError, AttributeError):
        return "unavailable"


def f_disk_lines(m, p, ctx):
    return "\n".join(
        f"- {d.path}: block under {_g(d.block_gb)} GB, warn under {_g(d.warn_gb)} GB (measured now: {_free(d.path, ctx)})"
        for d in m.placements[p].disks)


def f_guard_mode(m, p, ctx):
    if ctx.guard.mode == "block":
        return "blocking"
    return "warn mode: violations are logged and shown"


def f_guard_lines(m, p, ctx): return "\n".join(GUARD_LINES[p])
def f_floor_gb(m, p, ctx): return _g(m.placements[p].reclaim.floor_mb / 1024)
def f_interval_s(m, p, ctx): return str(m.placements[p].reclaim.interval_s)


def f_work_volume(m, p, ctx):
    pf = m.placements[p]
    if p != "wsl" or not pf.work_vhdx:
        return f"repos and builds live under `{pf.repos_root}`"
    return (f"`/` is ext4 (OS, home, caches, `/tmp`); repos and builds live under `{pf.repos_root}`, "
            f"{pf.work_fstype} (copy-on-write, reflink-capable) on its own {pf.work_gb} GiB disk")


def f_other_fs_example(m, p, ctx):
    if p == "windows":
        return "`\\\\wsl.localhost\\...`"
    drive = re.match(r"([A-Za-z]):", m.placements["windows"].repos_root)
    return f"`/mnt/{drive.group(1).lower() if drive else 'c'}/...`"


FIELDS: dict[str, Callable[[Machine, Placement, ProfileCtx], str]] = {
    name[2:]: fn for name, fn in globals().items() if name.startswith("f_") and callable(fn)}

# ---------------------------------------------------------------- rendering

_TEMPLATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates", "profile.md")
_FIELD_ONLY = re.compile(r"^\$(\w+)$")
_BLOCK = re.compile(r"^@\{(windows|wsl|end)\}$")


def _template_lines() -> list[str]:
    with open(_TEMPLATE_FILE, "rb") as f:
        return f.read().decode("utf-8").replace("\r\n", "\n").split("\n")


class _Lazy(dict):
    def __init__(self, m, p, ctx) -> None:
        super().__init__()
        self.args = (m, p, ctx)

    def __missing__(self, name: str) -> str:
        value = self[name] = FIELDS[name](*self.args)
        return value


def render_profile(m: Machine, p: Placement, *, notice: Notice | None, guard: GuardState, now: float,
                   free_gb: Callable = shutil.disk_usage, live: bool = True, heal_problems: int = 0) -> str:
    ctx = ProfileCtx(notice, guard, now, free_gb, live, __version__, heal_problems)
    values = _Lazy(m, p, ctx)  # a field is computed only when a shown line uses it (reclaim is L-only)
    out: list[str] = []
    shown = True
    for line in _template_lines():
        block = _BLOCK.match(line)
        if block:
            shown = block.group(1) in ("end", p)
            continue
        if not shown or (line == "" and not out):
            continue
        text = Template(line).substitute(values)
        if text == "" and _FIELD_ONLY.match(line):
            continue  # an empty field leaves no blank line
        out.append(text)
    while out and out[-1] == "":
        out.pop()
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------- the short profile (SessionStart hook)

_SHORT_PR_STYLES: dict[str, tuple[str, str]] = {
    "batch": (
        "pr (sole-maintainer — batch train PRs)",
        "combine 2-5 small/medium fixes (`Closes #a, Closes #b`) to cut CI/queue waits; "
        "isolate only large/risky/breaking/release changes; push (`--force-with-lease` after rebase, never `--force`), "
        "open a draft PR, never merge",
    ),
    "single": (
        "pr (upstream — single-topic)",
        "one issue per PR; push (`--force-with-lease` after rebase, never `--force`), open a draft PR, never merge",
    ),
}

_SHORT_ROUTES: dict[Placement, dict[str, str]] = {
    "windows": {
        "windows": "the director lands them here (`stile land`); to ask, file a GitHub issue",
        "wsl": "landed on WSL; your Windows branch is fetched from there, never pushed",
        "pr": "push your branch (`--force-with-lease` after a rebase, never `--force`), open a draft PR, never merge",
        "direct": "commit on main, `git push origin main`, never force-push",
    },
    "wsl": {
        "windows": "the director lands them on Windows; to ask, file a GitHub issue; never push your branch there",
        "wsl": "`stile land <repo> <branch>` here (the lead's call)",
        "pr": "push your branch (`--force-with-lease` after a rebase, never `--force`), open a draft PR, never merge",
        "direct": "commit on main, `git push origin main`, never force-push",
    },
}


def _norm(path: str, p: Placement) -> str:
    path = path.replace("\\", "/").rstrip("/")
    return path.lower() if p == "windows" else path


def repo_for_cwd(m: Machine, p: Placement, cwd: str | None) -> RepoFacts | None:
    """The repo whose clone or worktree folder holds `cwd`; None when unknown."""
    if not cwd or not isinstance(cwd, str):
        return None
    here = _norm(cwd, p) + "/"
    root = _norm(m.placements[p].repos_root, p)
    for r in _repos(m, p):
        for base in (f"{root}/{r.name}", f"{root}/{r.name}.worktrees"):
            if here == base + "/" or here.startswith(base + "/"):
                return r
    return None


def _low_disks(m: Machine, p: Placement, ctx: ProfileCtx) -> list[str]:
    out = []
    for d in m.placements[p].disks:
        try:
            free = ctx.free_gb(d.path).free / 1024 ** 3
        except (OSError, ValueError, AttributeError):
            continue
        if free < d.warn_gb:
            out.append(f"- Low disk: {d.path} has {round(free)} GB free (warn under {_g(d.warn_gb)} GB, block under "
                       f"{_g(d.block_gb)} GB).")
    return out


_NEVER = ("Never: `STILE_ALLOW` (owner only), `pkill -f` (use `stile reap <pid>`), plain `kill` except for PIDs you "
          "started, a plain `--force` push, `claude update`, commits on local main (except `direct` repos).")


def render_short(m: Machine, p: Placement, *, notice: Notice | None, guard: GuardState, now: float,
                 free_gb: Callable = shutil.disk_usage, heal_problems: int = 0, cwd: str | None = None,
                 source: str = "startup") -> str:
    """The SessionStart hook text: only what an agent would get wrong. `stile profile` prints the full text."""
    ctx = ProfileCtx(notice, guard, now, free_gb, True, __version__, heal_problems)
    root, sep = m.placements[p].repos_root, "\\" if p == "windows" else "/"
    lines = [f"# stile: {m.machine} ({p})"]
    for extra in (f_notice(m, p, ctx), f_heal_note(m, p, ctx)):
        if extra:
            lines.append(extra)
    lines += [
        f"- You are on **{p}**; **{other(p)}** is off limits (never work on or `cd` into its filesystem). "
        f"Repos root: `{root}`; clones `{root}{sep}<repo>`, worktrees `{root}{sep}<repo>.worktrees{sep}<branch>`.",
        "- Work in a worktree, never a clone's root checkout: `stile worktree new <repo> <branch>` (path printed last), "
        "`stile worktree remove <path>`, `stile worktree list <repo>`.",
    ]
    if source == "compact":
        lines.append("- Heavy builds and tests: `stile run --class <urgent|normal|background> -- <cmd>`. "
                     "Landing rules per repo: `stile profile`. " + _NEVER + " "
                     "Trouble: `stile heal`, then `stile doctor`.")
        return "\n".join(lines) + "\n"
    repos = _repos(m, p)
    here = repo_for_cwd(m, p, cwd)
    lines.append("## Landing")
    for route, text in _SHORT_ROUTES[p].items():
        if route == "pr":
            for style, (label, style_text) in _SHORT_PR_STYLES.items():
                names = [r.name + ("*" if r.note else "") for r in repos if _route(r) == "pr" and r.pr_style == style]
                if names:
                    lines.append(f"- `{label}` ({', '.join(names)}): {style_text}.")
            names = [r.name + ("*" if r.note else "") for r in repos if _route(r) == "pr" and r.pr_style is None]
            if names:
                lines.append(f"- `{route}` ({', '.join(names)}): {text}.")
        else:
            names = [r.name + ("*" if r.note else "") for r in repos if _route(r) == route]
            if names:
                lines.append(f"- `{route}` ({', '.join(names)}): {text}.")
    if here is not None and here.pr_style == "batch":
        lines.append(f'- **Current repo (`{here.name}`): sole-maintainer (`pr_style = "batch"`)** — default to '
                     "combined train PRs of 2-5 small/medium fixes (`Closes #a, Closes #b`); "
                     "isolate only large/risky/breaking/release changes.")
    elif here is not None and here.pr_style == "single":
        lines.append(f'- **Current repo (`{here.name}`): upstream (`pr_style = "single"`)** — stay single-topic '
                     "(one issue per PR).")
    noted = [r.name for r in repos if r.note]
    if noted:
        lines.append("- * has its own landing rule: see its note or `stile profile`.")
    lines += [
        "## Rules",
        "- Heavy builds and tests: `stile run --class <urgent|normal|background> -- <cmd>`; it waits until admitted. "
        "Build env: `stile build-env --shell`.",
        "- " + _NEVER,
        "- Other placement's branches appear as `" + other(p) + "/<branch>`: read them, never commit to them.",
    ]
    lines += _low_disks(m, p, ctx)
    if here is not None:
        if here.note:
            lines.append(f"- {here.name}: {here.note}")
    elif noted:
        lines.append(f"- Repos with notes (read before landing): {', '.join(noted)}; full text: `stile profile`.")
    lines += [
        "## Trouble",
        "- `stile heal` first (repairs what it can; a refused stile command usually needs it), then "
        "`stile doctor --placement " + p + "`; report what still fails and never work around a refusal by hand.",
        "- Full profile on demand: `stile profile`.",
    ]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- command

def _args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("--hook", action="store_true", help="print Claude Code's SessionStart hook output")


def cmd_profile(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    paths = paths_for(p, os.environ)
    now = time.time()
    try:
        from . import heal
        problems = len(heal.digest(p, now)["problems"])
    except Exception:  # noqa: BLE001 - the profile never fails over the digest
        problems = 0
    text = render_profile(m, p, notice=read_notice(paths, now), guard=read_guard_state(paths), now=now,
                          heal_problems=problems)
    if args.hook:
        text = render_short(m, p, notice=read_notice(paths, now), guard=read_guard_state(paths), now=now,
                            heal_problems=problems)
        return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}}
    return {"text": text, "lines": len(text.splitlines()), "digest": "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()}


cli.register("profile", _args, cmd_profile, read_only=True)
