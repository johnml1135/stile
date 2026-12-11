import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from unittest import mock

from stile import cli, twin
from stile.machine import RepoFacts
from tests.fixtures import GIT, git, two_clones


class TwinTest(unittest.TestCase):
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

    def test_twin_new_detached_on_both_with_ref(self):
        r = twin.new_twin(self.m, "windows", "r", "main", run_other=self.run_other)
        s12 = self.sha[:12]
        self.assertEqual(r.sha, self.sha)
        self.assertEqual(r.ref, f"refs/stile/twin/{s12}")
        for clone in (self.win, self.wsl):
            self.assertEqual(git("rev-parse", r.ref, cwd=clone), self.sha)
        self.assertEqual(set(r.paths), {"windows", "wsl"})
        for path in r.paths.values():
            self.assertEqual(os.path.basename(path), f"twin-{s12}")
            self.assertEqual(git("rev-parse", "HEAD", cwd=path), self.sha)
            self.assertEqual(git("branch", "--show-current", cwd=path), "")
        again = twin.new_twin(self.m, "windows", "r", self.sha, run_other=self.run_other)
        self.assertEqual(again.paths, r.paths)

    def test_twin_remove_cleans_worktrees_and_refs(self):
        r = twin.new_twin(self.m, "windows", "r", "main", run_other=self.run_other)
        out = twin.remove_twin(self.m, "windows", "r", self.sha, run_other=self.run_other)
        self.assertTrue(out["removed"])
        for path in r.paths.values():
            self.assertFalse(os.path.exists(path))
        for clone in (self.win, self.wsl):
            res = subprocess.run([GIT, "-C", clone, "rev-parse", "--verify", "-q", r.ref], capture_output=True)
            self.assertNotEqual(res.returncode, 0)

    def refs(self, clone):
        return git("for-each-ref", "refs/stile/twin/", cwd=clone)

    def assert_clean(self):
        for clone in (self.win, self.wsl):
            self.assertEqual(self.refs(clone), "")
            self.assertEqual(len(git("worktree", "list", cwd=clone).splitlines()), 1)

    def test_own_side_create_failure_leaves_no_ref(self):
        from stile import worktrees
        from stile.errors import Refused
        with mock.patch.object(worktrees, "new_worktree", side_effect=Refused("nope")):
            with self.assertRaises(Refused):
                twin.new_twin(self.m, "windows", "r", "main", run_other=self.run_other)
        self.assert_clean()

    def test_peer_worktree_failure_rolls_back_both_sides(self):
        from stile.errors import StileError

        def flaky(argv, **kw):
            if "worktree" in argv:
                return subprocess.CompletedProcess(argv, 1, '{"ok": false, "error": {"kind": "refused", '
                                                    '"message": "boom"}}', "")
            return self.run_other(argv)
        with self.assertRaises(StileError):
            twin.new_twin(self.m, "windows", "r", "main", run_other=flaky)
        self.assertEqual(self.refs(self.win), "")
        self.assertEqual(len(git("worktree", "list", cwd=self.win).splitlines()), 1)
        # Fetch may have created a peer ref; without a creation result, retain peer resources.
        self.assertIn("refs/stile/twin/", self.refs(self.wsl))

    def failing_hook(self, only):
        from stile import worktrees
        bad = worktrees.HookRun("failed (1): boom", True, ("boom",))
        return mock.patch.object(worktrees, "_run_repo_hook", lambda p, path, text, env=None, prefix=(): bad if p == only else None)

    def test_failed_hook_on_own_side_fails_the_twin_and_rolls_back(self):
        from stile.errors import Refused
        with self.failing_hook("windows"):
            with self.assertRaises(Refused) as cm:
                twin.new_twin(self.m, "windows", "r", "main", run_other=self.run_other)
        self.assertIn("rolled back", str(cm.exception))
        self.assert_clean()

    def test_failed_hook_on_peer_side_fails_the_twin_and_removes_both_worktrees(self):
        from stile.errors import Refused
        with self.failing_hook("wsl"):
            with self.assertRaises(Refused):
                twin.new_twin(self.m, "windows", "r", "main", run_other=self.run_other)
        self.assert_clean()

    def test_fetch_failure_keeps_preexisting_dirty_peer_twin(self):
        from stile.errors import StileError
        result = twin.new_twin(self.m, 'windows', 'r', 'main', run_other=self.run_other)
        peer = result.paths['wsl']
        twin.remove_twin(self.m, 'windows', 'r', self.sha, local_only=True)
        dirty = os.path.join(peer, 'untracked-owner-work.txt')
        with open(dirty, 'w', encoding='utf-8') as f:
            f.write('preserve me')
        def fail_fetch(argv, **kw):
            if 'fetch-other' in argv:
                return subprocess.CompletedProcess(argv, 1, '{"ok":false,"error":{"message":"fetch failed"}}', '')
            return self.run_other(argv)
        with self.assertRaises(StileError):
            twin.new_twin(self.m, 'windows', 'r', 'main', run_other=fail_fetch)
        with open(dirty, encoding='utf-8') as f:
            self.assertEqual(f.read(), 'preserve me')
        self.assertTrue(os.path.isdir(peer))

    def test_head_mismatch_rolls_back_peer_worktree_too(self):
        from stile.errors import StileError

        def liar(argv, **kw):
            res = self.run_other(argv)
            if "worktree" in argv:
                body = json.loads(res.stdout)
                body["head"] = "0" * 40
                return subprocess.CompletedProcess(argv, 0, json.dumps(body), "")
            return res
        with self.assertRaises(StileError) as cm:
            twin.new_twin(self.m, "windows", "r", "main", run_other=liar)
        self.assertIn("not " + self.sha, str(cm.exception))
        self.assert_clean()

    def test_rollback_errors_do_not_mask_the_original(self):
        from stile.errors import Refused

        def broken(argv, **kw):
            if "worktree" in argv:
                res = self.run_other(argv)
                body = json.loads(res.stdout)
                body["head"] = "0" * 40
                return subprocess.CompletedProcess(argv, 0, json.dumps(body), "")
            if "twin" in argv:
                raise OSError("gone")
            return self.run_other(argv)
        with self.assertRaises(Refused) as cm:
            twin.new_twin(self.m, "windows", "r", "main", run_other=broken)
        self.assertIn("not " + self.sha, str(cm.exception))
        self.assertTrue(getattr(cm.exception, "__notes__", None))

    def test_short_sha_remove_resolves_or_refuses(self):
        from stile.errors import Refused
        r = twin.new_twin(self.m, "windows", "r", "main", run_other=self.run_other)
        with self.assertRaises(Refused):
            twin.remove_twin(self.m, "windows", "r", "ffffff", run_other=self.run_other)
        self.assertTrue(all(os.path.exists(x) for x in r.paths.values()))
        out = twin.remove_twin(self.m, "windows", "r", self.sha[:8], run_other=self.run_other)
        self.assertTrue(out["removed"])
        self.assert_clean()
