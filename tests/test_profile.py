import contextlib
import dataclasses
import hashlib
import io
import json
import os
import tempfile
import tomllib
import unittest
from collections import namedtuple
from datetime import datetime
from unittest import mock

from stile import cli, profile
from tests.fixtures import validate
from stile.notice import Notice
from stile.profile import GuardState

HERE = os.path.dirname(__file__)
Usage = namedtuple("Usage", "total used free")
GIB = 1024 ** 3


def example_machine():
    path = os.path.join(HERE, "data", "machine.toml")
    with open(path, "rb") as f:
        raw = tomllib.loads(f.read().decode("utf-8"))
    return validate(raw, source="machine.toml", digest="8d41e0b2" + "0" * 56)


def golden(name):
    with open(os.path.join(HERE, "golden", name), "rb") as f:
        data = f.read()
    assert b"\r" not in data
    return data.decode("utf-8")


NOW = datetime(2026, 11, 5, 12, 0).timestamp()
UNTIL = datetime(2026, 11, 5, 14, 30).timestamp()
NOTICE = Notice("example-app has been split into one clone per placement. If you work in a WSL worktree of example-app, run "
                "`stile worktree adopt <path>` on WSL now; at 14:30 the rest are adopted for you.", UNTIL)
FREE_GB = {"D:\\": 412, "C:\\": 88, "/": 131, "/home/you/work": 431}


def free(path):
    return Usage(1000 * GIB, 0, FREE_GB[path] * GIB)


def render(p, *, notice=None, mode="warn", m=None, **kw):
    with mock.patch.object(profile, "__version__", "3f2a9c1"):
        return profile.render_profile(m or example_machine(), p, notice=notice, guard=GuardState(mode), now=NOW,
                                      free_gb=free, **kw)


def landing(text):
    return [l for l in text.splitlines() if l.startswith("- `") and " repos" in l]


class ProfileTest(unittest.TestCase):
    def test_heal_note_only_when_heal_left_problems(self):
        self.assertNotIn("stile heal:", render("wsl"))
        self.assertIn("**stile heal:** 2 problem(s)", render("wsl", heal_problems=2))

    def test_windows_golden(self):
        self.assertEqual(render("windows", notice=NOTICE, mode="warn"), golden("profile-windows.md"))

    def test_wsl_golden(self):
        self.assertEqual(render("wsl", mode="block"), golden("profile-wsl.md"))

    def test_line_bounds_all_combinations(self):
        for p in ("windows", "wsl"):
            for n in (NOTICE, None):
                for mode in ("warn", "block"):
                    for live in (True, False):
                        text = render(p, notice=n, mode=mode, live=live)
                        count = len(text.splitlines())
                        self.assertTrue(40 <= count <= 64, (p, n is not None, mode, live, count))
                        self.assertTrue(text.endswith("\n") and not text.endswith("\n\n"))
                        self.assertNotIn("@{", text)
                        self.assertNotIn("$", text)

    def test_review_due_shows_awaiting_controller_review(self):
        heading = "## Guardrails (warn mode: warn period complete; awaiting controller review)"
        for guard in (GuardState("warn", review_due=True), GuardState("warn", agent_seconds=3600.0)):
            with mock.patch.object(profile, "__version__", "3f2a9c1"):
                text = profile.render_profile(example_machine(), "windows", notice=None, guard=guard, now=NOW, free_gb=free)
            self.assertIn(heading, text.splitlines())
        self.assertNotIn("awaiting", render("windows", mode="warn"))
        self.assertNotIn("awaiting", profile.render_profile(example_machine(), "wsl", notice=None, now=NOW, free_gb=free,
                                                            guard=GuardState("block", review_due=True)))

    def test_codex_variant_points_at_the_live_profile(self):
        text = render("windows", notice=NOTICE, live=False)
        self.assertNotIn("412", text)
        self.assertNotIn("example-app has been split", text)
        self.assertIn("(measured now: see `stile profile`)", text)
        self.assertIn("see `stile profile`", text.splitlines()[2])

    def test_expired_notice_leaves_no_blank_line(self):
        lines = render("wsl").splitlines()
        self.assertEqual(lines[2], "## Where you are")
        self.assertNotIn("", lines)

    def test_landing_lines_keyed_by_route(self):
        m = example_machine()
        w, l = landing(render("windows", m=m)), landing(render("wsl", m=m))
        self.assertEqual([x.split(" repos")[0] for x in w], ["- `windows`", "- `wsl`", "- `pr`", "- `direct`"])
        self.assertIn("`windows` repos (example-app, example-assistant", w[0])
        self.assertIn("gh issue create", w[0])
        self.assertIn("direct` repos (example-direct)", w[3])
        self.assertIn("direct` repos (example-direct, example-tool)", l[-1])
        self.assertNotEqual(w[1], l[1])
        self.assertNotEqual(w[0], l[0])
        # a route with no repos writes no line
        only_pr = dataclasses.replace(m, repos=tuple(r for r in m.repos if r.merge == "pr"))
        lines = landing(render("windows", m=only_pr))
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("- `pr` repos"))

    def test_direct_landing_line_and_notes_on_both_placements(self):
        for p in ("windows", "wsl"):
            text = render(p)
            self.assertIn("| example-direct | direct | origin |", text)
            self.assertIn("`git push origin main`", text)
            self.assertIn("- example-vendor: PRs only: push branch, open a draft PR; never merge", text)
            self.assertIn("- example-direct: tool fixes: commit to main, push origin, then run "
                          "the installer", text)

    def test_capacity_names_only_stile_run_and_no_jobs(self):
        for p in ("windows", "wsl"):
            text = render(p)
            self.assertIn("`stile run --class <urgent|normal|background> -- <cmd>`", text)
            self.assertNotIn("stile admit", text)
            for gone in ("jobs", " lease", "release-blocker", "load \u2264"):
                self.assertNotIn(gone, text.split("## Capacity")[1].split("## Queue")[0])

    def test_free_space_failure_does_not_break_the_profile(self):
        def boom(path):
            raise OSError("gone")
        with mock.patch.object(profile, "__version__", "x"):
            text = profile.render_profile(example_machine(), "wsl", notice=None, guard=GuardState("block"), now=NOW,
                                          free_gb=boom)
        self.assertIn("(measured now: unavailable)", text)


class GuardReaderTest(unittest.TestCase):
    def test_missing_or_bad_file_means_warn(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = profile.paths_for("wsl", {"HOME": tmp})
            self.assertEqual(profile.read_guard_state(paths).mode, "warn")
            os.makedirs(os.path.join(paths.state, "guard"))
            file = os.path.join(paths.state, "guard", "state.json")
            with open(file, "w") as f:
                f.write("{nope")
            self.assertEqual(profile.read_guard_state(paths).mode, "warn")
            with open(file, "w") as f:
                json.dump({"mode": "block", "agent_seconds": 3}, f)
            self.assertEqual(profile.read_guard_state(paths).mode, "block")


class ProfileCliTest(unittest.TestCase):
    def run_cli(self, *argv, placement="wsl"):
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(out), \
                mock.patch.dict(os.environ, {"HOME": tmp, "USERPROFILE": tmp, "LOCALAPPDATA": tmp, "APPDATA": tmp}), \
                mock.patch("stile.cli.detect", return_value=placement), \
                mock.patch("stile.cli.load", return_value=example_machine()):
            code = cli.main(list(argv))
        return code, out.getvalue()

    def test_hook_shape(self):
        code, out = self.run_cli("profile", "--hook")
        self.assertEqual(code, 0)
        obj = json.loads(out)
        self.assertEqual(set(obj), {"hookSpecificOutput"})
        inner = obj["hookSpecificOutput"]
        self.assertEqual(set(inner), {"hookEventName", "additionalContext"})
        self.assertEqual(inner["hookEventName"], "SessionStart")
        self.assertTrue(inner["additionalContext"].startswith("# Machine profile: EXAMPLE-PC (wsl placement)"))

    def test_hook_error_prints_empty_object_exit_0(self):
        with mock.patch.object(profile, "render_profile", side_effect=RuntimeError("boom")):
            code, out = self.run_cli("profile", "--hook")
        self.assertEqual((code, out.strip()), (0, "{}"))

    def test_json_payload(self):
        code, out = self.run_cli("profile", "--json")
        obj = json.loads(out)
        self.assertEqual(code, 0)
        self.assertTrue(obj["ok"])
        self.assertEqual(obj["lines"], len(obj["text"].splitlines()))
        self.assertEqual(obj["digest"], "sha256:" + hashlib.sha256(obj["text"].encode("utf-8")).hexdigest())

    def test_plain_output_is_the_markdown(self):
        code, out = self.run_cli("profile")
        self.assertTrue(out.startswith("# Machine profile: EXAMPLE-PC"))


if __name__ == "__main__":
    unittest.main()
