import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest import mock

from stile import cli, notice
from stile.errors import Usage
from stile.paths import paths_for
from tests.fixtures import machine_from_raw, min_raw


class NoticeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.paths = paths_for("wsl", {"HOME": self.tmp.name})

    def test_set_until_and_expiry(self):
        self.assertIsNone(notice.read(self.paths, 100.0))
        n = notice.write(self.paths, "switching to WSL", 200.0)
        self.assertEqual((n.text, n.until), ("switching to WSL", 200.0))
        self.assertTrue(os.path.isfile(os.path.join(self.paths.state, "notice.json")))
        self.assertEqual(notice.read(self.paths, 199.9).text, "switching to WSL")
        self.assertIsNone(notice.read(self.paths, 200.0))

    def test_clear_and_garbage(self):
        notice.write(self.paths, "x", 10.0)
        notice.clear(self.paths)
        notice.clear(self.paths)
        self.assertIsNone(notice.read(self.paths, 0.0))
        os.makedirs(self.paths.state, exist_ok=True)
        with open(os.path.join(self.paths.state, "notice.json"), "w") as f:
            f.write("{nope")
        self.assertIsNone(notice.read(self.paths, 0.0))

    def test_duration(self):
        self.assertEqual(notice.parse_duration("90s"), 90)
        self.assertEqual(notice.parse_duration("30m"), 1800)
        self.assertEqual(notice.parse_duration("2h"), 7200)
        self.assertEqual(notice.parse_duration("1d"), 86400)
        for bad in ("", "5", "h", "-1h", "0m", "1w"):
            with self.assertRaises(Usage):
                notice.parse_duration(bad)

    def run_main(self, *argv):
        m = machine_from_raw(min_raw())
        out = io.StringIO()
        calls = []

        def fake_other(av):
            calls.append(av)
            return cli.Relayed({"ok": True}, 0)
        with contextlib.redirect_stdout(out), mock.patch("stile.cli.detect", return_value="wsl"), \
                mock.patch("stile.cli.load", return_value=m), \
                mock.patch("stile.notice._paths", return_value=self.paths), \
                mock.patch("stile.notice.run_other", fake_other):
            code = cli.main(list(argv))
        return code, out.getvalue(), calls

    def test_set_acts_on_both_placements_and_clear_too(self):
        code, out, calls = self.run_main("notice", "set", "--text", "hi", "--for", "1h", "--json")
        self.assertEqual(code, 0)
        n = notice.read(self.paths, 0.0)
        self.assertEqual(n.text, "hi")
        self.assertEqual(len(calls), 1)
        self.assertIn("--this-only", calls[0])
        self.assertIn(f"--until={n.until!r}", calls[0])
        self.assertEqual(json.loads(out)["text"], "hi")
        code, out, calls = self.run_main("notice", "clear", "--json")
        self.assertIsNone(notice.read(self.paths, 0.0))
        self.assertEqual(len(calls), 1)
        self.assertIn("--this-only", calls[0])

    def test_text_reaches_the_windows_side_as_one_untouched_argv_element(self):
        nasty = 'a & b | c ^ %PATH% !x! "q"'
        _, _, calls = self.run_main("notice", "set", "--text", nasty, "--for", "1h", "--json")
        argv = calls[0]
        self.assertEqual(argv.count(f"--text={nasty}"), 1)
        self.assertFalse(any(a.lower().endswith(("cmd.exe", ".cmd", ".bat")) for a in argv), argv)

    def test_this_only_skips_the_other_side(self):
        _, _, calls = self.run_main("notice", "set", "--text", "hi", "--until=5e9", "--this-only", "--json")
        self.assertEqual(calls, [])
        self.assertEqual(notice.read(self.paths, 0.0).until, 5e9)


if __name__ == "__main__":
    unittest.main()
