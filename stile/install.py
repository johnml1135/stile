"""stile install (spec 4.9): each placement's shims, hooks, Codex files, bridge daemon, mirrored networking and the
adopted page-cache reclaim timer, idempotently.

Every step is `step_<id>(m, p, dry, paths, run=subprocess.run) -> {"id", "changed", "detail"}`. A step that finds
its files already right reports changed False and does nothing. With `dry` it writes nothing and its detail lists
`write <path>` lines followed by a diff. Every external effect (schtasks, systemctl, wsl.exe) goes through `run`,
and every file location comes from `paths`, so a test points the whole install at a temp dir.
"""
from __future__ import annotations

import argparse
import codecs
import dataclasses
import difflib
import glob
import hashlib
import json
import ntpath
import os
import posixpath
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal
from xml.sax.saxutils import escape

from . import __version__, agentscope, cli, manifest, sccacheunit, skills, slices, spawn, textfile, units
from .errors import Refused, StileError, Usage
from .guard import gen_agy, gen_claude, gen_codex, gen_filter, gen_shim
from .guard import state as guard_state
from .machine import Machine, Placement, digest_of
from .paths import Paths, paths_for
from .placement import other, other_placement_argv
from .units import Unit

Scope = Literal["user", "system", "all"]
Step = dict
Run = Callable[..., subprocess.CompletedProcess]

TASK = "\\stile\\bridge"
HEAL_TASK = "\\stile\\heal"
BRIDGE_RESTART_S = 5
CREATE_NO_WINDOW = spawn.CREATE_NO_WINDOW
WSL_EXE_FROM_L = "/mnt/c/Windows/System32/wsl.exe"
_DAEMON_FLAGS = ("--export-all", "--reuseaddr", "--listen=127.0.0.1")
_DAEMON_LIMITS = ("--disable=receive-pack", "--disable=upload-archive", "--forbid-override=receive-pack",
                  "--max-connections=32", "--timeout=60", "--init-timeout=10")


# ---------------------------------------------------------------- files

@dataclass(frozen=True, slots=True)
class Out:
    path: str
    text: str
    enc: str = "utf-8"
    mode: int | None = None
    backup: bool = False  # a file the owner edits too: keep one copy of it before stile's first change
    blob: bytes | None = None  # a binary file (the native launcher): written as is, `text` is only its label

    @property
    def data(self) -> bytes:
        if self.blob is not None:
            return self.blob
        if self.enc == "utf-16":  # schtasks wants a BOM and little-endian
            return b"\xff\xfe" + self.text.encode("utf-16-le")
        return self.text.encode(self.enc)


def _read(path: str) -> bytes | None:
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


def _read_text(path: str) -> tuple[str, str]:
    """(text without a UTF-8 BOM, the BOM that was there or ""). Windows PowerShell 5.1 reads a BOM-less profile as
    ANSI, so a rewrite keeps the BOM it found; a new file gets none."""
    raw = _read(path)
    if raw is None:
        return "", ""
    return raw.decode("utf-8-sig"), ("﻿" if raw.startswith(codecs.BOM_UTF8) else "")


def _decode(data: bytes | None, enc: str) -> str:
    if data is None:
        return ""
    return data.decode("utf-16" if enc == "utf-16" else enc, "replace")


def _diff(out: Out, old: bytes | None) -> str:
    if out.blob is not None:
        return ""
    a = _decode(old, out.enc).splitlines(keepends=True)
    b = out.text.splitlines(keepends=True)
    return "".join(difflib.unified_diff(a, b, "current", "new", n=1)).rstrip("\n")


def _same_mode(path: str, mode: int | None) -> bool:
    return mode is None or os.name == "nt" or (os.stat(path).st_mode & 0o777) == mode


def _replace(tmp: str, real: str) -> None:
    """os.replace, except that on Windows a running exe cannot be overwritten (git.exe is always running somewhere):
    the old file is renamed aside, which Windows allows, and the new one takes its name. Leftovers are deleted by
    the next write of that file."""
    for old in glob.glob(glob.escape(real) + ".old-*"):
        try:
            os.remove(old)
        except OSError:
            pass  # still running; a later install gets it
    try:
        os.replace(tmp, real)
    except PermissionError:
        if os.name != "nt" and not os.path.exists(real):
            raise
        aside = f"{real}.old-{os.getpid()}-{int(time.time())}"
        os.replace(real, aside)
        try:
            os.replace(tmp, real)
        except OSError:
            os.replace(aside, real)  # never leave the name missing
            raise


def _write(out: Out) -> None:
    """Write through a symlink to its target (the link stays), keep the existing mode unless one is asked for, and
    leave one `.stile-bak` copy of a file the owner edits before the first change."""
    real = os.path.realpath(out.path)
    os.makedirs(os.path.dirname(real) or ".", exist_ok=True)
    mode = out.mode
    try:
        old_mode = os.stat(real).st_mode & 0o777
    except FileNotFoundError:
        old_mode = None
    if mode is None:
        mode = old_mode
    if out.backup and old_mode is not None and not os.path.exists(real + ".stile-bak"):
        shutil.copy2(real, real + ".stile-bak")
    tmp = f"{real}.stile-tmp.{os.getpid()}"
    try:
        with open(tmp, "wb") as f:
            f.write(out.data)
        if mode is not None and os.name != "nt":
            os.chmod(tmp, mode)
        _replace(tmp, real)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def put(outs: list[Out], dry: bool) -> tuple[bool, list[str]]:
    """Write each file whose bytes (or mode) differ. Returns (anything changed, detail lines)."""
    changed, lines = False, []
    for out in outs:
        old = _read(out.path)
        if old == out.data:
            if _same_mode(out.path, out.mode):
                continue
            if not dry:
                os.chmod(out.path, out.mode)  # type: ignore[arg-type]
            changed = True
            lines.append(f"{'write' if dry else 'wrote'} {out.path} (mode {oct(out.mode or 0)})")
            continue
        changed = True
        if dry:
            lines.append(f"write {out.path}")
            d = _diff(out, old)
            if d:
                lines.append(d)
        else:
            _write(out)
            lines.append(f"wrote {out.path}")
    return changed, lines


def remove_stale(paths: list[str], markers: tuple[str, ...], dry: bool) -> tuple[bool, list[str]]:
    """Delete each file in `paths` that is a script stile wrote (its first line holds one of `markers`). A file with
    any other content is somebody's own and stays."""
    changed, lines = False, []
    for path in paths:
        old = _read(path)
        head = b"\n".join(old.split(b"\n")[:3]) if old is not None else b""
        if not any(mk.encode() in head for mk in markers):
            continue
        changed = True
        if not dry:
            os.remove(path)
        lines.append(f"{'remove' if dry else 'removed'} {path} (Windows cannot run an extensionless script)")
    return changed, lines


def _step(id: str, changed: bool, lines: list[str]) -> Step:
    return {"id": id, "changed": changed, "detail": "\n".join(lines) if lines else "unchanged"}


def _j(p: Placement):
    return ntpath.join if p == "windows" else posixpath.join


def _template(name: str) -> str:
    return gen_shim.template(name)


def _command(run: Run, argv: list[str], *, check: bool = True) -> subprocess.CompletedProcess:
    r = run(argv, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL, **spawn.kw())
    if check and r.returncode != 0:
        raise StileError(f"{' '.join(argv)} failed ({r.returncode}): {(r.stderr or r.stdout or '').strip()[:300]}")
    return r


def _systemctl(run: Run, *args: str) -> None:
    _command(run, ["systemctl", *args])


# ---------------------------------------------------------------- launchers

def _launcher_text(name: str) -> str:
    """The canonical launcher bytes: <package>/../bin/<name>. In the repo that is stile/bin; in an app copy setup puts
    bin beside the package, so the same relative path finds it. setup copies these files and install writes them,
    which is why neither rewrites the other."""
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bin", name)
    try:
        with open(path, "rb") as f:
            return f.read().decode("utf-8")
    except FileNotFoundError:
        raise StileError(f"the launcher {path} is missing from this copy of stile") from None


def render_stile_cmd(m: Machine, paths: Paths) -> str:
    """stile.cmd, the human launcher on W. Machine-independent: the file is stile/bin/stile.cmd."""
    return _launcher_text("stile.cmd")


def render_sh_launcher(m: Machine, p: Placement, paths: Paths) -> str:
    """The POSIX launcher (Git Bash on W, ~/.local/share/stile/bin/stile on L): stile/bin/stile. It execs python with
    "$@" and nothing else touches the arguments (no eval, no word splitting)."""
    return _launcher_text("stile")


def render_static_stile(m: Machine, paths: Paths) -> str:
    """/usr/local/bin/stile: static, root-owned. It execs the user launcher when that is installed; otherwise python
    directly, with HOME set so root (wsl.exe -u root) finds the owner's machine file and app copy."""
    user = posixpath.join(paths.bin, "stile")
    return ("#!/bin/sh\n"
            f"# managed by stile {__version__}: static launcher; do not edit. User copy: {user}\n"
            f"U={gen_shim._quote_sh(user)}\n"
            '[ -x "$U" ] && exec "$U" "$@"\n'  # the user copy, when it is installed
            f"A={gen_shim._quote_sh(paths.app + '/current')}\n"
            '[ -d "$A/stile" ] || {\n'
            f'  echo "stile: not installed for {m.placements["wsl"].user} ($A/stile is missing); '
            'run: stile install --user" >&2\n'
            "  exit 127\n"
            "}\n"
            f"HOME={gen_shim._quote_sh(paths.home)} PYTHONPATH=\"$A\" "
            f'exec {gen_shim._quote_sh(m.placements["wsl"].python)} -P -m stile "$@"\n')  # else python, args untouched


def render_static_git(m: Machine, paths: Paths) -> str:
    """/usr/local/bin/git: runs git-guard when it is installed, the real git when it is not."""
    real = m.placements["wsl"].git
    guard = posixpath.join(paths.bin, "git-guard")
    return ("#!/bin/sh\n"
            f"# managed by stile: static shim. The digest-carrying guard is {guard}\n"
            f"G={gen_shim._quote_sh(guard)}\n"
            '[ -x "$G" ] && exec "$G" "$@"\n'
            f'[ -d {gen_shim._quote_sh(paths.home)} ] || {{\n'
            f'  echo "stile: git guard not installed and {paths.home} does not exist; '
            'run: stile install --user" >&2\n'
            "  exit 127\n"
            "}\n"
            f'exec {real} "$@"\n')


# ---------------------------------------------------------------- user steps

def step_state(m: Machine, p: Placement, dry: bool, paths: Paths, run: Run = subprocess.run) -> Step:
    """Create the state directory and state.json in block mode. An existing state.json is never touched."""
    path = os.path.join(guard_state.guard_dir(paths), "state.json")
    if os.path.exists(path):
        return _step("state", False, [])
    if dry:
        return _step("state", True, [f"write {path}"])
    os.makedirs(paths.state, exist_ok=True)
    guard_state.create(paths, time.time())
    return _step("state", True, [f"wrote {path}"])


RECORD = "installed-machine.sha256"


def step_record(m: Machine, p: Placement, dry: bool, paths: Paths, run: Run = subprocess.run) -> Step:
    """Record the digest of the machine file this user install ran with, so --system can refuse a different one."""
    return _step("record", *put([Out(posixpath.join(paths.state, RECORD), m.digest + "\n")], dry))


def check_home(m: Machine, paths: Paths) -> None:
    if not os.path.isdir(paths.home):
        raise Refused(f"refusing --system: the machine file's WSL user '{m.placements['wsl'].user}' has no home "
                      f"directory {paths.home}; check machine.toml, nothing was written")


def check_system(m: Machine, paths: Paths) -> None:
    """Refuse (before anything is written) a --system install whose static launchers would point at a user that has
    no home or no matching user install: that is how /usr/local/bin/stile ended up saying "No module named stile"."""
    user = m.placements["wsl"].user
    check_home(m, paths)
    data = _read(posixpath.join(paths.state, RECORD))
    if data is None:
        raise Refused(f"refusing --system: no user install is recorded for '{user}' ({paths.state}); "
                      "run stile install --user with this machine file first, nothing was written")
    if data.decode("utf-8", "replace").strip() != m.digest:
        raise Refused("refusing --system: this machine file differs from the one the user install recorded; "
                      "rerun stile install --user with it first, nothing was written")


def step_launcher(m: Machine, p: Placement, dry: bool, paths: Paths, run: Run = subprocess.run) -> Step:
    if p == "windows":
        gb = paths.git_bash_bin or ""
        outs = [Out(ntpath.join(paths.bin, "stile.cmd"), render_stile_cmd(m, paths)),
                *native_outs(m, paths, "stile", ntpath.join(gb, "stile.exe"))]
        changed, lines = put(outs, dry)
        c2, l2 = remove_stale([ntpath.join(gb, "stile")], ("stile launcher",), dry)  # the old extensionless sh launcher
        return _step("launcher", changed or c2, lines + l2)
    outs = [Out(posixpath.join(paths.bin, "stile"), render_sh_launcher(m, p, paths), mode=0o755),
            Out(posixpath.join(paths.bin, "pane-guard.sh"), _template("pane-guard.sh"), mode=0o644)]  # sourced from .bashrc
    changed, lines = put(outs, dry)
    c2, l2 = put_filter(m, paths, dry)
    return _step("launcher", changed or c2, lines + l2)


def put_filter(m: Machine, paths: Paths, dry: bool) -> tuple[bool, list[str]]:
    """Write the WSL hook's pre-filter from the rules of `m` and of the cached repo manifests.

    The launcher skips only while machine.toml holds the bytes beside the filter (those of the rules in `m`; a file
    edited since it was loaded gets a filter that skips nothing) and while the manifest cache is not newer than the
    filter. So the filter takes the cache's time as it was before the cache was read: a later write makes it newer."""
    machine, program = _read(m.source), os.path.join(paths.bin, "guard-filter.awk")
    if machine is None or digest_of(machine) != m.digest:
        return put([Out(program, gen_filter.NEVER)], dry)
    try:
        seen = os.stat(manifest.cache_dir(paths.state)).st_mtime_ns
    except FileNotFoundError:
        seen = None
    taken = manifest.rule_ids(m)
    repo_rules, writes = [], False
    for r in m.repos:
        text = manifest.read_cache(paths.state, r.name)
        mf = manifest.with_manifest(r, text, taken).manifest if "wsl" in r.placements else None
        repo_rules += [dataclasses.replace(rule, id=f"{r.name}:{rule.id}") for rule in (mf.rules if mf else ())]
        writes = writes or any("wsl" in rule.placements for rule in (mf.write_rules if mf else ()))
    result = put([Out(program, gen_filter.render((*m.guardrails.rules, *repo_rules), writes=writes)),
                  Out(posixpath.join(paths.bin, "guard-filter.toml"), "the machine file of the filter", blob=machine)], dry)
    if seen is not None and not dry:
        os.utime(program, ns=(seen, seen))
    return result


def refresh_filter(m: Machine, p: Placement, paths: Paths) -> None:
    """After a manifest refresh: rebuild the pre-filter where one is installed."""
    if p == "wsl" and os.path.exists(os.path.join(paths.bin, "guard-filter.awk")):
        put_filter(m, paths, False)


def native_outs(m: Machine, paths: Paths, mode: str, exe: str) -> list[Out]:
    """The Windows launcher pair: a copy of the prebuilt native exe at `exe` and its `<exe>.stile` config."""
    return [Out(exe, "native launcher", blob=_native_exe()),
            Out(exe + ".stile", gen_shim.render_native_config(m, paths, mode))]


def _native_exe() -> bytes:
    """stile/bin/stile-launcher.exe: the checked-in build of stile/native/launcher.c (native/build.cmd rebuilds it).
    Beside the package like the other launchers, so the app copy that setup makes carries it too."""
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bin", "stile-launcher.exe")
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        raise StileError(f"the native launcher {path} is missing from this copy of stile") from None


def step_shim(m: Machine, p: Placement, dry: bool, paths: Paths, run: Run = subprocess.run) -> Step:
    if p == "windows":
        gb = paths.git_bash_bin or ""
        changed, lines = put(native_outs(m, paths, "git", ntpath.join(gb, "git.exe")), dry)
        c2, l2 = remove_stale([ntpath.join(gb, "git")], ("generated by stile",), dry)  # the old extensionless sh shim
        return _step("shim", changed or c2, lines + l2)
    path = posixpath.join(paths.bin, "git-guard")
    return _step("shim", *put([Out(path, gen_shim.render_sh(m, p, paths), mode=0o755)], dry))


def step_pwsh(m: Machine, p: Placement, dry: bool, paths: Paths, run: Run = subprocess.run) -> Step:
    if not paths.pwsh_profile:
        return _step("pwsh", False, [])
    old_text, bom = _read_text(paths.pwsh_profile)
    new_text = gen_shim.install_pwsh(old_text, gen_shim.render_pwsh_block(m, paths))
    if new_text == old_text:
        return _step("pwsh", False, [])
    return _step("pwsh", *put([Out(paths.pwsh_profile, bom + new_text, backup=True)], dry))


def step_claude(m: Machine, p: Placement, dry: bool, paths: Paths, run: Run = subprocess.run) -> Step:
    entries = gen_claude.entries_for(p, paths)
    changed, lines = False, []
    for path in paths.claude_settings:
        if dry:
            with tempfile.TemporaryDirectory() as tmp:
                probe = os.path.join(tmp, "settings.json")
                old = _read(path)
                if old is not None:
                    with open(probe, "wb") as f:
                        f.write(old)
                moved = gen_claude.merge(probe, entries)  # on the copy only
                new = _read(probe) or b""
            if moved:
                changed = True
                lines.append(f"write {path}")
                d = _diff(Out(path, new.decode("utf-8")), old)
                if d:
                    lines.append(d)
        elif gen_claude.merge(path, entries):
            changed = True
            lines.append(f"wrote {path}")
    return _step("claude", changed, lines)


def step_agy(m: Machine, p: Placement, dry: bool, paths: Paths, run: Run = subprocess.run) -> Step:
    """Install stile's named bundle in Antigravity CLI's ~/.gemini/config/hooks.json."""
    if not paths.agy_hooks:
        return _step("agy", False, [])
    spec = gen_agy.hook_spec(p, paths)
    path = paths.agy_hooks
    changed, lines = False, []
    if dry:
        with tempfile.TemporaryDirectory() as tmp:
            probe = os.path.join(tmp, "hooks.json")
            old = _read(path)
            if old is not None:
                with open(probe, "wb") as f:
                    f.write(old)
            moved = gen_agy.merge(probe, spec)  # on the copy only
            new = _read(probe) or b""
        if moved:
            changed = True
            lines.append(f"write {path}")
            d = _diff(Out(path, new.decode("utf-8")), old)
            if d:
                lines.append(d)
    elif gen_agy.merge(path, spec):
        changed = True
        lines.append(f"wrote {path}")
    return _step("agy", changed, lines)


def step_claude_env(m: Machine, p: Placement, dry: bool, paths: Paths, run: Run = subprocess.run) -> Step:
    """env.DISABLE_AUTOUPDATER = "1" in every Claude settings.json (stile/claudeupdate.py, issue 130)."""
    from . import claudeupdate
    return claudeupdate.step_settings(m, p, dry, paths, run)


def _install_skill(base: str, files: dict[str, bytes]) -> None:
    """Put a skill folder in place whole. The files go into a temp folder next to `base` and a rename moves it into
    place, so an install killed part way leaves a temp folder (swept next time), never a half copy at the skill path."""
    parent, name = os.path.split(base)
    os.makedirs(parent, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix=f".{name}.stile-tmp-", dir=parent)
    try:
        for rel, data in files.items():
            dest = os.path.join(tmp, *rel.split("/"))
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(dest, "wb") as f:
                f.write(data)
        with open(os.path.join(tmp, skills.MARKER), "w", encoding="utf-8", newline="") as f:
            f.write(skills.marker_text(files))
        old = None
        if os.path.isdir(base):  # an outdated stile folder: move it aside, then the new one in; extra files go with it
            old = tempfile.mkdtemp(prefix=f".{name}.stile-old-", dir=parent)
            os.rmdir(old)
            os.rename(base, old)
        os.rename(tmp, base)
        if old:
            shutil.rmtree(old, ignore_errors=True)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise


def _sweep_skill_temps(root: str, name: str) -> None:
    """Remove temp folders an interrupted install left beside the skill."""
    for stale in glob.glob(os.path.join(glob.escape(root), f".{glob.escape(name)}.stile-*")):
        shutil.rmtree(stale, ignore_errors=True)


def step_skills(m: Machine, p: Placement, dry: bool, paths: Paths, run: Run = subprocess.run) -> Step:
    """Copy the shipped skills into each Claude skills folder. Anything at the skill path that stile did not write (a
    folder without the marker, a plain file, a symlink, a dangling symlink) is the owner's own and is skipped with a
    warning, never touched. A folder is written whole into a temp folder and renamed into place, so the marker is
    either with a complete copy or absent because no folder is there."""
    j = ntpath.join if p == "windows" else posixpath.join
    shipped = skills.shipped()
    if not shipped:
        raise Refused(f"no skills found at {skills.source_dir()}; run install.sh or install.ps1 from a full checkout")
    todo: list[tuple[str, str, dict[str, bytes], str]] = []
    lines: list[str] = []
    roots = (*paths.claude_skills, *((paths.agy_skills,) if paths.agy_skills else ()))
    for root in roots:
        for name, files in shipped.items():
            base = j(root, name)
            if os.path.lexists(base) and (os.path.islink(base) or not os.path.isdir(base)):
                st = "foreign"
            else:
                st = skills.state(files, lambda rel, base=base: _read(j(base, *rel.split("/"))), os.path.isdir(base))
            if st == "foreign":
                lines.append(f"warning: skipped {base}: it is not a stile skill (no {skills.MARKER}); "
                             "rename or remove it to install the stile one")
                continue
            if st != "current":
                todo.append((root, name, files, st))
    wrote: list[str] = []
    for root, name, files, st in todo:
        base = j(root, name)
        if st == "outdated":
            wrote.append(f"{'remove' if dry else 'removed'} files of {base} that are no longer shipped")
        wrote.extend(f"{'write' if dry else 'wrote'} {j(base, *rel.split('/'))}" for rel in [*sorted(files), skills.MARKER])
        if not dry:
            _sweep_skill_temps(root, name)
            _install_skill(base, files)
    return _step("skills", bool(todo), wrote + lines)


def step_codex(m: Machine, p: Placement, dry: bool, paths: Paths, run: Run = subprocess.run) -> Step:
    """Codex AGENTS.md and the stile block in rules/default.rules, for the guard mode in state.json."""
    guard = guard_state.load(paths)
    rules = gen_codex.rules_path(p, paths)
    old = _read(rules)
    old_text = old.decode("utf-8") if old is not None else ""
    block = gen_codex.render_rules(m, p, guard.mode).rstrip("\n").split("\n")
    new_text = gen_shim.managed_block(old_text, block[0], block[-1], "\n".join(block[1:-1]))
    outs = [Out(gen_codex.agents_path(p, paths), gen_codex.render_agents(m, p, guard=guard))]
    if new_text != old_text:
        outs.append(Out(rules, new_text, backup=True))
    return _step("codex", *put(outs, dry))


# ---------------------------------------------------------------- Codex workspace roots (4.9.4)

HERDR_BEGIN = "# BEGIN Herdr development folder defaults"
HERDR_END = "# END Herdr development folder defaults"
STILE_BEGIN = "# BEGIN stile workspace roots"
STILE_END = "# END stile workspace roots"
_ROOTS_HEADER = re.compile(r"^\[permissions\.[^\]]+\.workspace_roots\]\s*$")
_PROFILE_HEADER = re.compile(r"^\[permissions\.([^.\]]+)\]\s*$")
_FRESH_GRANTS = (".cache", ".nuget", ".cargo/registry", ".cargo/git", ".npm", ".local/share/dotnet",
                 ".local/share/NuGet")


def _find(lines: list[str], begin: str, end: str) -> tuple[int, int] | None:
    first = next((i for i, ln in enumerate(lines) if ln.strip() == begin), None)
    if first is None:
        return None
    last = next((i for i in range(first + 1, len(lines)) if lines[i].strip() == end), None)
    if last is None:
        raise Refused(f"config.toml has '{begin}' but no '{end}'; fix the file by hand")
    return first, last


def _set_roots(body: list[str], root: str, home: str) -> list[str]:
    """`body` with the workspace_roots table holding exactly `root`; everything else (the cache grants) untouched."""
    entry = f"{json.dumps(root)} = true"
    for i, ln in enumerate(body):
        if _ROOTS_HEADER.match(ln.strip()):
            j = i + 1
            while j < len(body) and not body[j].lstrip().startswith("["):  # the whole table, blank lines too
                j += 1
            return [*body[:i + 1], entry, *([""] if j < len(body) else []), *body[j:]]
    name = next((mm.group(1) for ln in body if (mm := _PROFILE_HEADER.match(ln.strip()))), "stile-development")
    extra: list[str] = []
    if not any(_PROFILE_HEADER.match(ln.strip()) for ln in body):
        extra = [f"[permissions.{name}]", 'description = "Repository, worktree and build-cache access (stile)."',
                 'extends = ":workspace"', "",
                 f"[permissions.{name}.workspace_roots]", entry, "",
                 f"[permissions.{name}.filesystem]",
                 *(f'{json.dumps(posixpath.join(home, g))} = "write"' for g in _FRESH_GRANTS),
                 f'{json.dumps(posixpath.join(root, "tmp"))} = "write"', '"/run/lock" = "write"',
                 '"/dev/shm" = "write"']
        return [*body, *extra]
    return [*body, "", f"[permissions.{name}.workspace_roots]", entry]


def codex_roots_block(config: str, root: str, home: str) -> str:
    """`config` (~/.codex/config.toml) with herdr's development-folder block replaced by a stile workspace-roots
    block: the workspace_roots table holds only `root`, and every other line of the old block (the cache write
    grants, the notice) is kept verbatim. An existing stile block is normalised the same way."""
    nl = "\r\n" if "\r\n" in config else "\n"
    lines = config.splitlines()
    herdr = _find(lines, HERDR_BEGIN, HERDR_END)
    mine = _find(lines, STILE_BEGIN, STILE_END)
    src = herdr or mine
    body = lines[src[0] + 1:src[1]] if src else []
    # the cache grants stay verbatim; write grants for W's clones (/mnt/...) do not outlive the switch
    body = [ln for ln in body if not re.match(r'^"/mnt/[^"]*"\s*=\s*"write"', ln.strip())]
    block = [STILE_BEGIN, *_set_roots(body, root, home), STILE_END]
    if herdr and mine:  # drop the stale stile block; the herdr one is the source
        a, b = mine
        lines = lines[:a] + lines[b + 1:]
        herdr = _find(lines, HERDR_BEGIN, HERDR_END)
    if src is None:
        out = lines + ([""] if lines and lines[-1].strip() else []) + block
    else:
        a, b = herdr or mine  # type: ignore[misc]
        out = lines[:a] + block + lines[b + 1:]
    return nl.join(_drop_mnt_projects(out)) + nl


def _drop_mnt_projects(lines: list[str]) -> list[str]:
    """Drop Codex's `[projects."/mnt/..."]` trust tables (doctor D-L10): after the switch WSL agents work under the
    repos root, and a folder on the Windows drive must be trusted afresh. A table ends at the next table or comment."""
    out, skipping = [], False
    for ln in lines:
        s = ln.strip()
        if re.match(r'^\[projects\."/mnt/', s):
            skipping = True
            continue
        if skipping and (s.startswith("[") or s.startswith("#")):
            skipping = False
        if not skipping:
            out.append(ln)
    return out


def step_codex_roots(m: Machine, p: Placement, dry: bool, paths: Paths, run: Run = subprocess.run) -> Step:
    path = posixpath.join(paths.codex_home, "config.toml")
    old = _read(path)
    old_text = old.decode("utf-8") if old is not None else ""
    new_text = codex_roots_block(old_text, m.placements["wsl"].repos_root, paths.home)
    if new_text == old_text:
        return _step("codex_roots", False, [])
    return _step("codex_roots", *put([Out(path, new_text, backup=True)], dry))


# ---------------------------------------------------------------- .wslconfig (W)

def ini_set(text: str, section: str, key: str, value: str) -> str:
    """Set `key=value` in `[section]`, keeping comments, blank lines, order and the file's line endings. Section and
    key names match case-insensitively; a missing key is added at the end of its section, a missing section at the
    end of the file."""
    nl = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines()
    want = section.strip().lower()
    start = end = None
    for i, ln in enumerate(lines):
        s = ln.strip()
        if s.startswith("[") and s.endswith("]"):
            if start is not None and end is None:
                end = i
            if s[1:-1].strip().lower() == want and start is None:
                start = i
    if start is not None and end is None:
        end = len(lines)
    if start is None:
        out = lines + ([""] if lines and lines[-1].strip() else []) + [f"[{section}]", f"{key}={value}"]
        return nl.join(out) + nl
    for i in range(start + 1, end):
        s = lines[i].strip()
        if s and s[0] not in "#;" and "=" in s and s.split("=", 1)[0].strip().lower() == key.lower():
            note = re.search(r"\s+[#;].*$", lines[i].split("=", 1)[1])  # an inline comment stays
            lines[i] = f"{key}={value}" + (note.group(0) if note else "")
            return nl.join(lines) + nl
    at = end
    while at > start + 1 and not lines[at - 1].strip():
        at -= 1
    lines.insert(at, f"{key}={value}")
    return nl.join(lines) + nl


def step_wslconfig(m: Machine, p: Placement, dry: bool, paths: Paths, run: Run = subprocess.run) -> Step:
    """mirrored networking and no auto memory reclaim; sparseVhd, memory, swap and processors are left alone.
    The change takes effect at the next `wsl --shutdown`, which this step never runs."""
    if not paths.wslconfig:
        return _step("wslconfig", False, [])
    old_text, bom = _read_text(paths.wslconfig)
    new_text = ini_set(ini_set(old_text, "wsl2", "networkingMode", "mirrored"),
                       "experimental", "autoMemoryReclaim", "disabled")
    if new_text == old_text:
        return _step("wslconfig", False, [])
    return _step("wslconfig", *put([Out(paths.wslconfig, bom + new_text, backup=True)], dry))


# ---------------------------------------------------------------- bridge (W task, L unit)

def daemon_argv(m: Machine, p: Placement) -> list[str]:
    pf = m.placements[p]
    base = pf.repos_root.replace("\\", "/")
    return [pf.git, "daemon", f"--base-path={base}", *_DAEMON_FLAGS, f"--port={pf.bridge_port}", *_DAEMON_LIMITS]


def _pythonw(python: str) -> str:
    d, name = ntpath.split(python)
    return ntpath.join(d, "pythonw.exe") if name.lower() == "python.exe" else python


# -P keeps the working directory off sys.path (a checkout must never shadow the installed app), so a task cannot rely on its
# WorkingDirectory to find stile. This bootstrap puts the pinned app copy on sys.path explicitly, then runs the package.
_TASK_BOOT = ("import sys,runpy;sys.path.insert(0,sys.argv.pop(1));"
              "runpy.run_module('stile',run_name='__main__',alter_sys=True)")


def task_arguments(app: str, tail: str) -> str:
    return f'-P -c "{_TASK_BOOT}" "{app}" {tail}'


def render_bridge_xml(m: Machine, paths: Paths) -> str:
    """The Task Scheduler definition: logon trigger, restart every minute up to 999 times, only while logged on."""
    pf = m.placements["windows"]
    user = ntpath.basename(paths.home.rstrip("\\/"))
    return (_template("stile-bridge.xml").replace("\n", "\r\n")
            .replace("@@USER@@", escape(user)).replace("@@PYTHONW@@", escape(_pythonw(pf.python)))
            .replace("@@ARGS@@", escape(task_arguments(gen_shim.live_app("windows", paths), "bridge-serve")))
            .replace("@@APP@@", escape(gen_shim.live_app("windows", paths)))
            .replace("@@BASE@@", escape(pf.repos_root.replace("\\", "/")))
            .replace("@@PORT@@", str(pf.bridge_port)))


def render_heal_xml(m: Machine, paths: Paths) -> str:
    """The heal task: at logon after 5 minutes, then every 30 minutes, only while logged on."""
    pf = m.placements["windows"]
    user = ntpath.basename(paths.home.rstrip("\\/"))
    return (_template("stile-heal.xml").replace("\n", "\r\n")
            .replace("@@USER@@", escape(user)).replace("@@PYTHONW@@", escape(_pythonw(pf.python)))
            .replace("@@ARGS@@", escape(task_arguments(gen_shim.live_app("windows", paths), "heal --json")))
            .replace("@@APP@@", escape(gen_shim.live_app("windows", paths))))


WORK_UNIT = "work-attach.service"


def render_work_attach_unit(m: Machine) -> str:
    """The unit that attaches the work VHDX to the WSL VM; fstab (LABEL=<work_label>, nofail,
    x-systemd.requires=work-attach.service) mounts it. Generated from machine.toml: nothing is hand-made."""
    pf = m.placements["wsl"]
    return (_template("work-attach.service").replace("@@WINVHDX@@", pf.work_vhdx or "")
            .replace("@@VHDX@@", (pf.work_vhdx or "").replace("\\", "\\\\").replace("%", "%%"))
            .replace("@@LABEL@@", pf.work_label or ""))


def render_bridge_unit(m: Machine) -> str:
    pf = m.placements["wsl"]
    return (_template("stile-bridge.service").replace("@@USER@@", pf.user or "")
            .replace("@@BASE@@", pf.repos_root).replace("@@PORT@@", str(pf.bridge_port)))


def _etc(paths: Paths, rel: str) -> str:
    return posixpath.join(paths.root, rel)


def step_system_shims(m: Machine, p: Placement, dry: bool, paths: Paths, run: Run = subprocess.run) -> Step:
    outs = [Out(_etc(paths, "usr/local/bin/git"), render_static_git(m, paths), mode=0o755),
            Out(_etc(paths, "usr/local/bin/stile"), render_static_stile(m, paths), mode=0o755)]
    return _step("system_shims", *put(outs, dry))


# ---------------------------------------------------------------- the adopted reclaim timer (4.9.3)

def reclaim_outputs(m: Machine, paths: Paths) -> list[Out]:
    rec = m.placements["wsl"].reclaim
    if rec is None:
        return []
    return [Out(_etc(paths, "usr/local/sbin/wsl-cache-trim"), _template("wsl-cache-trim"), mode=0o755),
            Out(_etc(paths, "etc/default/wsl-cache-trim"),
                f"# managed by stile\nFLOOR_MB={rec.floor_mb}\nMIN_EXCESS_MB={rec.min_excess_mb}\n"),
            Out(_etc(paths, "etc/systemd/system/wsl-cache-trim.service"), _template("wsl-cache-trim.service")),
            Out(_etc(paths, "etc/systemd/system/wsl-cache-trim.timer"),
                _template("wsl-cache-trim.timer").replace("@@INTERVAL@@", str(rec.interval_s)))]


# ---------------------------------------------------------------- sccache on WSL

SCCACHE_VERSION = "0.20.1"
_SCCACHE_BASE = "https://github.com/mozilla/sccache/releases/download"


def sccache_asset(version: str = SCCACHE_VERSION) -> str:
    return f"sccache-v{version}-x86_64-unknown-linux-musl"


def step_sccache(m: Machine, p: Placement, dry: bool, paths: Paths, run: Run = subprocess.run) -> Step:
    """Install the sccache musl release into ~/.local/bin (checksum-verified), unless it already reports this version.
    Only the live system (paths.root == "/") installs: a test root never downloads."""
    if paths.root != "/":
        return _step("sccache", False, [])
    dest = posixpath.join(paths.home, ".local", "bin", "sccache")
    have = ""
    if os.path.exists(dest):
        r = run([dest, "--version"], capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL, **spawn.kw())
        have = (r.stdout or "").strip() if r.returncode == 0 else ""
    if have == f"sccache {SCCACHE_VERSION}":
        return _step("sccache", False, [])
    if dry:
        return _step("sccache", True, [f"install sccache {SCCACHE_VERSION} to {dest}"])
    asset = sccache_asset()
    url = f"{_SCCACHE_BASE}/v{SCCACHE_VERSION}/{asset}.tar.gz"
    with tempfile.TemporaryDirectory() as tmp:
        tgz = os.path.join(tmp, "sccache.tar.gz")
        _command(run, ["curl", "-fsSL", "--retry", "3", "-o", tgz, url])
        want = _command(run, ["curl", "-fsSL", "--retry", "3", url + ".sha256"]).stdout.split()
        with open(tgz, "rb") as f:
            got = hashlib.sha256(f.read()).hexdigest()
        if not want or want[0].lower() != got:
            raise StileError(f"sccache {SCCACHE_VERSION}: checksum mismatch (published {want[:1]}, downloaded {got})")
        with tarfile.open(tgz) as t:
            src = t.extractfile(f"{asset}/sccache")
            if src is None:
                raise StileError(f"{url} has no {asset}/sccache")
            staged = os.path.join(tmp, "sccache")
            with open(staged, "wb") as out:
                shutil.copyfileobj(src, out)
        os.chmod(staged, 0o755)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.copy2(staged, dest + ".new")
        os.replace(dest + ".new", dest)
    return _step("sccache", True, [f"installed sccache {SCCACHE_VERSION} to {dest}"])


def step_sccache_env(m: Machine, p: Placement, dry: bool, paths: Paths, run: Run = subprocess.run) -> Step:
    """Windows: set SCCACHE_SERVER_PORT (and SCCACHE_DIR when expected) in the persistent user environment, as `setx` does
    (SetEnvironmentVariable writes HKCU\\Environment and broadcasts WM_SETTINGCHANGE). A plain Windows shell has no
    `stile build-env`; without these it dials the default port, which the WSL server owns (mirrored networking)."""
    from .doctor_hosts import sccache_client_env
    lines, changed = [], False
    for name, value in sccache_client_env(m, p).items():
        got = _command(run, ["powershell.exe", "-NoProfile", "-Command",
                             f"[Environment]::GetEnvironmentVariable('{name}','User')"]).stdout.strip()
        if got == value:
            continue
        changed = True
        if dry:
            lines.append(f"set user environment {name}={value} (now {got or 'unset'})")
            continue
        _command(run, ["powershell.exe", "-NoProfile", "-Command",
                       f"[Environment]::SetEnvironmentVariable('{name}','{value.replace(chr(39), chr(39) * 2)}','User')"])
        lines.append(f"set user environment {name}={value} (was {got or 'unset'}); new shells see it")
    return _step("sccache_env", changed, lines)


def step_metrics(m: Machine, p: Placement, dry: bool, paths: Paths, run: Run = subprocess.run, **kw) -> Step:
    """The pinned metrics binaries (stile/metrics.py); kw is `online=False` for `--skip-online`."""
    from . import metrics
    return metrics.step_metrics(m, p, dry, paths, run, **kw)


# ---------------------------------------------------------------- the declared units (ADR 0008)

def builtin_units(m: Machine, p: Placement, paths: Paths) -> list[Unit]:
    """stile's own units for this placement, in install order. A unit the machine file does not ask for (no work disk, no
    reclaim) is not on the list, so an installed one is removed by the next install."""
    if p == "windows":
        return [Unit(TASK, units.BUILTIN_OWNER, "windows-task", render_bridge_xml(m, paths), enc="utf-16"),
                Unit(HEAL_TASK, units.BUILTIN_OWNER, "windows-task", render_heal_xml(m, paths), enc="utf-16")]
    from . import queue_dispatch
    pf = m.placements["wsl"]
    own = units.BUILTIN_OWNER
    out: list[Unit] = []
    if pf.work_vhdx:
        out.append(Unit(WORK_UNIT, own, "wsl-system", render_work_attach_unit(m)))
    out.append(Unit("stile-bridge.service", own, "wsl-system", render_bridge_unit(m)))
    rec = pf.reclaim
    if rec is not None:
        extra = tuple((o.path, o.text, o.mode) for o in reclaim_outputs(m, paths)[:2])  # the script and its defaults
        out.append(Unit("wsl-cache-trim.service", own, "wsl-system", _template("wsl-cache-trim.service"), enabled=False, extra=extra))
        out.append(Unit("wsl-cache-trim.timer", own, "wsl-system",
                        _template("wsl-cache-trim.timer").replace("@@INTERVAL@@", str(rec.interval_s))))
    service = (_template("stile-heal.service").replace("@@USER@@", pf.user or "").replace("@@HOME@@", paths.home)
               .replace("@@STILE@@", _wsl_bin(m)))
    out.append(Unit("stile-heal.service", own, "wsl-system", service, enabled=False))
    out.append(Unit("stile-heal.timer", own, "wsl-system", _template("stile-heal.timer")))
    out.extend(slices.units())  # the priority-class slices (ADR 0012)
    out.extend(queue_dispatch.units(m, paths.bin, paths.state))
    out.extend(sccacheunit.units(m, p, paths.home))
    out.extend(agentscope.units(posixpath.join(paths.bin, "stile")))  # the 2-minute re-adopt timer
    out.append(Unit("stile-claude-update.service", own, "wsl-user",  # `stile claude update`, run by the timer (issue 130)
                    _template("stile-claude-update.service").replace("@@STILE@@", posixpath.join(paths.bin, "stile")),
                    enabled=False))
    out.append(Unit("stile-claude-update.timer", own, "wsl-user", _template("stile-claude-update.timer")))
    out.append(Unit("stile-worktree-cleanup.service", own, "wsl-user",  # `stile worktree sweep --apply` then `trim --auto --apply`, run by the timer
                    _template("stile-worktree-cleanup.service").replace("@@STILE@@", posixpath.join(paths.bin, "stile")),
                    enabled=False))
    out.append(Unit("stile-worktree-cleanup.timer", own, "wsl-user", _template("stile-worktree-cleanup.timer")))
    from . import metrics
    out += metrics.units(m, p, paths) + metrics.digest_units(m, p, paths)
    return out


def declared_units(m: Machine, p: Placement, paths: Paths, scope: str | None = None) -> list[Unit]:
    """The one list: stile's own units, then the entries other tools dropped in `paths.units_dir`."""
    got = units.check_unique(builtin_units(m, p, paths) + units.contributed(m, p, paths))
    return [u for u in got if scope in (None, u.scope)]


def declared_state(m: Machine, p: Placement, paths: Paths, scope: str | None = None) -> tuple[list[Unit], list[str]]:
    """`declared_units` that survives a bad drop-in: the units that could be read, and a problem line for each file or folder
    that could not. With any problem the list is incomplete, so nothing may be retired from it. A vanished folder is a
    problem when a manifest records contributed units."""
    expect = any(rec.get("owner") != units.BUILTIN_OWNER
                 for sc in ("user", "system") for rec in _read_manifest(units.manifest_path(sc, paths, p)).values())
    got, problems = units.contributions(m, p, paths, expect)
    both = units.check_unique(builtin_units(m, p, paths) + got)
    return [u for u in both if scope in (None, u.scope)], problems


def unit_outs(u: Unit, paths: Paths) -> list[Out]:
    return [Out(units.unit_path(u, paths), u.text, enc=u.enc), *(Out(path, text, mode=mode) for path, text, mode in u.extra)]


def _sc(u: Unit) -> list[str]:
    return ["systemctl", *(["--user"] if u.placement == "wsl-user" else [])]


def restartable(u: Unit) -> bool:
    """A running service of a stile-managed user unit whose changed file should restart it. Never a scope (an agent pane's
    only cgroup: restarting it would kill the pane; scopes are not install-managed anyway), a slice (the reload applies it),
    a timer (restarted on its own path) or a template (its instances are another step's)."""
    return (u.placement == "wsl-user" and u.name.endswith(".service") and "@" not in u.name
            and not u.name.startswith("pane-"))


def loadable(run: Run, u: Unit, path: str, dry: bool, lines: list[str]) -> bool:
    """The one gate before any `enable`: the unit's file is on disk (this run wrote it) and the manager this command talks to
    loaded it. A runner whose user manager reads another home (the install smoke), or a manager that has not seen the file,
    answers LoadState=not-found; enabling then fails with "Unit ... does not exist". Skip with a line instead, and doctor
    D-U still reports a unit that is really missing."""
    if dry:
        return True
    if not os.path.exists(path):
        lines.append(f"not enabling {u.name}: {path} was not written")
        return False
    got = _command(run, [*_sc(u), "show", "-p", "LoadState", "--value", u.name], check=False)
    if str(got.stdout or "").strip() == "not-found":
        lines.append(f"not enabling {u.name}: the {'user ' if u.placement == 'wsl-user' else ''}manager did not load {path}")
        return False
    return True


def converge_unit(run: Run, u: Unit, changed: bool, dry: bool, lines: list[str], path: str | None = None) -> bool:
    """Make a systemd unit live; the caller has already written every unit file and run `daemon-reload` once (a timer
    must not be enabled before the service it triggers is loaded). For an enabled unit `enable --now` when the file
    changed or it is not enabled and active (so a run after a failed enable tries again), a restart of a timer that was
    running when its file changed (so a new schedule takes effect), and a `try-restart` of a user service that was running when its
    file changed (so new flags take effect). Returns True when it did anything."""
    sc = _sc(u)
    if not u.enabled:
        return changed
    if path is not None and not loadable(run, u, path, dry, lines):
        return changed
    down = any(_command(run, [*sc, q, u.name], check=False).returncode != 0 for q in ("is-enabled", "is-active"))
    if not (changed or down):
        return False
    restart = (changed and u.name.endswith(".timer")
               and _command(run, [*sc, "is-active", u.name], check=False).returncode == 0)
    try_restart = (changed and restartable(u)  # a service this run is about to start needs no restart on top
                   and _command(run, [*sc, "is-active", u.name], check=False).returncode == 0)
    if dry:
        lines.append(f"run {' '.join(sc)} enable --now {u.name}"
                     + (f"; {' '.join(sc)} restart {u.name}" if restart else "")
                     + (f"; {' '.join(sc)} try-restart {u.name}" if try_restart else ""))
        return True
    _command(run, [*sc, "enable", "--now", u.name])
    lines.append(f"{' '.join(sc)} enable --now {u.name}")
    if restart:
        _command(run, [*sc, "restart", u.name])
        lines.append(f"{' '.join(sc)} restart {u.name} (its file changed)")
    if try_restart:
        _command(run, [*sc, "try-restart", u.name])
        lines.append(f"{' '.join(sc)} try-restart {u.name} (its file changed)")
    return True


def register_task(run: Run, u: Unit, path: str, changed: bool, dry: bool, lines: list[str]) -> bool:
    missing = _command(run, ["schtasks", "/Query", "/TN", u.name], check=False).returncode != 0
    create = ["schtasks", "/Create", "/TN", u.name, "/XML", path, "/F"]
    if not (changed or missing):
        return False
    if dry:
        lines.append("run " + " ".join(create))
    else:
        _command(run, create)
        lines.append(f"registered {u.name}")
    return True


def _read_manifest(path: str) -> dict[str, dict]:
    raw = _read(path)
    try:
        got = json.loads(raw.decode("utf-8")) if raw else {}
    except ValueError:
        got = {}
    got = got.get("units", {}) if isinstance(got, dict) else {}
    return {k: v for k, v in got.items() if isinstance(v, dict)} if isinstance(got, dict) else {}


def _manifest_out(path: str, owned: dict[str, dict]) -> Out:
    return Out(path, json.dumps({"units": owned}, indent=1, sort_keys=True) + "\n")


def _retire(run: Run, name: str, rec: dict, dry: bool, lines: list[str]) -> bool:
    """A unit the manifest holds and the list no longer declares: stop it, deregister it and delete the files stile wrote.
    Returns False when it would not stop or deregister: its files and record stay and the next run tries again."""
    systemd = rec.get("placement") != "windows-task"
    sc = ["systemctl", *(["--user"] if rec.get("placement") == "wsl-user" else [])]
    argv = [*sc, "disable", "--now", name] if systemd else ["schtasks", "/Delete", "/TN", name, "/F"]
    if dry:
        lines.append(f"run {' '.join(argv)} and remove {', '.join(rec.get('files', []))} ({rec.get('owner')} no longer declares {name})")
        return True
    got = _command(run, argv, check=False)
    if got.returncode != 0:
        why = str(got.stderr or got.stdout or "").strip()[:200]
        lines.append(f"could not retire {name} ({rec.get('owner')} no longer declares it): {' '.join(argv)} exited "
                     f"{got.returncode}{': ' + why if why else ''}; its files and record stay, the next run tries again")
        return False
    for f in rec.get("files", []):
        try:
            os.remove(f)
        except OSError:
            pass
    if systemd:
        _command(run, [*sc, "daemon-reload"], check=False)
    lines.append(f"removed {name} ({rec.get('owner')} no longer declares it)")
    return True


def unit_drift(u: Unit, paths: Paths, run: Run) -> str | None:
    """Why the live unit is not what the list declares (a file missing or different, not enabled, not running, a task not
    registered), or None when it is."""
    for o in unit_outs(u, paths):
        got = _read(o.path)
        if got is None:
            return f"{o.path} is missing"
        if got != o.data:
            return f"{o.path} differs from its template"
    if u.is_task:
        if _command(run, ["schtasks", "/Query", "/TN", u.name], check=False).returncode != 0:
            return "the task is not registered"
        return None
    sc = _sc(u)
    if u.how in ("enabled", "active") and _command(run, [*sc, "is-enabled", u.name], check=False).returncode != 0:
        return "it is not enabled"
    if u.how == "active" and (got := _command(run, [*sc, "is-active", u.name], check=False)).returncode != 0:
        if not ("RuntimeMaxSec=" in u.text and units.restarting_for_age(str(got.stdout or ""), lambda: str(
                _command(run, [*sc, "show", "-p", "Result", "--value", u.name], check=False).stdout or ""))):
            return "it is not active"
    return None


def retired_units(p: Placement, scope: str, declared: list[Unit], paths: Paths) -> list[tuple[str, str]]:
    """(name, owner) of the units the manifest holds for `scope` that the list no longer declares."""
    held = _read_manifest(units.manifest_path(scope, paths, p))
    gone = sorted(set(held) - {u.name for u in declared if u.scope == scope})
    return [(n, str(held[n].get("owner", "?"))) for n in gone]


def step_units(scope: str) -> Callable[..., Step]:
    def step(m: Machine, p: Placement, dry: bool, paths: Paths, run: Run = subprocess.run) -> Step:
        """Converge every declared unit of this scope: write changed files, make systemd units live or register changed or
        missing tasks, and retire the units the manifest holds that the list no longer declares."""
        lines: list[str] = []
        any_changed = False
        wanted, problems = declared_state(m, p, paths, scope)
        lines += [f"{why}; no unit is retired this run" for why in problems]
        mpath = units.manifest_path(scope, paths, p)
        held = _read_manifest(mpath)
        owned: dict[str, dict] = {}
        written: list[tuple[Unit, list[Out], bool]] = []
        reload: dict[tuple, list[str]] = {}
        for u in wanted:  # pass 1: every file first, so no unit is enabled before the unit it refers to exists
            outs = unit_outs(u, paths)
            changed, got = put(outs, dry)
            lines += got
            written.append((u, outs, changed))
            if changed and not u.is_task:
                reload[tuple(_sc(u))] = _sc(u)
            owned[u.name] = {"owner": u.owner, "placement": u.placement, "files": [o.path for o in outs]}
        for sc in reload.values():  # one daemon-reload per systemd manager, after the last file is written
            lines.append(f"{' '.join(sc)} daemon-reload" if not dry else f"run {' '.join(sc)} daemon-reload")
            if not dry:
                _command(run, [*sc, "daemon-reload"])
        for u, outs, changed in written:  # pass 2: enable, start, register
            if u.is_task:
                needed = register_task(run, u, outs[0].path, changed, dry, lines)
            else:
                needed = converge_unit(run, u, changed, dry, lines, outs[0].path)
            any_changed = any_changed or changed or needed
        for name in sorted(set(held) - set(owned)):
            if problems:  # the list is incomplete: keep what the manifest holds
                owned[name] = held[name]
            elif not _retire(run, name, held[name], dry, lines):
                owned[name] = held[name]  # it would not go: keep its files and record, try again next run
            any_changed = True
        if wanted or held:
            changed, got = put([_manifest_out(mpath, owned)], dry)
            lines += got
            any_changed = any_changed or changed
        return _step("units", any_changed, lines)
    step.__name__ = f"step_units_{scope}"
    return step


step_units_user = step_units("user")
step_units_system = step_units("system")


# ---------------------------------------------------------------- the sccache server unit (issue 157)

def step_sccache_unit(m: Machine, p: Placement, dry: bool, paths: Paths, run: Run = subprocess.run) -> Step:
    """Enable stile-sccache.service and take the port over when no build is running. The units step wrote the file."""
    from .doctor import Proc
    lines: list[str] = []
    if not sccacheunit.units(m, p, paths.home):
        return _step("sccache_unit", False, lines)
    if dry and not os.path.isfile(sccacheunit.unit_path(paths.home)):
        return _step("sccache_unit", True, [f"run systemctl --user enable {sccacheunit.NAME}; start it when no server "
                                            "outside it holds the port, or no build is running"])

    def sh(argv, timeout_s=60.0, env=None):
        r = run(argv, capture_output=True, text=True, timeout=timeout_s, stdin=subprocess.DEVNULL, **spawn.kw(),
                **({"env": {**os.environ, **env}} if env else {}))
        return Proc(r.returncode, r.stdout or "", r.stderr or "")
    if not loadable(run, Unit(sccacheunit.NAME, units.BUILTIN_OWNER, "wsl-user", ""), sccacheunit.unit_path(paths.home),
                    dry, lines):
        return _step("sccache_unit", False, lines)
    if _command(run, ["systemctl", "--user", "is-enabled", sccacheunit.NAME], check=False).returncode != 0:
        if dry:
            lines.append(f"run systemctl --user enable {sccacheunit.NAME}")
        else:
            _command(run, ["systemctl", "--user", "enable", sccacheunit.NAME])
            lines.append(f"systemctl --user enable {sccacheunit.NAME}")
    if (got := sccacheunit.takeover(m, sh, None, paths.home, dry)):
        lines.append(got[1])
    return _step("sccache_unit", bool(lines), lines)


# ---------------------------------------------------------------- the seed builds stile no longer makes (stile#170)

def step_remove_follow_main(m: Machine, p: Placement, dry: bool, paths: Paths, run: Run = subprocess.run) -> Step:
    """Stop and delete every installed stile-follow-main@* unit, paused ones included, and the seed check's metrics file.
    Nothing else goes: seed worktrees, seeds and the state folders stay. An instance that will not stop keeps all of it
    for the next run."""
    lines: list[str] = []
    unit_dir = posixpath.join(paths.home, ".config", "systemd", "user")
    found = (glob.glob(os.path.join(glob.escape(unit_dir), "stile-follow-main@*"))
             + glob.glob(os.path.join(glob.escape(unit_dir), "*.wants", "stile-follow-main@*")))
    files = sorted(f for f in found if os.path.islink(f) or os.path.isfile(f))  # a drop-in folder is the user's
    names = {os.path.basename(f) for f in files}
    for verb in (["list-unit-files"], ["list-units", "--all"]):
        got = _command(run, ["systemctl", "--user", *verb, "--plain", "--no-legend", "stile-follow-main@*.service"], check=False)
        names.update(tok for line in (got.stdout or "").splitlines() for tok in line.split()[:2])
    instances = sorted(n for n in names if re.fullmatch(r"stile-follow-main@[^.\s@]+\.service", n))
    failed = False
    for unit in instances:
        argv = ["systemctl", "--user", "disable", "--now", unit]
        if dry:
            lines.append("run " + " ".join(argv))
        elif (got := _command(run, argv, check=False)).returncode != 0:
            failed = True
            lines.append(f"could not stop {unit}: {(got.stderr or got.stdout or '').strip()[:200]}; the next run tries again")
        else:
            lines.append(" ".join(argv))
            _command(run, ["systemctl", "--user", "reset-failed", unit], check=False)  # or it stays listed with no file
    stale = os.path.join(textfile.dir_for(paths.state), "stile_builds.prom")
    for f in [] if failed else [*files, *([stale] if os.path.lexists(stale) else [])]:
        if dry:
            lines.append(f"remove {f}")
            continue
        if os.path.lexists(f):  # `disable` has already removed the enable links
            os.remove(f)
        lines.append(f"removed {f}")
    if not dry:
        mpath = units.manifest_path("user", paths, p)
        held = _read_manifest(mpath)
        if held.pop("stile-follow-main@.service", None) is not None:  # or the units step would retire the template itself
            lines += put([_manifest_out(mpath, held)], dry)[1]
        if files and not failed:
            _command(run, ["systemctl", "--user", "daemon-reload"], check=False)
    return _step("remove_follow_main", bool(lines), lines)


# ---------------------------------------------------------------- orchestration

STEPS: dict[tuple[Placement, str], tuple[Callable[..., Step], ...]] = {
    ("windows", "user"): (step_state, step_launcher, step_shim, step_pwsh, step_claude, step_claude_env, step_agy, step_skills, step_codex,
                          step_wslconfig, step_sccache_env, step_units_user),
    ("windows", "system"): (),  # the Defender check is report-only
    ("wsl", "user"): (step_state, step_record, step_launcher, step_shim, step_claude, step_claude_env, step_agy, step_skills, step_codex,
                      step_codex_roots, step_sccache, step_metrics, step_remove_follow_main, step_units_user, step_sccache_unit),
    ("wsl", "system"): (step_system_shims, step_units_system),
}


def install(m: Machine, p: Placement, scope: Scope, *, dry: bool, paths: Paths, run: Run = subprocess.run,
            online: bool = True) -> dict:
    """Run this placement's steps for `scope` here. `all` is user, then system. `online` False (`--skip-online`) downloads
    nothing: the metrics step lists what it would have fetched."""
    scopes = ("user", "system") if scope == "all" else (scope,)
    if p == "wsl" and "system" in scopes:
        if "user" in scopes:  # the user steps record this very file; only the home must already be there
            check_home(m, paths)
        else:
            check_system(m, paths)
    warnings: list[str] = []
    if "user" in scopes and not dry:  # read each repo's manifest from origin/main (both placements)
        m, unread = manifest.refresh_machine(m, p, paths.state)
        warnings = [f"manifest of {n} not read from origin/main; its cached copy stands" for n in unread]
    steps = [step(m, p, dry, paths, run, **({} if online or step is not step_metrics else {"online": False}))
             for s in scopes for step in STEPS[(p, s)]]
    return {"placement": p, "scope": scope, "dry_run": dry, "steps": steps, **({"warnings": warnings} if warnings else {}),
            "changed": any(s["changed"] for s in steps)}


def _wsl_bin(m: Machine) -> str:
    return f"/home/{m.placements['wsl'].user}/.local/share/stile/bin/stile"


def _remote_install(m: Machine, p: Placement, target: Placement, scope: str, dry: bool, online: bool = True) -> list[str]:
    tail = ["install", "--placement", target, f"--{scope}", "--json", *(["--dry-run"] if dry else []),
            *([] if online else ["--skip-online"])]
    if target == "windows":
        return other_placement_argv(m, p, tail)
    exe = "wsl.exe" if p == "windows" else WSL_EXE_FROM_L
    root = ["-u", "root"] if scope == "system" else []
    return [exe, "-d", m.placements["wsl"].distro or "", *root, "--exec", _wsl_bin(m), *tail]


def _call(run: Run, argv: list[str], placement: Placement, scope: str) -> dict:
    r = run(argv, capture_output=True, text=True, timeout=900, stdin=subprocess.DEVNULL, **spawn.kw())
    if r.returncode != 0:
        raise StileError(f"{' '.join(argv)} failed ({r.returncode}): {(r.stderr or r.stdout or '').strip()[:300]}")
    try:
        got = json.loads(r.stdout)
    except ValueError:
        got = {}
    got = got if isinstance(got, dict) else {}
    # `stile install --json` answers {"placements": [{"steps": [...]}, ...], "changed": ...}
    steps = [st for pl in got.get("placements", []) if isinstance(pl, dict) for st in pl.get("steps", [])]
    return {"placement": placement, "scope": scope, "via": argv, "steps": steps, "changed": bool(got.get("changed"))}


def is_root() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() == 0


def install_placements(m: Machine, p: Placement, target: str, scope: Scope, *, dry: bool, paths: Paths,
                       run: Run = subprocess.run, root: bool | None = None,
                       local: Callable[..., dict] = install, online: bool = True) -> dict:
    """The orchestration of 4.9.1. `target` is windows, wsl or both. This placement goes first (user, then system,
    the system part through wsl.exe -u root when L is not already root); the other follows (user then system on L)."""
    root = is_root() if root is None else root
    want = ("user", "system") if scope == "all" else (scope,)
    results: list[dict] = []

    def here() -> None:
        for s in want:
            if s == "system" and p == "wsl" and not root:
                results.append(_call(run, _self_root(m, dry), p, "system"))
            else:
                results.append(local(m, p, s, dry=dry, paths=paths, run=run, **({} if online else {"online": False})))

    def there() -> None:
        o = other(p)
        for s in want:  # user first: --system refuses until a user install has recorded the machine file
            if o == "windows" and s == "system":
                continue
            results.append(_call(run, _remote_install(m, p, o, s, dry, online), o, s))

    if target in (p, "both"):
        here()
    if target in (other(p), "both"):
        there()
    return {"dry_run": dry, "placements": results, "changed": any(r["changed"] for r in results)}


def _self_root(m: Machine, dry: bool) -> list[str]:
    """From L, the system part runs as root through wsl.exe, which needs no sudo password."""
    return [WSL_EXE_FROM_L, "-d", m.placements["wsl"].distro or "", "-u", "root", "--exec", _wsl_bin(m),
            "install", "--placement", "wsl", "--system", "--json", *(["--dry-run"] if dry else [])]


# ---------------------------------------------------------------- bridge-serve (W, hidden)

def bridge_serve(m: Machine, paths: Paths, *, popen=subprocess.Popen, sleep=time.sleep,
                 max_restarts: int | None = None) -> None:
    """Run `git daemon` for W with no console window and restart it 5 s after any exit. Logs to <state>/bridge.log.
    `max_restarts` stops the loop after that many restarts (tests only); the real task passes None."""
    os.makedirs(paths.state, exist_ok=True)
    log_path = os.path.join(paths.state, "bridge.log")
    try:
        if os.path.getsize(log_path) > 1024 * 1024:
            os.replace(log_path, log_path + ".1")
    except OSError:
        pass
    argv = daemon_argv(m, "windows")
    restarts = 0
    with open(log_path, "ab", buffering=0) as log:
        def note(msg: str) -> None:
            log.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {msg}\n".encode())

        while True:
            note("start " + " ".join(argv))
            proc = popen(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                         creationflags=spawn.CREATE_NO_WINDOW)
            code = proc.wait()
            note(f"git daemon exited with {code}")
            if max_restarts is not None and restarts >= max_restarts:
                return
            restarts += 1
            note(f"restarting in {BRIDGE_RESTART_S} s")
            sleep(BRIDGE_RESTART_S)


# ---------------------------------------------------------------- CLI

def _configure(sub: argparse.ArgumentParser) -> None:
    g = sub.add_mutually_exclusive_group()
    g.add_argument("--user", action="store_const", const="user", dest="scope", help="this user's files")
    g.add_argument("--system", action="store_const", const="system", dest="scope", help="root-owned files (L)")
    g.add_argument("--all", action="store_const", const="all", dest="scope", help="user, then system (default)")
    sub.add_argument("--dry-run", action="store_true", help="print what would change and write nothing")
    sub.add_argument("--skip-online", action="store_true",
                     help="download nothing (the pinned metrics binaries); doctor D-L14 fails until an online install")
    sub.add_argument("--placement", choices=("windows", "wsl", "both"),
                     help="where to install (default: this placement)")


def _local_paths(m: Machine, p: Placement) -> Paths:
    env = dict(os.environ)
    if p == "wsl" and is_root():  # wsl.exe -u root: the owner's files, not /root's
        env["HOME"] = f"/home/{m.placements['wsl'].user}"
    return paths_for(p, env)


def _cmd_install(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    scope: Scope = args.scope or "all"
    if p == "wsl" and is_root() and scope != "system":
        raise Refused("run as root, stile install writes only the --system files; the user files belong to the owner")
    target = args.placement or p
    if target not in ("windows", "wsl", "both"):
        raise Usage(f"unknown placement {target}")
    res = install_placements(m, p, target, scope, dry=args.dry_run, paths=_local_paths(m, p),
                             online=not (args.skip_online or os.environ.get("STILE_SKIP_ONLINE")))
    lines = []
    for r in res["placements"]:
        for s in r["steps"]:
            lines.append(f"{r['placement']} {r['scope']} {s['id']}: {'changed' if s['changed'] else 'unchanged'}"
                         + (f"\n{s['detail']}" if s["changed"] and s.get("detail") not in (None, "unchanged") else ""))
    return {**res, "text": "\n".join(lines) + ("\n" if lines else "")}


def _cmd_bridge_serve(m: Machine, p: Placement, args: argparse.Namespace) -> dict:
    if p != "windows":
        raise Refused("bridge-serve runs on the Windows placement only (L uses stile-bridge.service)")
    bridge_serve(m, paths_for(p, os.environ))
    return {}


cli.register("install", _configure, _cmd_install,
             help="Install launchers, hooks, shims, skills and units for a placement.")
cli.register("bridge-serve", lambda sub: None, _cmd_bridge_serve)
