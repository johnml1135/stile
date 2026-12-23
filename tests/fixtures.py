"""Shared test helpers: machines from TOML, real git in temp dirs, two placement clones."""
from __future__ import annotations

import copy
import dataclasses
import os
import subprocess
import tempfile
import tomllib
from pathlib import Path
import unittest
from unittest import mock

from stile import machine as _machine
from stile.errors import MachineError
from stile.machine import Machine

# Only this module sets STILE_TEST_GIT; gitx.real_git honours it so tests run the git they name.
os.environ["STILE_TEST_GIT"] = os.environ.get("STILE_TEST_GIT") or "git"
GIT = os.environ["STILE_TEST_GIT"]
ENV = {"USERNAME": "tester"}

# A git commit can start a detached `maintenance run --auto` that is still writing under .git when a test's temp dir is
# removed ("Directory not empty" on CI). Tests never need background maintenance, so turn it off for every git they run.
os.environ.update({"GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "maintenance.auto", "GIT_CONFIG_VALUE_0": "false",
                   "GIT_CONFIG_KEY_1": "gc.auto", "GIT_CONFIG_VALUE_1": "0"})

# The code under these tests is the WSL placement's (fcntl, sessions, signals, uid); Windows CI skips them.
posix_only = unittest.skipIf(os.name == "nt", "exercises POSIX-only code that runs on the WSL placement")

_GIT_ENV = {
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull, "GIT_TERMINAL_PROMPT": "0",
}


# The only tests that write to a real disk (tests/run.py puts every other temporary file in memory), with the reason.
DISK_TESTS = {
    "test_writes_of_a_process_that_outlives_the_command_are_recorded": "tmpfs counts no writes (0.5 MB)",
    "test_a_child_that_writes_shows_in_the_proc_io_delta": "tmpfs counts no writes (1 MB)",
}


def disk_tmp(test: unittest.TestCase) -> tempfile.TemporaryDirectory:
    """A temp dir on a real disk, for a test on DISK_TESTS only."""
    if test._testMethodName not in DISK_TESTS:
        raise AssertionError(f"{test.id()} is not on tests.fixtures.DISK_TESTS")
    return tempfile.TemporaryDirectory(dir="/var/tmp", prefix="stile-test-disk-")


def min_raw() -> dict:
    """A fresh minimal valid machine.toml as a dict: both placements, one repo, no rules."""
    return copy.deepcopy({
        "schema": 1,
        "machine": "TEST-PC",
        "placements": {
            "windows": {"repos_root": "D:\\repos", "python": "C:\\Users\\tester\\Python313\\python.exe"},
            "wsl": {"distro": "Ubuntu", "user": "you", "repos_root": "/home/you/work",
                    "vhdx": "D:\\WSL\\Ubuntu\\ext4.vhdx", "disk_gb": 700,
                    # the metrics stack is on by default (ADR 0012); other tests count units and files without it
                    "metrics": {"enabled": False, "reason": "test fixture"}},
        },
        "repos": [{"name": "r", "merge": "windows", "placements": ["windows", "wsl"],
                   "origin": "https://github.com/example/r.git"}],
    })


DATA_MANIFESTS = Path(__file__).parent / "data" / "manifests"


def _toml_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_toml_value(x) for x in v) + "]"
    if isinstance(v, str):
        return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return str(v)


def manifest_text(follow_main: dict | None = None, tools: list[dict] | None = None) -> str:
    """The `.stile/manifest.toml` text for a follow_main-style dict (command, quiet_seconds...) and tools."""
    out = ["schema = 1"]
    if follow_main is not None:
        fm = dict(follow_main)
        out += ["", "[build.modes]", f"seed = {_toml_value(fm.pop('command'))}", "", "[seed]", 'producer = "seed"']
        out += [f"{k} = {_toml_value(v)}" for k, v in fm.items()]
    for t in tools or ():
        out += ["", "[[tools]]", *[f"{k} = {_toml_value(v)}" for k, v in t.items()]]
    return "\n".join(out) + "\n"


def split_raw(raw: dict) -> tuple[dict, dict[str, str]]:
    """A machine dict that still carries `follow_main` per repo -> (the dict without it, each repo's manifest text)."""
    raw = copy.deepcopy(raw)
    texts: dict[str, str] = {}
    for r in raw.get("repos", []):
        fm = r.pop("follow_main", None)
        if fm is not None:
            texts[r.get("name", "?")] = manifest_text(fm)
    return raw, texts


def data_manifests() -> dict[str, str]:
    return {p.stem: p.read_text(encoding="utf-8") for p in DATA_MANIFESTS.glob("*.toml")}


def validate(raw: dict, *, source: str = "test", digest: str = "", manifests: dict[str, str] | None = None, strict: bool = True) -> Machine:
    """machine.validate for tests: legacy `follow_main` keys in `raw` become manifests, repos named in
    tests/data/manifests get theirs, and a manifest that fails validation raises (production records it for doctor)."""
    raw, texts = split_raw(raw)
    names = {r.get("name") for r in raw.get("repos", [])}
    texts = {**{k: v for k, v in data_manifests().items() if k in names}, **texts, **(manifests or {})}
    m = _machine.validate(raw, source=source, digest=digest, manifests=texts)
    for r in m.repos:
        if strict and r.manifest_error:
            raise MachineError(source, f"repos.{r.name}", r.manifest_error)
    return m


def machine_from(toml: str) -> Machine:
    return validate(tomllib.loads(toml), source="test")


def machine_from_raw(raw: dict) -> Machine:
    return validate(raw, source="test")


def git(*args: str, cwd: str | Path) -> str:
    proc = subprocess.run([GIT, *args], cwd=cwd, env={**os.environ, **_GIT_ENV},
                          capture_output=True, text=True, check=False)
    if proc.returncode:
        raise AssertionError(f"git {' '.join(args)} failed in {cwd}: {proc.stderr}")
    return proc.stdout.strip()


def two_clones(tmp: str | Path, case=None) -> tuple[str, str, Machine]:
    """Two real clones of repo 'r' standing in for the two placements.

    Each is the other's plain-path remote (named wsl / windows). Given a TestCase, placement.own_fs is patched so
    that the windows dir is W's filesystem and the wsl dir is L's, and the patch is undone on cleanup.
    """
    root = Path(tmp)
    win_root, wsl_root = root / "windows", root / "wsl"
    win_root.mkdir()
    wsl_root.mkdir()
    origin = root / "origin.git"
    win, wsl = win_root / "r", wsl_root / "r"
    git("init", "--bare", "-b", "main", str(origin), cwd=root)
    git("init", "-b", "main", str(win), cwd=root)
    (win / "a.txt").write_text("one\n")
    git("add", "a.txt", cwd=win)
    git("commit", "-m", "one", cwd=win)
    git("remote", "add", "origin", str(origin), cwd=win)
    git("push", "origin", "main", cwd=win)
    git("clone", str(origin), str(wsl), cwd=root)
    git("remote", "add", "wsl", str(wsl), cwd=win)
    git("remote", "set-url", "--push", "wsl", "NO_PUSH", cwd=win)
    git("remote", "add", "windows", str(win), cwd=wsl)
    git("remote", "set-url", "--push", "windows", "NO_PUSH", cwd=wsl)

    m = machine_from_raw(min_raw())
    places = {
        "windows": dataclasses.replace(m.placements["windows"], repos_root=str(win_root)),
        "wsl": dataclasses.replace(m.placements["wsl"], repos_root=str(wsl_root)),
    }
    repo = dataclasses.replace(m.repos[0], worktrees={"windows": str(root / "windows" / "r.worktrees"),
                                                      "wsl": str(root / "wsl" / "r.worktrees")})
    m = dataclasses.replace(m, placements=places, repos=(repo,))

    if case is not None:
        def own_fs(path: str, p: str) -> bool:
            base = win_root if p == "windows" else wsl_root
            try:
                Path(path).resolve().relative_to(base.resolve())
            except ValueError:
                return False
            return True
        patcher = mock.patch("stile.placement.own_fs", own_fs)
        patcher.start()
        case.addCleanup(patcher.stop)
        if os.sep == "/":
            # Tests act as W with a POSIX temp dir as its repos root. On the real W the root is a drive path and
            # ntpath joins it; here only the host's own joining reaches the temp dir. Production never joins a
            # placement path the running placement cannot name (adopt translates the other clone with to_view).
            for target in ("stile.machine._join", "stile.worktrees._join"):
                joiner = mock.patch(target, lambda p, *parts: os.path.join(*parts))
                joiner.start()
                case.addCleanup(joiner.stop)
    return str(win), str(wsl), m



def fake_spellings(case, root: str | Path, running: str) -> dict:
    """Patch stile.adopt.to_view and stile.adopt.spell so a temp tree reads like this PC's real paths.

    <root>/windows (the D: clone's repos root) is spelled /mnt/d/repos on L and D:/repos on W; <root>/wsl (the ext4
    repos root) is /home/you/work on L and //wsl.localhost/Ubuntu/home/you/work on W. to_view gives the running
    placement the real temp path, so files are read and written for real; spell always gives the fake spelling, which
    is what the classification's /home, /mnt and D:/ tests look at. Returns the prefixes by root.
    """
    root = Path(root)
    roots = [
        (str(root / "windows").replace("\\", "/"), "/mnt/d/repos", "D:/repos"),
        (str(root / "wsl").replace("\\", "/"), "/home/you/work", "//wsl.localhost/Ubuntu/home/you/work"),
    ]

    def convert(path: str, view: str, distro: str | None, real_for_running: bool) -> str | None:
        norm = path.replace("\\", "/")
        for real, lsp, wsp in roots:
            for prefix in (real, lsp, wsp):
                if norm.lower() == prefix.lower() or norm.lower().startswith(prefix.lower() + "/"):
                    rest = norm[len(prefix):]
                    if view == "windows" and lsp.startswith("/home") and distro is None and real_for_running:
                        return None  # an ext4 path has no Windows file name without the distro
                    if view == running and real_for_running:
                        return os.path.normpath(real + rest)
                    return (lsp if view == "wsl" else wsp) + rest
        return os.path.normpath(path) if view == running and os.path.isabs(path) else None

    def to_view(path: str, view: str, distro: str | None = None) -> str | None:
        return convert(path, view, distro, True)

    def spell(path: str, as_p: str) -> str | None:
        return convert(path, as_p, "Ubuntu", False)

    for name, fake in (("to_view", to_view), ("spell", spell)):
        patcher = mock.patch(f"stile.adopt.{name}", fake)
        patcher.start()
        case.addCleanup(patcher.stop)
    return {"H": roots[0], "L": roots[1]}
