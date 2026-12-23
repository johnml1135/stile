"""Cache caps (ADR 0010): evict least-recently-used units from a capped cache until it is under its cap.

A unit is the tool's natural entry and is evicted whole or not at all. Last use is the newest mtime/atime among the unit's own
marker files (NTFS last-access is often off, so a marker the tool rewrites on use is the better signal, and mtime counts
too). Per kind:
  sccache     a cache entry file; last use = its mtime/atime.
  nuget       `<pkg>/<ver>` under the global packages folder; markers = `.nupkg.metadata`, `*.nupkg`, `*.nupkg.sha512`
              (the folder's own times when it has none).
  cargo       a crate: `registry/cache/<index>/<crate>-<ver>.crate` plus `registry/src/<index>/<crate>-<ver>/`;
              markers = the .crate file and the src dir's `.cargo-ok`. `registry/index` is never evicted.
  playwright  a browser build `<root>/<browser>-<build>`; marker = `INSTALLATION_COMPLETE`.
  pip         a leaf folder under `wheels/` (wheel + origin.json) or a file under `http*/`; markers = the unit's own files.
  uv          no units: uv has no size-based eviction and its entries refer to one another, so stile only runs
              `uv cache prune` (drops what is unused) and reports when the cache is still over its cap.
The tool's own pruning is preferred where it exists; stile evicts only where the tool does not.
"""
from __future__ import annotations

import os
import re
import shutil
import stat
import time
from collections.abc import Callable
from dataclasses import dataclass

from . import removal_log

GIB = 1024 ** 3


@dataclass(frozen=True, slots=True)
class Unit:
    label: str
    paths: tuple[str, ...]
    size: int
    last_use: float


def _stamp(path: str) -> float:
    try:
        st = os.lstat(path)
    except OSError:
        return 0.0
    # A folder's atime moves when stile lists it, so only files count their atime.
    return st.st_mtime if stat.S_ISDIR(st.st_mode) else max(st.st_mtime, st.st_atime)


def _size(path: str) -> int:
    try:
        st = os.lstat(path)
    except OSError:
        return 0
    return removal_log.tree_bytes(path) if stat.S_ISDIR(st.st_mode) else st.st_size


def _ls(path: str) -> list[str]:
    try:
        return sorted(os.listdir(path))
    except OSError:
        return []


READ_SAMPLE = 200  # files per unit whose atime is looked at (the first ones found)


def _read_stamp(paths: list[str]) -> float:
    """The newest time a file of the unit was read after it was written: atime where it is later than mtime (relatime and
    strictatime record a read that way; noatime and NTFS often do not, and then this is 0 and the markers decide)."""
    seen, best = 0, 0.0
    for top in paths:
        for dirpath, _d, names in os.walk(top):
            for n in names:
                try:
                    st = os.lstat(os.path.join(dirpath, n))
                except OSError:
                    continue
                if st.st_atime > st.st_mtime:
                    best = max(best, st.st_atime)
                seen += 1
                if seen >= READ_SAMPLE:
                    return best
    return best


def _unit(label: str, paths: list[str], markers: list[str], reads: bool = False) -> Unit:
    paths = [x for x in paths if os.path.lexists(x)]
    stamps = [_stamp(x) for x in markers if os.path.lexists(x)] or [_stamp(x) for x in paths]
    if reads:
        stamps.append(_read_stamp(paths))
    return Unit(label, tuple(paths), sum(_size(x) for x in paths), max(stamps, default=0.0))


def sccache_units(root: str) -> list[Unit]:
    out = []
    for dirpath, _d, names in os.walk(root):
        for n in names:
            f = os.path.join(dirpath, n)
            if stat.S_ISREG(os.lstat(f).st_mode):
                out.append(_unit(os.path.relpath(f, root), [f], [f]))
    return out


def nuget_units(root: str) -> list[Unit]:
    out = []
    for pkg in _ls(root):
        for ver in _ls(os.path.join(root, pkg)):
            d = os.path.join(root, pkg, ver)
            if not os.path.isdir(d) or os.path.islink(d):
                continue
            marks = [os.path.join(d, n) for n in _ls(d) if n == ".nupkg.metadata" or n.endswith((".nupkg", ".nupkg.sha512"))]
            out.append(_unit(f"{pkg}/{ver}", [d], marks, reads=True))
    return out


def cargo_units(root: str) -> list[Unit]:
    """`root` is the cargo registry folder (`~/.cargo/registry`)."""
    keyed: dict[tuple[str, str], list[str]] = {}
    for sub in ("cache", "src"):
        for idx in _ls(os.path.join(root, sub)):
            for name in _ls(os.path.join(root, sub, idx)):
                keyed.setdefault((idx, name.removesuffix(".crate")), []).append(os.path.join(root, sub, idx, name))
    out = []
    for (idx, crate), paths in sorted(keyed.items()):
        marks = [x for x in paths if x.endswith(".crate")] + [os.path.join(x, ".cargo-ok") for x in paths if not x.endswith(".crate")]
        out.append(_unit(f"{idx}/{crate}", paths, marks, reads=True))
    return out


def playwright_units(root: str) -> list[Unit]:
    out = []
    for name in _ls(root):
        d = os.path.join(root, name)
        if name.startswith(".") or not os.path.isdir(d) or os.path.islink(d):
            continue
        out.append(_unit(name, [d], [os.path.join(d, "INSTALLATION_COMPLETE")], reads=True))
    return out


def pip_units(root: str) -> list[Unit]:
    out = []
    for top in _ls(root):
        base = os.path.join(root, top)
        if top == "wheels":
            for dirpath, dirs, files in os.walk(base):
                if files and not dirs:
                    out.append(_unit(os.path.relpath(dirpath, root), [dirpath], [os.path.join(dirpath, f) for f in files]))
        elif top.startswith("http") and os.path.isdir(base):
            for dirpath, _d, files in os.walk(base):
                out.extend(_unit(os.path.relpath(os.path.join(dirpath, f), root), [os.path.join(dirpath, f)], [os.path.join(dirpath, f)])
                           for f in files)
    return out


UNITS: dict[str, Callable[[str], list[Unit]]] = {
    "sccache": sccache_units, "nuget": nuget_units, "cargo": cargo_units, "playwright": playwright_units, "pip": pip_units,
    "uv": lambda root: [],
}


def tree_size(root: str) -> int:
    return removal_log.tree_bytes(root)


def plan(kind: str, root: str, cap_bytes: int) -> tuple[int, int, list[Unit]]:
    """(current size, bytes stile may never evict, the least recently used units whose eviction brings the cache to its cap).
    When the bytes that are not units (cargo's registry/index, a nuget root file, pip's other folders, ...) alone are over the cap,
    nothing is planned: evicting every unit would not lift the cache under the cap and would empty it."""
    total = tree_size(root)
    if total <= cap_bytes:
        return total, 0, []
    units = sorted(UNITS[kind](root), key=lambda u: (u.last_use, u.label))
    fixed = max(0, total - sum(u.size for u in units))
    if fixed >= cap_bytes:
        return total, fixed, []
    drop, excess = [], total - cap_bytes
    for u in units:
        if excess <= 0:
            break
        drop.append(u)
        excess -= u.size
    return total, fixed, drop


def _clear_readonly(func, path, exc) -> None:
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
        func(path)
    except OSError:
        raise exc


BATCH_UNITS = 50
BATCH_BYTES = GIB


def evict(units: list[Unit], root: str, guard: Callable[[], str | None] | None = None) -> tuple[int, list[str], list[Unit], str | None]:
    """Delete whole units; (bytes freed, errors, units fully deleted, why it stopped early or None). `guard` is called before the
    first unit and again after every 50 units or 1 GB; a reason from it stops the eviction there. A unit that failed part way is
    reported, not counted."""
    freed, errors, done, stopped = 0, [], [], None
    batch_n = batch_b = 0
    for u in units:
        if guard and (batch_n == 0 or batch_n >= BATCH_UNITS or batch_b >= BATCH_BYTES):
            if (stopped := guard()):
                break
            batch_n = batch_b = 0
        batch_n += 1
        batch_b += u.size
        bad = None
        for path in u.paths:
            try:
                if os.path.isdir(path) and not os.path.islink(path):
                    shutil.rmtree(path, onexc=_clear_readonly)
                else:
                    os.remove(path)
            except FileNotFoundError:
                pass
            except OSError as e:
                bad = f"{u.label}: {e}"
                break
        if bad:
            errors.append(bad)
            continue
        freed += u.size
        done.append(u)
        parent = os.path.dirname(u.paths[0]) if u.paths else None
        if parent and os.path.normpath(parent) != os.path.normpath(root):
            try:
                os.rmdir(parent)  # a package folder left without versions; fails (and is kept) when anything remains
            except OSError:
                pass
    return freed, errors, done, stopped


# ---------------------------------------------------------------- is this folder the tool's cache

_HEX1 = re.compile(r"^[0-9a-f]$")


def layout_refusal(kind: str, root: str) -> str | None:
    """Why the folder's contents are not this kind's layout (so evicting from it could delete something else), or None. An
    empty or missing folder passes: it has nothing to evict."""
    names = _ls(root)
    if not names:
        return None
    dirs = [n for n in names if os.path.isdir(os.path.join(root, n)) and not os.path.islink(os.path.join(root, n))]
    if kind == "nuget":
        for n in dirs:
            if n.startswith("."):
                continue
            vers = [v for v in _ls(os.path.join(root, n)) if os.path.isdir(os.path.join(root, n, v))]
            if not any(os.path.isfile(os.path.join(root, n, v, ".nupkg.metadata")) for v in vers):
                return f"{n}/ has no <version>/.nupkg.metadata: not a NuGet packages folder"
        return None if dirs else "has no package folders"
    if kind == "sccache":
        odd = [n for n in dirs if not _HEX1.match(n) and n != "preprocessor"]
        return f"{odd[0]}/ is not one of sccache's hex folders" if odd else None
    if kind == "cargo":
        miss = [n for n in ("cache", "src") if n not in dirs]
        return f"has no registry/{miss[0]}/: not a cargo registry folder" if miss else None
    if kind == "playwright":
        odd = [n for n in dirs if not n.startswith(".") and not re.fullmatch(r"[a-z_]+-[0-9]+", n)]
        return f"{odd[0]}/ is not a <browser>-<build> folder" if odd else None
    if kind == "pip":
        odd = [n for n in dirs if n not in ("wheels", "selfcheck") and not n.startswith("http")]
        return f"{odd[0]}/ is not one of pip's cache folders" if odd else None
    return None


# ---------------------------------------------------------------- who is using the cache

_NAMES = {
    "sccache": ("cargo", "rustc", "sccache"), "cargo": ("cargo", "rustc", "sccache"),
    "nuget": ("msbuild", "nuget"), "uv": ("uv", "pip", "pip3"), "pip": ("uv", "pip", "pip3"),
    "playwright": ("playwright", "chrome", "chromium", "msedge", "headless_shell"),
}
_DOTNET_WORK = re.compile(r"\b(restore|build|test|publish|pack|run|msbuild|tool)\b")


def running(kind: str, p: str, run) -> list[str] | None:
    """Processes that use this kind of cache now (compile and package tools; long-lived idle build servers do not count),
    or None when the process list cannot be read."""
    if p == "windows":
        argv = ["powershell.exe", "-NoProfile", "-Command",
                "Get-CimInstance Win32_Process | ForEach-Object { $_.Name + '|' + $_.CommandLine }"]
    else:
        argv = ["ps", "-eo", "comm=,args="]
    r = run(argv, 60.0)
    if r.code != 0:
        return None
    found = []
    for line in r.out.splitlines():
        if p == "windows":
            name, _, cmd = line.partition("|")
        else:
            parts = line.split(None, 1)
            if not parts:
                continue
            name, cmd = parts[0], parts[1] if len(parts) > 1 else ""
        stem = name.lower().removesuffix(".exe")
        args = cmd.strip()
        if stem in _NAMES.get(kind, ()):
            if stem == "sccache" and len(args.split()) <= 1:
                continue  # the bare server is not a build
            found.append(stem)
        elif stem == "dotnet" and kind == "nuget" and _DOTNET_WORK.search(args) and "nodeReuse" not in args and "build-server" not in args:
            found.append(stem)
        elif stem in ("node", "python", "python3") and kind == "playwright" and "playwright" in args.lower():
            found.append(stem)
        elif stem in ("python", "python3") and kind in ("pip", "uv") and re.search(r"-m\s+(pip|uv)\b", args):
            found.append(stem)
    return found


def refusal(m, p: str, c) -> str | None:
    """Why this declared cache must not be evicted from (a path that is not the kind's cache, or the wrong layout), or None.
    Checked at load (machine.py), by doctor and again on every heal run."""
    from .machine import cache_path_refusal, protected_paths
    facts = m.placements[p]
    why = cache_path_refusal(p, c.kind, c.path, protected_paths(facts, m.repos, p), facts.build.sccache_dir)
    if why is None and os.path.isdir(c.path) and (why := layout_refusal(c.kind, c.path)):
        why = f"{c.path}: {why}"
    return why


# ---------------------------------------------------------------- the record

LOUD = 100 * 1024 ** 2   # at or above this an evicted unit gets its own heal line; the rest are in the detail file
KEEP_FILES = 10


def gb(n: float) -> str:
    return f"{n / 1024 ** 3:.2f} GB"


def write_detail(state_dir: str, lines: list[str], now: float, dry: bool, prefix: str) -> str | None:
    """Every eviction of one run, one per line, in `<state>/heal/<prefix>-<time>.txt`; the last KEEP_FILES are kept."""
    d = os.path.join(state_dir, "heal")
    try:
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, f"{prefix}-{'dry-' if dry else ''}{time.strftime('%Y%m%dT%H%M%S', time.gmtime(now))}.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        old = sorted(n for n in os.listdir(d) if n.startswith(prefix + "-") and n.endswith(".txt"))
        for n in old[:-KEEP_FILES]:
            os.remove(os.path.join(d, n))
        return path
    except OSError:
        return None
