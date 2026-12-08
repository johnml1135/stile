"""Every subprocess spawn in stile/ carries spawn.kw() (CREATE_NO_WINDOW on Windows), so pythonw never opens a window."""
from __future__ import annotations

import ast
import os
import subprocess
import unittest
from unittest import mock

from stile import spawn

PKG = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "stile")
SPAWNERS = {"run", "Popen", "call", "check_call", "check_output"}
RUNNER_NAMES = {"run", "popen", "run_other"}  # injected stand-ins for subprocess.run/Popen
SPAWN_KWARGS = {"capture_output", "stdin", "stdout", "stderr"}


def _has_flag(call: ast.Call) -> bool:
    for k in call.keywords:
        if k.arg == "creationflags":
            return True
        if k.arg is None and isinstance(k.value, ast.Call) and ast.unparse(k.value.func) == "spawn.kw":
            return True
    return False


def unflagged(source: str, name: str = "<src>") -> list[str]:
    bad = []
    tree = ast.parse(source)
    modnames = {"subprocess"}
    fnnames = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            modnames |= {a.asname for a in n.names if a.name == "subprocess" and a.asname}
        elif isinstance(n, ast.ImportFrom) and n.module == "subprocess":
            fnnames |= {a.asname or a.name for a in n.names if a.name in SPAWNERS}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        direct = isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name) and fn.value.id in modnames \
            and fn.attr in SPAWNERS
        direct = direct or (isinstance(fn, ast.Name) and fn.id in fnnames)
        injected = isinstance(fn, ast.Name) and fn.id in RUNNER_NAMES \
            and any(k.arg in SPAWN_KWARGS for k in node.keywords)
        if isinstance(fn, ast.Attribute) and ast.unparse(fn) == "os.system":
            bad.append(f"{name}:{node.lineno}: os.system cannot take creationflags")
        elif (direct or injected) and not _has_flag(node):
            bad.append(f"{name}:{node.lineno}: {ast.unparse(fn)}(...) without **spawn.kw()")
    return bad


class SpawnScan(unittest.TestCase):
    def test_every_spawn_in_stile_has_the_no_window_flag(self):
        bad = []
        for root, _dirs, files in os.walk(PKG):
            for f in files:
                if f.endswith(".py") and f != "spawn.py":
                    path = os.path.join(root, f)
                    with open(path, encoding="utf-8") as fh:
                        bad += unflagged(fh.read(), os.path.relpath(path, PKG))
        self.assertEqual(bad, [])

    def test_scan_catches_an_unflagged_spawn(self):  # positive control: the scan can fail
        self.assertEqual(len(unflagged("import subprocess\nsubprocess.run(['git'])\n")), 1)
        self.assertEqual(len(unflagged("import subprocess\nsubprocess.Popen(['git'])\n")), 1)
        self.assertEqual(len(unflagged("run(argv, capture_output=True)\n")), 1)
        self.assertEqual(unflagged("import subprocess\nsubprocess.run(['git'], **spawn.kw())\n"), [])
        self.assertEqual(unflagged("subprocess.run(['git'], creationflags=1)\n"), [])
        self.assertEqual(len(unflagged("from subprocess import run as r\nr(['git'])\n")), 1)
        self.assertEqual(len(unflagged("import subprocess as sp\nsp.Popen(['git'])\n")), 1)


class SpawnKw(unittest.TestCase):
    def test_windows_without_console_gets_create_no_window_and_never_detached(self):
        with mock.patch.object(os, "name", "nt"), mock.patch.object(spawn, "has_console", return_value=False):
            self.assertEqual(spawn.kw(), {"creationflags": 0x08000000})

    def test_windows_with_console_shares_it(self):
        with mock.patch.object(os, "name", "nt"), mock.patch.object(spawn, "has_console", return_value=True):
            self.assertEqual(spawn.kw(), {})

    def test_posix_gets_nothing(self):
        with mock.patch.object(os, "name", "posix"):
            self.assertEqual(spawn.kw(), {})

    def test_constant_matches_subprocess(self):
        if hasattr(subprocess, "CREATE_NO_WINDOW"):
            self.assertEqual(spawn.CREATE_NO_WINDOW, subprocess.CREATE_NO_WINDOW)


if __name__ == "__main__":
    unittest.main()
