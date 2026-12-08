import contextlib
import dataclasses
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from stile import cli, fetch
from stile.errors import GitError, Refused, Unreachable, Usage
from stile.machine import RepoFacts
from tests.fixtures import git, two_clones

HEX = set("0123456789abcdef")


def _commit(clone, name):
    Path(clone, name).write_text(name)
    git("add", name, cwd=clone)
    git("commit", "-m", name, cwd=clone)
    return git("rev-parse", "HEAD", cwd=clone)


class FetchOtherTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.win, self.wsl, self.m = two_clones(self.tmp.name, self)
        self.repo = self.m.repos[0]
        self.url = self.wsl
        patch = mock.patch.object(RepoFacts, "bridge_url", lambda s, m, served_by: self.url)
        patch.start()
        self.addCleanup(patch.stop)
        # work on wsl: branches wip/a and feature/x, plus refs outside heads
        git("checkout", "-b", "wip/a", cwd=self.wsl)
        self.a = _commit(self.wsl, "a.txt")
        git("checkout", "-b", "feature/x", "main", cwd=self.wsl)
        self.x = _commit(self.wsl, "x.txt")
        git("update-ref", "refs/stile/mg/1", self.a, cwd=self.wsl)
        git("update-ref", "refs/stile/twin/abc", self.x, cwd=self.wsl)

    def fo(self, refs=(), main=False, dests=None, p="windows"):
        return fetch.fetch_other(self.m, p, self.repo, list(refs), main, dests)

    def rev(self, ref, cwd=None):
        return git("rev-parse", ref, cwd=cwd or self.win)

    def test_no_ref_fetches_all_heads_into_remotes_other(self):
        res = self.fo()
        self.assertEqual(res.refs["refs/remotes/wsl/wip/a"], self.a)
        self.assertEqual(res.refs["refs/remotes/wsl/feature/x"], self.x)
        self.assertIn("refs/remotes/wsl/main", res.refs)

    def test_full_ref_default_destination(self):
        res = self.fo(["refs/heads/feature/x"])
        self.assertEqual(res.refs, {"refs/remotes/wsl/feature/x": self.x})

    def test_refs_stile_keep_name(self):
        res = self.fo(["refs/stile/mg/1", "refs/stile/twin/abc"])
        self.assertEqual(res.refs, {"refs/stile/mg/1": self.a, "refs/stile/twin/abc": self.x})

    def test_other_ref_namespaces_are_not_a_destination(self):
        with self.assertRaises(Refused):
            self.fo(["refs/heads/feature/x"], dests=["refs/other/x"])

    def test_pattern_maps_and_lists_every_ref(self):
        git("branch", "wip/b", self.a, cwd=self.wsl)
        res = self.fo(["refs/heads/wip/*"])
        self.assertEqual(set(res.refs), {"refs/remotes/wsl/wip/a", "refs/remotes/wsl/wip/b"})
        for sha in res.refs.values():
            self.assertEqual(len(sha), 40)
            self.assertTrue(set(sha) <= HEX)

    def test_pattern_matching_nothing_is_empty_map_exit_0(self):
        self.assertEqual(self.fo(["refs/heads/nothing/*"]).refs, {})

    def test_dest_must_be_pattern_iff_ref_is(self):
        with self.assertRaises(Usage):
            self.fo(["refs/heads/wip/*"], dests=["refs/remotes/wsl/wip/a"])
        with self.assertRaises(Usage):
            self.fo(["refs/heads/feature/x"], dests=["refs/remotes/wsl/f/*"])
        self.assertEqual(Usage.exit_code, 2)

    def test_custom_dest(self):
        res = self.fo(["refs/heads/wip/*"], dests=["refs/remotes/wsl/d/*"])
        self.assertEqual(res.refs, {"refs/remotes/wsl/d/a": self.a})

    def test_pattern_prune_stays_inside_destination(self):
        self.fo()
        git("checkout", "main", cwd=self.wsl)
        git("branch", "-D", "wip/a", cwd=self.wsl)
        res = self.fo(["refs/heads/wip/*"])
        self.assertEqual(res.refs, {})
        self.rev("refs/remotes/wsl/main")
        self.rev("refs/remotes/wsl/feature/x")
        with self.assertRaises(AssertionError):
            self.rev("refs/remotes/wsl/wip/a")

    def test_dest_outside_fetch_namespaces_refused_and_branches_intact(self):
        git("branch", "local-only", cwd=self.win)
        before = git("for-each-ref", "--format=%(refname) %(objectname)", cwd=self.win)
        for ref, dest in (("refs/heads/zzz/*", "refs/heads/*"), ("refs/heads/zzz/*", "refs/*"),
                          ("refs/heads/zzz/*", "refs/tags/*"), ("refs/heads/feature/x", "refs/heads/main"),
                          ("refs/heads/zzz/*", "refs/remotes/windows/*"), ("refs/heads/zzz/*", "refs/remotes/*")):
            with self.assertRaises((Refused, Usage), msg=dest):
                self.fo([ref], dests=[dest])
        self.assertEqual(git("for-each-ref", "--format=%(refname) %(objectname)", cwd=self.win), before)

    def test_dest_shape_like_ref_shape(self):
        for dest in ("refs/stile/", "refs/stile//*", "refs/*/*", "refs/stile/a/"):
            with self.assertRaises(Usage, msg=dest):
                self.fo(["refs/heads/feature/x"], dests=[dest])
        with self.assertRaises(Usage):
            self.fo(["refs/heads/zzz/*"], dests=["/*"])

    def test_allowed_dest_namespaces(self):
        res = self.fo(["refs/heads/wip/*"], dests=["refs/stile/x/*"])
        self.assertEqual(res.refs, {"refs/stile/x/a": self.a})

    def test_timeout_is_unreachable(self):
        real = fetch.gitx.run_git

        def slow(m, p, repo, *args, **kw):
            if args and args[0] == "fetch":
                return fetch.gitx.GitResult(("git", *args), -1, "", "", True)
            return real(m, p, repo, *args, **kw)
        with mock.patch.object(fetch.gitx, "run_git", slow), self.assertRaises(Unreachable):
            self.fo()

    def test_wrong_pushurl_refused(self):
        git("remote", "set-url", "--push", "wsl", self.wsl, cwd=self.win)
        with self.assertRaises(Refused):
            self.fo()

    def test_wrong_url_refused(self):
        self.url = self.wsl + "-other"
        with self.assertRaises(Refused):
            self.fo()

    def test_unreachable_bridge_exits_5(self):
        gone = os.path.join(self.tmp.name, "missing")
        git("remote", "set-url", "wsl", gone, cwd=self.win)
        self.url = gone
        with self.assertRaises(Unreachable):
            self.fo()
        self.assertEqual(Unreachable.exit_code, 5)

    def test_missing_explicit_ref_is_git_error_not_unreachable(self):
        with self.assertRaises(GitError):
            self.fo(["refs/heads/nope"])

    def test_main_flag_fast_forwards_when_other_is_merge_placement(self):
        repo = dataclasses.replace(self.repo, merge="wsl")
        git("checkout", "main", cwd=self.wsl)
        new = _commit(self.wsl, "m.txt")
        res = fetch.fetch_other(self.m, "windows", repo, [], True)
        self.assertEqual(res.main, new)
        self.assertEqual(self.rev("refs/heads/main"), new)

    def test_main_flag_leaves_main_when_other_is_not_merge_placement(self):
        repo = dataclasses.replace(self.repo, merge="windows")
        before = self.rev("refs/heads/main")
        git("checkout", "main", cwd=self.wsl)
        _commit(self.wsl, "m.txt")
        res = fetch.fetch_other(self.m, "windows", repo, [], True)
        self.assertIsNone(res.main)
        self.assertEqual(self.rev("refs/heads/main"), before)


class EntryPointTest(unittest.TestCase):
    def test_commands_registered_after_plain_import(self):
        root = str(Path(__file__).resolve().parent.parent)
        code = f"import sys; sys.path.insert(0, {root!r}); import stile.cli as c; print(sorted(c.COMMANDS))"
        out = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True).stdout
        self.assertIn("clone-configure", out)
        self.assertIn("fetch-other", out)
