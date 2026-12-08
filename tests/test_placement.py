import os
import tempfile
import unittest
from pathlib import Path

from stile import gitx
from stile.errors import GitError, StileError
from stile.paths import Paths, paths_for
from stile.placement import detect, other, other_placement_argv, own_fs
from tests.fixtures import machine_from_raw, min_raw, two_clones


class PlacementTest(unittest.TestCase):
    def test_detect(self):
        self.assertEqual(detect(os_name="nt", env={}), "windows")
        self.assertEqual(detect(os_name="posix", env={"WSL_DISTRO_NAME": "Ubuntu"}), "wsl")
        with tempfile.TemporaryDirectory() as tmp:
            interop = os.path.join(tmp, "WSLInterop")
            Path(interop).write_text("")
            self.assertEqual(detect(os_name="posix", env={}, interop=interop), "wsl")
            with self.assertRaises(StileError) as ctx:
                detect(os_name="posix", env={}, interop=os.path.join(tmp, "missing"))
            self.assertEqual(ctx.exception.exit_code, 3)

    def test_other(self):
        self.assertEqual(other("windows"), "wsl")
        self.assertEqual(other("wsl"), "windows")

    def test_own_fs(self):
        self.assertTrue(own_fs("D:\\x", "windows"))
        self.assertFalse(own_fs("\\\\wsl.localhost\\U\\x", "windows"))
        self.assertFalse(own_fs("\\\\wsl$\\U\\x", "windows"))
        self.assertFalse(own_fs("/home/x", "windows"))
        self.assertFalse(own_fs("/mnt/d/x", "wsl"))
        self.assertFalse(own_fs("/mnt/c", "wsl"))
        self.assertTrue(own_fs("/home/x", "wsl"))
        self.assertTrue(own_fs("/mnt/wsl/x", "wsl"))
        self.assertFalse(own_fs("relative/x", "wsl"))

    def test_other_placement_argv_shapes(self):
        m = machine_from_raw(min_raw())
        self.assertEqual(other_placement_argv(m, "windows", ["profile", "--json"]),
                         ["wsl.exe", "-d", "Ubuntu", "--exec", "/usr/local/bin/stile", "profile", "--json"])
        argv = other_placement_argv(m, "wsl", ["profile", "--json"])
        self.assertEqual(argv[0], "/mnt/c/Users/tester/Python313/python.exe")
        self.assertEqual(argv[1], "-c")
        self.assertIn("LOCALAPPDATA", argv[2])
        self.assertEqual(argv[3:], ["profile", "--json"])

    def test_wsl_to_windows_never_goes_through_cmd(self):
        m = machine_from_raw(min_raw())
        nasty = 'a & b | c ^ %PATH% !x! "q"'
        argv = other_placement_argv(m, "wsl", ["notice", "set", f"--text={nasty}"])
        self.assertFalse(any(a.lower().endswith(("cmd.exe", ".cmd", ".bat")) for a in argv), argv)
        self.assertNotIn("/c", argv)
        self.assertEqual(argv[-1], f"--text={nasty}")  # one element, untouched
        self.assertEqual(argv.count(f"--text={nasty}"), 1)

    def test_windows_to_wsl_has_no_shell(self):
        m = machine_from_raw(min_raw())
        nasty = "$(x); `y` 'q' \"z\" | &"
        argv = other_placement_argv(m, "windows", ["notice", "set", f"--text={nasty}"])
        self.assertEqual(argv[:5], ["wsl.exe", "-d", "Ubuntu", "--exec", "/usr/local/bin/stile"])
        self.assertNotIn("bash", argv)
        self.assertNotIn("-c", argv)
        self.assertEqual(argv[-1], f"--text={nasty}")


class PathsTest(unittest.TestCase):
    def test_windows(self):
        env = {"USERPROFILE": "C:\\Users\\you", "LOCALAPPDATA": "C:\\Users\\you\\AppData\\Local",
               "APPDATA": "C:\\Users\\you\\AppData\\Roaming"}
        p = paths_for("windows", env)
        self.assertIsInstance(p, Paths)
        self.assertEqual(p.home, "C:\\Users\\you")
        self.assertEqual(p.state, "C:\\Users\\you\\AppData\\Local\\stile\\state")
        self.assertEqual(p.app, "C:\\Users\\you\\AppData\\Local\\stile\\app")
        self.assertEqual(p.bin, "C:\\Users\\you\\AppData\\Local\\stile\\bin")
        self.assertEqual(p.machine_file, "C:\\Users\\you\\AppData\\Roaming\\stile\\machine.toml")
        self.assertEqual(p.claude_settings, ("C:\\Users\\you\\.claude\\settings.json",
                                             "C:\\Users\\you\\.claude-personal\\settings.json"))
        self.assertEqual(p.codex_home, "C:\\Users\\you\\.codex")
        self.assertEqual(p.wslconfig, "C:\\Users\\you\\.wslconfig")
        self.assertEqual(p.pwsh_profile, "C:\\Users\\you\\Documents\\PowerShell\\profile.ps1")
        self.assertEqual(p.git_bash_bin, "C:\\Users\\you\\bin")
        self.assertEqual(p.root, "/")

    def test_wsl(self):
        p = paths_for("wsl", {"HOME": "/home/you"}, root="/tmp/fake")
        self.assertEqual(p.home, "/home/you")
        self.assertEqual(p.state, "/home/you/.local/state/stile")
        self.assertEqual(p.app, "/home/you/.local/share/stile/app")
        self.assertEqual(p.bin, "/home/you/.local/share/stile/bin")
        self.assertEqual(p.machine_file, "/home/you/.config/stile/machine.toml")
        self.assertEqual(p.claude_settings, ("/home/you/.claude/settings.json", "/home/you/.claude-personal/settings.json"))
        self.assertEqual(p.codex_home, "/home/you/.codex")
        self.assertEqual((p.wslconfig, p.pwsh_profile, p.git_bash_bin), (None, None, None))
        self.assertEqual(p.root, "/tmp/fake")

    def test_missing_env_is_a_machine_error(self):
        from stile.errors import MachineError
        with self.assertRaises(MachineError):
            paths_for("windows", {})
        with self.assertRaises(MachineError):
            paths_for("wsl", {})

    def test_paths_is_frozen_and_slotted(self):
        p = paths_for("wsl", {"HOME": "/h"})
        with self.assertRaises(Exception):
            p.home = "/x"
        self.assertFalse(hasattr(p, "__dict__"))


class GitxTest(unittest.TestCase):
    def test_real_git_is_the_machine_toml_path_not_a_lookup(self):
        m = machine_from_raw(min_raw())
        saved = os.environ.pop("STILE_TEST_GIT", None)
        try:
            self.assertEqual(gitx.real_git(m, "windows"), "C:\\Program Files\\Git\\cmd\\git.exe")
            self.assertEqual(gitx.real_git(m, "wsl"), "/usr/bin/git")
            os.environ["STILE_TEST_GIT"] = "/opt/other/git"
            self.assertEqual(gitx.real_git(m, "wsl"), "/opt/other/git")
        finally:
            os.environ.pop("STILE_TEST_GIT", None)
            if saved is not None:
                os.environ["STILE_TEST_GIT"] = saved

    def test_run_git_real_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            win, wsl, m = two_clones(tmp)
            r = gitx.run_git(m, "windows", win, "rev-parse", "--abbrev-ref", "HEAD")
            self.assertEqual((r.code, r.out.strip(), r.timed_out), (0, "main", False))
            self.assertEqual(r.argv[-3:], ("rev-parse", "--abbrev-ref", "HEAD"))
            self.assertEqual(r.to_json()["code"], 0)

    def test_run_git_failure_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            win, _, m = two_clones(tmp)
            with self.assertRaises(GitError) as ctx:
                gitx.run_git(m, "windows", win, "rev-parse", "no-such-ref")
            self.assertIsInstance(ctx.exception.result, gitx.GitResult)
            self.assertNotEqual(ctx.exception.result.code, 0)
            self.assertIn("rev-parse", str(ctx.exception))
            r = gitx.run_git(m, "windows", win, "rev-parse", "no-such-ref", check=False)
            self.assertNotEqual(r.code, 0)

    def test_run_git_env_and_stdin(self):
        with tempfile.TemporaryDirectory() as tmp:
            win, _, m = two_clones(tmp)
            r = gitx.run_git(m, "windows", win, "hash-object", "--stdin", stdin=b"hello\n")
            self.assertEqual(r.out.strip(), "ce013625030ba8dba906f756967f9e9ca394464a")
            r = gitx.run_git(m, "windows", win, "config", "--get", "x.y", check=False, env={"GIT_CONFIG_COUNT": "1",
                                                                                           "GIT_CONFIG_KEY_0": "x.y",
                                                                                           "GIT_CONFIG_VALUE_0": "v"})
            self.assertEqual(r.out.strip(), "v")

    def test_run_git_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            win, _, m = two_clones(tmp)
            slow = ("-c", "alias.slow=!sleep 3", "slow")  # a shell alias that outlasts the timeout
            r = gitx.run_git(m, "windows", win, *slow, timeout_s=0.5, check=False)
            self.assertTrue(r.timed_out)
            with self.assertRaises(GitError) as ctx:
                gitx.run_git(m, "windows", win, *slow, timeout_s=0.5)
            self.assertIn("timed out", str(ctx.exception))


class RelayStubTest(unittest.TestCase):
    def test_the_l_to_w_relay_imports_stile_from_the_current_junction(self):
        from stile import placement
        self.assertIn("'app', 'current'", placement._W_STUB)
        self.assertEqual(placement._W_STUB.count("'app'"), 1)


if __name__ == "__main__":
    unittest.main()
