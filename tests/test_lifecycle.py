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

    def test_an_ignored_nested_repo_that_cannot_be_read_blocks_the_twin_remove(self):
        path = self.make()
        nested = os.path.join(path, "vendor-clone")
        git("init", "-q", nested, cwd=path)
        Path(nested, "work.txt").write_text("only here\n")
        git("add", "work.txt", cwd=nested)
        git("commit", "-q", "-m", "only here", cwd=nested)
        exclude = git("rev-parse", "--git-path", "info/exclude", cwd=path)
        exclude = exclude if os.path.isabs(exclude) else os.path.join(path, exclude)
        os.makedirs(os.path.dirname(exclude), exist_ok=True)
        with open(exclude, "a") as f:
            f.write("vendor-clone/\n")
        Path(nested, ".git", "HEAD").write_text("garbage\n")  # git can no longer read its state
        st = ws.survey(self.m, "windows", path)
        self.assertEqual([k for _, k in st.nested_repos], ["unknown"])
        with self.assertRaises(ws.RemovalRefused) as cm:
            self.remove_local()
        self.assertIn("nested-repo-unknown", {b.code for b in cm.exception.verdict.blockers})
        self.assertNotIn("nested-repo-unknown", twin.REMOVE_ALLOW | twin.ROLLBACK_ALLOW)
        self.assertTrue(os.path.isdir(nested))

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
                # an unconfirmed manifest with no cache also leaves the [worktree] keep rules unknown (#77)
                self.assertEqual([b.code for b in v.blockers], (["manifest-error"] if "manifest_unconfirmed" in what else []) + ["keep"])
                with self.assertRaises(ws.RemovalRefused):
                    ws.remove(m, "wsl", path, force=True)
                self.assertTrue(os.path.isdir(path))
                other = worktrees.new_worktree(m, "wsl", "r", "b" + str(len(what)), start=None, path=None, detach=None).path
                self.assertIsNone(ws.survey(m, "wsl", other).keep)
                if "manifest_unconfirmed" in what:
                    with self.assertRaises(ws.RemovalRefused):
                        ws.remove(m, "wsl", other)
                else:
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
        manifest.write_cache(state, r.name, "not [valid toml", "a" * 40)  # a refused cache is unknown, not absent
        bad = manifest.attach_cached(m, "wsl", state).repos[0]
        self.assertTrue(bad.manifest_unconfirmed)
        self.assertTrue(bad.manifest_error)
        os.remove(manifest.cache_file(state, r.name))  # a lost cache with its key still there
        manifest.write_cache(state, r.name, "", "a" * 40)
        os.remove(manifest.cache_file(state, r.name))
        self.assertFalse(manifest.confirmed(state, r.name))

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

    @unittest.skipUnless(os.path.isdir("/proc"), "reap reads /proc, which Windows has not")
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


class GoneFolderTest(unittest.TestCase):
    """#29: a registered worktree whose folder is gone is cleared through its admin dir, one registration at a time.
    git never lists a registration without an admin dir, so the cases are about finding that admin dir."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.win, self.wsl, self.m = two_clones(self.tmp.name, self)

    def common(self):
        return os.path.join(self.win, ".git")

    def listed_set(self):
        """The folders git lists, compared as stile compares them (real paths, case folded on Windows)."""
        out = git("worktree", "list", "--porcelain", "-z", cwd=self.win).split("\0")
        return {worktrees._norm(x[len("worktree "):]) for x in out if x.startswith("worktree ")}

    def test_a_prunable_registration_with_its_admin_dir_is_removed_alone(self):
        a = worktrees.new_worktree(self.m, "windows", "r", "a", start=None, path=None, detach=None).path
        b = worktrees.new_worktree(self.m, "windows", "r", "b", start=None, path=None, detach=None).path
        keep = worktrees.new_worktree(self.m, "windows", "r", "live", start=None, path=None, detach=None).path
        for x in (a, b):
            shutil_rmtree(x)
        self.assertTrue(ws.survey(self.m, "windows", a).registered)
        ws.remove(self.m, "windows", a)
        listed = self.listed_set()
        self.assertNotIn(worktrees._norm(a), listed)
        self.assertIn(worktrees._norm(b), listed)  # the other leftover registration was not pruned
        self.assertIn(worktrees._norm(keep), listed)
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
        listed = self.listed_set()
        self.assertNotIn(worktrees._norm(a), listed)
        self.assertIn(worktrees._norm(b), listed)

    def gone_with_pointer(self, branch, rewrite):
        """A worktree holding a commit only in refs/worktree/precious, its folder deleted and its gitdir rewritten."""
        a = worktrees.new_worktree(self.m, "windows", "r", branch, start=None, path=None, detach=None).path
        Path(a, "x.txt").write_text("precious\n")
        git("add", "x.txt", cwd=a)
        git("commit", "-q", "-m", "precious", cwd=a)
        sha = git("rev-parse", "HEAD", cwd=a)
        git("update-ref", "refs/worktree/precious", sha, cwd=a)
        git("reset", "-q", "--hard", "HEAD~1", cwd=a)
        admin = git("rev-parse", "--absolute-git-dir", cwd=a)
        shutil_rmtree(a)
        Path(admin, "gitdir").write_text(rewrite(a, admin))
        return a, admin, sha

    def listed_path(self, branch):
        out = git("worktree", "list", "--porcelain", "-z", cwd=self.win).split("\0")
        paths = [x[len("worktree "):] for x in out if x.startswith("worktree ")]
        return next(x for x in paths if os.path.basename(os.path.normpath(x)).startswith(branch) or branch in x)

    def test_pointers_git_accepts_are_matched_so_the_refs_are_read(self):
        """Repro from the review: no `/.git` suffix, a trailing slash, a doubled slash, a relative pointer. Each is listed by
        git; stile must find the admin dir, see refs/worktree/precious and refuse, never answer yes."""
        variants = {
            "nosuffix": lambda a, admin: a + "\n",
            "slash": lambda a, admin: a + "/.git/\n",
            "dslash": lambda a, admin: a.replace("/windows/", "//windows/") + "/.git\n",
            "rel": lambda a, admin: os.path.relpath(os.path.join(a, ".git"), admin).replace(os.sep, "/") + "\n",  # git writes forward slashes
        }
        for name, rewrite in variants.items():
            with self.subTest(name):
                a, admin, sha = self.gone_with_pointer(name, rewrite)
                path = self.listed_path(name)
                st = ws.survey(self.m, "windows", path)
                self.assertTrue(st.registered)
                self.assertEqual([r for r, _ in st.worktree_refs or ()], ["refs/worktree/precious"])
                v = ws.verdict(st)
                self.assertFalse(v.may_remove)
                self.assertIn("worktree-refs", [b.code for b in v.blockers])
                with self.assertRaises(ws.RemovalRefused):
                    ws.remove(self.m, "windows", path)
                self.assertTrue(os.path.isdir(admin))
                self.assertEqual(Path(admin, "refs", "worktree", "precious").read_text().strip(), sha)

    def test_a_listed_worktree_whose_admin_dir_cannot_be_matched_is_never_a_yes(self):
        a, admin, sha = self.gone_with_pointer("odd", lambda a, admin: a + "\n")
        path = self.listed_path("odd")
        with mock.patch.object(ws, "_pointer_path", lambda admin, back: back + ".no-match"):
            st = ws.survey(self.m, "windows", path)
        self.assertIsNone(st.worktree_refs)
        v = ws.verdict(st)
        self.assertFalse(v.may_remove)
        self.assertIn("unknown-refs", [b.code for b in v.blockers])
        self.assertTrue(os.path.isdir(admin))


def shutil_rmtree(path):
    import shutil
    shutil.rmtree(path)


def shutil_move(src, dst):
    import shutil
    shutil.move(src, dst)
