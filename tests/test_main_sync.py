import dataclasses
import hashlib
import os
import tempfile
import unittest
from pathlib import Path

from stile import clones, gitx
from stile.errors import GitError, Refused
from tests.fixtures import git, two_clones


def _repo(m, merge):
    return dataclasses.replace(m.repos[0], merge=merge)


def _commit(clone, name, text="x\n", msg=None):
    Path(clone, name).write_text(text)
    git("add", name, cwd=clone)
    git("commit", "-m", msg or name, cwd=clone)
    return git("rev-parse", "HEAD", cwd=clone)


def _push_origin(clone):
    git("push", "origin", "main", cwd=clone)


class MainSyncTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.win, self.wsl, self.m = two_clones(self.tmp.name, self)

    def main(self, clone):
        return git("rev-parse", "refs/heads/main", cwd=clone)

    def test_pr_repo_syncs_from_origin(self):
        repo = _repo(self.m, "pr")
        new = _commit(self.win, "b.txt")
        _push_origin(self.win)
        for p, clone in (("wsl", self.wsl), ("windows", self.win)):
            self.assertEqual(clones.sync_main(self.m, p, repo), new)
            self.assertEqual(self.main(clone), new)

    def test_merge_placement_takes_origin_only_when_ahead(self):
        repo = _repo(self.m, "windows")
        old = self.main(self.win)
        # origin ahead
        other = os.path.join(self.tmp.name, "other")
        git("clone", os.path.join(self.tmp.name, "origin.git"), other, cwd=self.tmp.name)
        new = _commit(other, "c.txt")
        _push_origin(other)
        self.assertEqual(clones.sync_main(self.m, "windows", repo), new)
        self.assertEqual(self.main(self.win), new)
        # origin behind: local main moves ahead by landing
        landed = _commit(self.win, "d.txt")
        self.assertEqual(clones.sync_main(self.m, "windows", repo), landed)
        self.assertEqual(self.main(self.win), landed)
        sha, note = clones.sync_main_report(self.m, "windows", repo)
        self.assertEqual(sha, landed)
        self.assertIn("origin behind or diverged", note)
        # diverged: origin has a commit local main does not
        git("reset", "--hard", old, cwd=other)
        _commit(other, "e.txt")
        git("push", "-f", "origin", "main", cwd=other)
        sha, note = clones.sync_main_report(self.m, "windows", repo)
        self.assertEqual(sha, landed)
        self.assertIn("origin behind or diverged", note)
        self.assertEqual(self.main(self.win), landed)

    def test_direct_repo_follows_origin_and_never_resets_unpushed_commits(self):
        repo = _repo(self.m, "direct")
        for p in ("windows", "wsl"):
            self.assertEqual(repo.main_source(p), "origin")
        # origin ahead: fast-forward
        other = os.path.join(self.tmp.name, "other")
        git("clone", os.path.join(self.tmp.name, "origin.git"), other, cwd=self.tmp.name)
        base = self.main(self.win)
        new = _commit(other, "c.txt")
        _push_origin(other)
        self.assertEqual(clones.sync_main(self.m, "windows", repo), new)
        # unpushed local commit: left alone
        mine = _commit(self.win, "mine.txt")
        sha, note = clones.sync_main_report(self.m, "windows", repo)
        self.assertEqual((sha, self.main(self.win)), (mine, mine))
        self.assertEqual(note, clones.AHEAD_NOTE)
        # diverged: origin moves elsewhere; local commits kept, no backup branch, nothing reset
        git("reset", "--hard", base, cwd=other)
        _commit(other, "e.txt")
        git("push", "-f", "origin", "main", cwd=other)
        sha, note = clones.sync_main_report(self.m, "windows", repo)
        self.assertEqual((sha, note), (mine, clones.DIRECT_DIVERGED_NOTE))
        self.assertEqual(self.main(self.win), mine)
        self.assertEqual(git("branch", "--list", clones.BACKUP_PREFIX + "*", cwd=self.win), "")
        from stile import heal
        acts = heal.heal_main(self.m, "windows", repo, False)
        self.assertEqual([a["status"] for a in acts], ["failed"])
        self.assertEqual(self.main(self.win), mine)

    def test_guard_allows_main_commit_only_for_direct_repos(self):
        from stile.guard.rules import GitFacts
        for merge, expect in (("direct", False), ("windows", True), ("pr", True)):
            m = dataclasses.replace(self.m, repos=(_repo(self.m, merge),))
            facts = GitFacts(m, "windows")
            self.assertEqual(facts.head_is_main(self.win), expect, merge)

    def test_other_placement_syncs_from_bridge_remote(self):
        repo = _repo(self.m, "windows")
        new = _commit(self.win, "b.txt")
        self.assertEqual(clones.sync_main(self.m, "wsl", repo), new)
        self.assertEqual(self.main(self.wsl), new)
        self.assertEqual(git("rev-parse", "refs/remotes/windows/main", cwd=self.wsl), new)

    def test_dead_bridge_falls_back_to_origin_only_for_a_fast_forward(self):
        repo = _repo(self.m, "windows")
        git("remote", "set-url", "windows", "/nonexistent/bridge", cwd=self.wsl)
        sha, note = clones.sync_main_report(self.m, "wsl", repo)
        self.assertEqual(note, clones.BRIDGE_DOWN_NOTE)
        other = os.path.join(self.tmp.name, "other")
        git("clone", os.path.join(self.tmp.name, "origin.git"), other, cwd=self.tmp.name)
        new = _commit(other, "e.txt")
        _push_origin(other)
        self.assertEqual(clones.sync_main(self.m, "wsl", repo), new)
        self.assertEqual(self.main(self.wsl), new)
        _commit(self.wsl, "local.txt")  # local main ahead of origin: not a fast-forward, so the bridge is needed
        with self.assertRaises(GitError):
            clones.sync_main_report(self.m, "wsl", repo)

    def test_bridge_returning_resets_main_and_keeps_the_fallback_tip_as_a_backup(self):
        repo = _repo(self.m, "windows")
        windows_url = git("remote", "get-url", "windows", cwd=self.wsl)
        git("remote", "set-url", "windows", "/nonexistent/bridge", cwd=self.wsl)
        other = os.path.join(self.tmp.name, "other")
        git("clone", os.path.join(self.tmp.name, "origin.git"), other, cwd=self.tmp.name)
        ahead = _commit(other, "m2.txt")  # origin lands M2; Windows main does not have it
        _push_origin(other)
        windows_main = self.main(self.win)
        self.assertEqual(clones.sync_main_report(self.m, "wsl", repo), (ahead, clones.BRIDGE_DOWN_NOTE))
        git("remote", "set-url", "windows", windows_url, cwd=self.wsl)
        sha, note = clones.sync_main_report(self.m, "wsl", repo)
        self.assertEqual(sha, windows_main)
        self.assertEqual(self.main(self.wsl), windows_main)
        self.assertIn("main-backup", note)
        backup = f"{clones.BACKUP_PREFIX}{ahead[:12]}"
        self.assertEqual(git("rev-parse", f"refs/heads/{backup}", cwd=self.wsl), ahead)  # nothing lost

    def test_cas_refuses_divergence(self):
        repo = _repo(self.m, "windows")
        _commit(self.win, "b.txt")
        mine = _commit(self.wsl, "mine.txt")
        with self.assertRaises(Refused) as ctx:
            clones.fast_forward(self.m, "wsl", repo, "main", self.main(self.win), mine)
        self.assertIn("local main diverged from windows", str(ctx.exception))
        self.assertEqual(self.main(self.wsl), mine)

    def test_diverged_main_resyncs_and_keeps_a_backup(self):
        repo = _repo(self.m, "windows")
        theirs = _commit(self.win, "b.txt")
        mine = _commit(self.wsl, "mine.txt")
        git("checkout", "--detach", cwd=self.wsl)
        sha, note = clones.sync_main_report(self.m, "wsl", repo)
        self.assertEqual(sha, theirs)
        self.assertEqual(self.main(self.wsl), theirs)
        backup = clones.BACKUP_PREFIX + mine[:12]
        self.assertEqual(git("rev-parse", f"refs/heads/{backup}", cwd=self.wsl), mine)
        self.assertIn(backup, note)

    def test_diverged_main_in_a_clean_root_follows(self):
        repo = _repo(self.m, "windows")
        theirs = _commit(self.win, "b.txt")
        mine = _commit(self.wsl, "mine.txt")  # the root has main checked out
        self.assertEqual(clones.sync_main(self.m, "wsl", repo), theirs)
        self.assertEqual(self.main(self.wsl), theirs)
        self.assertTrue(Path(self.wsl, "b.txt").exists())
        self.assertFalse(Path(self.wsl, "mine.txt").exists())
        self.assertEqual(git("rev-parse", "refs/heads/" + clones.BACKUP_PREFIX + mine[:12], cwd=self.wsl), mine)

    def test_untracked_files_in_the_root_do_not_block(self):
        repo = _repo(self.m, "windows")
        theirs = _commit(self.win, "b.txt")
        Path(self.wsl, "notes.txt").write_text("mine")  # the root has main checked out
        self.assertEqual(clones.sync_main(self.m, "wsl", repo), theirs)
        self.assertTrue(Path(self.wsl, "b.txt").exists())
        self.assertEqual("mine", Path(self.wsl, "notes.txt").read_text())

    def test_diverged_main_in_a_dirty_root_is_refused_but_backed_up(self):
        repo = _repo(self.m, "windows")
        _commit(self.win, "b.txt")
        mine = _commit(self.wsl, "mine.txt")
        Path(self.wsl, "a.txt").write_text("edited\n")
        with self.assertRaises(Refused):
            clones.sync_main(self.m, "wsl", repo)
        self.assertEqual(self.main(self.wsl), mine)
        self.assertEqual(git("rev-parse", "refs/heads/" + clones.BACKUP_PREFIX + mine[:12], cwd=self.wsl), mine)

    def test_detached_root_checkout_untouched(self):
        repo = _repo(self.m, "windows")
        git("checkout", "--detach", cwd=self.wsl)
        before = hashlib.sha256(Path(self.wsl, "a.txt").read_bytes()).hexdigest()
        _commit(self.win, "b.txt")
        clones.sync_main(self.m, "wsl", repo)
        self.assertEqual(hashlib.sha256(Path(self.wsl, "a.txt").read_bytes()).hexdigest(), before)
        self.assertFalse(Path(self.wsl, "b.txt").exists())
        self.assertEqual(git("status", "--porcelain", cwd=self.wsl), "")

    def test_configure_sets_remote_pushurl_refspec_and_unsets_prune_expire(self):
        repo = self.m.repos[0]
        git("config", "gc.worktreePruneExpire", "now", cwd=self.wsl)
        cmds = clones.configure(self.m, "wsl", repo)
        self.assertTrue(all(isinstance(c, str) for c in cmds))
        cfg = lambda k: git("config", "--get", k, cwd=self.wsl)
        self.assertEqual(cfg("remote.windows.pushurl"), "NO_PUSH")
        self.assertEqual(cfg("remote.windows.url"), "git://127.0.0.1:9418/r")
        self.assertEqual(cfg("remote.windows.fetch"), "+refs/heads/*:refs/remotes/windows/*")
        self.assertEqual(cfg("remote.windows.tagOpt"), "--no-tags")
        self.assertEqual(cfg("pull.ff"), "only")
        self.assertEqual(cfg("worktree.useRelativePaths"), "false")
        self.assertEqual(gitx.run_git(self.m, "wsl", self.wsl, "config", "--get", "gc.worktreePruneExpire",
                                      check=False).code, 1)
        clones.configure(self.m, "wsl", repo)  # idempotent, unset ignored
        # and when the remote is absent
        git("remote", "remove", "windows", cwd=self.wsl)
        clones.configure(self.m, "wsl", repo)
        self.assertEqual(cfg("remote.windows.pushurl"), "NO_PUSH")
        # windows side uses the wsl port
        clones.configure(self.m, "windows", repo)
        self.assertEqual(git("config", "--get", "remote.wsl.url", cwd=self.win), "git://127.0.0.1:9419/r")


class SyncCheckedOutMainTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.win, self.wsl, self.m = two_clones(self.tmp.name, self)
        self.repo = _repo(self.m, "pr")
        pusher = os.path.join(self.tmp.name, "pusher")
        git("clone", os.path.join(self.tmp.name, "origin.git"), pusher, cwd=self.tmp.name)
        self.new = _commit(pusher, "b.txt")
        git("push", "origin", "main", cwd=pusher)
        self.old = git("rev-parse", "main", cwd=self.wsl)

    def test_linked_worktree_on_main_refused(self):
        git("checkout", "--detach", cwd=self.wsl)
        wt = os.path.join(self.tmp.name, "linked")
        git("worktree", "add", wt, "main", cwd=self.wsl)
        files = sorted(os.listdir(wt))
        with self.assertRaises(Refused) as cm:
            clones.sync_main(self.m, "wsl", self.repo)
        self.assertIn("linked", str(cm.exception))
        self.assertEqual(git("rev-parse", "main", cwd=self.wsl), self.old)
        self.assertEqual(git("rev-parse", "HEAD", cwd=wt), self.old)
        self.assertEqual(sorted(os.listdir(wt)), files)
        self.assertEqual(git("status", "--porcelain", cwd=wt), "")

    def test_clean_root_on_main_advances_working_tree(self):
        self.assertEqual(clones.sync_main(self.m, "wsl", self.repo), self.new)
        self.assertTrue(Path(self.wsl, "b.txt").exists())
        self.assertEqual(git("status", "--porcelain", cwd=self.wsl), "")

    def test_dirty_root_on_main_refused(self):
        Path(self.wsl, "a.txt").write_text("dirty\n")
        with self.assertRaises(Refused):
            clones.sync_main(self.m, "wsl", self.repo)
        self.assertEqual(git("rev-parse", "main", cwd=self.wsl), self.old)
        self.assertEqual(Path(self.wsl, "a.txt").read_text(), "dirty\n")


if __name__ == "__main__":
    unittest.main()
