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

    def test_an_unmapped_file_is_reported_and_docs_are_not(self):
        self.assertEqual(run.select(["native/x.c", "docs/x.md"], TESTS), ([], ["native/x.c"]))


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


if __name__ == "__main__":
    unittest.main()
