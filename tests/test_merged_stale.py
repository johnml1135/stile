"""The `merged` fact (how HEAD reached the default branch) and the `stale` reason (idle past [lanes] stale_days)."""
import contextlib
import dataclasses
import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from stile import cli, machine, worktree_state as ws, worktrees
from stile.errors import Refused
from tests import fixtures
from tests.fixtures import git, two_clones
from tests.test_landing import LandingTest as _Landing


class MergedStaleTest(unittest.TestCase):
    new, commit, _commit, cli, codes = _Landing.new, _Landing.commit, _Landing._commit, _Landing.cli, _Landing.codes

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.win, self.wsl, self.m = two_clones(self.tmp.name, self)
        self.state_dir = os.path.join(self.tmp.name, "state")

    aged: dict = {}

    def state(self, path, *extra):
        self.reage()
        code, out = self.cli("worktree", "state", path, "--json", *extra)
        self.assertEqual(code, 0)
        return json.loads(out)["worktrees"][0]

    def with_lanes(self, **kw):
        self.m = dataclasses.replace(self.m, lanes=machine.LaneFacts(**kw))

    def reage(self):
        for path, days in self.aged.items():  # reading the state can refresh an index: age again before each read
            self.age(path, days)

    def age(self, path, days):
        """Make the worktree look quiet for `days`: its folder and git admin files get an old mtime."""
        self.aged = {**self.aged, path: days}
        old = time.time() - days * 86400
        admin = Path(path, ".git").read_text().split(":", 1)[1].strip()
        for n in (path, os.path.join(admin, "HEAD"), os.path.join(admin, "index"), os.path.join(admin, "logs", "HEAD")):
            if os.path.exists(n):
                os.utime(n, (old, old))

    # -- merged
    def test_merged_is_reported_without_asking_for_landing(self):
        r = self.new("a")
        w = self.state(r.path)
        self.assertEqual((w["merged"], w["landing"]), ("ancestor", None))

    def test_merged_ancestor_patch_id_squash_no(self):
        a = self.new("a")
        self.commit(a.path, "w.txt", "w\n")
        self.assertEqual(self.state(a.path)["merged"], "no")
        git("merge", "--no-ff", "-m", "merge a", "a", cwd=self.win)
        self.assertEqual(self.state(a.path)["merged"], "ancestor")

        s = self.new("s")
        self.commit(s.path, "s.txt", "s\n")
        self.commit(self.win, "s.txt", "s\n", msg="squash of s")
        self.assertEqual(self.state(s.path)["merged"], "squash")

        p = self.new("p")
        self.commit(p.path, "p.txt", "p\n")
        self.commit(self.win, "other.txt")
        git("checkout", "-q", "-b", "tmp", "p", cwd=self.win)
        git("rebase", "main", cwd=self.win)
        git("checkout", "-q", "main", cwd=self.win)
        git("merge", "--no-ff", "-m", "merge", "tmp", cwd=self.win)
        git("branch", "-D", "tmp", cwd=self.win)
        self.commit(self.win, "p.txt", "p changed after\n")
        self.assertEqual(self.state(p.path)["merged"], "patch-id")

    def test_partial_squash_is_no_not_squash(self):
        r = self.new("a")
        self.commit(r.path, "one.txt", "1\n")
        self.commit(r.path, "two.txt", "2\n")
        self.commit(self.win, "one.txt", "1\n", msg="partial squash")  # main took only the first file
        self.assertEqual(self.state(r.path)["merged"], "no")

    def test_a_whitespace_only_variant_is_not_patch_id(self):
        r = self.new("a")
        self.commit(r.path, "py.txt", "if x:\n    B\n")
        self.commit(self.win, "py.txt", "if x:\nB\n", msg="main holds the unindented lines")  # same patch but for indentation
        w = self.state(r.path)
        self.assertEqual(w["merged"], "no")
        code, out = self.cli("worktree", "state", r.path, "--action", "remove-branch", "--json")
        self.assertEqual([b["code"] for b in json.loads(out)["worktrees"][0]["verdict"]["blockers"]], ["branch-unmerged"])

    def test_reading_the_state_does_not_refresh_the_index_or_reset_the_idle_clock(self):
        r = self.new("a")
        admin = Path(r.path, ".git").read_text().split(":", 1)[1].strip()
        index = os.path.join(admin, "index")
        Path(r.path, "a.txt").touch()  # stat-dirty: a plain `git status` would rewrite the index
        old = time.time() - 30 * 86400
        os.utime(index, (old, old))
        self.state(r.path)
        self.assertEqual(int(os.stat(index).st_mtime), int(old))

    def test_unknown_when_the_branch_is_too_far_from_the_base_to_compare(self):
        r = self.new("a")
        self.commit(r.path, "w.txt", "w\n")
        self.commit(self.win, "other.txt")
        git("checkout", "-q", "-b", "tmp", "a", cwd=self.win)
        git("rebase", "main", cwd=self.win)
        git("checkout", "-q", "main", cwd=self.win)
        git("merge", "--no-ff", "-m", "merge", "tmp", cwd=self.win)
        self.commit(self.win, "w.txt", "w later\n")
        self.assertEqual(self.state(r.path)["merged"], "patch-id")
        with mock.patch.object(ws, "CHERRY_MAX_BASE", 1):
            self.assertEqual(self.state(r.path)["merged"], "unknown")

    def test_a_landed_answer_is_cached_between_runs_by_head_and_base(self):
        r = self.new("a")
        self.commit(r.path, "w.txt", "w\n")
        self.commit(self.win, "w.txt", "w\n", msg="squash of a")
        cache = os.path.join(self.state_dir, "landed.json")
        first = ws.Survey(self.m, "windows", merged=True, cache_path=cache)
        self.assertEqual(first.state(r.path).merged, "squash")
        first.cache.save()  # normally written when the process exits
        with mock.patch.object(ws.Survey, "_measure", side_effect=AssertionError("asked git again")):
            sv2 = ws.Survey(self.m, "windows", merged=True, cache_path=cache)
            self.assertEqual(sv2.state(r.path).merged, "squash")
        self.assertEqual(len(json.loads(Path(cache).read_text())["entries"]), 1)
        self.commit(self.win, "later.txt")  # the base moved: a new key, asked again
        self.assertEqual(ws.Survey(self.m, "windows", merged=True, cache_path=cache).state(r.path).merged, "squash")

    # -- stale
    def test_stale_needs_a_configured_limit_and_a_quiet_worktree(self):
        r = self.new("a")
        self.age(r.path, 30)
        self.assertIsNone(self.state(r.path)["stale"])  # no limit configured
        self.with_lanes(stale_days=14.0)
        w = self.state(r.path)
        self.assertRegex(w["stale"], r"^idle 30\.\d days \(limit 14\)$")
        fresh = self.new("b")
        self.assertIsNone(self.state(fresh.path)["stale"])
        self.assertIsNone(self.state(self.win)["stale"])  # the main checkout is never stale

    def test_per_repo_limit_overrides_and_zero_exempts(self):
        r = self.new("a")
        self.age(r.path, 30)
        self.with_lanes(stale_days=14.0, repo_stale_days=(("r", 60.0),))
        self.assertIsNone(self.state(r.path)["stale"])
        self.with_lanes(stale_days=14.0, repo_stale_days=(("r", 20.0),))
        self.assertIsNotNone(self.state(r.path)["stale"])
        self.with_lanes(stale_days=14.0, repo_stale_days=(("r", 0.0),))
        self.assertIsNone(self.state(r.path)["stale"])

    def test_stale_worktree_with_unique_work_is_not_removable_without_rescue(self):
        self.with_lanes(stale_days=14.0)
        r = self.new("a")
        self.commit(r.path, "w.txt", "w\n")
        self.age(r.path, 30)
        w = self.state(r.path)
        self.assertEqual((w["merged"], self.codes(w)), ("no", ["stale-unrescued"]))
        self.reage()
        st = ws.Survey(self.m, "windows").state(r.path)
        v = ws.verdict(st, force=True)  # force never skips it
        self.assertEqual([b.code for b in v.blockers], ["stale-unrescued"])
        self.reage()
        with self.assertRaises(Refused):
            worktrees.remove_worktree(self.m, "windows", r.path, force=True)
        self.assertTrue(os.path.isdir(r.path))

    def test_removing_it_with_rescue_saves_the_head_first(self):
        self.with_lanes(stale_days=14.0)
        r = self.new("a")
        self.commit(r.path, "w.txt", "w\n")
        head = git("rev-parse", "HEAD", cwd=r.path)
        self.age(r.path, 30)
        self.reage()
        out = worktrees.remove_worktree(self.m, "windows", r.path, force=False, rescue=True)
        self.assertFalse(os.path.isdir(r.path))
        refs = git("for-each-ref", "--format=%(objectname) %(refname)", "refs/stile/rescue", cwd=self.win).split("\n")
        self.assertEqual(len(refs), 1)
        self.assertEqual(refs[0].split()[0], head)
        self.assertEqual(out["rescued"], refs[0].split()[1])

    def test_stale_but_landed_needs_no_rescue(self):
        self.with_lanes(stale_days=14.0)
        r = self.new("a")
        self.commit(r.path, "w.txt", "w\n")
        self.commit(self.win, "w.txt", "w\n", msg="squash of a")
        self.age(r.path, 30)
        w = self.state(r.path)
        self.assertEqual((w["merged"], w["verdict"]["may_remove"]), ("squash", True))

    def test_state_deep_defers_its_pull_request_lookups_while_load_is_high_and_records_why(self):
        self.with_lanes(stale_days=14.0)
        r = self.new("a")
        self.commit(r.path, "w.txt", "w\n")
        self.age(r.path, 30)
        self.reage()
        with mock.patch.object(ws, "_pr_merged", return_value=True) as pr, \
                mock.patch("stile.admit.scan_deferral", return_value="load 99 is above the admit load limit 50"):
            code, out = self.cli("worktree", "state", r.path, "--json", "--deep")
            self.assertEqual(code, 0)
            pr.assert_not_called()
            self.assertIn("above the admit load limit", json.loads(out)["deep_deferred"])
        with mock.patch.object(ws, "_pr_merged", return_value=True) as pr, mock.patch("stile.admit.scan_deferral", return_value=None):
            code, out = self.cli("worktree", "state", r.path, "--json", "--deep")
            self.assertNotIn("deep_deferred", json.loads(out))
            pr.assert_called()

    def test_remove_with_deep_sees_a_merged_pull_request_so_a_stale_worktree_needs_no_rescue(self):
        self.with_lanes(stale_days=14.0)
        r = self.new("a")
        self.commit(r.path, "w.txt", "w\n")  # landed only through a PR that conflicted with later work: no tree or patch match
        self.age(r.path, 30)
        self.reage()
        with mock.patch.object(ws, "_pr_merged", return_value=True):
            self.assertEqual(self.state(r.path, "--deep")["merged"], "squash")
            with self.assertRaises(Refused):  # without --deep the removal survey cannot see the PR
                worktrees.remove_worktree(self.m, "windows", r.path, force=False)
            self.reage()
            worktrees.remove_worktree(self.m, "windows", r.path, force=False, deep=True)
        self.assertFalse(os.path.isdir(r.path))

    def test_not_stale_unique_work_is_removable_as_before(self):
        self.with_lanes(stale_days=14.0)
        r = self.new("a")
        self.commit(r.path, "w.txt", "w\n")
        self.assertTrue(self.state(r.path)["verdict"]["may_remove"])


if __name__ == "__main__":
    unittest.main()
