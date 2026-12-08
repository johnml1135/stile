"""worktree_state: facts, verdict and remove on real fixture repos (git is never mocked; /proc is a fake dir)."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from stile import gitx, worktree_state as ws, worktrees
from stile.errors import GitError, Refused
from tests.fixtures import git, two_clones


class WorktreeStateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.win, self.wsl, self.m = two_clones(self.tmp.name, self)

    def new(self, branch, p="windows", **kw):
        return worktrees.new_worktree(self.m, p, "r", branch, start=None, path=kw.pop("path", None),
                                      detach=kw.pop("detach", None), **kw)

    def codes(self, path, p="windows", **kw):
        force, rescue = kw.pop("force", False), kw.pop("rescue", False)
        return [b.code for b in ws.verdict(ws.survey(self.m, p, path, **kw), force=force, rescue=rescue).blockers]

    def remove_refused(self, path, p="windows", **kw):
        with self.assertRaises(ws.RemovalRefused) as cm:
            ws.remove(self.m, p, path, **kw)
        self.assertTrue(os.path.exists(path))
        return cm.exception

    def with_submodule(self):
        sub = os.path.join(self.tmp.name, "subsrc")
        os.makedirs(sub)
        git("init", "-q", "-b", "main", cwd=sub)
        Path(sub, "f.txt").write_text("f")
        git("add", "-A", cwd=sub)
        git("commit", "-q", "-m", "s", cwd=sub)
        git("-c", "protocol.file.allow=always", "submodule", "add", sub, "machine", cwd=self.win)
        git("commit", "-q", "-m", "add submodule", cwd=self.win)
        r = self.new("sm")
        git("-c", "protocol.file.allow=always", "submodule", "update", "--init", cwd=r.path)
        return r, os.path.join(r.path, "machine")

    def test_a_clean_worktree_may_go(self):
        r = self.new("clean")
        st = ws.survey(self.m, "windows", r.path)
        self.assertEqual((st.registered, st.branch, st.dirty, st.detached_unique, st.submodules), (True, "clean", 0, 0, ()))
        self.assertIsNotNone(st.last_activity)
        self.assertEqual(ws.verdict(st), ws.Verdict(True, ()))
        self.assertEqual(ws.remove(self.m, "windows", r.path).to_json()["removed"], r.path)
        self.assertFalse(os.path.exists(r.path))

    def test_dirty_blocks_and_force_overrides(self):
        r = self.new("d")
        Path(r.path, "u.txt").write_text("u")
        self.assertEqual(self.codes(r.path), ["dirty"])
        self.assertEqual(self.codes(r.path, force=True), [])
        self.assertEqual(self.remove_refused(r.path).verdict.blockers[0].code, "dirty")
        ws.remove(self.m, "windows", r.path, force=True)
        self.assertFalse(os.path.exists(r.path))

    def test_unregistered_other_placement_and_main_checkout_never_go(self):
        self.assertEqual(self.codes(os.path.join(self.tmp.name, "windows", "r.worktrees", "nope")), ["unregistered"])
        self.assertEqual(self.codes(os.path.join(self.tmp.name, "wsl", "r.worktrees", "z")), ["other-placement"])
        self.assertEqual(self.codes(self.win, force=True), ["main-checkout"])

    def test_unknown_dirty_fails_closed(self):
        r = self.new("u")
        with mock.patch.object(worktrees, "_count_dirty", return_value=None):
            st = ws.survey(self.m, "windows", r.path)
        self.assertIsNone(st.dirty)
        v = ws.verdict(st)
        self.assertEqual([b.code for b in v.blockers], ["unknown-dirty"])
        self.assertTrue(ws.verdict(st, force=True).may_remove)

    def test_unknown_registration_fails_closed_for_everyone(self):
        r = self.new("g")
        with mock.patch.object(worktrees, "registrations", side_effect=GitError(gitx.GitResult(("git",), -1, "", "", True))):
            st = ws.survey(self.m, "windows", r.path)
        self.assertIsNone(st.registered)
        self.assertEqual([b.code for b in ws.verdict(st, force=True, rescue=True).blockers], ["unknown-registration"])

    def test_unknown_submodule_list_fails_closed(self):
        r = self.new("us")
        st = ws.survey(self.m, "windows", r.path)
        st = ws.WorktreeState(**{**{f: getattr(st, f) for f in st.__slots__}, "submodules": None})
        self.assertEqual([b.code for b in ws.verdict(st).blockers], ["unknown-submodules"])

    def test_submodule_dirty_unpushed_and_stash(self):
        r, sm = self.with_submodule()
        self.assertEqual(self.codes(r.path), [])
        Path(sm, "u.txt").write_text("u")
        self.assertEqual(self.codes(r.path)[0], "submodule-dirty")  # the parent shows it dirty too
        os.remove(os.path.join(sm, "u.txt"))
        Path(sm, "g.txt").write_text("g")
        git("add", "-A", cwd=sm)
        git("commit", "-q", "-m", "local", cwd=sm)
        self.assertEqual(self.codes(r.path)[0], "submodule-unpushed")
        git("reset", "-q", "--hard", "HEAD~1", cwd=sm)
        self.assertEqual(self.codes(r.path), [])
        Path(sm, "f.txt").write_text("changed")
        git("stash", "push", "-q", cwd=sm)
        self.assertEqual(self.codes(r.path), ["submodule-stash"])
        e = self.remove_refused(r.path)
        self.assertIn("stash", str(e))
        self.assertEqual(self.codes(r.path, force=True), [])

    def test_keep_markers_block_even_with_force(self):
        r = self.new("k")
        Path(r.path, ".herdr-keep-build").write_text("")
        self.assertEqual(self.codes(r.path, force=True), ["keep"])
        os.remove(os.path.join(r.path, ".herdr-keep-build"))
        os.makedirs(os.path.join(r.path, "src", "obj"))
        Path(r.path, "src", "obj", ".keep").write_text("")
        e = self.remove_refused(r.path, force=True)
        self.assertEqual(e.verdict.blockers[0].code, "keep")
        self.assertIn(".keep", str(e))

    def _proc(self, pid, **links):
        proc = os.path.join(self.tmp.name, "proc")
        os.makedirs(os.path.join(proc, pid), exist_ok=True)
        for name, target in links.items():
            try:
                os.symlink(target, os.path.join(proc, pid, name))
            except OSError:
                self.skipTest("no symlinks")
        return proc

    def test_busy_by_cwd_and_by_exe_through_a_fake_proc(self):
        r = self.new("b", "wsl")
        proc = self._proc("42", cwd=r.path)
        st = ws.survey(self.m, "wsl", r.path, procs=ws.ProcSnapshot(proc))
        self.assertEqual(st.holders, (ws.Holder("42", "cwd"),))
        self.assertEqual([b.code for b in ws.verdict(st, force=True).blockers], ["busy"])
        e = self.remove_refused(r.path, "wsl", force=True, proc_root=proc, busy_wait_s=0)
        self.assertIn("cwd inside it", str(e))
        proc2 = self._proc("43", exe=os.path.join(r.path, "bin", "app") + " (deleted)")
        e = self.remove_refused(r.path, "wsl", force=True, proc_root=proc2, busy_wait_s=0)
        self.assertIn("executable or mapped file", str(e))

    def test_a_holder_that_leaves_during_the_wait_is_not_a_blocker(self):
        r = self.new("w", "wsl")
        proc = self._proc("42", cwd=r.path)
        ws.remove(self.m, "wsl", r.path, force=True, proc_root=proc,
                  sleep=lambda s: os.remove(os.path.join(proc, "42", "cwd")), clock=lambda: 0.0)
        self.assertFalse(os.path.exists(r.path))

    def test_detached_with_commits_on_no_branch_is_blocked_even_with_force(self):
        r = self.new("tmp")
        Path(r.path, "x.txt").write_text("x")
        git("add", "-A", cwd=r.path)
        git("commit", "-q", "-m", "only here", cwd=r.path)
        sha = git("rev-parse", "HEAD", cwd=r.path)
        git("checkout", "-q", "--detach", cwd=r.path)
        git("branch", "-D", "tmp", cwd=self.win)
        st = ws.survey(self.m, "windows", r.path)
        self.assertEqual((st.branch, st.detached_unique), (None, 1))
        self.assertEqual(self.codes(r.path, force=True), ["detached-unique"])
        e = self.remove_refused(r.path, force=True)
        self.assertIn("--rescue", str(e))
        self.assertEqual(git("branch", "--contains", sha, cwd=self.win), "")

    def test_rescue_saves_the_commits_under_a_ref_before_removal(self):
        r = self.new("tmp2")
        Path(r.path, "x.txt").write_text("x")
        git("add", "-A", cwd=r.path)
        git("commit", "-q", "-m", "only here", cwd=r.path)
        sha = git("rev-parse", "HEAD", cwd=r.path)
        git("checkout", "-q", "--detach", cwd=r.path)
        git("branch", "-D", "tmp2", cwd=self.win)
        out = ws.remove(self.m, "windows", r.path, rescue=True)
        ref = f"refs/stile/rescue/{os.path.basename(r.path)}-{sha[:12]}"
        self.assertEqual(out.rescued, ref)
        self.assertEqual(git("rev-parse", ref, cwd=self.win), sha)
        self.assertFalse(os.path.exists(r.path))
        # the CLI-facing wrapper carries it too
        self.assertEqual(out.to_json()["rescued"], ref)

    def test_detached_on_a_branch_or_twin_ref_loses_nothing(self):
        main = git("rev-parse", "main", cwd=self.win)
        r = worktrees.new_worktree(self.m, "windows", "r", None, start=None, detach=main, path=None)
        self.assertEqual(self.codes(r.path), [])
        Path(r.path, "x.txt").write_text("x")
        git("add", "-A", cwd=r.path)
        git("commit", "-q", "-m", "twin", cwd=r.path)
        sha = git("rev-parse", "HEAD", cwd=r.path)
        self.assertEqual(self.codes(r.path), ["detached-unique"])
        git("update-ref", "refs/stile/twin/" + sha[:12], sha, cwd=self.win)
        self.assertEqual(self.codes(r.path), [])

    def test_lock_note_blocks_even_with_force(self):
        r = self.new("lk")
        git("worktree", "lock", "--reason", "on a USB stick", r.path, cwd=self.win)
        self.assertEqual(self.codes(r.path, force=True), ["locked"])
        e = self.remove_refused(r.path, force=True)
        self.assertIn("on a USB stick", str(e))
        git("worktree", "unlock", r.path, cwd=self.win)
        ws.remove(self.m, "windows", r.path, force=True)
        self.assertFalse(os.path.exists(r.path))

    def test_the_state_is_rechecked_right_before_acting(self):
        r = self.new("re")
        real = ws.survey
        def dirty_then_survey(*a, **kw):
            Path(r.path, "late.txt").write_text("late")  # work appears between the caller's look and the removal
            return real(*a, **kw)
        with mock.patch.object(ws, "survey", dirty_then_survey):
            self.remove_refused(r.path)

    def test_multiple_blockers_are_all_listed(self):
        r = self.new("many")
        Path(r.path, "u.txt").write_text("u")
        Path(r.path, ".herdr-keep-build").write_text("")
        e = self.remove_refused(r.path)
        self.assertEqual([b.code for b in e.verdict.blockers], ["keep", "dirty"])
        self.assertIn("also: dirty", str(e))
        self.assertFalse(e.verdict.blockers[0].overridable)
        self.assertTrue(e.verdict.blockers[1].overridable)


if __name__ == "__main__":
    unittest.main()
