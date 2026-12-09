"""Lifecycle callers on the worktree-state module (epic #1): twin remove, the follow-main seed, adopt, heal, reap.

Every case runs on temp repos built by tests.fixtures; nothing here touches a real worktree. Each deletion path asserts
that work survives: the command refused and the files are still there, or what went was disposable.
"""
import dataclasses
import contextlib
import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from stile import cli, twin, worktree_state as ws, worktrees
from stile.errors import Refused
from stile.machine import FollowMain, RepoFacts
from tests.fixtures import git, two_clones


class TwinPolicyTest(unittest.TestCase):
    """#9: twin remove no longer forces; only the twin's own overrides remain."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.win, self.wsl, self.m = two_clones(self.tmp.name, self)
        patch = mock.patch.object(RepoFacts, "bridge_url",
                                  lambda s, m, served_by: self.win if served_by == "windows" else self.wsl)
        patch.start()
        self.addCleanup(patch.stop)
        self.sha = git("rev-parse", "main", cwd=self.win)

    def run_other(self, argv, **kw):
        i = next(i for i, a in enumerate(argv) if a in ("fetch-other", "worktree", "twin"))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), mock.patch("stile.cli.detect", return_value="wsl"), \
                mock.patch("stile.cli.load", return_value=self.m):
            code = cli.main(list(argv[i:]))
        return subprocess.CompletedProcess(argv, code, buf.getvalue(), "")

    def make(self):
        return twin.new_twin(self.m, "windows", "r", "main", run_other=self.run_other).paths["windows"]

    def remove_local(self):
        return twin.remove_twin(self.m, "windows", "r", self.sha, local_only=True)

    def test_twin_remove_no_longer_passes_blanket_force(self):
        seen = []
        real = worktrees.remove_worktree

        def spy(*a, **kw):
            seen.append(kw)
            return real(*a, **kw)
        self.make()
        with mock.patch("stile.worktrees.remove_worktree", spy):
            self.remove_local()
        self.assertEqual(len(seen), 1)
        self.assertFalse(seen[0]["force"])
        self.assertEqual(seen[0]["allow"], twin.REMOVE_ALLOW)

    def test_an_edit_in_a_twin_is_refused_and_kept(self):
        path = self.make()
        Path(path, "a.txt").write_text("edited by a person\n")
        Path(path, "new.txt").write_text("untracked work\n")
        with self.assertRaises(ws.RemovalRefused) as cm:
            self.remove_local()
        self.assertEqual({b.code for b in cm.exception.verdict.blockers}, {"dirty"})
        self.assertEqual(Path(path, "a.txt").read_text(), "edited by a person\n")
        self.assertEqual(Path(path, "new.txt").read_text(), "untracked work\n")

    def test_a_commit_made_in_a_twin_is_refused_and_kept(self):
        path = self.make()
        Path(path, "c.txt").write_text("c\n")
        git("add", "c.txt", cwd=path)
        git("commit", "-q", "-m", "only here", cwd=path)
        with self.assertRaises(ws.RemovalRefused) as cm:
            self.remove_local()
        self.assertIn("detached-unique", {b.code for b in cm.exception.verdict.blockers})
        self.assertEqual(git("log", "-1", "--format=%s", cwd=path), "only here")

    def test_a_busy_twin_is_refused(self):
        path = twin.new_twin(self.m, "windows", "r", "main", run_other=self.run_other).paths["wsl"]
        proc = os.path.join(self.tmp.name, "proc")
        os.makedirs(os.path.join(proc, "42"))
        try:
            os.symlink(path, os.path.join(proc, "42", "cwd"), target_is_directory=True)
        except OSError:
            self.skipTest("no symlinks")
        with self.assertRaises(ws.RemovalRefused) as cm:
            worktrees.remove_worktree(self.m, "wsl", path, force=False, allow=twin.REMOVE_ALLOW, proc_root=proc,
                                      busy_wait_s=0.0)
        self.assertIn("busy", {b.code for b in cm.exception.verdict.blockers})
        self.assertTrue(os.path.isdir(path))

    def test_the_twins_own_override_covers_unknown_ignored_files_only(self):
        path = self.make()
        Path(path, "scratch.dat").write_text("build output the allowlist does not know\n")
        exclude = git("rev-parse", "--git-path", "info/exclude", cwd=path)
        exclude = exclude if os.path.isabs(exclude) else os.path.join(path, exclude)
        os.makedirs(os.path.dirname(exclude), exist_ok=True)
        with open(exclude, "a") as f:
            f.write("scratch.dat\n")
        self.assertEqual([b.code for b in ws.verdict(ws.survey(self.m, "windows", path)).blockers], ["ignored-files"])
        out = self.remove_local()
        self.assertEqual(out["removed"][0], path)
        self.assertFalse(os.path.exists(path))

    def test_allow_never_overrides_what_force_cannot(self):
        r = worktrees.new_worktree(self.m, "windows", "r", "b", start=None, path=None, detach=None)
        git("worktree", "lock", "--reason", "mine", r.path, cwd=self.win)
        every = frozenset(["locked", "busy", "keep", "worktree-refs", "unknown-refs", "main-checkout", "detached-unique"])
        v = ws.verdict(ws.survey(self.m, "windows", r.path), allow=every)
        self.assertEqual([b.code for b in v.blockers], ["locked"])


STILE_KEEP = ".stile-keep"


class SeedKeepTest(unittest.TestCase):
    """#9: the follow-main seed worktree is a keep reason from machine config."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.win, self.wsl, m = two_clones(self.tmp.name, self)
        repo = dataclasses.replace(m.repos[0], follow_main=FollowMain("seed-main", ("x",), 4))
        self.m = dataclasses.replace(m, repos=(repo,))

    def seed(self):
        head = git("rev-parse", "HEAD", cwd=self.wsl)
        path = os.path.join(worktrees._worktree_root(self.m, "wsl", self.m.repos[0]), "seed-main")
        return worktrees.new_worktree(self.m, "wsl", "r", None, start=None, path=path, detach=head).path

    def test_the_seed_worktree_keeps_without_any_marker_file(self):
        path = self.seed()
        self.assertFalse(os.path.exists(os.path.join(path, STILE_KEEP)))
        st = ws.survey(self.m, "wsl", path)
        self.assertIn("follow-main seed worktree of r", st.keep)
        for force in (False, True):
            codes = [b.code for b in ws.verdict(st, force=force).blockers]
            self.assertEqual(codes, ["keep"])
        with self.assertRaises(ws.RemovalRefused):
            ws.remove(self.m, "wsl", path, force=True)
        self.assertTrue(os.path.isdir(path))

    def test_the_seed_is_kept_when_its_folder_is_missing(self):
        path = self.seed()
        os.rename(path, path + ".away")
        st = ws.survey(self.m, "wsl", path)
        self.assertIn("seed worktree", st.keep or "")
        self.assertIn("keep", [b.code for b in ws.verdict(st, force=True).blockers])

    def test_the_marker_file_is_still_a_second_signal(self):
        repo = dataclasses.replace(self.m.repos[0], follow_main=None)
        m = dataclasses.replace(self.m, repos=(repo,))
        path = worktrees.new_worktree(m, "wsl", "r", "b", start=None, path=None, detach=None).path
        Path(path, STILE_KEEP).write_text("")
        self.assertIn(STILE_KEEP, ws.survey(m, "wsl", path).keep)

    def test_another_worktree_of_the_repo_is_not_the_seed(self):
        path = worktrees.new_worktree(self.m, "wsl", "r", "b", start=None, path=None, detach=None).path
        self.assertIsNone(ws.survey(self.m, "wsl", path).keep)
        self.assertEqual(ws.remove(self.m, "wsl", path).to_json()["removed"], path)

    def test_a_seed_whose_manifest_could_not_be_confirmed_stays_protected(self):
        for what in ({"manifest_unconfirmed": True}, {"manifest_error": "r .stile/manifest.toml: bad"}):
            with self.subTest(what):
                repo = dataclasses.replace(self.m.repos[0], follow_main=None, **what)
                m = dataclasses.replace(self.m, repos=(repo,))
                path = self.seed()
                st = ws.survey(m, "wsl", path)
                self.assertIn("seed-unknown", st.keep or "")
                v = ws.verdict(st, force=True)
                self.assertFalse(v.may_remove)
                self.assertEqual([b.code for b in v.blockers], ["keep"])
                with self.assertRaises(ws.RemovalRefused):
                    ws.remove(m, "wsl", path, force=True)
                self.assertTrue(os.path.isdir(path))
                other = worktrees.new_worktree(m, "wsl", "r", "b" + str(len(what)), start=None, path=None, detach=None).path
                self.assertIsNone(ws.survey(m, "wsl", other).keep)
                ws.remove(m, "wsl", other)
                os.rename(path, path + ".away")
                self.assertIn("seed-unknown", ws.survey(m, "wsl", path).keep or "")  # kept even with its folder missing
                os.rename(path + ".away", path)

    def test_a_confirmed_manifest_without_a_seed_protects_no_folder_name(self):
        repo = dataclasses.replace(self.m.repos[0], follow_main=None)
        m = dataclasses.replace(self.m, repos=(repo,))
        path = self.seed()
        self.assertIsNone(ws.survey(m, "wsl", path).keep)

    def test_load_marks_a_repo_unconfirmed_until_its_cache_and_key_are_there(self):
        from stile import manifest
        state = os.path.join(self.tmp.name, "state")
        r = self.m.repos[0]
        m = dataclasses.replace(self.m, repos=(r,))
        manifest.write_cache(state, r.name, "", "a" * 40)
        self.assertFalse(manifest.attach_cached(m, "wsl", state).repos[0].manifest_unconfirmed)
        os.remove(manifest.cache_file(state, r.name))
        self.assertTrue(manifest.attach_cached(m, "wsl", state).repos[0].manifest_unconfirmed)

    def test_the_seed_sync_reads_the_modules_work_fact(self):
        from stile import follow
        path = self.seed()
        sha = git("rev-parse", "HEAD", cwd=path)
        Path(path, "scratch.txt").write_text("work\n")
        self.assertEqual(ws.work_dirty(self.m, "wsl", path), 1)
        with mock.patch("stile.worktree_state.work_dirty", return_value=1) as seen, self.assertRaises(Refused) as cm:
            follow.ensure_worktree(self.m, "wsl", self.m.repos[0], self.m.repos[0].follow_main, sha)
        seen.assert_called_once()
        self.assertIn("uncommitted", str(cm.exception))
        self.assertEqual(Path(path, "scratch.txt").read_text(), "work\n")


class SharedFactsTest(unittest.TestCase):
    """#10: adopt, heal and reap read worktree facts from the module."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.win, self.wsl, self.m = two_clones(self.tmp.name, self)

    def proc(self, pid, comm, argv=(), cwd=None):
        root = os.path.join(self.tmp.name, "proc")
        os.makedirs(os.path.join(root, str(pid)), exist_ok=True)
        Path(root, str(pid), "comm").write_text(comm + "\n")
        Path(root, str(pid), "cmdline").write_bytes(b"".join(a.encode() + b"\0" for a in argv))
        if cwd:
            os.symlink(cwd, os.path.join(root, str(pid), "cwd"), target_is_directory=True)
        return root

    def test_one_scan_answers_holders_git_holders_and_git_running(self):
        inside = os.path.join(self.tmp.name, "wt")
        os.makedirs(inside)
        root = self.proc(5, "git", ["git", "status"], cwd=inside)
        self.proc(6, "git", ["git", "-C", os.path.join(self.tmp.name, "elsewhere"), "log"])
        self.proc(7, "bash", ["bash"], cwd=inside)
        snap = ws.ProcSnapshot(root, once=True)
        self.assertEqual({h.pid for h in snap.holders(inside)}, {"5", "7"})
        self.assertEqual(snap.git_holders(inside), ("5",))
        self.assertEqual(snap.git_holders(os.path.join(self.tmp.name, "elsewhere")), ("6",))
        self.assertTrue(snap.git_running())
        self.assertEqual(snap.scans, 1)

    def test_a_git_naming_a_sibling_folder_prefix_still_counts_by_name_only(self):
        root = self.proc(8, "git", ["git", "-C", "/x/feat-two"])
        self.assertEqual(ws.ProcSnapshot(root).git_holders("/x/feat"), ("8",))  # adopt's rule: the name is in the command line
        self.assertEqual(ws.ProcSnapshot(root).git_holders("/y/other"), ())

    def test_no_git_process_means_git_is_not_running(self):
        root = self.proc(9, "bash", ["bash"])
        self.assertFalse(ws.ProcSnapshot(root).git_running())

    def test_git_locks_lists_only_the_ones_that_exist(self):
        d = os.path.join(self.tmp.name, "admin")
        os.makedirs(d)
        extra = os.path.join(self.tmp.name, "ref.lock")
        self.assertEqual(ws.git_locks([d], [extra]), [])
        Path(d, "HEAD.lock").write_text("")
        Path(extra).write_text("")
        self.assertEqual(ws.git_locks([d], [extra]), [os.path.join(d, "HEAD.lock"), extra])

    def test_heal_git_running_reads_the_snapshot(self):
        from stile import heal
        with mock.patch.object(ws.ProcSnapshot, "git_running", return_value=True):
            self.assertTrue(heal.git_running("wsl"))
        with mock.patch.object(ws.ProcSnapshot, "git_running", return_value=False):
            self.assertFalse(heal.git_running("wsl"))

    def test_heal_leaves_a_fresh_lock_while_a_git_runs(self):
        from stile import heal
        wt = worktrees.new_worktree(self.m, "windows", "r", "b", start=None, path=None, detach=None).path
        admin = os.path.join(self.win, ".git", "worktrees", os.path.basename(wt))
        lock = os.path.join(admin, "index.lock")
        Path(lock).write_text("")
        old = 1000.0
        os.utime(lock, (old, old))
        repo = self.m.repos[0]
        acts = heal.heal_lock_files(self.m, "windows", repo, self.win, False, busy=lambda p: True, now=old + 7200, booted=0.0)
        self.assertTrue(os.path.exists(lock), acts)
        self.assertEqual(acts[0]["status"], "skipped")
        acts = heal.heal_lock_files(self.m, "windows", repo, self.win, False, busy=lambda p: False, now=old + 7200, booted=0.0)
        self.assertFalse(os.path.exists(lock), acts)
        self.assertTrue(os.path.isdir(wt))  # only the lock file went

    def test_reap_reads_comm_argv_and_cwd_through_the_modules_reader(self):
        from stile import reap
        with mock.patch("stile.worktree_state.proc_basics", wraps=ws.proc_basics) as seen:
            me = reap.read_proc(os.getpid())
        self.assertIsNotNone(me)
        seen.assert_called_once_with("/proc", os.getpid())
        self.assertEqual(me.cwd, os.readlink(f"/proc/{os.getpid()}/cwd"))
        self.assertIsNone(reap.read_proc(2 ** 22 + 12345))


class AdoptKeepIsAKeepReasonTest(unittest.TestCase):
    """#10: machine.toml adopt_keep keeps a worktree from removal as well as from adopt."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.win, self.wsl, m = two_clones(self.tmp.name, self)
        self.path = worktrees.new_worktree(m, "windows", "r", "deploy", start=None, path=None, detach=None).path
        self.other = worktrees.new_worktree(m, "windows", "r", "scratch", start=None, path=None, detach=None).path
        self.m = dataclasses.replace(m, adopt_keep=(self.path,))

    def test_a_listed_worktree_is_kept_and_force_does_not_override(self):
        st = ws.survey(self.m, "windows", self.path)
        self.assertEqual(st.keep, "an entry in machine.toml adopt_keep")
        for force in (False, True):
            self.assertEqual([b.code for b in ws.verdict(st, force=force).blockers], ["keep"])
        with self.assertRaises(ws.RemovalRefused):
            ws.remove(self.m, "windows", self.path, force=True)
        self.assertTrue(os.path.isdir(self.path))

    def test_an_unlisted_worktree_goes(self):
        self.assertIsNone(ws.survey(self.m, "windows", self.other).keep)
        ws.remove(self.m, "windows", self.other)
        self.assertFalse(os.path.exists(self.other))

    def test_the_listing_matches_in_either_placement_spelling(self):
        self.assertTrue(ws.on_adopt_keep(["D:\\repos\\r.worktrees\\deploy"], ["d:/repos/r.worktrees/deploy"]))
        self.assertTrue(ws.on_adopt_keep(["/mnt/d/repos/x"], ["D:\\repos\\x"]))
        self.assertFalse(ws.on_adopt_keep(["/mnt/d/repos/x"], ["D:/repos/xy"]))


class RegistrationGoneTest(unittest.TestCase):
    """#29: clear a registration whose folder and admin dir are both gone; never a repo-wide prune."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.win, self.wsl, self.m = two_clones(self.tmp.name, self)
        self.ghost = os.path.join(self.tmp.name, "windows", "r.worktrees", "ghost")
        os.makedirs(os.path.dirname(self.ghost), exist_ok=True)

    def common(self):
        return os.path.join(self.win, ".git")

    def with_ghost(self, prunable=True):
        """git lists a worktree whose folder and admin dir are not there (git itself cannot reach this state, so the
        listing is injected; everything else is the real clone)."""
        real = worktrees.registrations

        def listing(m, p, repo, clone=None):
            rows = real(m, p, repo, clone)
            return [*rows, worktrees.WorktreeRow(repo.name, p, self.ghost, "ghost", "0" * 40, None, prunable, None)]
        return mock.patch.object(worktrees, "registrations", listing)

    def codes(self, **kw):
        with self.with_ghost(**kw):
            st = ws.survey(self.m, "windows", self.ghost)
            return st, [b.code for b in ws.verdict(st).blockers]

    # ---- the proof: each way it can fail is "not proven", so the old refusal stands ----
    def test_a_registration_with_nothing_behind_it_may_be_cleared(self):
        st, codes = self.codes()
        self.assertTrue(st.registration_gone)
        self.assertEqual(st.worktree_refs, ())
        self.assertNotIn("unknown-refs", codes)
        self.assertEqual([c for c in codes if c not in ("unknown-detached",)], [])

    def test_a_registration_git_does_not_call_prunable_is_not_proven(self):
        st, codes = self.codes(prunable=False)
        self.assertFalse(st.registration_gone)
        self.assertIn("unknown-refs", codes)

    def test_a_missing_parent_folder_could_be_a_missing_mount(self):
        self.ghost = os.path.join(self.tmp.name, "windows", "not-mounted", "r.worktrees", "ghost")
        st, codes = self.codes()
        self.assertFalse(st.registration_gone)
        self.assertIn("unknown-refs", codes)

    def test_an_empty_parent_on_another_device_that_is_not_a_mount_is_not_proven(self):
        parent = os.path.dirname(self.ghost)
        real_stat = os.stat

        def stat(p, *a, **kw):
            r = real_stat(p, *a, **kw)
            if os.path.normpath(p) == os.path.normpath(parent):
                return os.stat_result((r.st_mode, r.st_ino, r.st_dev + 1, *tuple(r)[3:]))
            return r
        with mock.patch("stile.worktree_state.os.stat", stat), mock.patch("stile.worktree_state.os.path.ismount",
                                                                        lambda p: False):
            st, codes = self.codes()
        self.assertFalse(st.registration_gone)

    def test_an_existing_folder_is_never_a_gone_registration(self):
        os.makedirs(self.ghost)
        st, codes = self.codes()
        self.assertFalse(st.registration_gone)
        with self.with_ghost(), self.assertRaises(ws.RemovalRefused):
            ws.remove(self.m, "windows", self.ghost)
        self.assertTrue(os.path.isdir(self.ghost))

    def test_a_surviving_admin_dir_pointing_at_it_is_not_gone(self):
        admin = os.path.join(self.common(), "worktrees", "elsewhere-id")
        os.makedirs(admin)
        Path(admin, "gitdir").write_text(os.path.join(self.ghost, ".git") + "\n")
        self.assertFalse(ws._registration_gone(self.ghost, True, self.common()))
        os.remove(os.path.join(admin, "gitdir"))
        Path(admin, "gitdir").mkdir()  # unreadable as a file: cannot be proven either way
        self.assertFalse(ws._registration_gone(self.ghost, True, self.common()))

    def test_a_reftable_repo_is_never_proven(self):
        os.makedirs(os.path.join(self.common(), "reftable"))
        self.assertFalse(ws._registration_gone(self.ghost, True, self.common()))

    def test_no_common_dir_is_not_proven(self):
        self.assertFalse(ws._registration_gone(self.ghost, True, None))

    # ---- the removal ----
    def test_removal_runs_lock_unlock_and_remove_for_that_path_and_never_prune(self):
        calls = []
        real = ws.gitx.run_git

        def spy(m, p, repo, *args, **kw):
            if args[:2] in (("worktree", "lock"), ("worktree", "unlock"), ("worktree", "remove"), ("worktree", "prune")):
                calls.append(args)
                return ws.gitx.GitResult(("git", *args), 0, "", "", False)
            return real(m, p, repo, *args, **kw)
        with self.with_ghost(), mock.patch.object(ws.gitx, "run_git", spy):
            out = ws.remove(self.m, "windows", self.ghost).to_json()
        self.assertTrue(out["registration_only"])
        self.assertEqual([a[1] for a in calls], ["lock", "unlock", "remove"])
        self.assertTrue(all(self.ghost in a for a in calls))
        self.assertIn("--force", calls[2])
        self.assertFalse(any(a[1] == "prune" for a in calls))

    def test_a_removal_that_disturbs_other_registrations_is_reported(self):
        real = worktrees.registrations
        seen = []

        def listing(m, p, repo, clone=None):
            rows = real(m, p, repo, clone)
            rows = [*rows, worktrees.WorktreeRow(repo.name, p, self.ghost, "ghost", "0" * 40, None, True, None)]
            if len(seen) >= 3:  # after the removal another registration has vanished
                rows = [r for r in rows if "bystander" not in r.path]
            seen.append(1)
            return rows

        def run(m, p, repo, *args, **kw):
            if args[:2] in (("worktree", "lock"), ("worktree", "unlock"), ("worktree", "remove")):
                return ws.gitx.GitResult(("git", *args), 0, "", "", False)
            return real_run(m, p, repo, *args, **kw)
        real_run = ws.gitx.run_git
        r = worktrees.new_worktree(self.m, "windows", "r", "bystander", start=None, path=None, detach=None)
        with mock.patch.object(worktrees, "registrations", listing), mock.patch.object(ws.gitx, "run_git", run):
            with self.assertRaises(Refused) as cm:
                ws.remove(self.m, "windows", self.ghost)
        self.assertIn("other registrations changed", str(cm.exception))
        self.assertTrue(os.path.isdir(r.path))

    def test_real_git_refuses_to_lock_a_registration_it_does_not_have_and_nothing_is_touched(self):
        r = worktrees.new_worktree(self.m, "windows", "r", "bystander", start=None, path=None, detach=None)
        Path(r.path, "work.txt").write_text("uncommitted\n")
        before = sorted(os.listdir(os.path.join(self.common(), "worktrees")))
        with self.with_ghost(), self.assertRaises(Refused):
            ws.remove(self.m, "windows", self.ghost)
        self.assertEqual(sorted(os.listdir(os.path.join(self.common(), "worktrees"))), before)
        self.assertEqual(Path(r.path, "work.txt").read_text(), "uncommitted\n")

    def test_a_prunable_registration_with_its_admin_dir_is_removed_alone(self):
        a = worktrees.new_worktree(self.m, "windows", "r", "a", start=None, path=None, detach=None).path
        b = worktrees.new_worktree(self.m, "windows", "r", "b", start=None, path=None, detach=None).path
        keep = worktrees.new_worktree(self.m, "windows", "r", "live", start=None, path=None, detach=None).path
        for x in (a, b):
            shutil_rmtree(x)
        self.assertTrue(ws.survey(self.m, "windows", a).registered)
        ws.remove(self.m, "windows", a)
        listed = git("worktree", "list", "--porcelain", cwd=self.win)
        self.assertNotIn(a, listed)
        self.assertIn(b, listed)  # the other leftover registration was not pruned
        self.assertIn(keep, listed)
        self.assertTrue(os.path.isdir(keep))

    def test_the_same_works_when_the_clones_dot_git_is_a_file(self):
        """A clone with a separate git dir has no <clone>/.git/worktrees; the admin dir is found through git's common dir."""
        sep = os.path.join(self.tmp.name, "sep-git-dir")
        shutil_move(os.path.join(self.win, ".git"), sep)
        Path(self.win, ".git").write_text(f"gitdir: {sep}\n")
        a = worktrees.new_worktree(self.m, "windows", "r", "a", start=None, path=None, detach=None).path
        b = worktrees.new_worktree(self.m, "windows", "r", "b", start=None, path=None, detach=None).path
        shutil_rmtree(a)
        shutil_rmtree(b)
        st = ws.survey(self.m, "windows", a)
        self.assertEqual(st.worktree_refs, ())  # was unknown-refs: the admin dir was looked for in the wrong place
        ws.remove(self.m, "windows", a)
        listed = git("worktree", "list", "--porcelain", cwd=self.win)
        self.assertNotIn(a, listed)
        self.assertIn(b, listed)


def shutil_rmtree(path):
    import shutil
    shutil.rmtree(path)


def shutil_move(src, dst):
    import shutil
    shutil.move(src, dst)
