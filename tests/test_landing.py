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
from tests import fixtures
from tests.fixtures import git, two_clones


class LandingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.win, self.wsl, self.m = two_clones(self.tmp.name, self)

    def new(self, branch):
        return worktrees.new_worktree(self.m, "windows", "r", branch, start=None, path=None, detach=None)

    _tick = 0

    def commit(self, cwd, name, text="x\n", msg=None):
        Path(cwd, name).write_text(text)
        git("add", ".", cwd=cwd)
        self._commit(cwd, msg or name)

    def _commit(self, cwd, msg, *extra):
        import subprocess
        LandingTest._tick += 1  # distinct dates: two commits with equal trees must not collapse to one sha
        d = f"2030-01-01T00:00:{LandingTest._tick % 60:02d}+0000"
        env = {**os.environ, **fixtures._GIT_ENV, "GIT_AUTHOR_DATE": d, "GIT_COMMITTER_DATE": d}
        subprocess.run([fixtures.GIT, "commit", "-q", *extra, "-m", msg], cwd=cwd, env=env, check=True, capture_output=True)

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
        self.commit(self.win, "w.txt", "w\n", msg="squash of a")
        self.assertEqual(self.row(r.path)["landing"], "squash-merged")

    def test_multi_commit_squash(self):
        r = self.new("a")
        self.commit(r.path, "one.txt", "1\n")
        self.commit(r.path, "two.txt", "2\n")
        self.commit(r.path, "one.txt", "1b\n")
        Path(self.win, "one.txt").write_text("1b\n")
        Path(self.win, "two.txt").write_text("2\n")
        git("add", ".", cwd=self.win)
        self.commit(self.win, "z.txt", "z\n", msg="squash of a")
        w = self.row(r.path)
        self.assertEqual((w["landing"], w["landing_unique"]), ("squash-merged", 3))

    def test_net_zero_branch_counts_as_squash_merged(self):
        r = self.new("a")
        self.commit(r.path, "w.txt", "w\n")
        git("rm", "-q", "w.txt", cwd=r.path)
        self.commit(r.path, "gone.txt", "g\n")
        git("rm", "-q", "gone.txt", cwd=r.path)
        git("commit", "-q", "-m", "revert", cwd=r.path)
        self.assertEqual(self.row(r.path)["landing"], "squash-merged")

    def test_evil_merge_commit_is_not_patch_merged(self):
        r = self.new("a")
        self.commit(r.path, "a1.txt", "a\n")
        self.commit(self.win, "old.txt")
        old = git("rev-parse", "main", cwd=self.win)
        self.commit(self.win, "a1.txt", "a\n", msg="squash of a")  # main squash-merges the branch's one commit
        git("merge", "--no-commit", "--no-ff", old, cwd=r.path)  # the branch merges an ancestor of main ...
        Path(r.path, "secret.txt").write_text("secret\n")  # ... and hides content in the merge commit
        git("add", ".", cwd=r.path)
        self._commit(r.path, "merge")
        self.assertEqual(git("rev-list", "--merges", "--count", "main..a", cwd=self.win), "1")
        w = self.row(r.path)
        self.assertEqual((w["landing"], self.codes(w)), ("unpushed", ["branch-unmerged"]))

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
        self.assertEqual((w["landing"], w["landing_unique"]), ("unpushed", 1))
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
        self.assertEqual(self.row(r.path)["landing"], "unpushed")
        with mock.patch.object(ws, "_pr_merged", return_value=True) as pr:
            self.assertEqual(self.row(r.path)["landing"], "unpushed")
            pr.assert_not_called()
            self.assertEqual(self.row(r.path, "--deep")["landing"], "pr-merged")
            self.assertEqual(pr.call_args.args[1:4], ("a", self.row(r.path)["head"], "main"))  # then the per-run gh cache

    def test_pr_lookup_without_gh_is_just_false(self):
        with mock.patch.object(ws.shutil, "which", return_value=None):
            self.assertFalse(ws._pr_merged(self.win, "a", "0" * 40, "main"))

    def test_landing_is_cached_by_head_and_base(self):
        r = self.new("a")
        self.commit(r.path, "w.txt")
        sv = ws.Survey(self.m, "windows", landing=True)
        sv.state(r.path)
        with mock.patch.object(ws, "_git", wraps=ws._git) as g:
            sv.state(r.path)
            self.assertNotIn("merge-tree", [c.args[4] for c in g.call_args_list if len(c.args) > 4])
            self.assertNotIn("cherry", [c.args[4] for c in g.call_args_list if len(c.args) > 4])

    def test_pr_merged_requires_base_branch_and_same_repo(self):
        def gh(rows):
            return mock.Mock(returncode=0, stdout=json.dumps(rows))
        ok = {"headRefOid": "h", "baseRefName": "main", "isCrossRepository": False}
        with mock.patch.object(ws.shutil, "which", return_value="gh"):
            for row, want in ((ok, True), ({**ok, "baseRefName": "release"}, False),
                              ({**ok, "isCrossRepository": True}, False), ({**ok, "headRefOid": "x"}, False)):
                with mock.patch.object(ws.subprocess, "run", return_value=gh([row])):
                    self.assertEqual(ws._pr_merged(self.win, "a", "h", "main"), want)

    def test_gh_is_asked_once_per_repo_and_still_matches_branch_head_and_base(self):
        rows = [{"headRefName": "a", "headRefOid": "h1", "baseRefName": "main", "isCrossRepository": False},
                {"headRefName": "b", "headRefOid": "h2", "baseRefName": "main", "isCrossRepository": False}]
        cache = {}
        with mock.patch.object(ws.shutil, "which", return_value="gh"), mock.patch.object(
                ws.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=json.dumps(rows))) as run:
            self.assertTrue(ws._pr_merged(self.win, "a", "h1", "main", cache))
            self.assertTrue(ws._pr_merged(self.win, "b", "h2", "main", cache))
            self.assertFalse(ws._pr_merged(self.win, "a", "h2", "main", cache))  # another branch's commit
            self.assertFalse(ws._pr_merged(self.win, "a", "h1", "release", cache))
            self.assertFalse(ws._pr_merged(self.win, "c", "h1", "main", cache))
            self.assertEqual(run.call_count, 1)

    def test_a_cut_off_gh_list_falls_back_to_asking_about_the_branch(self):
        full = [{"headRefName": f"x{i}", "headRefOid": "h", "baseRefName": "main", "isCrossRepository": False}
                for i in range(ws.GH_PR_LIMIT)]
        mine = [{"headRefOid": "h9", "baseRefName": "main", "isCrossRepository": False}]
        answers = iter([mock.Mock(returncode=0, stdout=json.dumps(full)), mock.Mock(returncode=0, stdout=json.dumps(mine))])
        with mock.patch.object(ws.shutil, "which", return_value="gh"), mock.patch.object(
                ws.subprocess, "run", side_effect=lambda *a, **k: next(answers)):
            self.assertTrue(ws._pr_merged(self.win, "old", "h9", "main", {}))

    def test_patch_ids_are_computed_once_per_commit_and_kept_between_runs(self):
        r = self.new("a")
        self.commit(r.path, "w.txt", "w\n")
        path = os.path.join(self.tmp.name, "patchids.json")
        cache = ws.PatchIdCache(path)
        first = ws._patch_ids(self.m, "windows", r.path, "main..a", cache)
        self.assertEqual(len(first), 1)
        cache.save()
        with mock.patch.object(ws.gitx, "run_git", wraps=ws.gitx.run_git) as g:
            again = ws._patch_ids(self.m, "windows", r.path, "main..a", ws.PatchIdCache(path))
        self.assertEqual(again, first)
        self.assertNotIn("log", [c.args[3] for c in g.call_args_list])  # only rev-list ran: no diff was recomputed

    def test_cache_files_are_versioned_and_a_wrong_or_missing_version_is_dropped(self):
        for cls, name, val in ((ws.PatchIdCache, "p.json", "abc"), (ws.LandedCache, "l.json", ["merged", 0])):
            path = os.path.join(self.tmp.name, name)
            for body in ({"k": val}, {"version": ws.CACHE_VERSION + 1, "entries": {"k": val}}):
                Path(path).write_text(json.dumps(body))
                self.assertEqual(cls(path).data, {})
            Path(path).write_text(json.dumps({"version": ws.CACHE_VERSION, "entries": {"k": val}}))
            self.assertEqual(cls(path).data, {"k": val})

    def test_too_big_marker_lapses_after_a_week_or_a_new_git(self):
        cache = ws.PatchIdCache(None, lambda: "git 2.50")
        cache.put("c1", ws.TOO_BIG)
        self.assertEqual(cache.get("c1"), ws.TOO_BIG)
        cache.git_version = lambda: "git 2.51"
        self.assertIsNone(cache.get("c1"))
        cache.git_version = lambda: "git 2.50"
        with mock.patch.object(ws.time, "time", return_value=ws.time.time() + 8 * 86400):
            self.assertIsNone(cache.get("c1"))

    def test_saves_merge_with_what_another_run_wrote(self):
        path = os.path.join(self.tmp.name, "patchids.json")
        a, b = ws.PatchIdCache(path), ws.PatchIdCache(path)
        a.put("c1", "p1")
        a.save()
        b.put("c2", "p2")
        b.save()
        self.assertEqual(ws.PatchIdCache(path).data, {"c1": "p1", "c2": "p2"})
        with mock.patch.object(ws.time, "monotonic", return_value=ws.time.monotonic() + ws.SAVE_EVERY_S + 1):
            a.put("c3", "p3")  # a long run saves on its own, before exit
        self.assertIn("c3", ws.PatchIdCache(path).data)

    def test_past_the_hard_deadline_no_git_call_starts(self):
        r = self.new("a")
        self.commit(r.path, "w.txt")
        ws.Survey(self.m, "windows", budget_s=-ws.GRACE_S - 1)
        try:
            self.assertIsNone(ws._git(self.m, "windows", r.path, "status"))
            self.assertIsNone(ws._git_timeout())
        finally:
            ws.Survey(self.m, "windows")  # clears the deadline

    def test_no_base_resolves_each_repos_default_branch_even_when_it_is_master(self):
        r = self.new("a")
        git("branch", "-m", "main", "master", cwd=self.win)
        git("push", "-q", "origin", "master", cwd=self.win)
        git("symbolic-ref", "HEAD", "refs/heads/master", cwd=os.path.join(self.tmp.name, "origin.git"))
        git("push", "-q", "origin", "--delete", "main", cwd=self.win)
        git("fetch", "-q", "--prune", "origin", cwd=self.win)
        sv = ws.Survey(self.m, "windows", landing=True)
        f = self.m.repos[0]
        self.assertEqual(sv.default_branch(f), "master")
        st = sv.state(r.path)
        self.assertEqual((st.landing, st.landing_base), ("at-base", "refs/heads/master"))

    def test_a_repo_with_no_main_or_master_is_unknown_not_guessed(self):
        r = self.new("a")
        git("branch", "-m", "main", "trunk", cwd=self.win)
        git("push", "-q", "origin", "trunk", cwd=self.win)
        git("symbolic-ref", "HEAD", "refs/heads/trunk", cwd=os.path.join(self.tmp.name, "origin.git"))
        git("push", "-q", "origin", "--delete", "main", cwd=self.win)
        git("fetch", "-q", "--prune", "origin", cwd=self.win)
        git("remote", "set-head", "origin", "-d", cwd=self.win)
        sv = ws.Survey(self.m, "windows", landing=True)
        self.assertIsNone(sv.default_branch(self.m.repos[0]))
        self.assertIsNone(sv.state(r.path).landing)

    def test_origin_head_wins_over_the_guesses(self):
        git("branch", "trunk", cwd=self.win)
        git("push", "-q", "origin", "trunk", cwd=self.win)
        git("fetch", "-q", "origin", cwd=self.win)
        git("remote", "set-head", "origin", "trunk", cwd=self.win)
        self.assertEqual(ws.Survey(self.m, "windows").default_branch(self.m.repos[0]), "trunk")

    @unittest.skipUnless(os.name == "posix", "needs POSIX signals")
    def test_sigterm_mid_survey_exits_143_with_empty_stdout_one_stderr_line_and_an_intact_cache(self):
        import signal as sig
        import subprocess
        import sys
        import time
        root = Path(__file__).resolve().parent.parent
        env = {**os.environ, **{k: self.tmp.name for k in ("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA",
                                                          "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME")}}
        script = (
            "import sys, time, pathlib\n"
            "from unittest import mock\n"
            "from stile import cli, worktree_state as ws, paths\n"
            "from tests.fixtures import two_clones\n"
            "d = pathlib.Path(sys.argv[1]); (d / 'fx').mkdir()\n"
            "class Case:\n"
            "    def addCleanup(self, f): pass\n"
            "_, _, m = two_clones(d / 'fx', Case())\n"
            "import os\n"
            "state = paths.paths_for('windows', os.environ).state\n"
            "c = ws.PatchIdCache(os.path.join(state, 'patchids.json')); c.put('c1', 'p1'); c.save()\n"
            "def slow(self, path, **k):\n"
            "    (d / 'ready').write_text('x'); time.sleep(60)\n"
            "with mock.patch('stile.cli.detect', return_value='windows'), mock.patch('stile.cli.load', return_value=m), \\\n"
            "        mock.patch.object(ws.Survey, 'state', slow):\n"
            "    sys.exit(cli.main(['worktree', 'state', '--all', '--json']))\n")
        work = Path(self.tmp.name, "sig")
        work.mkdir()
        proc = subprocess.Popen([sys.executable, "-c", script, str(work)], cwd=root, env=env, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 60
            while not (work / "ready").exists() and proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertTrue((work / "ready").exists(), (proc.poll(), proc.communicate() if proc.poll() is not None else ""))
            proc.send_signal(sig.SIGTERM)
            out, err = proc.communicate(timeout=30)
        finally:
            if proc.poll() is None:
                proc.kill()
        self.assertEqual(proc.returncode, 128 + sig.SIGTERM)
        self.assertEqual(out, "")
        self.assertEqual(len(err.strip().splitlines()), 1, err)
        from stile import paths as stile_paths
        cache = json.loads(Path(stile_paths.paths_for("windows", env).state, "patchids.json").read_text())
        self.assertEqual(cache, {"version": ws.CACHE_VERSION, "entries": {"c1": "p1"}})

    def test_past_the_time_budget_an_unmeasured_row_is_unknown(self):
        r = self.new("a")
        self.commit(r.path, "w.txt")
        st = ws.Survey(self.m, "windows", landing=True, budget_s=-1.0).state(r.path)
        self.assertIsNone(st.landing)
        self.assertEqual(self.codes(ws.state_json(st, ws.verdict(st, "remove-branch"))), ["unknown-landing"])

    def test_a_project_data_check_past_the_budget_is_unknown_never_may_remove(self):
        r = self.new("a")
        def row():
            code, out = self.cli("worktree", "state", r.path, "--json")
            self.assertIn("worktrees", json.loads(out), out)
            return json.loads(out)["worktrees"][0]
        self.assertTrue(row()["verdict"]["may_remove"])
        with mock.patch.object(ws.Survey, "over_budget", return_value=False), \
                mock.patch.object(ws.Survey, "_over_budget", return_value=True):
            w = row()
        self.assertFalse(w["verdict"]["may_remove"])
        self.assertEqual(set(self.codes(w)), {"rescue-incomplete"})
        # the walk itself stops when the budget runs out mid-way
        Path(r.path, "x.db").write_bytes(b"1")
        self.assertIsNone(ws.project_data(self.m, "windows", r.path, ("*.db",), lambda: True))

    def test_pushed_unmerged_and_unpushed(self):
        r = self.new("a")
        self.commit(r.path, "w.txt")
        self.assertEqual(self.row(r.path)["landing"], "unpushed")
        git("push", "-q", "origin", "a", cwd=r.path)
        w = self.row(r.path)
        self.assertEqual(w["landing"], "pushed-unmerged")
        self.assertEqual(self.codes(w), ["branch-unmerged"])

    def test_landed_on_origin_main_counts(self):
        r = self.new("a")
        self.commit(r.path, "w.txt", "w\n")
        git("push", "-q", "origin", "a:main", cwd=r.path)
        git("fetch", "-q", "origin", cwd=self.win)
        w = self.row(r.path)
        self.assertEqual((w["landing"], w["landing_base"]), ("at-base", "refs/remotes/origin/main"))

    def test_detached_worktree_has_no_branch_to_delete(self):
        sha = git("rev-parse", "main", cwd=self.win)
        r = worktrees.new_worktree(self.m, "windows", "r", None, start=None, path=None, detach=sha)
        self.assertEqual(self.codes(self.row(r.path)), ["no-branch"])

    def test_git_failure_is_unknown_not_unmerged(self):
        r = self.new("a")
        self.commit(r.path, "w.txt")
        with mock.patch.object(ws, "_patch_ids", return_value=None):  # the patch-id comparison could not run
            w = self.row(r.path)
        self.assertEqual((w["landing"], self.codes(w)), (None, ["unknown-landing"]))

    def test_remove_asks_gh_once(self):
        r = self.new("a")
        self.commit(r.path, "w.txt")
        with mock.patch.object(ws, "_pr_merged", return_value=False) as pr:
            self.cli("worktree", "remove", r.path, "--delete-branch", "--deep")
        self.assertEqual(pr.call_count, 1)
