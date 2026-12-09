"""The unit declaration format (ADR 0008): drop-in entries, their validation, and the task result rule."""
import os
import posixpath
import tempfile
import unittest

from stile import units
from stile.paths import paths_for
from tests.test_install import M, wsl_paths, win_paths

GOOD = '''[[unit]]
name = "example-cleanup.timer"
owner = "example-tool"
placement = "wsl-user"
template = "example-cleanup.timer"
'''


class ContributedTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = os.path.realpath(self._tmp.name)
        self.paths = wsl_paths(self.tmp)
        self.d = self.paths.units_dir
        os.makedirs(self.d)

    def drop(self, name, text):
        with open(os.path.join(self.d, name), "w", encoding="utf-8") as f:
            f.write(text)

    def load(self):
        return units.contributed(M, "wsl", self.paths)

    def test_no_folder_is_no_units(self):
        os.rmdir(self.d)
        self.assertEqual(self.load(), [])

    def test_an_entry_is_read_with_its_template_and_defaults(self):
        self.drop("example.toml", GOOD)
        self.drop("example-cleanup.timer", "[Timer]\nExec=@@STILE@@ @@USER@@ @@HOME@@\n")
        (u,) = self.load()
        self.assertEqual((u.name, u.owner, u.placement, u.enabled, u.how, u.scope),
                         ("example-cleanup.timer", "example-tool", "wsl-user", True, "active", "user"))
        self.assertIn(posixpath.join(self.paths.bin, "stile") + " " + M.placements["wsl"].user, u.text)
        self.assertNotIn("@@", u.text)
        self.assertTrue(units.unit_path(u, self.paths).endswith(".config/systemd/user/example-cleanup.timer"))

    def test_a_disabled_entry_defaults_to_present(self):
        self.drop("a.toml", GOOD.replace('placement = "wsl-user"', 'placement = "wsl-system"\nenabled = false'))
        self.drop("example-cleanup.timer", "x")
        (u,) = self.load()
        self.assertEqual((u.how, u.scope), ("present", "system"))

    def test_entries_for_the_other_placement_are_ignored(self):
        self.drop("a.toml", GOOD.replace("wsl-user", "windows-task").replace("example-cleanup.timer", "\\\\t\\\\j", 1))
        self.assertEqual(self.load(), [])

    def test_errors_name_the_file_and_the_key(self):
        cases = [
            (GOOD.replace('owner = "example-tool"', 'owner = "stile"'), "reserved"),
            (GOOD.replace("wsl-user", "somewhere"), "placement"),
            (GOOD + 'color = "red"\n', "unknown key"),
            (GOOD.replace('name = "example-cleanup.timer"', 'name = "bad name"'), "name"),
            (GOOD.replace('template = "example-cleanup.timer"', 'template = "../x"'), "template"),
            (GOOD.replace('template = "example-cleanup.timer"', 'template = "missing.timer"'), "cannot be read"),
            (GOOD + 'probe = "task"\n', "probe"),
            ("[unit]\nname = 1\n", "array of tables"),
            ("[[unit]]\nname = 1\n", "is required"),
            ("nonsense = 1\n", "unknown key"),
            ("= broken", "TOML"),
        ]
        for text, needle in cases:
            with self.subTest(needle=needle, text=text[:40]):
                self.drop("bad.toml", text)
                self.drop("example-cleanup.timer", "x")
                with self.assertRaises(units.UnitError) as cm:
                    self.load()
                self.assertIn("bad.toml", str(cm.exception))
                self.assertIn(needle, str(cm.exception))

    def test_an_unknown_placeholder_is_an_error(self):
        self.drop("a.toml", GOOD)
        self.drop("example-cleanup.timer", "x=@@NOPE@@")
        with self.assertRaises(units.UnitError) as cm:
            self.load()
        self.assertIn("@@NOPE@@", str(cm.exception))

    def test_a_name_declared_twice_is_refused(self):
        self.drop("a.toml", GOOD)
        self.drop("b.toml", GOOD.replace("example-tool", "other-tool"))
        self.drop("example-cleanup.timer", "x")
        with self.assertRaises(units.UnitError) as cm:
            units.check_unique(self.load())
        self.assertIn("declared twice", str(cm.exception))


class TaskResultTest(unittest.TestCase):
    def test_running_ready_and_not_yet_run_are_healthy(self):
        for code in (0, 267008, 267009, 0x41301, 267011):
            self.assertTrue(units.task_result_ok(code), code)

    def test_a_failure_is_not(self):
        for code in (1, 2147942402, -2147024894, 267014):
            self.assertFalse(units.task_result_ok(code), code)
        self.assertEqual(units.task_result_text(-2147024894), "2147942402 (0x80070002)")
        self.assertEqual(units.task_result_text(1), "1 (0x1)")
        self.assertEqual(units.task_result_text(267011), "ready, never run (267011)")


if __name__ == "__main__":
    unittest.main()
