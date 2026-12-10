"""The removal audit log (#48): every deletion is written as an intent before and a result after, with its caller."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from stile import cli, jsonlog, removal_log, worktrees
from tests.fixtures import git, two_clones


class RemovalLogTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.win, self.wsl, self.m = two_clones(self.tmp.name, self)
        home = os.path.join(self.tmp.name, "home")  # each test has its own state dir, so its own log
        patch = mock.patch.dict(os.environ, {"HOME": home, "USERPROFILE": home, "LOCALAPPDATA": home})
        patch.start()
        self.addCleanup(patch.stop)
        self.log = removal_log.log_path("windows")
        self.assertTrue(self.log)

    def new(self, branch="a"):
        return worktrees.new_worktree(self.m, "windows", "r", branch, start=None, path=None, detach=None)

    def cli(self, *argv, env=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch("stile.cli.detect", return_value="windows"), mock.patch("stile.cli.load", return_value=self.m), \
                mock.patch.dict(os.environ, {**{k: "" for k in removal_log.ENV_MARKERS}, **(env or {})}):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def records(self):
        return list(jsonlog.read(self.log))

    def test_remove_writes_intent_then_result_with_the_caller(self):
        r = self.new()
        tip = git("rev-parse", "a", cwd=self.win)
        code, out, _ = self.cli("worktree", "remove", r.path, "--delete-branch", "--json",
                                env={"HERDR_PANE_ID": "w1:p9", "CLAUDE_CODE_SESSION_ID": "sess-1"})
        self.assertEqual(code, 0, out)
        recs = self.records()
        wt = [x for x in recs if x["kind"] == "worktree"]
        self.assertEqual([x["phase"] for x in wt], ["intent", "result"])
        intent, result = wt
        self.assertEqual(intent["id"], result["id"])
        self.assertEqual(intent["path"], r.path)
        self.assertEqual((intent["repo"], intent["branch"], intent["placement"]), ("r", "a", "windows"))
        self.assertEqual(intent["head"], tip)
        self.assertTrue(intent["verdict"]["may_remove"])
        self.assertTrue(intent["flags"]["delete_branch"])
        self.assertFalse(intent["flags"]["force"])
        self.assertEqual(intent["caller"]["pid"], os.getpid())
        self.assertEqual(intent["caller"]["env"], {"CLAUDE_CODE_SESSION_ID": "sess-1", "HERDR_PANE_ID": "w1:p9"})
        self.assertIn("cwd", intent["caller"])
        self.assertLessEqual(len(intent["caller"]["chain"]), 4)
        self.assertEqual(result["outcome"], "removed")
        self.assertIsInstance(result["bytes_freed"], int)
        self.assertEqual([(x["phase"], x["outcome"]) for x in recs if x["kind"] == "branch" and x["phase"] == "result"],
                         [("result", "removed")])
        self.assertLess(intent["time"], result["time"] + 1)

    def test_intent_is_on_disk_before_the_delete_starts(self):
        r = self.new()
        seen = []
        from stile import worktree_state

        def spy(path):
            seen.append([x["phase"] for x in self.records()])
            raise OSError("disk says no")
        with mock.patch.object(worktree_state, "_delete_tree", spy):
            code, _, _ = self.cli("worktree", "remove", r.path, "--json")
        self.assertNotEqual(code, 0)
        self.assertEqual(seen, [["intent"]])
        last = self.records()[-1]
        self.assertEqual((last["phase"], last["outcome"]), ("result", "failed"))
        self.assertIn("disk says no", last["error"])

    def test_refused_removal_writes_nothing(self):
        r = self.new()
        Path(r.path, "dirty.txt").write_text("x")
        code, _, _ = self.cli("worktree", "remove", r.path, "--json")
        self.assertNotEqual(code, 0)
        self.assertEqual(self.records(), [])

    def test_unwritable_log_warns_on_stderr_and_still_removes(self):
        r = self.new()
        with mock.patch.object(jsonlog, "append", return_value=False):
            code, _, err = self.cli("worktree", "remove", r.path, "--json")
        self.assertEqual(code, 0)
        self.assertIn("removal log", err)
        self.assertFalse(os.path.exists(r.path))

    def test_removals_lists_and_filters(self):
        r = self.new()
        self.cli("worktree", "remove", r.path, "--json")
        code, out, _ = self.cli("worktree", "removals", "--json", "--since", "1h")
        self.assertEqual(code, 0)
        got = json.loads(out)["removals"]
        self.assertEqual([x["phase"] for x in got], ["intent", "result"])
        _, none, _ = self.cli("worktree", "removals", "--json", "--path", "no-such-thing")
        self.assertEqual(json.loads(none)["removals"], [])
        _, text, _ = self.cli("worktree", "removals")
        self.assertIn(r.path, text)

    def test_caller_chain_is_capped_at_four_levels_and_args_are_truncated(self):
        c = removal_log.caller({"INVOCATION_ID": "inv"})
        self.assertLessEqual(len(c["chain"]), 4)
        self.assertTrue(all(len(x["args"]) <= removal_log.ARGS_MAX for x in c["chain"]))
        self.assertEqual(c["env"], {"INVOCATION_ID": "inv"})


if __name__ == "__main__":
    unittest.main()
