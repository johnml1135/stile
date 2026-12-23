"""worktree_state: facts, verdict and remove on real fixture repos (git is never mocked; /proc is a fake dir)."""
import dataclasses
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from stile.machine import LaneFacts
from stile import gitx, worktree_state as ws, worktrees
from stile.errors import GitError, Refused
from tests.fixtures import git, two_clones, posix_only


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

    def test_dirty_blocks_and_only_force_with_rescue_overrides(self):
        r = self.new("d")
        Path(r.path, "u.txt").write_text("u")
        self.assertEqual(self.codes(r.path), ["dirty"])
        self.assertEqual(self.codes(r.path, force=True), ["dirty"])  # --force alone never deletes unsaved work
        self.assertEqual(self.codes(r.path, force=True, rescue=True), [])
        self.assertEqual(self.remove_refused(r.path).verdict.blockers[0].code, "dirty")
        self.remove_refused(r.path, force=True)
        ws.remove(self.m, "windows", r.path, force=True, rescue=True)
        self.assertFalse(os.path.exists(r.path))

    def test_unregistered_other_placement_and_main_checkout_never_go(self):
        self.assertEqual(self.codes(os.path.join(self.tmp.name, "windows", "r.worktrees", "nope")), ["unregistered"])
        self.assertEqual(self.codes(os.path.join(self.tmp.name, "wsl", "r.worktrees", "z")), ["other-placement"])
        self.assertEqual(self.codes(self.win, force=True), ["main-checkout"])

    def test_unknown_dirty_fails_closed(self):
        r = self.new("u")
        with mock.patch.object(worktrees, "_status", return_value=None):
            st = ws.survey(self.m, "windows", r.path)
        self.assertIsNone(st.dirty)
        v = ws.verdict(st)
        self.assertEqual([b.code for b in v.blockers], ["unknown-dirty"])
        self.assertFalse(ws.verdict(st, force=True).may_remove)  # it cannot be shown nothing is lost
        self.assertTrue(ws.verdict(st, force=True, rescue=True).may_remove)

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
        self.assertEqual(self.codes(r.path, force=True, rescue=True), ["submodule-stash"])  # a nested repo's work is never forced

    def commit_in(self, sm, name):
        """A commit in the submodule, pinned by the worktree so that only the submodule's own facts differ."""
        Path(sm, name).write_text(name)
        git("add", "-A", cwd=sm)
        git("commit", "-q", "-m", name, cwd=sm)
        git("commit", "-q", "-a", "-m", f"pin {name}", cwd=os.path.dirname(sm))

    def with_tagged_commit(self, *tag_args):
        """A submodule on a commit that no remote branch holds, under the local tag v1."""
        r, sm = self.with_submodule()
        self.commit_in(sm, "g.txt")
        git("tag", *tag_args, "v1", cwd=sm)
        return r, sm

    def test_a_submodule_commit_under_a_pushed_tag_is_published(self):
        for args in ((), ("-a", "-m", "v1")):
            with self.subTest(args=args):
                self.setUp()
                r, sm = self.with_tagged_commit(*args)
                git("push", "-q", "origin", "v1", cwd=sm)
                self.assertEqual(self.codes(r.path), ["submodule-unpushed"])  # a listing counts no tag
                real, asked = gitx.run_git, []

                def spy(m, p, repo, *a, **kw):
                    if a[:2] == ("ls-remote", "--tags"):
                        asked.append(kw["timeout_s"])
                    return real(m, p, repo, *a, **kw)

                with mock.patch.object(gitx, "run_git", spy):
                    self.codes(r.path)
                    self.assertEqual(asked, [])
                    ws.remove(self.m, "windows", r.path)
                self.assertEqual(asked, [ws.TAGS_TIMEOUT_S])  # once for the removal's two surveys
                self.assertFalse(os.path.exists(r.path))

    def test_an_origin_that_is_removed_with_the_worktree_publishes_nothing(self):
        r, sm = self.with_tagged_commit()
        own = git("rev-parse", "--absolute-git-dir", cwd=sm)
        link = os.path.join(self.tmp.name, "link")
        urls = [".", "../machine", sm, own, Path(own).as_uri()]
        try:
            os.symlink(sm, link)
            urls.append(link)
        except OSError:
            pass
        for url in urls:
            with self.subTest(url=url):
                git("remote", "set-url", "origin", url, cwd=sm)
                self.assertIn("outlive this removal", str(self.remove_refused(r.path)))

    def test_a_local_only_tag_publishes_nothing(self):
        r, _ = self.with_tagged_commit()
        self.assertEqual(self.codes(r.path, tags={}), ["submodule-unpushed"])

    def test_a_tag_with_another_id_on_the_remote_publishes_nothing(self):
        r, sm = self.with_tagged_commit("-a", "-m", "v1")
        git("push", "-q", "origin", "v1", cwd=sm)
        git("tag", "-f", "-a", "-m", "again", "v1", cwd=sm)  # same commit, another tag object
        self.assertEqual(self.codes(r.path, tags={}), ["submodule-unpushed"])

    def test_a_commit_on_top_of_a_pushed_tag_is_unpushed(self):
        r, sm = self.with_tagged_commit()
        git("push", "-q", "origin", "v1", cwd=sm)
        self.commit_in(sm, "h.txt")
        fact, = ws.survey(self.m, "windows", r.path, tags={}).submodules
        self.assertEqual(fact.unpushed, 1)

    def test_an_unreachable_remote_refuses_and_says_why(self):
        r, sm = self.with_tagged_commit()
        git("push", "-q", "origin", "v1", cwd=sm)
        git("remote", "set-url", "origin", "http://127.0.0.1:1/x", cwd=sm)
        self.assertIn("could not ask origin", str(self.remove_refused(r.path)))

    def test_the_remote_is_not_asked_when_no_local_tag_holds_the_commits(self):
        r, sm = self.with_submodule()
        git("tag", "old", cwd=sm)  # on a commit the remote branch holds
        self.commit_in(sm, "g.txt")
        git("remote", "set-url", "origin", os.path.join(self.tmp.name, "gone"), cwd=sm)
        fact, = ws.survey(self.m, "windows", r.path, tags={}).submodules
        self.assertEqual((fact.unpushed, fact.why), (1, ""))

    def test_a_configured_keep_marker_blocks_like_stiles_own_and_an_unconfigured_one_does_not(self):
        r = self.new("lane")
        Path(r.path, ".example-keep").write_text("")
        self.assertNotIn("keep", self.codes(r.path))  # the machine file does not name it: just an untracked file
        self.m = dataclasses.replace(self.m, lanes=LaneFacts(keep_markers=(".example-keep",)))
        self.assertEqual(self.codes(r.path, force=True, rescue=True), ["keep"])
        self.assertIn(".example-keep", str(self.remove_refused(r.path, force=True, rescue=True)))

    def test_keep_markers_block_even_with_force(self):
        r = self.new("k")
        Path(r.path, ".stile-keep").write_text("")
        self.assertEqual(self.codes(r.path, force=True, rescue=True), ["keep"])
        os.remove(os.path.join(r.path, ".stile-keep"))
        os.makedirs(os.path.join(r.path, "src", "obj"))
        Path(r.path, "src", "obj", ".keep").write_text("")
        e = self.remove_refused(r.path, force=True, rescue=True)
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

    @posix_only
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

    def holding(self, file):
        """A process with its cwd elsewhere and `file` open, until it reads a first line."""
        child = subprocess.Popen(
            [sys.executable, "-c", "import sys\nf = open(sys.argv[1])\nprint(flush=True)\nsys.stdin.readline()\n"
             "f.close()\nprint(flush=True)\nsys.stdin.readline()", file],
            cwd=self.tmp.name, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(child.communicate)
        child.stdout.readline()
        return child

    @unittest.skipUnless(os.path.isdir("/proc/self/fd"), "needs /proc")
    def test_a_file_opened_after_the_first_survey_still_blocks(self):
        r = self.new("late-open", "wsl")
        fingerprint, children = ws._fingerprint, []

        def open_then_fingerprint(*a):  # runs under the lock, between the two surveys
            if not children:
                children.append(self.holding(os.path.join(r.path, ".git")))
            return fingerprint(*a)

        with mock.patch.object(ws, "_fingerprint", open_then_fingerprint):
            e = self.remove_refused(r.path, "wsl", busy_wait_s=0)
        self.assertIn(f"process {children[0].pid} has a file open under it", str(e))

    @unittest.skipUnless(os.path.isdir("/proc/self/fd"), "needs /proc")
    def test_a_file_held_open_from_elsewhere_blocks_until_it_is_closed(self):
        r = self.new("open", "wsl")
        child = self.holding(os.path.join(r.path, ".git"))
        e = self.remove_refused(r.path, "wsl", force=True, busy_wait_s=0)
        self.assertIn(f"process {child.pid} has a file open under it", str(e))
        child.stdin.write("\n")
        child.stdin.flush()
        child.stdout.readline()
        ws.remove(self.m, "wsl", r.path, busy_wait_s=0)
        self.assertFalse(os.path.exists(r.path))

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

    def test_a_commit_made_between_survey_and_remove_is_refused_and_unlocked(self):
        r = self.new("race")
        real, calls = ws.survey, []
        def survey_then_commit(*a, **kw):
            calls.append(1)
            if len(calls) == 2:  # the re-check after the lock
                Path(r.path, "n.txt").write_text("n")
                git("add", "-A", cwd=r.path)
                git("commit", "-q", "-m", "late", cwd=r.path)
            return real(*a, **kw)
        for force in (False, True):
            calls.clear()
            with mock.patch.object(ws, "survey", survey_then_commit):
                with self.assertRaises(Refused) as cm:
                    ws.remove(self.m, "windows", r.path, force=force)
            self.assertIn("HEAD moved", str(cm.exception))
            self.assertEqual([x.locked for x in worktrees.registrations(self.m, "windows", self.m.repo("r"))
                              if x.path.endswith("race")], [None])
            git("reset", "-q", "--hard", "HEAD~1", cwd=r.path)

    def test_an_edit_after_the_recheck_is_refused_by_git_and_nothing_is_lost(self):
        r = self.new("late")
        real = os.rename
        def edit_before_move(src, dst):
            if src == r.path:
                Path(r.path, "late.txt").write_text("precious")
            return real(src, dst)
        with mock.patch("stile.worktree_state.os.rename", edit_before_move), self.assertRaises(Refused) as cm:
            ws.remove(self.m, "windows", r.path)
        self.assertIn("changed after it was checked", str(cm.exception))
        self.assertEqual(Path(r.path, "late.txt").read_text(), "precious")
        self.assertEqual([x.locked for x in worktrees.registrations(self.m, "windows", self.m.repo("r"))
                          if x.path.endswith("late")], [None])

    def test_a_lock_held_by_someone_else_is_refused_and_left_alone(self):
        r = self.new("theirs")
        git("worktree", "lock", "--reason", "mine", r.path, cwd=self.win)
        e = self.remove_refused(r.path)
        self.assertEqual(e.verdict.blockers[0].code, "locked")
        row = next(x for x in worktrees.registrations(self.m, "windows", self.m.repo("r")) if x.path.endswith("theirs"))
        self.assertEqual(row.locked, "mine")
        # and one taken between the survey and our lock is refused too, untouched
        git("worktree", "unlock", r.path, cwd=self.win)
        real = gitx.run_git
        def lock_first(m, p, cwd, *args, **kw):
            if args[:2] == ("worktree", "lock"):
                git("worktree", "lock", "--reason", "raced", r.path, cwd=self.win)
            return real(m, p, cwd, *args, **kw)
        with mock.patch("stile.gitx.run_git", lock_first), self.assertRaises(Refused):
            ws.remove(self.m, "windows", r.path)
        row = next(x for x in worktrees.registrations(self.m, "windows", self.m.repo("r")) if x.path.endswith("theirs"))
        self.assertEqual(row.locked, "raced")

    def test_rescue_ref_name_is_made_safe_and_failure_after_rescue_names_the_ref(self):
        path = os.path.join(self.tmp.name, "windows", "r.worktrees", "we ird~^:name" if os.name != "nt" else "we ird~name")  # : and ^ cannot be in a Windows file name
        r = worktrees.new_worktree(self.m, "windows", "r", None, start=None, detach=git("rev-parse", "main", cwd=self.win), path=path)
        Path(r.path, "x.txt").write_text("x")
        git("add", "-A", cwd=r.path)
        git("commit", "-q", "-m", "only here", cwd=r.path)
        sha = git("rev-parse", "HEAD", cwd=r.path)
        def fail_move(src, dst):
            raise OSError("boom")
        with mock.patch("stile.worktree_state.os.rename", fail_move), self.assertRaises(Refused) as cm:
            ws.remove(self.m, "windows", r.path, rescue=True)
        self.assertIn(f"refs/stile/rescue/we-ird-name-{sha[:12]}", str(cm.exception))
        self.assertTrue(os.path.exists(r.path))
        self.assertIsNone(next(x.locked for x in worktrees.registrations(self.m, "windows", self.m.repo("r"))
                               if x.path.endswith("name")))
        out = ws.remove(self.m, "windows", r.path, rescue=True)
        self.assertIsNone(out.rescued)  # already saved, so nothing is unique to it any more
        self.assertEqual(git("rev-parse", f"refs/stile/rescue/we-ird-name-{sha[:12]}", cwd=self.win), sha)

    def test_unknown_detached_does_not_suggest_rescue(self):
        r = self.new("ud")
        st = ws.survey(self.m, "windows", r.path)
        st = ws.WorktreeState(**{**{f: getattr(st, f) for f in st.__slots__}, "branch": None, "detached_unique": None})
        v = ws.verdict(st, rescue=True)
        self.assertEqual([b.code for b in v.blockers], ["unknown-detached"])
        self.assertNotIn("--rescue", v.blockers[0].detail)

    def test_a_surviving_unpushed_branch_is_named_in_the_result(self):
        r = self.new("up")
        Path(r.path, "x.txt").write_text("x")
        git("add", "-A", cwd=r.path)
        git("commit", "-q", "-m", "local", cwd=r.path)
        out = ws.remove(self.m, "windows", r.path).to_json()
        self.assertEqual(out["branch_unpushed"], 1)
        self.assertEqual(out["branch_note"], "branch up kept: 1 commit not on any remote")

    def test_multiple_blockers_are_all_listed(self):
        r = self.new("many")
        Path(r.path, "u.txt").write_text("u")
        Path(r.path, ".stile-keep").write_text("")
        e = self.remove_refused(r.path)
        self.assertEqual([b.code for b in e.verdict.blockers], ["keep", "dirty"])
        self.assertIn("also: dirty", str(e))
        self.assertFalse(e.verdict.blockers[0].overridable)
        self.assertFalse(e.verdict.blockers[1].overridable)  # dirty goes only with --rescue --force


if __name__ == "__main__":
    unittest.main()
