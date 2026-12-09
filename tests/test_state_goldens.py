"""Golden `worktree state --json` documents for real fixture repos, which external sweepers can pin to (schema 1).

One file per scenario under tests/golden/state/. A change to a blocker code, its wording, overridable flag or a state
field shows up here as a diff a sweeper's owner can read. Regenerate with STILE_WRITE_GOLDEN=1 and review the diff.
"""
import contextlib
import io
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from stile import cli, worktrees
from tests import fixtures
from tests.fixtures import git, two_clones

GOLDEN = Path(__file__).parent / "golden" / "state"


class StateGoldenTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.win, self.wsl, self.m = two_clones(self.tmp.name, self)

    def new(self, branch, detach=None):
        return worktrees.new_worktree(self.m, "windows", "r", branch, start=None, path=None, detach=detach)

    def commit(self, cwd, name, text="x\n", msg=None):
        Path(cwd, name).write_text(text)
        git("add", name, cwd=cwd)
        git("commit", "-q", "-m", msg or name, cwd=cwd)

    def state(self, path, *flags):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), mock.patch("stile.cli.detect", return_value="windows"), \
                mock.patch("stile.cli.load", return_value=self.m):
            code = cli.main(["worktree", "state", path, "--json", *flags])
        self.assertEqual(code, 0)
        return json.loads(buf.getvalue())

    def scrub(self, doc):
        text = json.dumps(doc, indent=1, sort_keys=True)
        for real in {os.path.realpath(self.tmp.name), self.tmp.name}:
            for form in (real, real.replace("\\", "\\\\"), real.replace("\\", "/")):
                text = text.replace(form, "<TMP>")
        text = text.replace("\\\\", "/")  # a Windows path in JSON: the golden keeps one spelling
        text = re.sub(r"detached-[0-9a-f]{6,}", "detached-<SHA>", text)
        doc = json.loads(text)
        for w in doc["worktrees"]:
            w["head"] = "<HEAD>" if w["head"] else None
            w["last_activity"] = "<TIME>" if w["last_activity"] else None
        for k in ("stile", "placement"):
            doc.pop(k, None)
        return doc

    def check(self, name, doc):
        got = self.scrub(doc)
        path = GOLDEN / f"{name}.json"
        if os.environ.get("STILE_WRITE_GOLDEN"):
            GOLDEN.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(got, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
        self.assertEqual(got, json.loads(path.read_text(encoding="utf-8")), name)

    def test_a_clean_worktree_may_go(self):
        r = self.new("clean")
        self.check("clean", self.state(r.path))

    def test_squash_merged_branch_may_go_with_its_branch(self):
        r = self.new("sq")
        self.commit(r.path, "f.txt", "f\n")
        self.commit(self.win, "f.txt", "f\n", msg="squash of sq")  # the same change landed on main by another commit
        self.check("squash-merged", self.state(r.path, "--action", "remove-branch"))

    def test_unpushed_commit_blocks_the_branch(self):
        r = self.new("lonely")
        self.commit(r.path, "only.txt", "only here\n")
        self.check("unpushed-branch", self.state(r.path, "--action", "remove-branch"))

    def test_dirty_tree_is_overridable(self):
        r = self.new("d")
        Path(r.path, "u.txt").write_text("u")
        self.check("dirty", self.state(r.path))

    def test_keep_marker_is_not_overridable(self):
        r = self.new("k")
        Path(r.path, ".stile-keep").write_text("")
        self.check("keep-marker", self.state(r.path))

    def test_detached_commits_on_no_branch(self):
        r = self.new(None, detach=git("rev-parse", "HEAD", cwd=self.win))
        self.commit(r.path, "d.txt", "d\n")
        self.check("detached-unique", self.state(r.path))
