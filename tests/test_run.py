import os
import subprocess
import sys
import unittest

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
        self.interop = __file__  # any existing file stands in for the WSLInterop marker

    def runner(self, result):
        def f(argv, *, cwd, timeout, capture):
            self.calls.append((argv, cwd, timeout, capture))
            if isinstance(result, Exception):
                raise result
            return result
        return f

    def test_wsl_to_windows_execs_windows_python_with_an_argv_stub(self):
        r = run.run_on(self.m, "wsl", "windows", ["git", "log", "a b"], cwd="H:\\repos", timeout=30,
                       runner=self.runner(done(5, "o", "e")), interop=self.interop)
        argv, cwd, timeout, _ = self.calls[0]
        self.assertEqual(argv[:2], ["/mnt/c/Py/python.exe", "-c"])
        self.assertEqual(argv[3:], ["H:\\repos", "30.0", "git", "log", "a b"])  # one element per argument: no shell
        self.assertEqual((cwd, timeout, r.returncode, r.stdout, r.stderr), ("/mnt/h/repos", 45, 5, "o", "e"))

    def test_no_cwd_starts_in_mnt_c_and_stub_gets_dash(self):
        run.run_on(self.m, "wsl", "windows", ["x"], runner=self.runner(done()), interop=self.interop)
        argv, cwd, timeout, _ = self.calls[0]
        self.assertEqual((argv[3], argv[4], timeout), ("-", "0", None))

    def test_interop_disabled_fails_with_a_fix_hint(self):
        with self.assertRaises(Unreachable) as c:
            run.run_on(self.m, "wsl", "windows", ["x"], runner=self.runner(done()), interop="/nonexistent/WSLInterop")
        self.assertIn("wsl.conf", str(c.exception))
        self.assertIn("--shutdown", str(c.exception))

    def test_exec_failure_is_unreachable_with_the_hint(self):
        with self.assertRaises(Unreachable) as c:
            run.run_on(self.m, "wsl", "windows", ["x"], runner=self.runner(OSError("Exec format error")), interop=self.interop)
        self.assertIn("interop", str(c.exception))

    def test_windows_to_wsl_uses_wsl_exe(self):
        run.run_on(self.m, "windows", "wsl", ["ls", "-l"], cwd="/home/u", runner=self.runner(done()))
        self.assertEqual(self.calls[0][0], ["wsl.exe", "-d", "Ubu", "--cd", "/home/u", "--exec", "ls", "-l"])

    def test_empty_command_and_missing_placement(self):
        with self.assertRaises(Usage):
            run.run_on(self.m, "wsl", "windows", [], runner=self.runner(done()))
        del self.m.placements["windows"]
        with self.assertRaises(Refused):
            run.run_on(self.m, "wsl", "windows", ["x"], runner=self.runner(done()), interop=self.interop)

    def test_same_placement_runs_directly(self):
        run.run_on(self.m, "wsl", "wsl", ["echo", "1"], cwd="/tmp", runner=self.runner(done()))
        self.assertEqual(self.calls[0][:2], (["echo", "1"], "/tmp"))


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
