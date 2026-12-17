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
                                env={"HERDR_PANE_ID": "w1:p9", "CLAUDE_CODE_SESSION_ID": "sess-1",
                                     "ANTIGRAVITY_CONVERSATION_ID": "conv-1"})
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
        self.assertEqual(intent["caller"]["env"], {"CLAUDE_CODE_SESSION_ID": "sess-1",
                                                   "ANTIGRAVITY_CONVERSATION_ID": "conv-1", "HERDR_PANE_ID": "w1:p9"})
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

    def test_redact_masks_flags_pairs_bearer_and_url_credentials(self):
        r = removal_log._redact
        self.assertEqual(r("tool --password hunter2 --x"), "tool --password=*** --x")
        self.assertEqual(r("tool --token=abc123 go"), "tool --token=*** go")
        self.assertEqual(r("tool --api-key k1 go"), "tool --api-key=*** go")
        self.assertEqual(r("TOKEN=abc cmd"), "TOKEN=*** cmd")
        self.assertEqual(r("db_password=p cmd"), "db_password=*** cmd")
        self.assertEqual(r('curl -H "Authorization: Bearer abc.def" u'), 'curl -H "Authorization: ***" u')
        self.assertEqual(r("fatal: https://me:pw@host.example/r.git"), "fatal: https://***@host.example/r.git")
        self.assertEqual(r("stile worktree remove /p --force"), "stile worktree remove /p --force")
        for secret in ("hunter2", "abc123", "k1", "abc", "pw"):
            self.assertNotIn(secret, r(f"--password {secret} --token={secret} KEY={secret} https://u:{secret}@h"))

    def test_redact_quoted_values_colon_forms_and_short_flags(self):
        r = removal_log._redact
        self.assertEqual(r("tool --password 'a b' go"), "tool --password=*** go")
        self.assertEqual(r('tool --token "x y" go'), "tool --token=*** go")
        self.assertEqual(r('TOKEN="a b" cmd'), "TOKEN=*** cmd")
        self.assertEqual(r('curl -H "Authorization: Basic dXNlcjpwdw==" u'), 'curl -H "Authorization: ***" u')
        self.assertEqual(r('curl -H "X-Auth: sekrit" u'), 'curl -H "X-Auth: ***" u')
        self.assertEqual(r("TOKEN: abc"), "TOKEN: ***")
        self.assertEqual(r("token: x"), "token: ***")
        self.assertEqual(r("db -p hunter2 go"), "db -p *** go")
        self.assertEqual(r("db -phunter2 go"), "db -p *** go")
        self.assertEqual(r("db --pass hunter2 go"), "db --pass=*** go")
        self.assertEqual(r("see https://host/x and C:\\dir"), "see https://host/x and C:\\dir")
        for secret in ("a b", "x y", "dXNlcjpwdw", "sekrit", "hunter2"):
            self.assertNotIn(secret, r(f"--password '{secret}' -p{secret.split()[0]} X-Auth: {secret}"))

    def test_the_writer_redacts_every_field_and_the_file_is_private(self):
        rec = removal_log.Record("windows", "worktree", {"path": "/p", "error": "https://u:s3cret@h/x"})
        rec.caller = {"chain": [{"args": "x --password s3cret"}]}
        rec.begin()
        rec.finish("failed", error="remote https://a:b@h token=zzz")
        text = Path(self.log).read_text()
        for secret in ("s3cret", "a:b@", "zzz"):
            self.assertNotIn(secret, text)
        if os.name == "posix":
            self.assertEqual(os.stat(self.log).st_mode & 0o777, 0o600)

    def test_windows_chain_comes_from_the_snapshot_without_args(self):
        procs = {10: (9, "a.exe"), 9: (8, "b.exe"), 8: (7, "c.exe"), 7: (6, "d.exe"), 6: (5, "e.exe")}
        with mock.patch.object(os, "getppid", return_value=10):
            c = removal_log.caller({}, windows_procs=procs)
        self.assertEqual([x["comm"] for x in c["chain"]], ["a.exe", "b.exe", "c.exe", "d.exe"])
        self.assertTrue(all(x["args"] == "" for x in c["chain"]))
        self.assertEqual(removal_log._chain_windows({1: (2, "x"), 2: (1, "y")}, 1)[-1]["comm"], "y")  # a cycle ends

    def test_rotation_keeps_the_log_readable_across_files(self):
        with mock.patch.object(jsonlog, "MAX_BYTES", 1), mock.patch.object(jsonlog, "append", wraps=jsonlog.append) as ap:
            for i in range(3):
                removal_log.Record("windows", "branch", {"path": f"/p{i}"}).begin()
        self.assertTrue(ap.called)
        got = [x for x in jsonlog.read(self.log)]
        self.assertTrue(os.path.exists(self.log + ".1") or len(got) == 3)

    def test_twin_ref_removal_is_recorded(self):
        from stile import twin
        sha = git("rev-parse", "main", cwd=self.win)
        git("update-ref", twin.twin_ref(sha), sha, cwd=self.win)
        twin._remove_local(self.m, "windows", self.m.repo("r"), sha)
        recs = [x for x in self.records() if x["kind"] == "twin-ref"]
        self.assertEqual([(x["phase"], x.get("outcome")) for x in recs], [("intent", None), ("result", "removed")])
        self.assertEqual(recs[0]["head"], sha)

    def test_interrupt_during_the_size_scan_is_not_started_and_the_tree_is_put_back(self):
        from stile import worktree_state
        r = self.new()
        with mock.patch.object(removal_log, "tree_bytes", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            worktree_state.remove(self.m, "windows", r.path)
        last = self.records()[-1]
        self.assertEqual((last["phase"], last["outcome"]), ("result", "not-removed"))
        self.assertTrue(os.path.isdir(r.path))


if __name__ == "__main__":
    unittest.main()
