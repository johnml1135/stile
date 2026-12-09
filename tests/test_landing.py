"""Landing facts: how a worktree's HEAD landed in a base, and the remove-branch verdict built on them."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from stile import cli, worktree_state as ws, worktrees
from tests.fixtures import git, two_clones


class LandingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.win, self.wsl, self.m = two_clones(self.tmp.name, self)

    def new(self, branch):
        return worktrees.new_worktree(self.m, "windows", "r", branch, start=None, path=None, detach=None)

    def commit(self, cwd, name, text="x\n"):
        Path(cwd, name).write_text(text)
        git("add", ".", cwd=cwd)
        git("commit", "-m", name, cwd=cwd)

    def cli(self, *argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), mock.patch("stile.cli.detect", return_value="windows"), \
                mock.patch("stile.cli.load", return_value=self.m):
            code = cli.main(list(argv))
        return code, buf.getvalue()

    def row(self, path, *extra):
        code, out = self.cli("worktree", "state", path, "--action", "remove-branch", "--json", *extra)
        self.assertEqual(code, 0)
        return json.loads(out)["worktrees"][0]

    def codes(self, row):
        return [b["code"] for b in row["verdict"]["blockers"]]

    def test_no_landing_unless_asked(self):
        r = self.new("a")
        code, out = self.cli("worktree", "state", r.path, "--json")
        w = json.loads(out)["worktrees"][0]
        self.assertEqual((w["landing"], w["verdict"]["may_remove"]), (None, True))

    def test_fresh_branch_at_base_may_go_with_its_branch(self):
        r = self.new("a")
        w = self.row(r.path)
        self.assertEqual((w["landing"], w["landing_base"]), ("at-base", "refs/heads/main"))
        self.assertTrue(w["verdict"]["may_remove"])

    def test_ancestor_merged(self):
        r = self.new("a")
        self.commit(r.path, "w.txt")
        git("merge", "--no-ff", "-m", "merge a", "a", cwd=self.win)
        w = self.row(r.path)
        self.assertEqual(w["landing"], "merged")
        self.assertTrue(w["verdict"]["may_remove"])

    def test_squash_merged(self):
        r = self.new("a")
        self.commit(r.path, "w.txt", "w\n")
        self.commit(self.win, "w.txt", "w\n")
        self.assertEqual(self.row(r.path)["landing"], "squash-merged")

    def test_rebased_then_merged_is_patch_merged(self):
        r = self.new("a")
        self.commit(r.path, "w.txt", "w\n")
        self.commit(self.win, "other.txt")  # main moves on, so a rebase gives new shas
        git("checkout", "-q", "-b", "tmp", "a", cwd=self.win)
        git("rebase", "main", cwd=self.win)
        git("checkout", "-q", "main", cwd=self.win)
        self.commit(self.win, "later.txt")  # a later change on the same path, so the trees differ from the branch's
        git("merge", "--no-ff", "-m", "merge", "tmp", cwd=self.win)
        git("branch", "-D", "tmp", cwd=self.win)
        self.commit(self.win, "w.txt", "w changed after\n")  # content no longer matches either: only the patch id does
        w = self.row(r.path)
        self.assertEqual(w["landing"], "patch-merged")
        self.assertTrue(w["verdict"]["may_remove"])

    def test_unmerged_with_unique_commits_is_refused_and_force_does_not_override(self):
        r = self.new("a")
        self.commit(r.path, "w.txt")
        w = self.row(r.path)
        self.assertEqual((w["landing"], w["landing_unique"]), ("unmerged", 1))
        self.assertEqual(self.codes(w), ["branch-unmerged"])
        sv = ws.Survey(self.m, "windows", landing=True)
        v = ws.verdict(sv.state(r.path), "remove-branch", force=True)
        self.assertEqual([b.code for b in v.blockers], ["branch-unmerged"])
        code, out = self.cli("worktree", "state", r.path, "--json")  # plain remove stays allowed
        self.assertTrue(json.loads(out)["worktrees"][0]["verdict"]["may_remove"])

    def test_delete_branch_keeps_unique_commits_but_removes_the_worktree(self):
        r = self.new("a")
        self.commit(r.path, "w.txt")
        code, out = self.cli("worktree", "remove", r.path, "--delete-branch", "--json")
        d = json.loads(out)
        self.assertEqual(d["branch_kept"], "a")
        self.assertFalse(os.path.exists(r.path))
        git("rev-parse", "--verify", "refs/heads/a", cwd=self.win)

    def test_delete_branch_deletes_rebased_merged_branch(self):
        r = self.new("a")
        self.commit(r.path, "w.txt", "w\n")
        self.commit(self.win, "other.txt")
        git("cherry-pick", "a", cwd=self.win)
        code, out = self.cli("worktree", "remove", r.path, "--delete-branch", "--json")
        self.assertEqual(json.loads(out)["branch_deleted"], "a")
        self.assertEqual(git("branch", "--list", "a", cwd=self.win), "")

    def test_branch_checked_out_elsewhere_is_refused(self):
        r = self.new("a")
        other = os.path.join(self.tmp.name, "windows", "dup")
        git("worktree", "add", "--force", other, "a", cwd=self.win)
        w = self.row(r.path)
        self.assertEqual(self.codes(w), ["branch-elsewhere"])

    def test_default_branch_is_refused(self):
        w = self.row(self.win)
        self.assertIn("default-branch", self.codes(w))

    def test_base_option_changes_the_answer(self):
        r = self.new("a")
        self.commit(r.path, "w.txt")
        git("branch", "release", "a", cwd=self.win)
        w = self.row(r.path, "--base", "release")
        self.assertEqual((w["landing"], w["landing_base"]), ("at-base", "release"))
        self.assertEqual(self.row(r.path, "--base", "nope")["landing"], None)
        self.assertEqual(self.codes(self.row(r.path, "--base", "nope")), ["unknown-landing"])

    def test_closed_merged_pr_counts_only_when_deep_and_head_matches(self):
        r = self.new("a")
        self.commit(r.path, "w.txt")
        self.assertEqual(self.row(r.path)["landing"], "unmerged")
        with mock.patch.object(ws, "_pr_merged", return_value=True) as pr:
            self.assertEqual(self.row(r.path)["landing"], "unmerged")
            pr.assert_not_called()
            self.assertEqual(self.row(r.path, "--deep")["landing"], "pr-merged")

    def test_pr_lookup_without_gh_is_just_false(self):
        with mock.patch.object(ws.shutil, "which", return_value=None):
            self.assertFalse(ws._pr_merged(self.win, "a", "0" * 40))

    def test_landing_is_cached_by_head_and_base(self):
        r = self.new("a")
        self.commit(r.path, "w.txt")
        sv = ws.Survey(self.m, "windows", landing=True)
        sv.state(r.path)
        with mock.patch.object(ws, "_git", wraps=ws._git) as g:
            sv.state(r.path)
            self.assertNotIn("merge-tree", [c.args[4] for c in g.call_args_list if len(c.args) > 4])
            self.assertNotIn("cherry", [c.args[4] for c in g.call_args_list if len(c.args) > 4])
