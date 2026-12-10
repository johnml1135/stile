import contextlib
import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from stile import cli, gitx, worktrees
from stile.errors import GitError, Refused
from tests.fixtures import git, two_clones, posix_only


def _norm(p):
    return os.path.normcase(os.path.realpath(p))


class WorktreesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.win, self.wsl, self.m = two_clones(self.tmp.name, self)
        self.root = os.path.join(self.tmp.name, "windows", "r.worktrees")

    def new(self, branch, **kw):
        kw.setdefault("start", None)
        kw.setdefault("path", None)
        kw.setdefault("detach", None)
        return worktrees.new_worktree(self.m, "windows", "r", branch, **kw)

    def cli(self, *argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), mock.patch("stile.cli.detect", return_value="windows"), \
                mock.patch("stile.cli.load", return_value=self.m):
            code = cli.main(list(argv))
        return code, buf.getvalue()

    def test_new_creates_then_reuses_same_branch(self):
        a = self.new("feat")
        self.assertTrue(a.created)
        self.assertEqual(len(a.head), 40)
        b = self.new("feat")
        self.assertFalse(b.created)
        self.assertEqual(a.path, b.path)
        code, out = self.cli("worktree", "new", "r", "feat")
        self.assertEqual(code, 0)
        self.assertEqual(Path(out.strip().splitlines()[-1]), Path(a.path))

    @posix_only
    def test_repo_hook_comes_from_the_default_branch_and_failure_is_loud(self):
        d = os.path.join(self.tmp.name, "hooked")
        os.makedirs(d)
        self.assertIsNone(worktrees._run_repo_hook("wsl", d, None))
        text = "pwd > ran.txt\necho fetched map\n"
        self.assertIsNone(worktrees._run_repo_hook("windows", d, text))
        ok = worktrees._run_repo_hook("wsl", d, text)
        self.assertEqual((ok.note, ok.failed), ("ok: fetched map", False))
        self.assertEqual(_norm(Path(d, "ran.txt").read_text().strip()), _norm(d))
        bad = worktrees._run_repo_hook("wsl", d, "echo one\necho no gh >&2\nexit 3\n")
        self.assertEqual((bad.note, bad.failed), ("failed (3): no gh", True))
        self.assertEqual(bad.output, ("one", "no gh"))

    def test_hook_timeout_is_a_failure(self):
        d = os.path.join(self.tmp.name, "slow")
        os.makedirs(d)
        with mock.patch.object(worktrees, "HOOK_TIMEOUT_S", 1):
            run = worktrees._run_repo_hook("wsl", d, "echo started\nsleep 30\n")
        self.assertTrue(run.failed)
        self.assertEqual(run.note, "failed (timeout after 1 s; its process group was killed)")

    @posix_only
    def test_hook_timeout_kills_the_whole_process_group(self):
        d = os.path.join(self.tmp.name, "orphan")
        os.makedirs(d)
        with mock.patch.object(worktrees, "HOOK_TIMEOUT_S", 1):
            run = worktrees._run_repo_hook("wsl", d, "sleep 60 &\necho $! > child.pid\nsleep 60\n")
        self.assertTrue(run.failed)
        pid = int(Path(d, "child.pid").read_text())
        for _ in range(50):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.1)
        else:
            os.kill(pid, 9)
            self.fail("the hook's background child survived the timeout")

    def test_failed_hook_exits_nonzero_keeps_worktree_and_prints_path_last(self):
        hook = worktrees.HookRun("failed (3): no gh", True, ("fetching", "no gh"))
        with mock.patch.object(worktrees, "_run_repo_hook", return_value=hook):
            code, out = self.cli("worktree", "new", "r", "hooked")
            self.assertNotEqual(code, 0)
            lines = out.strip().splitlines()
            self.assertIn("  no gh", lines)
            self.assertTrue(any("FAILED" in line and "kept" in line for line in lines))
            self.assertTrue(os.path.isdir(lines[-1]))  # the worktree is there and its path is the last line
            code, out = self.cli("worktree", "new", "r", "hooked2", "--json")
            self.assertNotEqual(code, 0)
            data = json.loads(out)
            self.assertFalse(data["ok"])
            self.assertTrue(data["hook_failed"] and data["hook_output"] == ["fetching", "no gh"])
            self.assertTrue(os.path.isdir(data["path"]) and data["created"])
        ok = worktrees.HookRun("ok: seeded", False, ("seeded",))
        with mock.patch.object(worktrees, "_run_repo_hook", return_value=ok):
            code, out = self.cli("worktree", "new", "r", "hooked3", "--json")
            data = json.loads(out)
            self.assertEqual((code, data["ok"], data["hook"]), (0, True, "ok: seeded"))
            self.assertNotIn("hook_failed", data)

    def test_repo_hook_text_is_read_from_the_default_branch(self):
        # The script is read from the default branch, not from a branch that carries its own.
        main = self.m.repo("r").main
        self.assertIsNone(worktrees._repo_hook_text(self.m, "windows", self.win, main))
        git("checkout", "-q", "-b", "evil", cwd=self.win)
        os.makedirs(os.path.join(self.win, ".stile"))
        Path(self.win, ".stile", "on-worktree-new").write_bytes(b"echo evil\n")  # bytes: write_text would store CRLF on Windows
        git("add", "-A", cwd=self.win)
        git("commit", "-q", "-m", "hook", cwd=self.win)
        self.assertIsNone(worktrees._repo_hook_text(self.m, "windows", self.win, main))
        git("checkout", "-q", main, cwd=self.win)
        git("merge", "-q", "evil", cwd=self.win)
        self.assertEqual(worktrees._repo_hook_text(self.m, "windows", self.win, main), "echo evil\n")

    def test_existing_other_dir_refused(self):
        os.makedirs(os.path.join(self.root, "feat"))
        with self.assertRaises(Refused):
            self.new("feat")
        self.new("other")
        with self.assertRaises(Refused):
            self.new("feat2", path=os.path.join(self.root, "other"))

    def test_other_placements_branch_refused_with_twin_hint(self):
        git("branch", "wfeat", cwd=self.win)
        git("fetch", "windows", cwd=self.wsl)
        with self.assertRaises(Refused) as cm:
            worktrees.new_worktree(self.m, "wsl", "r", "wfeat", start=None, path=None, detach=None)
        self.assertIn("stile twin new", str(cm.exception))

    def test_default_path_convention(self):
        r = self.new("x/y")
        self.assertEqual(_norm(r.path), _norm(os.path.join(self.root, "x-y")))
        self.assertEqual(worktrees.worktree_name("a/b/c"), "a-b-c")

    def test_slash_branch_path_and_collision_refused(self):
        self.new("a-b")
        with self.assertRaises(Refused):
            self.new("a/b")
        code, out = self.cli("worktree", "new", "r", "a/b", "--json")
        self.assertEqual(code, 1)

    def test_path_with_space_and_unicode(self):
        p = os.path.join(self.tmp.name, "windows", "My Repo.worktrees", "ünï")
        r = self.new("sp", path=p)
        self.assertTrue(r.created)
        rows = worktrees.list_worktrees(self.m, "windows", "r", dirty=True)
        self.assertIn(_norm(p), [_norm(x.path) for x in rows])

    def test_list_dirty_and_timeout_gives_null(self):
        r = self.new("dd")
        Path(r.path, "u.txt").write_text("u")
        rows = {_norm(x.path): x for x in worktrees.list_worktrees(self.m, "windows", None, dirty=True)}
        self.assertEqual(rows[_norm(r.path)].dirty, 1)
        self.assertEqual(rows[_norm(r.path)].branch, "dd")
        self.assertIsNone(worktrees.list_worktrees(self.m, "windows", "r", dirty=False)[0].dirty)
        real = gitx.run_git

        def fake(m, p, repo, *args, **kw):
            if "status" in args:
                raise GitError(gitx.GitResult(("git",), -1, "", "", True))
            return real(m, p, repo, *args, **kw)
        with mock.patch("stile.gitx.run_git", fake):
            rows = worktrees.list_worktrees(self.m, "windows", "r", dirty=True)
        self.assertTrue(rows and all(x.dirty is None for x in rows))

    def test_remove_refuses_dirty_and_foreign(self):
        r = self.new("rm")
        Path(r.path, "u.txt").write_text("u")
        with self.assertRaises(Refused):
            worktrees.remove_worktree(self.m, "windows", r.path, force=False)
        with self.assertRaises(Refused) as cm:
            worktrees.remove_worktree(self.m, "windows", os.path.join(self.tmp.name, "wsl", "r.worktrees", "z"),
                                      force=False)
        self.assertIn("wsl", str(cm.exception))
        with self.assertRaises(Refused):  # --force alone never deletes unsaved work
            worktrees.remove_worktree(self.m, "windows", r.path, force=True)
        out = worktrees.remove_worktree(self.m, "windows", r.path, force=True, rescue=True)
        self.assertEqual(out["removed"], r.path)
        self.assertFalse(os.path.exists(r.path))

    @posix_only
    def test_remove_resolves_relative_and_tilde_paths_on_wsl(self):
        """A relative or ~ path is the caller's wsl path, not the windows placement's (it used to be refused as such)."""
        seen = []
        args = mock.Mock(force=False, delete_branch=False, json=True, delete_data=[])
        with mock.patch("stile.worktrees.remove_worktree", lambda m, p, path, **kw: seen.append(path) or {"removed": path}):
            args.path = "r.worktrees/x"
            worktrees.cmd_worktree_remove(self.m, "wsl", args)
            args.path = "~/r.worktrees/x"
            worktrees.cmd_worktree_remove(self.m, "wsl", args)
        self.assertEqual(seen, [os.path.abspath("r.worktrees/x"), os.path.expanduser("~/r.worktrees/x")])

    def _plain_wsl_worktree(self, name):
        """A worktree made by plain `git worktree add` under the wsl root, as when the Windows bridge was down."""
        path = os.path.join(self.tmp.name, "wsl", "r.worktrees", name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        git("worktree", "add", "-q", "-b", f"tmp/{name}", path, "main", cwd=self.wsl)
        return path

    def test_remove_accepts_a_plain_git_worktree_on_the_wsl_root(self):
        path = self._plain_wsl_worktree("plain")
        out = worktrees.remove_worktree(self.m, "wsl", path, force=False, busy_wait_s=0)
        self.assertEqual(out["removed"], path)
        self.assertFalse(os.path.exists(path))

    def test_remove_a_plain_git_worktree_by_relative_path_and_keeps_safety_checks(self):
        path = self._plain_wsl_worktree("rel")
        Path(path, "u.txt").write_text("u")
        args = mock.Mock(force=False, delete_branch=False, json=True, delete_data=[])
        old = os.getcwd()
        self.addCleanup(os.chdir, old)
        os.chdir(os.path.dirname(path))
        args.path = "rel"
        with mock.patch.object(worktrees, "BUSY_WAIT_S", 0), self.assertRaises(Refused) as cm:
            worktrees.cmd_worktree_remove(self.m, "wsl", args)
        self.assertIn("uncommitted", str(cm.exception))
        os.remove(os.path.join(path, "u.txt"))
        os.chdir(old)
        os.chdir(os.path.dirname(path))
        out = worktrees.cmd_worktree_remove(self.m, "wsl", args)
        self.assertEqual(out["removed"], path)

    def test_remove_still_refuses_mnt_and_peer_paths_on_wsl(self):
        with self.assertRaises(Refused) as cm:
            worktrees.remove_worktree(self.m, "wsl", "/mnt/c/work/r.worktrees/x", force=False)
        self.assertIn("windows placement", str(cm.exception))
        with self.assertRaises(Refused) as cm:
            worktrees.remove_worktree(self.m, "wsl", os.path.join(self.tmp.name, "windows", "r.worktrees", "x"),
                                      force=False)
        self.assertIn("windows placement", str(cm.exception))

    def _with_submodule(self):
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
        return r

    def test_remove_clean_worktree_with_submodule(self):
        r = self._with_submodule()
        out = worktrees.remove_worktree(self.m, "windows", r.path, force=False)
        self.assertEqual(out["removed"], r.path)
        self.assertFalse(os.path.exists(r.path))

    def test_remove_refuses_dirty_submodule_by_name(self):
        r = self._with_submodule()
        Path(r.path, "machine", "u.txt").write_text("u")
        with self.assertRaises(Refused) as cm:
            worktrees.remove_worktree(self.m, "windows", r.path, force=False)
        self.assertIn("machine", str(cm.exception))
        self.assertIn("uncommitted", str(cm.exception))
        self.assertTrue(os.path.exists(r.path))

    def test_remove_refuses_unpushed_submodule_commit_by_name(self):
        r = self._with_submodule()
        sm = os.path.join(r.path, "machine")
        Path(sm, "g.txt").write_text("g")
        git("add", "-A", cwd=sm)
        git("commit", "-q", "-m", "local", cwd=sm)
        with self.assertRaises(Refused) as cm:
            worktrees.remove_worktree(self.m, "windows", r.path, force=False)
        self.assertIn("machine", str(cm.exception))
        self.assertIn("unpushed", str(cm.exception))
        self.assertTrue(os.path.exists(r.path))

    def test_remove_never_deletes_branch(self):
        r = self.new("keep")
        code, out = self.cli("worktree", "remove", r.path, "--json")
        self.assertEqual(json.loads(out)["removed"], r.path)
        git("rev-parse", "--verify", "refs/heads/keep", cwd=self.win)
        r = self.new("keep")
        code, out = self.cli("worktree", "remove", "--force", r.path, "--json")
        self.assertEqual(json.loads(out)["removed"], r.path)

    def _advance_main(self, n=1):
        for i in range(n):
            Path(self.win, f"m{i}.txt").write_text("x\n")
            git("add", ".", cwd=self.win)
            git("commit", "-m", f"main {i}", cwd=self.win)

    def test_new_branch_has_no_reuse_note(self):
        self.assertNotIn("reuse", self.new("fresh").to_json())

    def test_leftover_branch_behind_main_is_refused_with_fix_hint(self):
        git("branch", "old", cwd=self.win)
        self._advance_main(2)
        with self.assertRaises(Refused) as cm:
            self.new("old")
        msg = str(cm.exception)
        self.assertIn("2 commits behind main", msg)
        self.assertIn("0 commits not on main", msg)
        self.assertIn("--reset-to-main", msg)
        self.assertIn("new branch name", msg)
        code, out = self.cli("worktree", "new", "r", "old")
        self.assertEqual(code, 1)
        self.assertFalse(os.path.exists(os.path.join(self.root, "old")))

    def test_reset_to_main_fast_forwards_a_leftover(self):
        git("branch", "old", cwd=self.win)
        self._advance_main(2)
        code, out = self.cli("worktree", "new", "r", "old", "--reset-to-main", "--json")
        self.assertEqual(code, 0)
        d = json.loads(out)
        self.assertTrue(d["reuse"]["reset"])
        main = git("rev-parse", "main", cwd=self.win).strip()
        self.assertEqual(d["head"], main)
        self.assertEqual(git("rev-parse", "old", cwd=self.win).strip(), main)

    def test_reset_to_main_refused_when_branch_has_unique_commits(self):
        r = self.new("work")
        Path(r.path, "w.txt").write_text("w\n")
        git("add", ".", cwd=r.path)
        git("commit", "-m", "work", cwd=r.path)
        worktrees.remove_worktree(self.m, "windows", r.path, force=False)
        self._advance_main()
        with self.assertRaises(Refused) as cm:
            self.new("work", reset_to_main=True)
        self.assertIn("1 commit not on main", str(cm.exception))

    def test_unique_work_is_reused_with_a_plain_message(self):
        r = self.new("work")
        Path(r.path, "w.txt").write_text("w\n")
        git("add", ".", cwd=r.path)
        git("commit", "-m", "work", cwd=r.path)
        tip = git("rev-parse", "HEAD", cwd=r.path).strip()
        worktrees.remove_worktree(self.m, "windows", r.path, force=False)
        self._advance_main(2)
        code, out = self.cli("worktree", "new", "r", "work", "--json")
        d = json.loads(out)
        self.assertEqual(d["reuse"]["unique"], 1)
        msg = f"reused existing branch work at {tip[:8]}, 2 commits behind main, 1 commit not on main"
        self.assertEqual(d["reuse"]["message"], msg)
        r = self.new("work")  # already present now: idempotent, no refusal
        self.assertFalse(r.created)
        worktrees.remove_worktree(self.m, "windows", r.path, force=False)
        code, out = self.cli("worktree", "new", "r", "work")
        self.assertEqual(code, 0)
        self.assertIn(msg, out)

    def test_reset_to_main_on_missing_branch_refused(self):
        with self.assertRaises(Refused):
            self.new("nope", reset_to_main=True)

    def test_detached_new_unchanged(self):
        sha = git("rev-parse", "main", cwd=self.win).strip()
        r = self.new(None, detach=sha)
        self.assertTrue(r.created)
        self.assertNotIn("reuse", r.to_json())

    def test_delete_branch_removes_a_merged_branch(self):
        r = self.new("done")
        code, out = self.cli("worktree", "remove", r.path, "--delete-branch", "--json")
        self.assertEqual(json.loads(out)["branch_deleted"], "done")
        self.assertEqual(git("branch", "--list", "done", cwd=self.win).strip(), "")

    def test_delete_branch_keeps_an_unmerged_branch_and_says_why(self):
        r = self.new("wip")
        Path(r.path, "w.txt").write_text("w\n")
        git("add", ".", cwd=r.path)
        git("commit", "-m", "wip", cwd=r.path)
        code, out = self.cli("worktree", "remove", r.path, "--delete-branch")
        self.assertEqual(code, 0)
        self.assertIn("kept branch wip", out)
        self.assertIn("not fully merged", out)
        git("rev-parse", "--verify", "refs/heads/wip", cwd=self.win)

    def test_remove_without_flag_leaves_merged_branch(self):
        r = self.new("stay")
        code, out = self.cli("worktree", "remove", r.path, "--json")
        self.assertNotIn("branch_deleted", json.loads(out))
        git("rev-parse", "--verify", "refs/heads/stay", cwd=self.win)

    def _squash_merged(self, name):
        """A branch with a commit whose content main already holds through a different (squash) commit."""
        r = self.new(name)
        Path(r.path, "w.txt").write_text("w\n")
        git("add", ".", cwd=r.path)
        git("commit", "-m", "work", cwd=r.path)
        Path(self.win, "w.txt").write_text("w\n")
        git("add", ".", cwd=self.win)
        git("commit", "-m", "squash of work", cwd=self.win)
        return r

    def test_squash_merged_branch_is_a_leftover_and_reset_works(self):
        r = self._squash_merged("sq")
        worktrees.remove_worktree(self.m, "windows", r.path, force=False)
        with self.assertRaises(Refused) as cm:
            self.new("sq")
        self.assertIn("content already in main (squash-merged)", str(cm.exception))
        self.assertIn("--reset-to-main", str(cm.exception))
        code, out = self.cli("worktree", "new", "r", "sq", "--reset-to-main")
        self.assertEqual(code, 0)
        self.assertIn("content already in main (squash-merged)", out)
        self.assertEqual(git("rev-parse", "sq", cwd=self.win), git("rev-parse", "main", cwd=self.win))

    def test_delete_branch_deletes_squash_merged_branch(self):
        r = self._squash_merged("sq")
        code, out = self.cli("worktree", "remove", r.path, "--delete-branch")
        self.assertEqual(code, 0)
        self.assertIn("content already in main (squash-merged)", out)
        self.assertEqual(git("branch", "--list", "sq", cwd=self.win), "")

    def test_reset_refused_when_branch_is_checked_out_elsewhere(self):
        self.new("busy")
        self._advance_main()
        with self.assertRaises(Refused) as cm:
            self.new("busy", path=os.path.join(self.tmp.name, "windows", "other"), reset_to_main=True)
        self.assertIn("already checked out at", str(cm.exception))

    def test_delete_branch_kept_when_checked_out_elsewhere(self):
        r = self.new("shared")
        other = os.path.join(self.tmp.name, "windows", "other")
        git("worktree", "add", "--force", other, "shared", cwd=self.win)
        code, out = self.cli("worktree", "remove", r.path, "--delete-branch")
        self.assertEqual(code, 0)
        self.assertIn("checked out at", out)
        git("rev-parse", "--verify", "refs/heads/shared", cwd=self.win)

    def test_busy_scan_refuses_on_wsl(self):
        proc = os.path.join(self.tmp.name, "proc")
        os.makedirs(os.path.join(proc, "42"))
        r = worktrees.new_worktree(self.m, "wsl", "r", "b1", start=None, path=None, detach=None)
        try:
            os.symlink(r.path, os.path.join(proc, "42", "cwd"), target_is_directory=True)
        except OSError:
            self.skipTest("no symlinks")
        clock = [0.0]
        with self.assertRaises(Refused):  # still there after the wait
            worktrees.remove_worktree(self.m, "wsl", r.path, force=True, proc_root=proc,
                                      sleep=lambda s: clock.__setitem__(0, clock[0] + s), clock=lambda: clock[0])
        self.assertGreaterEqual(clock[0], worktrees.BUSY_WAIT_S)

    @posix_only
    def test_running_exe_or_mapped_file_under_the_worktree_refuses_with_cwd_elsewhere(self):
        r = worktrees.new_worktree(self.m, "wsl", "r", "b1", start=None, path=None, detach=None)
        for kind in ("exe", "maps"):
            proc = os.path.join(self.tmp.name, "proc-" + kind)
            os.makedirs(os.path.join(proc, "42"))
            app = os.path.join(r.path, "bin", "app")
            try:
                if kind == "exe":
                    os.symlink(app + " (deleted)", os.path.join(proc, "42", "exe"))
                else:
                    Path(proc, "42", "maps").write_text("7f-80 r-xp 0 08:01 1 " + app + "\n")
            except OSError:
                self.skipTest("no symlinks")
            clock = [0.0]
            with self.assertRaises(Refused) as cm:
                worktrees.remove_worktree(self.m, "wsl", r.path, force=True, proc_root=proc,
                                          sleep=lambda s: clock.__setitem__(0, clock[0] + s), clock=lambda: clock[0])
            self.assertIn("executable or mapped file", str(cm.exception))
            self.assertTrue(os.path.exists(r.path))

    def test_keep_build_marker_at_the_root_refuses_removal(self):
        r = worktrees.new_worktree(self.m, "wsl", "r", "b1", start=None, path=None, detach=None)
        Path(r.path, ".stile-keep").write_text("")
        with self.assertRaises(Refused) as cm:
            worktrees.remove_worktree(self.m, "wsl", r.path, force=True, proc_root=os.path.join(self.tmp.name, "none"))
        self.assertIn(".stile-keep", str(cm.exception))
        self.assertTrue(os.path.exists(r.path))

    def test_keep_file_in_a_build_dir_refuses_removal(self):
        r = worktrees.new_worktree(self.m, "wsl", "r", "b1", start=None, path=None, detach=None)
        os.makedirs(os.path.join(r.path, "src", "obj"))
        Path(r.path, "src", "obj", ".keep").write_text("")
        with self.assertRaises(Refused) as cm:
            worktrees.remove_worktree(self.m, "wsl", r.path, force=True, proc_root=os.path.join(self.tmp.name, "none"))
        self.assertIn(".keep", str(cm.exception))
        self.assertTrue(os.path.exists(r.path))

    def test_a_process_leaving_during_the_wait_lets_the_removal_go_ahead(self):
        proc = os.path.join(self.tmp.name, "proc")
        os.makedirs(os.path.join(proc, "42"))
        r = worktrees.new_worktree(self.m, "wsl", "r", "b1", start=None, path=None, detach=None)
        link = os.path.join(proc, "42", "cwd")
        try:
            os.symlink(r.path, link, target_is_directory=True)
        except OSError:
            self.skipTest("no symlinks")
        worktrees.remove_worktree(self.m, "wsl", r.path, force=True, proc_root=proc,
                                  sleep=lambda s: os.remove(link), clock=lambda: 0.0)  # the shell exits
        self.assertFalse(os.path.exists(r.path))

    def test_commands_registered(self):
        for name in ("worktree new", "worktree list", "worktree remove", "worktree adopt", "twin new", "twin remove"):
            self.assertIn(name, cli.COMMANDS)
