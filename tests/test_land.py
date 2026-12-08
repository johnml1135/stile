import dataclasses
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from stile import cli, land
from stile.errors import Refused, Usage
from stile.machine import RepoFacts
from tests.fixtures import git, two_clones


def _commit(clone, name, text="x\n"):
    Path(clone, name).write_text(text)
    git("add", name, cwd=clone)
    git("commit", "-m", name, cwd=clone)
    return git("rev-parse", "HEAD", cwd=clone)


class LandTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.win, self.wsl, self.m = two_clones(self.tmp.name, self)
        self.repo = dataclasses.replace(self.m.repos[0], merge="windows")
        self.old = git("rev-parse", "main", cwd=self.win)
        git("checkout", "-b", "feat/x", cwd=self.win)
        self.new = _commit(self.win, "f.txt")
        git("checkout", "main", cwd=self.win)

    def main(self, clone=None):
        return git("rev-parse", "refs/heads/main", cwd=clone or self.win)

    def land(self, branch="feat/x", p="windows", repo=None, dry_run=False):
        return land.land(self.m, p, repo or self.repo, branch, dry_run=dry_run)

    def test_pr_repo_refused(self):
        with self.assertRaisesRegex(Refused, "pull requests on GitHub"):
            self.land(repo=dataclasses.replace(self.repo, merge="pr"))

    def test_wrong_placement_refused(self):
        with self.assertRaisesRegex(Refused, "lands on windows; run `stile land` there"):
            self.land(p="wsl")

    def test_not_fast_forward_refused(self):
        _commit(self.win, "m.txt")
        with self.assertRaisesRegex(Refused, r"1 commit\(s\) behind main at [0-9a-f]{9} .*rebase onto [0-9a-f]{9}"):
            self.land()

    def test_dirty_root_on_main_refused(self):
        Path(self.win, "a.txt").write_text("dirty\n")
        with self.assertRaisesRegex(Refused, "root checkout has changes"):
            self.land()
        self.assertEqual(self.main(), self.old)

    def test_detached_cas_moves_main(self):
        git("checkout", "--detach", cwd=self.win)
        r = self.land()
        self.assertTrue(r.moved)
        self.assertEqual((r.old, r.new), (self.old, self.new))
        self.assertEqual(self.main(), self.new)

    def test_lost_race_exits_1(self):
        git("checkout", "--detach", cwd=self.win)
        git("checkout", "-b", "other", self.old, cwd=self.win)
        other = _commit(self.win, "o.txt")
        git("checkout", "--detach", cwd=self.win)

        def hook():
            git("update-ref", "refs/heads/main", other, self.old, cwd=self.win)
        with mock.patch.object(land, "_before_update", hook):
            with self.assertRaisesRegex(Refused, "main moved; run again") as cm:
                self.land()
        self.assertEqual(cm.exception.exit_code, 1)
        self.assertEqual(self.main(), other)

    def test_clean_root_on_main_uses_merge_ff_only(self):
        r = self.land()
        self.assertTrue(r.moved)
        self.assertEqual(self.main(), self.new)
        self.assertTrue(Path(self.win, "f.txt").exists())
        self.assertEqual(git("status", "--porcelain", cwd=self.win), "")

    def test_other_slash_branch_fetches_first(self):
        repo = dataclasses.replace(self.repo, merge="wsl")
        git("checkout", "-b", "feat/z", "main", cwd=self.win)
        y = _commit(self.win, "y.txt")
        git("checkout", "main", cwd=self.win)
        with mock.patch.object(RepoFacts, "bridge_url", lambda s, m, served_by: self.win):
            r = self.land("windows/feat/z", p="wsl", repo=repo)
        self.assertEqual(r.source_ref, "refs/remotes/windows/feat/z")
        self.assertEqual(r.new, y)
        self.assertEqual(self.main(self.wsl), y)

    def test_same_sha_moved_false(self):
        r = self.land("main")
        self.assertFalse(r.moved)
        self.assertEqual(r.old, r.new)

    def test_dry_run_reports_old_new_and_writes_nothing(self):
        r = self.land("refs/heads/feat/x", dry_run=True)
        self.assertFalse(r.moved)
        self.assertEqual((r.old, r.new), (self.old, self.new))
        self.assertEqual(self.main(), self.old)
        self.assertFalse(Path(self.win, "f.txt").exists())

    def test_never_pushes(self):
        origin = str(Path(self.tmp.name, "origin.git"))
        before = git("for-each-ref", cwd=origin)
        self.land()
        self.land("main")
        self.assertEqual(git("for-each-ref", cwd=origin), before)

    def test_bad_source_is_usage(self):
        for bad in ("refs/tags/v1", "refs/remotes/wsl/x", ""):
            with self.assertRaises(Usage):
                self.land(bad)

    def test_registered(self):
        self.assertIn("land", cli.COMMANDS)
        self.assertIn("land", cli.COMMAND_MODULES)

    def _linked_on_main(self):
        git("checkout", "--detach", cwd=self.win)
        wt = str(Path(self.tmp.name, "linked"))
        git("worktree", "add", wt, "main", cwd=self.win)
        return wt

    def test_linked_worktree_on_main_refused_and_untouched(self):
        wt = self._linked_on_main()
        files = sorted(p.name for p in Path(wt).iterdir())
        with self.assertRaises(Refused) as cm:
            self.land()
        self.assertIn(Path(wt).name, str(cm.exception))
        self.assertEqual(cm.exception.exit_code, 1)
        self.assertEqual(self.main(), self.old)
        self.assertEqual(git("rev-parse", "HEAD", cwd=wt), self.old)
        self.assertEqual(sorted(p.name for p in Path(wt).iterdir()), files)
        self.assertEqual(git("status", "--porcelain", cwd=wt), "")

    def test_dry_run_on_dirty_root_reports(self):
        Path(self.win, "a.txt").write_text("dirty\n")
        r = self.land(dry_run=True)
        self.assertEqual((r.old, r.new, r.moved), (self.old, self.new, False))
        self.assertEqual(self.main(), self.old)
        self.assertEqual(Path(self.win, "a.txt").read_text(), "dirty\n")
        self.assertFalse(Path(self.win, "f.txt").exists())

    def test_dry_run_reports_linked_worktree_refusal(self):
        self._linked_on_main()
        with self.assertRaises(Refused):
            self.land(dry_run=True)
        self.assertEqual(self.main(), self.old)
