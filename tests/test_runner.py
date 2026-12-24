import os
import sys
import tempfile
import unittest
from unittest import mock

from tests import fixtures, run

TESTS = {
    "test_rules": "",
    "test_guard_rules": "",
    "test_hook": "from stile.guard import rules\n",
    "test_install": "def f():\n    import stile.guard.rules\nUNIT = 'heal.timer'\n",
    "test_other": "from stile import cli\n",
}


class SelectTests(unittest.TestCase):
    def test_a_module_selects_its_namesakes_and_direct_importers(self):
        self.assertEqual(run.select(["stile/guard/rules.py"], TESTS),
                         (["test_guard_rules", "test_hook", "test_install", "test_rules"], []))

    def test_a_test_file_selects_itself_and_another_file_the_tests_that_name_it(self):
        self.assertEqual(run.select(["tests/test_other.py", "stile/templates/heal.timer", "tests/test_gone.py"], TESTS),
                         (["test_install", "test_other"], ["tests/test_gone.py"]))

    def test_a_changed_module_also_runs_the_tests_that_read_the_whole_tree(self):
        tests = {**TESTS, **dict.fromkeys(run.TREE_SCANS, "")}
        self.assertEqual(run.select(["stile/new.py"], tests), (sorted(run.TREE_SCANS), ["stile/new.py"]))
        self.assertEqual(run.select(["native/x.c"], tests), ([], ["native/x.c"]))
        here = os.path.dirname(os.path.abspath(__file__))
        for name in run.TREE_SCANS:
            self.assertTrue(os.path.isfile(os.path.join(here, name + ".py")), name)

    def test_every_unmapped_file_is_reported_a_template_too(self):
        changed = ["native/x.c", "stile/templates/profile.md"]
        self.assertEqual(run.select(changed, TESTS), ([], changed))


class MemoryTests(unittest.TestCase):
    def test_short_memory_waits_then_stops_with_the_reason(self):
        with mock.patch("sys.stderr"):
            self.assertEqual(run.wait_for_memory(lambda: "short", wait_s=0, sleep=self.fail), "short")
            answers = iter(["short", None])
            self.assertIsNone(run.wait_for_memory(lambda: next(answers), wait_s=60, sleep=lambda s: None))

    def test_a_module_is_not_run_on_disk_when_memory_stays_short(self):
        with mock.patch("sys.platform", "linux"), mock.patch.object(run, "wait_for_memory", lambda: "short"), \
                mock.patch("subprocess.run", side_effect=AssertionError("ran")):
            _, _, code, output = run.run_module("test_rules")
        self.assertEqual(code, 1)
        self.assertIn("short", output)

    def test_only_a_listed_test_gets_a_disk_dir(self):
        with self.assertRaisesRegex(AssertionError, "DISK_TESTS"):
            fixtures.disk_tmp(self)


class RunFolderTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "linux", "reads /proc")
    def test_a_sweep_removes_only_the_folders_of_runners_that_are_gone(self):
        with tempfile.TemporaryDirectory() as d:
            mine = f"stile-test-{os.getpid()}-{run.start_time(os.getpid())}-a"
            reused_pid = f"stile-test-{os.getpid()}-1-b"
            for name in (mine, reused_pid, "stile-test-999999999-1-c", "stile-test-runner-d", "other-1-1-e"):
                os.mkdir(os.path.join(d, name))
            run.sweep(d)
            self.assertEqual(sorted(os.listdir(d)), sorted(["other-1-1-e", mine, "stile-test-runner-d"]))

    def test_linux_without_a_usable_ram_dir_fails_at_once(self):
        with mock.patch("sys.platform", "linux"), mock.patch("sys.argv", ["run.py", "test_rules"]), \
                mock.patch.object(run, "RAM_DIR", "/no/such/dir"), mock.patch("sys.stderr"), \
                mock.patch.object(run, "run_module", side_effect=AssertionError("ran")):
            self.assertTrue(run.main())


if __name__ == "__main__":
    unittest.main()
