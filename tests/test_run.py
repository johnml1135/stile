import argparse
import os
import subprocess
import sys
import unittest
from unittest import mock

from stile import run
from stile.errors import Refused, Unreachable, Usage
from stile.machine import load
from stile.placement import WSL_INTEROP


class FakeM:
    def __init__(self):
        from types import SimpleNamespace as N
        self.placements = {"windows": N(python=r"C:\Py\python.exe"), "wsl": N(distro="Ubu")}


def done(code=0, out="", err=""):
    return subprocess.CompletedProcess([], code, out, err)


class RunTests(unittest.TestCase):
    def setUp(self):
        self.m, self.calls = FakeM(), []
        self.exists = lambda path: True
        self.interop = __file__  # any existing file stands in for the WSLInterop marker

    def runner(self, result):
        def f(argv, *, cwd, timeout, capture):
            self.calls.append((argv, cwd, timeout, capture))
            if isinstance(result, Exception):
                raise result
            return result
        return f

    def test_wsl_to_windows_execs_windows_python_with_an_argv_stub(self):
        r = run.run_on(self.m, "wsl", "windows", ["git", "log", "a b"], cwd="C:\\src\\example-app", timeout=30,
                       runner=self.runner(done(5, "o", "e")), interop=self.interop, exists=self.exists)
        argv, cwd, timeout, _ = self.calls[0]
        self.assertEqual(argv[:2], ["/mnt/c/Py/python.exe", "-c"])
        self.assertEqual(argv[3:], ["C:\\src\\example-app", "30.0", "git", "log", "a b"])  # one element per argument: no shell
        self.assertEqual((cwd, timeout, r.returncode, r.stdout, r.stderr), ("/mnt/c/src/example-app", 45, 5, "o", "e"))

    def test_no_cwd_starts_in_mnt_c_and_stub_gets_dash(self):
        run.run_on(self.m, "wsl", "windows", ["x"], runner=self.runner(done()), interop=self.interop, exists=self.exists)
        argv, cwd, timeout, _ = self.calls[0]
        self.assertEqual((argv[3], argv[4], timeout), ("-", "0", None))

    def test_interop_disabled_fails_with_a_fix_hint(self):
        with self.assertRaises(Unreachable) as c:
            run.run_on(self.m, "wsl", "windows", ["x"], runner=self.runner(done()), interop="/nonexistent/WSLInterop")
        self.assertIn("wsl.conf", str(c.exception))
        self.assertIn("--shutdown", str(c.exception))

    def test_exec_failure_is_unreachable_with_the_hint(self):
        with self.assertRaises(Unreachable) as c:
            run.run_on(self.m, "wsl", "windows", ["x"], runner=self.runner(OSError("Exec format error")), interop=self.interop, exists=self.exists)
        self.assertIn("interop", str(c.exception))

    def test_a_missing_windows_python_has_its_own_hint_not_the_interop_one(self):
        with self.assertRaises(Unreachable) as c:
            run.run_on(self.m, "wsl", "windows", ["x"], runner=self.runner(done()), interop=self.interop,
                       exists=lambda path: False)
        self.assertIn("placements.windows.python", str(c.exception))
        self.assertIn("/mnt/c/Py/python.exe", str(c.exception))
        self.assertNotIn("interop", str(c.exception).lower())
        self.assertEqual(self.calls, [])  # nothing was started

    def test_windows_to_wsl_uses_wsl_exe(self):
        run.run_on(self.m, "windows", "wsl", ["ls", "-l"], cwd="/home/u", runner=self.runner(done()))
        self.assertEqual(self.calls[0][0], ["wsl.exe", "-d", "Ubu", "--cd", "/home/u", "--exec", "ls", "-l"])

    def test_empty_command_and_missing_placement(self):
        with self.assertRaises(Usage):
            run.run_on(self.m, "wsl", "windows", [], runner=self.runner(done()))
        del self.m.placements["windows"]
        with self.assertRaises(Refused):
            run.run_on(self.m, "wsl", "windows", ["x"], runner=self.runner(done()), interop=self.interop, exists=self.exists)

    def test_memory_max_without_class_is_a_usage_error(self):
        args = argparse.Namespace(klass=None, placement="windows", timeout=None, cwd=None, name=None, json=False,
                                  memory_max="1G", cmd=["x"])
        with self.assertRaises(Usage):
            run.cmd_run(None, "wsl", args)

    def test_memory_max_none_or_off_means_no_cap_and_absent_leaves_the_default(self):
        seen = []

        def classed(m, p, klass, cmd, **kw):
            seen.append(kw["memory_max"])
            return 0, {}
        with mock.patch.object(run.runclass, "run_classed", classed), \
                mock.patch.object(run, "_dirs", return_value=("/nowhere", "/nowhere")):
            for value in (None, "none", "off", "OFF", "2G"):
                args = argparse.Namespace(klass="background", placement=None, timeout=None, cwd=None, name=None, json=False,
                                          memory_max=value, cmd=["--", "x"], key=None, reuse_pass=None, detach=False)
                run.cmd_run(None, "wsl", args)
        self.assertEqual(seen, [None, 0, 0, 0, 2 * 1024 ** 3])

    def test_same_placement_runs_directly(self):
        run.run_on(self.m, "wsl", "wsl", ["echo", "1"], cwd="/tmp", runner=self.runner(done()))
        self.assertEqual(self.calls[0][:2], (["echo", "1"], "/tmp"))


HAZARDS = [
    'say "hi"', 'a"b', '"', 'ends with backslash\\', 'C:\\dir with space\\', 'two\\\\', '\\"', "", " ", "a & b", "100%", "x=y",
]


def windows_split(line):
    """CommandLineToArgvW rules for the arguments after the program name: 2n backslashes + quote = n backslashes and a
    quote toggle; 2n+1 = n backslashes and a literal quote; backslashes elsewhere are literal."""
    out, cur, have, inq, i = [], [], False, False, 0
    while i < len(line):
        c = line[i]
        if c == "\\":
            j = i
            while j < len(line) and line[j] == "\\":
                j += 1
            n = j - i
            if j < len(line) and line[j] == '"':
                cur.append("\\" * (n // 2))
                if n % 2:
                    cur.append('"')
                    have, i = True, j + 1
                else:
                    inq, have, i = not inq, True, j + 1
            else:
                cur.append("\\" * n)
                have, i = True, j
        elif c == '"':
            inq, have, i = not inq, True, i + 1
        elif c in " \t" and not inq:
            if have:
                out.append("".join(cur))
            cur, have, i = [], False, i + 1
        else:
            cur.append(c)
            have, i = True, i + 1
    if have:
        out.append("".join(cur))
    return out


class ClassedCwdTests(unittest.TestCase):
    def test_cwd_is_applied_and_timeout_refused(self):
        import argparse
        import shutil
        import tempfile
        from unittest import mock
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)  # registered first, so it runs last: after the cwd is restored
        self.addCleanup(os.chdir, os.getcwd())  # Windows cannot remove the directory that is the cwd
        with mock.patch.object(run.runclass, "run_classed", return_value=(0, {})) as rc:
            args = argparse.Namespace(klass="normal", placement=None, timeout=None, cwd=d, name=None, json=False, cmd=["x"])
            run._cmd_classed(FakeM(), "wsl", args, ["x"])
            self.assertEqual(os.path.realpath(os.getcwd()), os.path.realpath(d))
            self.assertTrue(rc.called)
            args.timeout = 5.0
            with self.assertRaises(Usage):
                run._cmd_classed(FakeM(), "wsl", args, ["x"])
            args.timeout, args.cwd = None, d + "/missing"
            with self.assertRaises(Usage):
                run._cmd_classed(FakeM(), "wsl", args, ["x"])


class QuotingTests(unittest.TestCase):
    def build(self, cmd):
        return run.build(FakeM(), "wsl", "windows", cmd, "C:\\src\\example-app", 5, interop=__file__, exists=lambda p: True)[0]

    def test_every_argument_stays_one_untouched_element_of_the_argv_list(self):
        argv = self.build(["prog", *HAZARDS])
        self.assertEqual(argv[3 + 2:], ["prog", *HAZARDS])  # cwd and timeout precede the command; nothing is quoted or dropped
        self.assertEqual(len(argv), 5 + 1 + len(HAZARDS))
        self.assertIn("", argv)  # an empty argument is kept as an element, not removed

    def test_the_stubs_hop_round_trips_embedded_quotes_trailing_backslashes_and_empty_arguments(self):
        # The stub hands this same list to subprocess.run on Windows, which joins it with list2cmdline.
        for arg in HAZARDS:
            with self.subTest(arg=arg):
                line = subprocess.list2cmdline(["prog", arg, "tail"])
                self.assertEqual(windows_split(line[len("prog "):]), [arg, "tail"])

    def test_the_parser_used_above_matches_documented_cases(self):
        self.assertEqual(windows_split(r'"a b" c\"d "" e\\'), ["a b", 'c"d', "", "e\\\\"])


class TimeoutStubTests(unittest.TestCase):
    """The -c stub run on this machine (the Windows python is the same code) with a fake taskkill on PATH."""

    @unittest.skipIf(os.name == "nt", "the fake taskkill is a shell script")
    def test_a_timeout_runs_taskkill_on_the_tree_and_exits_124(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            log = os.path.join(d, "taskkill.log")
            fake = os.path.join(d, "taskkill")
            with open(fake, "w") as f:
                f.write(f'#!/bin/sh\necho "$@" > {log}\n')
            os.chmod(fake, 0o755)
            env = {**os.environ, "PATH": d + os.pathsep + os.environ["PATH"]}
            r = subprocess.run([sys.executable, "-c", run._STUB, "-", "0.3", "sleep", "30"], env=env, capture_output=True,
                               text=True, timeout=30)
            self.assertEqual(r.returncode, 124, r.stderr)
            with open(log) as f:
                self.assertRegex(f.read(), r"^/F /T /PID \d+$")

    def test_a_missing_program_exits_127_and_a_normal_exit_code_is_returned(self):
        r = subprocess.run([sys.executable, "-c", run._STUB, "-", "0", "no-such-program-xyz"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 127)
        r = subprocess.run([sys.executable, "-c", run._STUB, "-", "0", sys.executable, "-c", "raise SystemExit(7)"])
        self.assertEqual(r.returncode, 7)


@unittest.skipUnless(os.path.exists(WSL_INTEROP) and os.path.exists("/mnt/c/Windows/System32/cmd.exe"), "not on WSL with interop")
class RealWindows(unittest.TestCase):
    def test_exit_code_stdout_and_stderr_come_back(self):
        try:
            m = load()
            win_python = m.placements["windows"].python
        except Exception:
            self.skipTest("no machine description with a windows python")
        if not os.path.exists(run._wsl_view(win_python)):
            self.skipTest("windows python is not installed")
        code = "import sys; sys.stdout.write('out'); sys.stderr.write('err'); sys.exit(7)"
        r = run.run_on(m, "wsl", "windows", ["python", "-c", code], timeout=60)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (7, "out", "err"))


if __name__ == "__main__":
    unittest.main()
