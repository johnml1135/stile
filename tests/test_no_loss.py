"""The never-lose-work suite: adversarial cases through the public removal interface.

Every case drives `stile worktree remove` (with --delete-branch, --rescue, --force) or `worktree state --action
remove-branch` through cli.main and then asserts that no commit and no file content is gone. Work survives in one of two
ways: the command refused (the worktree and branch are still there), or the content is held by a ref that outlives the
command (a branch, a refs/stile/rescue/ ref, or the default branch). A case that loses work today is marked
a known_loss test naming its issue (none is open now).
"""
import functools
import contextlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from stile import cli, gitx, heal, scratch, worktree_state as ws, worktrees
from tests import fixtures
from tests.fixtures import git, two_clones
from tests.test_scratch import ScratchCase

SURVIVING = ("refs/heads", "refs/stile")  # refs that outlive a removal; remote-tracking refs are not trusted


class LossObserved(AssertionError):
    """Raised by a known_loss test at the point where it sees the specific, known loss."""


def known_loss(issue):
    """Mark a test as an expected failure for one known loss (an issue). Only LossObserved counts as that loss; any
    other exception in the body is reported as an error, so an unrelated breakage cannot hide behind the marker."""
    def deco(fn):
        @unittest.expectedFailure
        @functools.wraps(fn)
        def inner(self):
            try:
                fn(self)
            except LossObserved:
                raise
            except BaseException as e:  # reported by the cleanup, which is outside the expected-failure window
                def rethrow():
                    raise e
                self.addCleanup(rethrow)
                raise LossObserved(f"unrelated failure in a known-loss test for {issue}: {e!r}") from e
        return inner
    return deco


class NoLossCase(unittest.TestCase):
    _tick = 0

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.win, self.wsl, self.m = two_clones(self.tmp.name, self)

    # ---- helpers ----
    def new(self, branch="a"):
        return worktrees.new_worktree(self.m, "windows", "r", branch, start=None, path=None, detach=None)

    def commit(self, cwd, name, text="x\n", msg=None):
        Path(cwd, name).parent.mkdir(parents=True, exist_ok=True)
        Path(cwd, name).write_text(text)
        git("add", "-f", name, cwd=cwd)
        self.raw_commit(cwd, msg or name)

    def raw_commit(self, cwd, msg, *extra):
        NoLossCase._tick += 1  # distinct dates so equal trees do not collapse into one sha
        d = f"2030-01-01T00:00:{NoLossCase._tick % 60:02d}+0000"
        env = {**os.environ, **fixtures._GIT_ENV, "GIT_AUTHOR_DATE": d, "GIT_COMMITTER_DATE": d}
        subprocess.run([fixtures.GIT, "commit", "-q", *extra, "-m", msg], cwd=cwd, env=env, check=True,
                       capture_output=True)

    def cli(self, *argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), mock.patch("stile.cli.detect", return_value="windows"), \
                mock.patch("stile.cli.load", return_value=self.m):
            code = cli.main(list(argv))
        return code, buf.getvalue()

    def remove(self, path, *flags):
        code, out = self.cli("worktree", "remove", path, "--json", *flags)
        return code, json.loads(out) if out.strip().startswith("{") else {}

    def sha(self, ref, cwd=None):
        return git("rev-parse", ref, cwd=cwd or self.win)

    def tree(self, sha):
        """{path: blob sha} of every file in a commit."""
        out = git("ls-tree", "-r", sha, cwd=self.win)
        return {line.split("\t", 1)[1]: line.split()[2] for line in out.splitlines() if line}

    def surviving_tips(self):
        out = git("for-each-ref", "--format=%(objectname)", *SURVIVING, cwd=self.win)
        return set(out.split())

    def holds(self, sha):
        """Is every file of commit `sha` held, byte for byte, by a surviving ref (or is the commit itself reachable)?"""
        tips = self.surviving_tips()
        for tip in tips:
            if subprocess.run([fixtures.GIT, "merge-base", "--is-ancestor", sha, tip], cwd=self.win).returncode == 0:
                return True
        held = {}
        for tip in tips:
            held.update(self.tree(tip))
        want = self.tree(sha)
        return all(held.get(p) == b for p, b in want.items())

    def assertCommitsKept(self, *shas):
        for s in shas:
            self.assertTrue(self.holds(s), f"commit {s[:12]} is no longer held by any branch or rescue ref")

    def assertRefused(self, code, out):
        self.assertNotEqual(code, 0, out)

    def read(self, path):
        return Path(path).read_text()


class DeleteDataTest(NoLossCase):
    def test_delete_data_lets_go_of_the_named_file_and_nothing_else(self):  # #155
        r = self.new()
        self.commit(r.path, ".gitignore", "*.fwdata\n*.log\n")
        self.commit(r.path, "src.txt", "a\n")
        tip = self.sha("a")
        work = {"src.txt": "edited\n", "note.txt": "untracked\n", "run.log": "ignored\n", "stay.fwdata": "<stay/>"}
        for name, text in {**work, "go.fwdata": "<go/>"}.items():
            Path(r.path, name).write_text(text)
        flags = ("--delete-data", "go.fwdata", "--delete-branch")
        for name in ("stay.fwdata", "run.log", "note.txt", "src.txt"):  # each one blocks until it is gone
            code, out = self.remove(r.path, *flags)
            self.assertRefused(code, out)
            for kept, text in work.items():
                self.assertEqual(self.read(os.path.join(r.path, kept)), text, kept)
            del work[name]
            if name == "src.txt":
                git("checkout", "--", name, cwd=r.path)
            else:
                os.unlink(os.path.join(r.path, name))
        code, out = self.remove(r.path, *flags)
        self.assertEqual(code, 0, out)
        self.assertCommitsKept(tip)


class CommittedWorkTest(NoLossCase):
    def test_content_only_in_a_merge_commit_after_a_squash(self):
        r = self.new()
        self.commit(r.path, "a1.txt", "a\n")
        self.commit(self.win, "old.txt")
        old = self.sha("main")
        self.commit(self.win, "a1.txt", "a\n", msg="squash of a")
        git("merge", "--no-commit", "--no-ff", old, cwd=r.path)
        Path(r.path, "secret.txt").write_text("secret\n")
        git("add", ".", cwd=r.path)
        self.raw_commit(r.path, "merge")
        tip = self.sha("a")
        code, out = self.remove(r.path, "--delete-branch")
        self.assertCommitsKept(tip)
        self.assertEqual(out.get("branch_kept"), "a")
        git("rev-parse", "--verify", "refs/heads/a", cwd=self.win)

    def test_squash_then_an_extra_commit_keeps_the_branch(self):
        r = self.new()
        self.commit(r.path, "w.txt", "w\n")
        self.commit(self.win, "w.txt", "w\n", msg="squash of a")
        self.commit(r.path, "extra.txt", "extra\n")
        tip = self.sha("a")
        code, out = self.remove(r.path, "--delete-branch")
        self.assertEqual(out.get("branch_kept"), "a")
        self.assertCommitsKept(tip)

    def test_squash_then_an_extra_commit_state_refuses_the_branch(self):
        r = self.new()
        self.commit(r.path, "w.txt", "w\n")
        self.commit(self.win, "w.txt", "w\n", msg="squash of a")
        self.commit(r.path, "extra.txt", "extra\n")
        code, out = self.cli("worktree", "state", r.path, "--action", "remove-branch", "--json")
        row = json.loads(out)["worktrees"][0]
        self.assertIn("branch-unmerged", [b["code"] for b in row["verdict"]["blockers"]])

    def test_partial_squash_keeps_the_branch(self):
        r = self.new()
        self.commit(r.path, "one.txt", "1\n")
        self.commit(r.path, "two.txt", "2\n")
        self.commit(self.win, "one.txt", "1\n", msg="partial squash")  # main took only the first file
        tip = self.sha("a")
        code, out = self.remove(r.path, "--delete-branch")
        self.assertEqual(out.get("branch_kept"), "a")
        self.assertCommitsKept(tip)

    def test_landed_on_origin_only_then_a_local_commit(self):
        r = self.new()
        self.commit(r.path, "w.txt", "w\n")
        git("push", "-q", "origin", "a:main", cwd=r.path)
        git("fetch", "-q", "origin", cwd=self.win)
        self.commit(r.path, "later.txt", "later\n")  # after the push: on no remote
        tip = self.sha("a")
        code, out = self.remove(r.path, "--delete-branch")
        self.assertEqual(out.get("branch_kept"), "a")
        self.assertCommitsKept(tip)

    def test_pushed_but_unmerged_branch_is_kept(self):
        r = self.new()
        self.commit(r.path, "w.txt", "w\n")
        git("push", "-q", "origin", "a", cwd=r.path)
        tip = self.sha("a")
        code, out = self.remove(r.path, "--delete-branch")
        self.assertEqual(out.get("branch_kept"), "a")
        self.assertCommitsKept(tip)

    def test_force_never_deletes_an_unlanded_branch(self):
        r = self.new()
        self.commit(r.path, "w.txt", "w\n")
        tip = self.sha("a")
        code, out = self.remove(r.path, "--delete-branch", "--force")
        self.assertEqual(out.get("branch_kept"), "a")
        self.assertCommitsKept(tip)

    def test_plain_remove_keeps_the_branch(self):
        r = self.new()
        self.commit(r.path, "w.txt", "w\n")
        tip = self.sha("a")
        self.remove(r.path)
        self.assertCommitsKept(tip)

    def test_branch_checked_out_elsewhere_is_not_deleted(self):
        r = self.new()
        other = os.path.join(self.tmp.name, "windows", "dup")
        git("worktree", "add", "--force", other, "a", cwd=self.win)
        tip = self.sha("a")
        code, out = self.remove(r.path, "--delete-branch")
        self.assertCommitsKept(tip)
        git("rev-parse", "--verify", "refs/heads/a", cwd=self.win)
        self.assertTrue(os.path.isdir(other))

    def test_state_remove_branch_never_says_yes_for_unique_commits(self):
        r = self.new()
        self.commit(r.path, "w.txt", "w\n")
        code, out = self.cli("worktree", "state", r.path, "--action", "remove-branch", "--json")
        self.assertFalse(json.loads(out)["worktrees"][0]["verdict"]["may_remove"])


class DetachedTest(NoLossCase):
    def detached(self):
        sha = self.sha("main")
        return worktrees.new_worktree(self.m, "windows", "r", None, start=None, path=None, detach=sha)

    def test_detached_with_unique_commits_is_refused(self):
        r = self.detached()
        self.commit(r.path, "d.txt", "d\n")
        tip = self.sha("HEAD", r.path)
        code, out = self.remove(r.path)
        self.assertRefused(code, out)
        self.assertTrue(os.path.isdir(r.path))
        self.assertEqual(self.read(os.path.join(r.path, "d.txt")), "d\n")
        self.assertEqual(self.sha("HEAD", r.path), tip)

    def test_force_does_not_override_detached_unique(self):
        r = self.detached()
        self.commit(r.path, "d.txt", "d\n")
        code, out = self.remove(r.path, "--force")
        self.assertRefused(code, out)
        self.assertTrue(os.path.isdir(r.path))

    def test_rescue_saves_the_commits_under_a_ref(self):
        r = self.detached()
        self.commit(r.path, "d.txt", "d\n")
        tip = self.sha("HEAD", r.path)
        code, out = self.remove(r.path, "--rescue")
        self.assertEqual(code, 0, out)
        self.assertFalse(os.path.exists(r.path))
        self.assertTrue(out.get("rescued", "").startswith("refs/stile/rescue/"))
        self.assertEqual(self.sha(out["rescued"]), tip)
        self.assertCommitsKept(tip)

    def test_rescue_with_a_dirty_tree_still_refuses(self):
        r = self.detached()
        self.commit(r.path, "d.txt", "d\n")
        Path(r.path, "d.txt").write_text("edited\n")
        code, out = self.remove(r.path, "--rescue")
        self.assertRefused(code, out)
        self.assertEqual(self.read(os.path.join(r.path, "d.txt")), "edited\n")

    def test_detached_at_a_commit_on_a_branch_is_removable_without_loss(self):
        self.commit(self.win, "m.txt", "m\n")
        r = self.detached()
        code, out = self.remove(r.path)
        self.assertEqual(code, 0, out)
        self.assertCommitsKept(self.sha("main"))


class UncommittedTest(NoLossCase):
    def test_modified_tracked_file_refuses(self):
        r = self.new()
        Path(r.path, "a.txt").write_text("edited\n")
        code, out = self.remove(r.path)
        self.assertRefused(code, out)
        self.assertEqual(self.read(os.path.join(r.path, "a.txt")), "edited\n")

    def test_untracked_file_refuses(self):
        r = self.new()
        Path(r.path, "scratch.txt").write_text("precious\n")
        for flags in ((), ("--delete-branch",), ("--rescue",)):
            code, out = self.remove(r.path, *flags)
            self.assertRefused(code, out)
            self.assertEqual(self.read(os.path.join(r.path, "scratch.txt")), "precious\n")

    def test_staged_new_file_refuses(self):
        r = self.new()
        Path(r.path, "s.txt").write_text("staged\n")
        git("add", "s.txt", cwd=r.path)
        code, out = self.remove(r.path)
        self.assertRefused(code, out)
        self.assertTrue(os.path.exists(os.path.join(r.path, "s.txt")))

    def test_force_with_rescue_saves_then_deletes_uncommitted_work(self):
        # --rescue --force speaks for the tree once its loose files are saved in a verified commit; --force alone
        # refuses (#44); committed work never goes.
        r = self.new()
        self.commit(r.path, "w.txt", "w\n")
        Path(r.path, "scratch.txt").write_text("gone\n")
        tip = self.sha("a")
        code, out = self.remove(r.path, "--force")
        self.assertRefused(code, out)
        self.assertTrue(os.path.exists(os.path.join(r.path, "scratch.txt")))
        code, out = self.remove(r.path, "--force", "--rescue")
        self.assertEqual(code, 0, out)
        self.assertFalse(os.path.exists(r.path))
        self.assertCommitsKept(tip)
        self.assertIn("scratch.txt", self.tree(out["files_rescued"]["ref"]))

    def ignored_worktree(self, rel, text="secret-config\n", ignore="*.env\nout-cache/\n"):
        r = self.new()
        self.commit(r.path, ".gitignore", ignore)
        Path(r.path, rel).parent.mkdir(parents=True, exist_ok=True)
        Path(r.path, rel).write_text(text)
        self.assertEqual(git("status", "--porcelain", cwd=r.path), "")
        return r

    def test_ignored_precious_file_blocks_removal(self):
        # Issue #23 (and #12): a local .env is ignored, so git would delete it without a word; stile refuses.
        r = self.ignored_worktree("local.env")
        code, out = self.remove(r.path)
        self.assertRefused(code, out)
        self.assertIn("local.env", out["error"]["message"])
        self.assertEqual(self.read(os.path.join(r.path, "local.env")), "secret-config\n")
        code, out = self.remove(r.path, "--rescue")  # rescue is for commits and refs, not files
        self.assertRefused(code, out)
        self.assertEqual(self.read(os.path.join(r.path, "local.env")), "secret-config\n")

    def test_ignored_precious_file_in_a_wholly_ignored_dir_blocks(self):
        r = self.ignored_worktree("out-cache/db.sqlite", ignore="out-cache/\n")
        code, out = self.remove(r.path)
        self.assertRefused(code, out)
        self.assertTrue(os.path.exists(os.path.join(r.path, "out-cache/db.sqlite")))

    def test_ignored_build_output_does_not_block(self):
        r = self.new()
        self.commit(r.path, ".gitignore", "bin/\nobj/\n__pycache__/\n*.pyc\n")
        for rel in ("bin/Debug/x.dll", "obj/y.o", "pkg/__pycache__/m.pyc", "m.pyc"):
            Path(r.path, rel).parent.mkdir(parents=True, exist_ok=True)
            Path(r.path, rel).write_text("build\n")
        code, out = self.remove(r.path)
        self.assertEqual(code, 0, out)
        self.assertFalse(os.path.exists(r.path))

    def test_tool_caches_anywhere_do_not_block(self):
        r = self.new()
        self.commit(r.path, ".gitignore", ".hypothesis/\n__pycache__/\n")
        for rel in ("herdr/.hypothesis/v/x", "tools/a/__pycache__/m.txt"):
            Path(r.path, rel).parent.mkdir(parents=True, exist_ok=True)
            Path(r.path, rel).write_text("cache\n")
        code, out = self.remove(r.path)
        self.assertEqual(code, 0, out)
        self.assertFalse(os.path.exists(r.path))

    def test_hypothesis_layout_with_its_own_gitignore_and_nested_dir_does_not_block(self):
        r = self.new()
        d = Path(r.path, "herdr/.hypothesis")
        (d / "constants").mkdir(parents=True)
        (d / ".gitignore").write_text("# Hypothesis wrote this file.\n#\n# Delete it to check the cache in.\n\n*\n")
        (d / "constants/3cf2f524bc0c58e3").write_text("c\n")
        self.assertEqual(self.blocker_codes(r), [])
        (d / "constants/x.db").write_text("d\n")
        self.assertIn("ignored-files", self.blocker_codes(r))

    def test_cache_dir_holding_a_tracked_file_keeps_its_ignored_files_as_work(self):
        r = self.new()
        self.commit(r.path, ".gitignore", "*.log\n")
        self.commit(r.path, "x/__pycache__/keep.txt", "tracked\n")
        Path(r.path, "x/__pycache__/my.log").write_text("mine\n")
        self.assertIn("ignored-files", self.blocker_codes(r))

    def test_data_file_in_a_tool_cache_still_blocks(self):
        r = self.new()
        self.commit(r.path, ".gitignore", ".hypothesis/\n")
        Path(r.path, "herdr/.hypothesis").mkdir(parents=True)
        Path(r.path, "herdr/.hypothesis/x.db").write_text("data\n")
        self.assertIn("ignored-files", self.blocker_codes(r))

    def test_tox_not_beside_a_project_file_is_work(self):
        r = self.new()
        self.commit(r.path, ".gitignore", ".tox/\n")
        Path(r.path, "notes/.tox").mkdir(parents=True)
        Path(r.path, "notes/.tox/x").write_text("mine\n")
        self.assertIn("ignored-files", self.blocker_codes(r))
        self.commit(r.path, "notes/pyproject.toml", "[x]\n")
        self.assertEqual(self.blocker_codes(r), [])

    def test_hand_made_cache_dir_is_work(self):
        r = self.new()
        self.commit(r.path, ".gitignore", ".cache/\n")
        self.commit(r.path, "pyproject.toml", "[x]\n")
        Path(r.path, ".cache").mkdir()
        Path(r.path, ".cache/notes.md").write_text("mine\n")
        self.assertIn("ignored-files", self.blocker_codes(r))

    def test_cache_dir_with_cachedir_tag_is_disposable_under_any_name(self):
        r = self.new()
        self.commit(r.path, ".gitignore", "stuff/\n")
        d = Path(r.path, "stuff")
        d.mkdir()
        (d / ".gitignore").write_text("*\n")
        (d / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n")
        (d / "x").write_text("c\n")
        self.assertEqual(self.blocker_codes(r), [])

    TAG = "Signature: 8a477f597d28d172789f06886806bc55\n# cargo target\n"

    def renamed_target(self, r, tag=None):
        d = Path(r.path, "rust", "target.aside")
        (d / "debug").mkdir(parents=True)
        (d / "CACHEDIR.TAG").write_text(self.TAG if tag is None else tag)
        (d / "debug" / "big.rlib").write_text("x" * 5000)
        return d

    def test_renamed_cargo_target_with_cachedir_tag_is_build_output_not_rescued(self):
        r = self.new()
        self.renamed_target(r)
        with mock.patch.dict(os.environ, {"STILE_RESCUE_MAX_BYTES": "100"}):  # the 5000-byte file is over the limit
            self.assertEqual(self.blocker_codes(r), [])
            code, out = self.remove(r.path, "--rescue")
        self.assertEqual(code, 0, out)
        self.assertFalse(Path(r.path).exists())
        self.assertEqual(git("for-each-ref", "refs/stile/rescue/", cwd=self.win), "")

    def test_cachedir_tag_with_a_wrong_signature_is_still_work(self):
        r = self.new()
        self.renamed_target(r, tag="Signature: nope\n")
        with mock.patch.dict(os.environ, {"STILE_RESCUE_MAX_BYTES": "100"}):
            code, out = self.remove(r.path, "--rescue")
        self.assertNotEqual(code, 0, out)
        self.assertTrue(Path(r.path, "rust", "target.aside", "debug", "big.rlib").exists())

    def test_cachedir_tag_does_not_cover_data_or_secrets_or_tracked_dirs(self):
        r = self.new()
        d = self.renamed_target(r)
        (d / "mine.fwdata").write_text("data\n")
        self.assertTrue(self.blocker_codes(r))
        (d / "mine.fwdata").unlink()
        self.assertEqual(self.blocker_codes(r), [])
        (d / ".env").write_text("secret\n")
        self.assertTrue(self.blocker_codes(r))
        (d / ".env").unlink()
        self.commit(r.path, "rust/target.aside/tracked.txt", "mine\n")
        self.assertTrue(self.blocker_codes(r))

    def test_cachedir_tag_dir_ignored_with_a_commented_gitignore_is_disposable(self):
        r = self.new()
        self.commit(r.path, ".gitignore", "stuff/\n")
        d = Path(r.path, "stuff")
        d.mkdir()
        (d / "CACHEDIR.TAG").write_text(self.TAG)
        (d / "x").write_text("c\n")
        self.assertEqual(self.blocker_codes(r), [])
        (d / "CACHEDIR.TAG").write_text("Signature: nope\n")
        self.assertIn("ignored-files", self.blocker_codes(r))

    def test_cachedir_tag_at_the_worktree_root_is_not_honoured(self):
        r = self.new()
        Path(r.path, "CACHEDIR.TAG").write_text(self.TAG)
        Path(r.path, "mine.txt").write_text("work\n")
        self.assertTrue(self.blocker_codes(r))

    def test_symlinked_cachedir_tag_is_no_tag(self):
        r = self.new()
        real = Path(self.tmp.name, "real-tag")
        real.write_text(self.TAG)
        d = self.renamed_target(r)
        (d / "CACHEDIR.TAG").unlink()
        (d / "CACHEDIR.TAG").symlink_to(real)
        self.assertTrue(self.blocker_codes(r))

    def test_nested_repo_with_unpushed_work_under_a_tagged_dir_blocks(self):
        r = self.new()
        d = self.renamed_target(r)
        src = os.path.join(self.tmp.name, "nested-src2")
        git("init", "-q", "-b", "main", src, cwd=self.tmp.name)
        self.commit(src, "f.txt", "f\n")
        n = d / "clone"
        git("clone", "-q", src, str(n), cwd=r.path)
        self.commit(str(n), "mine.txt", "unpushed\n")
        self.assertIn("nested-repo-work", self.blocker_codes(r))

    def test_root_next_needs_package_json_and_self_ignoring_cache_needs_a_tool_name(self):
        r = self.new()
        self.commit(r.path, ".gitignore", ".next/\nnotes/\n")
        Path(r.path, ".next").mkdir()
        Path(r.path, ".next/x").write_text("c\n")
        self.assertIn("ignored-files", self.blocker_codes(r))
        self.commit(r.path, "package.json", "{}\n")
        self.assertEqual(self.blocker_codes(r), [])
        Path(r.path, "notes/.cache").mkdir(parents=True)
        Path(r.path, "notes/.cache/.gitignore").write_text("*\n")
        Path(r.path, "notes/.cache/mine").write_text("c\n")
        self.assertIn("ignored-files", self.blocker_codes(r))

    def test_gradle_properties_and_netrc_in_a_cache_block(self):
        r = self.new()
        self.commit(r.path, ".gitignore", ".gradle/\n")
        self.commit(r.path, "build.gradle", "x\n")
        Path(r.path, ".gradle").mkdir()
        self.assertEqual(self.blocker_codes(r), [])
        Path(r.path, ".gradle", "gradle.properties").write_text("pw=1\n")
        self.assertIn("ignored-files", self.blocker_codes(r))
        Path(r.path, ".gradle", "gradle.properties").unlink()
        Path(r.path, ".gradle", "my.netrc").write_text("pw\n")
        self.assertIn("ignored-files", self.blocker_codes(r))

    def test_force_with_rescue_saves_ignored_files_first(self):
        r = self.ignored_worktree("local.env")
        code, out = self.remove(r.path, "--force")
        self.assertRefused(code, out)
        self.assertTrue(os.path.exists(os.path.join(r.path, "local.env")))
        code, out = self.remove(r.path, "--force", "--rescue")
        self.assertEqual(code, 0, out)
        self.assertFalse(os.path.exists(r.path))
        self.assertIn("local.env", self.tree(out["files_rescued"]["ref"]))

    def nested_clone(self, r, name="conformance"):
        """An ignored nested git clone with a pushed commit, like a pinned fixture repo that tooling fetches."""
        src = os.path.join(self.tmp.name, "nested-src")
        git("init", "-q", "-b", "main", src, cwd=self.tmp.name)
        self.commit(src, "f.txt", "f\n")
        Path(r.path, ".gitignore").write_text(f"{name}/\n")
        git("add", ".gitignore", cwd=r.path)
        self.raw_commit(r.path, "ignore nested")
        git("clone", "-q", src, os.path.join(r.path, name), cwd=r.path)
        return os.path.join(r.path, name)

    def test_clean_pushed_nested_repo_is_disposable(self):
        r = self.new()
        self.nested_clone(r)
        code, out = self.remove(r.path)
        self.assertEqual(code, 0, out)

    def test_dirty_nested_repo_blocks(self):
        r = self.new()
        n = self.nested_clone(r)
        Path(n, "wip.txt").write_text("wip\n")
        code, out = self.remove(r.path)
        self.assertRefused(code, out)
        self.assertIn("uncommitted", out["error"]["message"])
        self.assertTrue(os.path.exists(os.path.join(n, "wip.txt")))
        code, out = self.cli("worktree", "state", r.path, "--json")
        self.assertIn("nested-repo-work", [b["code"] for b in json.loads(out)["worktrees"][0]["verdict"]["blockers"]])

    def test_unpushed_nested_repo_blocks(self):
        r = self.new()
        n = self.nested_clone(r)
        self.commit(n, "local.txt", "local\n")
        code, out = self.remove(r.path)
        self.assertRefused(code, out)
        self.assertTrue(os.path.exists(os.path.join(n, "local.txt")))
        code, out = self.cli("worktree", "state", r.path, "--json")
        self.assertIn("nested-repo-work",
                      [b["code"] for b in json.loads(out)["worktrees"][0]["verdict"]["blockers"]])

    def blocker_codes(self, r):
        code, out = self.cli("worktree", "state", r.path, "--json")
        return [b["code"] for b in json.loads(out)["worktrees"][0]["verdict"]["blockers"]]

    def test_nested_repo_with_a_stash_blocks(self):
        r = self.new()
        n = self.nested_clone(r)
        Path(n, "f.txt").write_text("changed\n")
        git("stash", "push", "-q", cwd=n)
        self.assertEqual(git("status", "--porcelain", cwd=n), "")
        self.assertIn("nested-repo-work", self.blocker_codes(r))
        code, out = self.remove(r.path)
        self.assertRefused(code, out)
        self.assertTrue(os.path.isdir(n))

    def test_nested_repo_with_a_tag_only_commit_blocks(self):
        r = self.new()
        n = self.nested_clone(r)
        self.commit(n, "t.txt", "t\n")
        git("tag", "keep-me", cwd=n)
        git("checkout", "-q", "--detach", "HEAD~1", cwd=n)
        git("branch", "-D", "main", cwd=n)
        self.assertIn("nested-repo-work", self.blocker_codes(r))
        code, out = self.remove(r.path)
        self.assertRefused(code, out)

    def tagged_download(self, r, *clone_args):
        """An ignored clone like a fetched dependency: HEAD detached at tag v1, whose commit no remote branch holds."""
        src = os.path.join(self.tmp.name, "dep-src")
        git("init", "-q", "-b", "main", src, cwd=self.tmp.name)
        self.commit(src, "f.txt", "f\n")
        git("checkout", "-q", "--detach", cwd=src)
        self.commit(src, "release.txt", "release\n")
        git("tag", "-a", "-m", "v1", "v1", cwd=src)
        git("checkout", "-q", "main", cwd=src)
        git("config", "uploadpack.allowFilter", "true", cwd=src)
        Path(r.path, ".gitignore").write_text("dep/\n")
        git("add", ".gitignore", cwd=r.path)
        self.raw_commit(r.path, "ignore dep")
        n = os.path.join(r.path, "dep")
        url = Path(src).as_uri() if clone_args else src  # --depth is ignored for a plain path
        git("clone", "-q", *clone_args, url, n, cwd=r.path)
        git("checkout", "-q", "--detach", "v1", cwd=n)
        return n

    def test_a_nested_repo_on_a_tag_its_origin_has_is_disposable(self):
        for clone_args in ((), ("--depth", "1", "--branch", "v1"), ("--filter=blob:none",)):
            with self.subTest(clone_args=clone_args):
                self.setUp()
                r = self.new()
                self.tagged_download(r, *clone_args)
                self.assertEqual(self.blocker_codes(r), ["nested-repo-work"])  # a listing asks no remote
                real, asked = gitx.run_git, []

                def spy(m, p, repo, *a, **kw):
                    if a[:2] == ("ls-remote", "--tags"):
                        asked.append(kw["timeout_s"])
                    return real(m, p, repo, *a, **kw)

                with mock.patch.object(gitx, "run_git", spy):
                    code, out = self.remove(r.path)
                self.assertEqual(code, 0, out)
                self.assertEqual(asked, [ws.TAGS_TIMEOUT_S])  # once for the removal's two surveys
                self.assertFalse(os.path.exists(r.path))

    def test_a_nested_repo_with_more_than_its_origins_tags_blocks(self):
        def commit_on_top(n):
            self.commit(n, "mine.txt")

        def local_only_tag(n):
            self.commit(n, "mine.txt")
            git("tag", "mine", cwd=n)
            git("checkout", "-q", "--detach", "v1", cwd=n)

        def moved_tag(n):
            self.commit(n, "mine.txt")
            git("tag", "-f", "v1", cwd=n)

        def origin_unreachable(n):
            git("remote", "set-url", "origin", Path(self.tmp.name, "gone").as_uri(), cwd=n)

        def origin_removed_too(n):
            git("remote", "set-url", "origin", ".", cwd=n)

        for change in (commit_on_top, local_only_tag, moved_tag, origin_unreachable, origin_removed_too):
            with self.subTest(change.__name__):
                self.setUp()
                r = self.new()
                n = self.tagged_download(r)
                change(n)
                code, out = self.remove(r.path)
                self.assertRefused(code, out)
                self.assertIn("commits on no remote", out["error"]["message"])
                self.assertTrue(os.path.isdir(n))

    def add_submodule(self, n):
        """A pushed submodule `x` in nested repo `n`: added in n's origin, then fetched into n."""
        src = git("config", "remote.origin.url", cwd=n)
        lib = os.path.join(self.tmp.name, "lib-src")
        git("init", "-q", "-b", "main", lib, cwd=self.tmp.name)
        self.commit(lib, "l.txt", "l\n")
        git("-c", "protocol.file.allow=always", "submodule", "add", "-q", lib, "x", cwd=src)
        self.raw_commit(src, "add x")
        git("pull", "-q", cwd=n)
        git("-c", "protocol.file.allow=always", "submodule", "update", "-q", "--init", cwd=n)
        return os.path.join(n, "x")

    def test_a_commit_only_another_ref_or_head_of_a_nested_repo_holds_blocks(self):  # #189
        def linked_worktree(n):
            wt = os.path.join(self.tmp.name, "dep-wt")
            git("worktree", "add", "-q", "--detach", wt, cwd=n)
            self.commit(wt, "mine.txt")

        def linked_worktree_own_ref(n):
            linked_worktree(n)
            wt = os.path.join(self.tmp.name, "dep-wt")
            git("update-ref", "refs/worktree/mine", "HEAD", cwd=wt)
            git("reset", "-q", "--hard", "HEAD~1", cwd=wt)

        def custom_ref(n):
            self.commit(n, "mine.txt")
            git("update-ref", "refs/wip/x", "HEAD", cwd=n)
            git("reset", "-q", "--hard", "HEAD~1", cwd=n)

        def submodule_branch(n):
            x = self.add_submodule(n)
            git("checkout", "-q", "-b", "mine", cwd=x)
            self.commit(x, "mine.txt")
            git("checkout", "-q", "--detach", "HEAD~1", cwd=x)

        def submodule_stash(n):
            x = self.add_submodule(n)
            Path(x, "l.txt").write_text("changed\n")
            git("stash", "push", "-q", cwd=x)

        def submodule_dirty_ignored_by_status(n):
            x = self.add_submodule(n)
            git("config", "submodule.x.ignore", "all", cwd=n)
            Path(x, "l.txt").write_text("changed\n")

        def deinitialised_submodule_branch(n):
            submodule_branch(n)
            git("submodule", "deinit", "-q", "-f", "x", cwd=n)

        def deinitialised_submodule_stash(n):
            submodule_stash(n)
            git("submodule", "deinit", "-q", "-f", "x", cwd=n)

        def removed_submodule_branch(n):
            submodule_branch(n)
            src = git("config", "remote.origin.url", cwd=n)
            git("rm", "-q", "-f", "x", cwd=src)
            self.raw_commit(src, "remove x")
            shutil.rmtree(os.path.join(n, "x"))
            git("pull", "-q", cwd=n)

        for change, holder in ((linked_worktree, "dep-wt"), (linked_worktree_own_ref, "refs/worktree/mine of worktree"),
                               (custom_ref, "held by ref refs/wip/x"), (submodule_branch, "held by submodule x"),
                               (submodule_stash, "stash in submodule x"),
                               (submodule_dirty_ignored_by_status, "submodule x"),
                               (deinitialised_submodule_branch, "git dir .git/modules/x"),
                               (deinitialised_submodule_stash, "git dir .git/modules/x"),
                               (removed_submodule_branch, "held by git dir .git/modules/x")):
            with self.subTest(change.__name__):
                self.setUp()
                r = self.new()
                n = self.nested_clone(r)
                change(n)
                code, out = self.remove(r.path)
                self.assertRefused(code, out)
                self.assertIn(holder, out["error"]["message"])
                self.assertNotIn("push them", out["error"]["message"])
                self.assertEqual(self.blocker_codes(r), ["nested-repo-work"])
                self.assertTrue(os.path.isdir(n))

    def test_a_clean_nested_clone_with_ordinary_refs_and_pushed_submodules_is_disposable(self):  # #189
        def prefetch_and_bisect(n):
            git("fetch", "-q", "origin", cwd=n)
            self.commit(n, "ahead.txt")  # like a prefetch: the remote has it, no remote-tracking ref does yet
            git("update-ref", "refs/prefetch/remotes/origin/main", "HEAD", cwd=n)
            git("reset", "-q", "--hard", "HEAD~1", cwd=n)
            git("update-ref", "refs/bisect/bad", "HEAD", cwd=n)
            git("worktree", "add", "-q", "--detach", os.path.join(self.tmp.name, "dep-wt"), cwd=n)
            git("update-ref", "refs/bisect/bad", "HEAD", cwd=os.path.join(self.tmp.name, "dep-wt"))

        def reflog_only(n):
            self.commit(n, "dropped.txt")
            git("reset", "-q", "--hard", "HEAD~1", cwd=n)

        def deinitialised_submodule(n):
            self.add_submodule(n)
            git("submodule", "deinit", "-q", "-f", "x", cwd=n)

        def removed_submodule(n):
            self.add_submodule(n)
            src = git("config", "remote.origin.url", cwd=n)
            git("rm", "-q", "-f", "x", cwd=src)
            self.raw_commit(src, "remove x")
            shutil.rmtree(os.path.join(n, "x"))
            git("pull", "-q", cwd=n)

        for change in (prefetch_and_bisect, reflog_only, self.add_submodule, deinitialised_submodule, removed_submodule):
            with self.subTest(change.__name__):
                self.setUp()
                r = self.new()
                n = self.nested_clone(r)
                change(n)
                code, out = self.remove(r.path)
                self.assertEqual(code, 0, out)

    def test_nested_repo_with_its_own_ignored_secret_blocks(self):
        r = self.new()
        n = self.nested_clone(r)
        Path(n, ".git", "info", "exclude").write_text("*.env\nnotes.db\n")
        Path(n, "local.env").write_text("secret\n")
        Path(n, "notes.db").write_text("notes\n")
        self.assertEqual(git("status", "--porcelain", cwd=n), "")
        self.assertIn("nested-repo-work", self.blocker_codes(r))
        code, out = self.remove(r.path)
        self.assertRefused(code, out)
        self.assertTrue(os.path.exists(os.path.join(n, "notes.db")))

    def test_nested_commit_held_by_the_machines_own_clone_is_pushed(self):
        r = self.new()
        url = git("config", "remote.origin.url", cwd=self.win)
        Path(r.path, ".gitignore").write_text("conformance/\n")
        git("add", ".gitignore", cwd=r.path)
        self.raw_commit(r.path, "ignore nested")
        n = os.path.join(r.path, "conformance")
        git("clone", "-q", url, n, cwd=r.path)
        self.commit(n, "pin.txt", "pin\n")
        self.assertIn("nested-repo-work", [k for k in self.blocker_codes(r)])  # no clone holds it yet
        pin = self.sha("HEAD", n)
        git("fetch", "-q", n, f"{pin}:refs/remotes/origin/pin", cwd=self.win)  # the machine's clone has it, read-only here
        self.assertEqual(self.blocker_codes(r), [])
        code, out = self.remove(r.path)
        self.assertEqual(code, 0, out)

    def test_self_ignoring_cache_dirs_are_disposable_unless_they_hold_a_secret(self):
        r = self.new()
        for d in (".pytest_cache", ".hypothesis"):
            Path(r.path, d, "v").mkdir(parents=True)
            Path(r.path, d, ".gitignore").write_text("*\n")
            Path(r.path, d, "v", "nodeids").write_text("x\n")
        self.assertEqual(self.blocker_codes(r), [])
        Path(r.path, ".hypothesis", "v", ".env").write_text("secret\n")
        self.assertIn("ignored-files", self.blocker_codes(r))

    def test_self_ignoring_dir_needs_a_tool_marker(self):
        r = self.new()
        Path(r.path, "scratch").mkdir()
        Path(r.path, "scratch", ".gitignore").write_text("*\n")
        Path(r.path, "scratch", "notes.db").write_text("x\n")
        self.assertIn("ignored-files", self.blocker_codes(r))
        Path(r.path, "scratch", "notes.db").unlink()
        Path(r.path, "scratch", "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n# cache\n")
        Path(r.path, "scratch", "x.bin").write_text("x\n")
        Path(r.path, ".venv").mkdir()
        Path(r.path, "myenv").mkdir()
        Path(r.path, "myenv", ".gitignore").write_text("*\n")
        Path(r.path, "myenv", "pyvenv.cfg").write_text("home = /x\n")
        Path(r.path, "myenv", "lib.txt").write_text("x\n")
        self.assertEqual(self.blocker_codes(r), [])
        Path(r.path, "scratch", "CACHEDIR.TAG").write_text("Signature: nope\n")
        self.assertIn("ignored-files", self.blocker_codes(r))

    def test_cmake_fetchcontent_deps_are_disposable(self):
        r = self.new()
        self.commit(r.path, ".gitignore", "src/cmk/\n")
        d = Path(r.path, "src/cmk/_deps/x-build")
        d.mkdir(parents=True)
        Path(r.path, "src/cmk/CMakeCache.txt").write_text("c\n")
        Path(d, "Makefile").write_text("m\n")
        self.assertEqual(self.blocker_codes(r), [])

    def test_only_ssh_key_names_count_as_id_secrets(self):
        r = self.new()
        self.commit(r.path, ".gitignore", "*.o\nid_*\n")
        Path(r.path, "id_arena-abc.o").write_text("dep\n")
        self.assertEqual(self.blocker_codes(r), [])
        Path(r.path, "id_ed25519").write_text("key\n")
        self.assertIn("ignored-files", self.blocker_codes(r))

    def test_secret_under_a_build_named_parent_blocks(self):
        # `packages` is a build name for keep markers only; a .env below it is work (and below a wholly ignored bin too).
        r = self.new()
        self.commit(r.path, "packages/web/index.ts", "x\n")
        self.commit(r.path, ".gitignore", ".env*\nbin/\n")
        Path(r.path, "packages/web/.env.local").write_text("TOKEN=1\n")
        Path(r.path, "bin").mkdir()
        Path(r.path, "bin/.env").write_text("TOKEN=2\n")
        Path(r.path, "bin/app.dll").write_text("build\n")
        code, out = self.remove(r.path)
        self.assertRefused(code, out)
        self.assertEqual(self.read(os.path.join(r.path, "packages/web/.env.local")), "TOKEN=1\n")
        self.assertEqual(self.read(os.path.join(r.path, "bin/.env")), "TOKEN=2\n")
        code, out = self.cli("worktree", "state", r.path, "--json")
        row = json.loads(out)["worktrees"][0]
        self.assertEqual(row["ignored_count"], 2)

    def test_package_tree_with_key_like_file_names_is_disposable(self):
        r = self.new()
        self.commit(r.path, ".gitignore", "node_modules/\n")
        Path(r.path, "node_modules/pkg").mkdir(parents=True)
        Path(r.path, "node_modules/pkg/credentials.json").write_text("{}\n")
        code, out = self.remove(r.path)
        self.assertEqual(code, 0, out)

    def test_state_json_lists_at_most_twenty_ignored_paths(self):
        r = self.new()
        self.commit(r.path, ".gitignore", "*.env\n")
        for i in range(30):
            Path(r.path, f"f{i}.env").write_text("x\n")
        code, out = self.cli("worktree", "state", r.path, "--json")
        row = json.loads(out)["worktrees"][0]
        self.assertEqual((row["ignored_count"], len(row["ignored"])), (30, 20))

    def test_tracked_edit_in_a_build_named_dir_in_the_window_is_refused(self):
        r = self.new()
        self.commit(r.path, "bin/tool.sh", "one\n")
        real = os.rename

        def edit_then_move(src, dst):
            if src == r.path:
                Path(r.path, "bin/tool.sh").write_text("two edited\n")
            return real(src, dst)
        with mock.patch("stile.worktree_state.os.rename", edit_then_move):
            code, out = self.remove(r.path, "--force")
        self.assertRefused(code, out)
        self.assertEqual(self.read(os.path.join(r.path, "bin/tool.sh")), "two edited\n")

    def test_sigterm_after_the_move_puts_the_tree_back_and_unlocks(self):
        import signal
        r = self.new()
        Path(r.path, "keep.txt").write_text("k\n")
        real = ws._fingerprint
        calls = []

        def fp_then_signal(*a, **kw):
            calls.append(1)
            if len(calls) == 2:  # the check after the rename
                signal.raise_signal(signal.SIGTERM)  # os.kill would terminate the process outright on Windows
            return real(*a, **kw)
        before = signal.getsignal(signal.SIGTERM)
        with mock.patch.object(ws, "_fingerprint", fp_then_signal), self.assertRaises(KeyboardInterrupt):
            ws.remove(self.m, "windows", r.path, force=True, rescue=True)
        self.assertEqual(signal.getsignal(signal.SIGTERM), before)
        self.assertEqual(self.read(os.path.join(r.path, "keep.txt")), "k\n")
        self.assertEqual([x for x in os.listdir(os.path.dirname(r.path)) if "stile-removing" in x], [])
        self.assertEqual(git("worktree", "list", "--porcelain", cwd=self.win).count("locked"), 0)

    def test_missing_folder_with_per_worktree_refs_is_not_removed_silently(self):
        r = self.new()
        self.commit(r.path, "w.txt", "w\n")
        tip = self.sha("HEAD", r.path)
        git("update-ref", "refs/bisect/bad", tip, cwd=r.path)
        gone = r.path + ".away"
        os.rename(r.path, gone)
        code, out = self.remove(r.path)
        self.assertRefused(code, out)
        self.assertIn("worktree-refs", json.dumps(self.cli("worktree", "state", r.path, "--json")[1]))
        os.rename(gone, r.path)

    def test_reftable_style_admin_dir_fails_closed(self):
        r = self.new()
        admin = ws._admin_dir(r.path, self.win)
        os.mkdir(os.path.join(admin, "reftable"))
        code, out = self.remove(r.path)
        self.assertRefused(code, out)
        self.assertTrue(os.path.isdir(r.path))
        code, out = self.cli("worktree", "state", r.path, "--json")
        self.assertIn("unknown-refs", [b["code"] for b in json.loads(out)["worktrees"][0]["verdict"]["blockers"]])
        code, out = self.remove(r.path, "--force")
        self.assertRefused(code, out)

    def test_removal_leaves_another_worktrees_admin_dir_alone(self):
        r = self.new("a")
        other = self.new("b")
        other_admin = ws._admin_dir(other.path, self.win)
        code, out = self.remove(r.path)
        self.assertEqual(code, 0, out)
        self.assertTrue(os.path.isdir(other_admin))
        self.assertTrue(os.path.isdir(other.path))

    def test_clean_submodule_worktree_goes_through_the_new_delete(self):
        sub = SubmoduleTest.make_sub(self)
        code, out = self.remove(sub.path)
        self.assertEqual(code, 0, out)
        self.assertFalse(os.path.exists(sub.path))

    def test_rescuing_twice_under_one_name_keeps_both_commits(self):
        tips = []
        for i in range(2):
            r = self.new("a")
            note = git("commit-tree", "-p", "HEAD", "-m", f"note {i}", "HEAD^{tree}", cwd=r.path)  # on no branch
            git("update-ref", "refs/worktree/notes", note, cwd=r.path)
            tips.append(note)
            code, out = self.remove(r.path, "--rescue")
            self.assertEqual(code, 0, out)
        for t in tips:
            self.assertCommitsKept(t)

    def test_per_worktree_refs_block_and_rescue_keeps_them(self):
        r = self.new()
        self.commit(r.path, "w.txt", "w\n")
        tip = self.sha("HEAD", r.path)
        git("update-ref", "refs/worktree/notes", tip, cwd=r.path)
        git("update-ref", "refs/bisect/bad", tip, cwd=r.path)
        for flags in ((), ("--force",)):
            code, out = self.remove(r.path, *flags)
            self.assertRefused(code, out)
            self.assertTrue(os.path.isdir(r.path))
            self.assertEqual(self.sha("refs/worktree/notes", r.path), tip)
        code, out = self.remove(r.path, "--rescue")
        self.assertEqual(code, 0, out)
        self.assertFalse(os.path.exists(r.path))
        refs = git("for-each-ref", "--format=%(refname) %(objectname)", "refs/stile/rescue", cwd=self.win).splitlines()
        self.assertEqual(sorted(x.split()[0].rsplit("/", 2)[-2:][0] + "/" + x.split()[0].rsplit("/", 1)[1]
                                for x in refs), ["bisect/bad", "worktree/notes"])
        self.assertTrue(all(x.split()[1] == tip for x in refs))

    def test_edit_after_survey_is_refused_not_deleted(self):
        # An edit that lands after the second survey (the lock window) is caught by git's own clean check.
        r = self.new()
        real = ws.survey
        calls = []

        def survey_then_edit(*a, **kw):
            st = real(*a, **kw)
            calls.append(1)
            if len(calls) == 2:
                Path(r.path, "late.txt").write_text("late\n")
            return st
        with mock.patch.object(ws, "survey", survey_then_edit):
            code, out = self.remove(r.path)
        self.assertRefused(code, out)
        self.assertEqual(self.read(os.path.join(r.path, "late.txt")), "late\n")
        self.assertEqual(git("worktree", "list", "--porcelain", cwd=self.win).count("locked"), 0)

    def test_edit_between_surveys_is_caught_by_the_second_survey(self):
        r = self.new()
        real = ws.survey
        calls = []

        def edit_then_survey(*a, **kw):
            calls.append(1)
            if len(calls) == 2:
                Path(r.path, "a.txt").write_text("edited\n")
            return real(*a, **kw)
        with mock.patch.object(ws, "survey", edit_then_survey):
            code, out = self.remove(r.path)
        self.assertRefused(code, out)
        self.assertEqual(self.read(os.path.join(r.path, "a.txt")), "edited\n")

    def test_forced_removal_refuses_an_edit_in_the_last_window(self):
        # Issue #22: with --force a write after the second survey used to be deleted with the tree.
        r = self.new()
        real = ws.survey
        calls = []

        def survey_then_edit(*a, **kw):
            st = real(*a, **kw)
            calls.append(1)
            if len(calls) == 2:
                Path(r.path, "late.txt").write_text("late\n")
            return st
        with mock.patch.object(ws, "survey", survey_then_edit):
            code, out = self.remove(r.path, "--force")
        self.assertRefused(code, out)
        self.assertEqual(self.read(os.path.join(r.path, "late.txt")), "late\n")
        self.assertEqual(git("worktree", "list", "--porcelain", cwd=self.win).count("locked"), 0)

    def test_forced_removal_refuses_an_edit_that_lands_just_before_the_move(self):
        r = self.new()
        real = os.rename

        def edit_then_move(src, dst):
            if src == r.path:
                Path(r.path, "late.txt").write_text("late\n")
            return real(src, dst)
        with mock.patch("stile.worktree_state.os.rename", edit_then_move):
            code, out = self.remove(r.path, "--force")
        self.assertRefused(code, out)
        self.assertEqual(self.read(os.path.join(r.path, "late.txt")), "late\n")
        self.assertEqual(git("worktree", "list", "--porcelain", cwd=self.win).count("locked"), 0)

    def test_head_moving_between_surveys_refuses(self):
        r = self.new()
        real = ws.survey
        calls = []

        def move_head(*a, **kw):
            calls.append(1)
            if len(calls) == 2:
                self.commit(r.path, "new.txt", "n\n")
            return real(*a, **kw)
        with mock.patch.object(ws, "survey", move_head):
            code, out = self.remove(r.path)
        self.assertRefused(code, out)
        self.assertTrue(os.path.exists(os.path.join(r.path, "new.txt")))


class GitFailureTest(NoLossCase):
    """Git failing or timing out during a survey is unknown, and unknown blocks removal (docs/review.md item 4)."""

    def removal_with_failing_git(self, subcommand, how):
        r = self.new()
        real = gitx.run_git

        def flaky(m, p, repo, *args, **kw):
            if subcommand in args[:2]:
                if how == "timeout":
                    return gitx.GitResult((subcommand,), -1, "", "", True)
                return gitx.GitResult((subcommand,), 128, "", "fatal: boom", False)
            return real(m, p, repo, *args, **kw)
        with mock.patch.object(gitx, "run_git", flaky):
            code, out = self.remove(r.path)
        self.assertRefused(code, out)
        self.assertTrue(os.path.isdir(r.path))
        self.assertIn("refs/heads/a", git("for-each-ref", "refs/heads/a", cwd=self.win))
        return r

    def test_failing_git_keeps_the_worktree(self):
        for sub in ("status",):
            with self.subTest(sub=sub):
                self.removal_with_failing_git(sub, "fail")

    def test_timing_out_git_keeps_the_worktree(self):
        for sub in ("status",):
            with self.subTest(sub=sub):
                self.removal_with_failing_git(sub, "timeout")


class LockTest(NoLossCase):
    def test_lock_taken_before_removal_refuses(self):
        r = self.new()
        git("worktree", "lock", "--reason", "someone else", r.path, cwd=self.win)
        code, out = self.remove(r.path)
        self.assertRefused(code, out)
        code, out = self.remove(r.path, "--force")
        self.assertRefused(code, out)
        self.assertTrue(os.path.isdir(r.path))

    def test_lock_taken_between_survey_and_removal_refuses(self):
        r = self.new()
        real = ws.survey
        calls = []

        def lock_first(*a, **kw):
            st = real(*a, **kw)
            calls.append(1)
            if len(calls) == 1:
                git("worktree", "lock", "--reason", "taken", r.path, cwd=self.win)
            return st
        with mock.patch.object(ws, "survey", lock_first):
            code, out = self.remove(r.path)
        self.assertRefused(code, out)
        self.assertTrue(os.path.isdir(r.path))
        self.assertIn("locked", git("worktree", "list", "--porcelain", cwd=self.win))  # the foreign lock is left alone


class KeepMarkerTest(NoLossCase):
    def marker(self, rel):
        r = self.new()
        p = Path(r.path, rel)
        p.parent.mkdir(parents=True)
        p.write_text("")
        Path(p.parent, "output.dll").write_text("build output\n")
        return r, p

    def assertKept(self, r, p):
        for flags in ((), ("--force",), ("--delete-branch",)):
            code, out = self.remove(r.path, *flags)
            self.assertRefused(code, out)
            self.assertTrue(p.exists())
            self.assertEqual(self.read(p.parent / "output.dll"), "build output\n")

    def test_keep_marker_in_bin(self):
        self.assertKept(*self.marker("bin/.keep"))

    def test_keep_marker_in_obj(self):
        self.assertKept(*self.marker("obj/.keep"))

    def test_nested_keep_marker_in_bin_under_a_project(self):
        self.assertKept(*self.marker("src/proj/bin/.keep"))

    def test_deeply_nested_keep_marker(self):
        self.assertKept(*self.marker("build/foo/bin/.keep"))

    def test_root_marker(self):
        r = self.new()
        Path(r.path, ".stile-keep").write_text("")
        code, out = self.remove(r.path, "--force")
        self.assertRefused(code, out)
        self.assertTrue(os.path.isdir(r.path))

    def test_keep_marker_inside_node_modules_is_not_honoured(self):
        r = self.new()
        p = Path(r.path, "node_modules/pkg/bin/.keep")
        p.parent.mkdir(parents=True)
        p.write_text("")
        Path(r.path, ".gitignore").write_text("node_modules\n")
        git("add", ".gitignore", cwd=r.path)
        self.raw_commit(r.path, "ignore")
        self.assertIsNone(ws._keep_marker(r.path, (".stile-keep",)))
        code, out = self.remove(r.path)
        self.assertEqual(code, 0, out)  # package trees are reproducible; the exception is documented in worktree_state

    def test_keep_marker_not_in_a_build_dir_is_not_a_keep(self):
        r = self.new()
        Path(r.path, "docs").mkdir()
        Path(r.path, "docs", ".keep").write_text("")
        git("add", "-f", "docs/.keep", cwd=r.path)
        self.raw_commit(r.path, "docs keep")
        code, out = self.remove(r.path)
        self.assertEqual(code, 0, out)

    def test_keep_marker_beyond_the_depth_limit_is_a_known_gap(self):
        # A marker deeper than the walk's depth limit is not seen; the bin dir is plain build output then.
        r = self.new()
        p = Path(r.path, "a/b/c/d/e/f/g/bin/.keep")
        p.parent.mkdir(parents=True)
        p.write_text("")
        self.assertIsNone(ws._keep_marker(r.path, (".stile-keep",)))


class SubmoduleTest(NoLossCase):
    def make_sub(self):
        sub = os.path.join(self.tmp.name, "sub")
        git("init", "-b", "main", sub, cwd=self.tmp.name)
        self.commit(sub, "s.txt", "s\n")
        r = self.new()
        subprocess.run([fixtures.GIT, "-c", "protocol.file.allow=always", "submodule", "add", "-q", sub, "libs/sub"],
                       cwd=r.path, env={**os.environ, **fixtures._GIT_ENV}, check=True, capture_output=True)
        self.raw_commit(r.path, "add submodule")
        return r

    def test_dirty_submodule_refuses(self):
        r = self.make_sub()
        Path(r.path, "libs/sub/s.txt").write_text("edited\n")
        code, out = self.remove(r.path)
        self.assertRefused(code, out)
        self.assertEqual(self.read(os.path.join(r.path, "libs/sub/s.txt")), "edited\n")

    def test_untracked_file_in_submodule_refuses(self):
        r = self.make_sub()
        Path(r.path, "libs/sub/new.txt").write_text("new\n")
        code, out = self.remove(r.path)
        self.assertRefused(code, out)
        self.assertTrue(os.path.exists(os.path.join(r.path, "libs/sub/new.txt")))

    def test_unpushed_submodule_commit_refuses(self):
        r = self.make_sub()
        self.commit(os.path.join(r.path, "libs/sub"), "n.txt", "n\n")
        code, out = self.remove(r.path)
        self.assertRefused(code, out)
        self.assertTrue(os.path.exists(os.path.join(r.path, "libs/sub/n.txt")))

    def test_a_listing_leaves_a_submodules_off_branch_tags_to_the_removal(self):  # #189
        r = self.make_sub()
        src, sub = os.path.join(self.tmp.name, "sub"), os.path.join(r.path, "libs/sub")
        git("checkout", "-q", "--detach", cwd=src)
        self.commit(src, "old.txt")
        git("tag", "old", cwd=src)
        git("checkout", "-q", "main", cwd=src)
        git("fetch", "-q", "--tags", "origin", cwd=sub)

        def listed():
            code, out = self.cli("worktree", "state", r.path, "--json")
            return [b["code"] for b in json.loads(out)["worktrees"][0]["verdict"]["blockers"]]

        self.assertNotIn("submodule-unpushed", listed())  # what the sweep reads before it calls remove
        git("update-ref", "refs/wip/x", git("commit-tree", "-m", "mine", "HEAD^{tree}", "-p", "HEAD", cwd=sub), cwd=sub)
        self.assertIn("submodule-unpushed", listed())
        git("update-ref", "-d", "refs/wip/x", cwd=sub)
        code, out = self.remove(r.path)
        self.assertEqual(code, 0, out)

    def test_a_submodule_commit_only_a_tag_or_another_ref_holds_refuses(self):  # #189
        for ref in ("refs/tags/mine", "refs/wip/x"):
            with self.subTest(ref):
                self.setUp()
                r = self.make_sub()
                sub = os.path.join(r.path, "libs/sub")
                self.commit(sub, "n.txt", "n\n")
                git("update-ref", ref, "HEAD", cwd=sub)
                git("reset", "-q", "--hard", "HEAD~1", cwd=sub)
                code, out = self.remove(r.path)
                self.assertRefused(code, out)
                self.assertIn("commit", out["error"]["message"])
                self.assertTrue(os.path.isdir(sub))

    def test_force_never_deletes_a_dirty_submodule(self):
        r = self.make_sub()
        Path(r.path, "libs/sub/s.txt").write_text("edited\n")
        for flags in (("--force",), ("--force", "--rescue")):
            code, out = self.remove(r.path, *flags)
            self.assertRefused(code, out)
            self.assertTrue(os.path.exists(os.path.join(r.path, "libs/sub/s.txt")))


class GoneFolderPointerTest(NoLossCase):
    """#29 (review P1-1): a worktree whose folder is gone and whose admin dir git lists through an unusual gitdir
    spelling keeps the commit that only a per-worktree ref holds; `worktree remove` refuses."""

    def test_a_pointer_without_the_dot_git_suffix_still_protects_a_per_worktree_ref(self):
        r = self.new("pr")
        self.commit(r.path, "x.txt", "precious\n")
        sha = self.sha("HEAD", cwd=r.path)
        git("update-ref", "refs/worktree/precious", sha, cwd=r.path)
        git("reset", "-q", "--hard", "HEAD~1", cwd=r.path)
        admin = git("rev-parse", "--absolute-git-dir", cwd=r.path)
        import shutil
        shutil.rmtree(r.path)
        Path(admin, "gitdir").write_text(r.path + "\n")
        code, out = self.remove(r.path)
        self.assertRefused(code, out)
        self.assertEqual(Path(admin, "refs", "worktree", "precious").read_text().strip(), sha)
        code, out = self.remove(r.path, "--force")
        self.assertRefused(code, out)  # --force never speaks for per-worktree refs
        self.assertEqual(Path(admin, "refs", "worktree", "precious").read_text().strip(), sha)


@fixtures.posix_only
class TrimNoLossTest(NoLossCase):
    """`stile worktree trim` (#136) through cli.main: what a declared glob may not take, and that a dry run takes nothing.
    The worktree is made idle by moving the clock a day on, since ctime cannot be set back."""

    def setUp(self):
        super().setUp()
        import dataclasses
        self.m = dataclasses.replace(self.m, repos=(dataclasses.replace(self.m.repos[0], trim=("rust/target/*/incremental",)),))
        Path(self.wsl, ".git", "info", "exclude").write_text("*.bin\n")
        self.home = os.path.join(self.tmp.name, "home")
        os.makedirs(self.home)

    def trim_cli(self, *argv):
        buf = io.StringIO()
        later = __import__("time").time() + 24 * 3600
        with contextlib.redirect_stdout(buf), mock.patch("stile.cli.detect", return_value="wsl"), \
                mock.patch("stile.cli.load", return_value=self.m), mock.patch.dict(os.environ, {"HOME": self.home}), \
                mock.patch("stile.trim.time.time", return_value=later):
            code = cli.main(["worktree", "trim", "--json", *argv])
        return code, json.loads(buf.getvalue())

    def wt(self, name="t"):
        r = worktrees.new_worktree(self.m, "wsl", "r", name, start=None, path=None, detach=None)
        inc = os.path.join(r.path, "rust", "target", "debug", "incremental")
        os.makedirs(inc)
        Path(inc, "c.bin").write_text("cache")
        return r.path, inc

    def test_a_dry_run_deletes_nothing_and_apply_deletes_only_the_cache(self):
        wt, inc = self.wt()
        deps = os.path.join(wt, "rust", "target", "debug", "deps")
        os.makedirs(deps)
        Path(deps, "keep.rlib").write_text("not declared")
        code, out = self.trim_cli()
        self.assertEqual((code, out["apply"]), (0, False))
        self.assertEqual(out["worktrees"][0]["status"], "trim")
        self.assertTrue(os.path.exists(os.path.join(inc, "c.bin")))
        self.assertFalse(os.path.exists(os.path.join(self.home, ".local", "state", "stile", "worktree", "removals.jsonl")))
        code, out = self.trim_cli("--apply")
        self.assertEqual(code, 0)
        self.assertFalse(os.path.exists(inc))
        self.assertEqual(Path(deps, "keep.rlib").read_text(), "not declared")

    def test_a_symlink_escape_loses_nothing_outside(self):
        wt, inc = self.wt()
        outside = os.path.join(self.tmp.name, "outside")
        os.makedirs(os.path.join(outside, "incremental"))
        Path(outside, "incremental", "precious").write_text("p")
        os.symlink(outside, os.path.join(wt, "rust", "target", "evil"))
        code, out = self.trim_cli("--apply")
        self.assertEqual(code, 0)
        self.assertEqual(Path(outside, "incremental", "precious").read_text(), "p")

    def test_tracked_untracked_and_nested_repo_content_is_never_deleted(self):
        wt, inc = self.wt()
        tracked = os.path.join(inc, "tracked.txt")
        Path(tracked).write_text("t")
        git("add", "-f", tracked, cwd=wt)
        code, out = self.trim_cli("--apply")
        self.assertTrue(os.path.exists(tracked))
        git("rm", "-q", "--cached", tracked, cwd=wt)  # now it is an untracked, not ignored, file
        code, out = self.trim_cli("--apply")
        self.assertEqual(Path(tracked).read_text(), "t")

    def test_a_nested_repo_under_an_ignored_cache_folder_is_never_deleted(self):
        Path(self.wsl, ".git", "info", "exclude").write_text("rust/target/\n")  # git lists nothing: only the .git check helps
        wt, inc = self.wt()
        nested = os.path.join(inc, "clone")
        os.makedirs(nested)
        git("init", "-q", "-b", "main", nested, cwd=wt)
        Path(nested, "w.bin").write_text("unpushed")
        git("add", "-f", "w.bin", cwd=nested)
        git("commit", "-q", "-m", "w", cwd=nested)
        code, out = self.trim_cli("--apply")
        self.assertEqual(Path(nested, "w.bin").read_text(), "unpushed")

    def test_the_root_clone_is_refused_and_untouched(self):
        inc = os.path.join(self.wsl, "rust", "target", "debug", "incremental")
        os.makedirs(inc)
        Path(inc, "c.bin").write_text("cache")
        code, out = self.trim_cli(self.wsl, "--apply")
        self.assertNotEqual(code, 0)
        self.assertEqual(Path(inc, "c.bin").read_text(), "cache")
        code, out = self.trim_cli("--apply")  # and an unnamed run does not find it either
        self.assertEqual(Path(inc, "c.bin").read_text(), "cache")

    def test_a_busy_worktree_is_not_trimmed(self):
        wt, inc = self.wt()
        p = subprocess.Popen(["sleep", "30"], cwd=wt)
        self.addCleanup(lambda: (p.kill(), p.wait()))
        code, out = self.trim_cli("--apply")
        self.assertIn("busy", out["worktrees"][0]["reason"])
        self.assertTrue(os.path.exists(os.path.join(inc, "c.bin")))


class ScratchSweepTest(ScratchCase):
    """Scratch cleanup (ADR 0010) must leave local work intact when it removes a disposable clone."""

    def survives(self):
        self.assertEqual(heal.heal_scratch(self.m, "wsl", False, **self.kw()), [])
        self.assertTrue(self.folder.is_dir())

    def test_the_only_copy_of_a_commit(self):
        repo = self.repo()
        self.survives()
        self.assertEqual(git("show", "HEAD:a", cwd=repo), "a")

    def test_the_git_dir_of_a_tree_outside(self):
        outside = self.root / "project"
        git("init", "--separate-git-dir", str(self.folder / "scratchpad" / "gd"), str(outside), cwd=self.root)
        (outside / "staged").write_text("s\n")
        git("add", "staged", cwd=outside)
        self.survives()
        self.assertEqual(git("show", ":staged", cwd=outside), "s")

    def test_a_submodule_with_a_worktree_outside(self):
        lib, repo = self.repo("lib"), self.repo()
        git("-c", "protocol.file.allow=always", "submodule", "add", str(lib), "sub", cwd=repo)
        outside = self.root / "wt"
        git("worktree", "add", str(outside), "-b", "side", cwd=repo / "sub")
        (outside / "staged").write_text("s\n")
        git("add", "staged", cwd=outside)
        self.survives()
        self.assertEqual(git("show", ":staged", cwd=outside), "s")

    def test_keep_protects_a_repo_an_outside_clone_borrows_from(self):
        repo, borrower = self.repo(pushed=True), self.root / "borrower"
        git("clone", "--shared", str(repo), str(borrower), cwd=self.root)
        (self.folder / "KEEP").touch()  # git records the dependency only in the borrower
        self.survives()
        self.assertEqual(git("log", "--format=%s", cwd=borrower), "one")

    def test_deleted_files_are_still_in_the_remote(self):
        repo = self.repo(pushed=True)
        (repo / "a").unlink()
        [act] = heal.heal_scratch(self.m, "wsl", False, **self.kw())
        self.assertEqual(act["status"], "fixed")
        self.assertFalse(repo.exists())
        self.assertEqual(git("show", "main:a", cwd=self.root / "repo-origin.git"), "a")

    def test_clean_repo_with_an_outside_worktree(self):
        repo, outside = self.repo(pushed=True), self.root / "outside"
        git("worktree", "add", "-b", "side", str(outside), cwd=repo)
        (outside / "a").write_text("staged\n")
        git("add", "a", cwd=outside)
        self.survives()
        self.assertEqual(git("show", ":a", cwd=outside), "staged")

    def test_a_new_untracked_file_between_surveys(self):
        repo = self.repo(pushed=True)
        with self.during_second_look(lambda _: (repo / "new").write_text("mine")):
            self.survives()
        self.assertEqual((repo / "new").read_text(), "mine")

    def test_an_unreadable_overlay_work_dir_with_a_file_blocks_the_whole_deletion(self):
        work = self.folder / "scratchpad" / "ov" / "work" / "work"
        work.mkdir(parents=True)
        (work / "hidden").write_text("mine")
        self.unreadable(work)
        [act] = heal.heal_scratch(self.m, "wsl", False, **self.kw())
        self.assertEqual(act["status"], "failed")
        work.chmod(0o700)
        self.assertEqual((work / "hidden").read_text(), "mine")
        self.assertTrue((self.folder / "scratchpad" / "note.txt").exists())

    def test_replacing_an_overlay_parent_with_a_symlink_does_not_remove_an_outside_directory(self):
        ov = self.folder / "scratchpad" / "ov"
        work = ov / "work" / "work"
        work.mkdir(parents=True)
        work.chmod(0)
        if os.access(work, os.R_OK):
            self.skipTest("running as root")
        outside = self.root / "outside"
        (outside / "work" / "work").mkdir(parents=True)
        remove = scratch._remove_overlay_work

        def swap(top, path):
            ov.rename(self.root / "original")
            ov.symlink_to(outside, target_is_directory=True)
            remove(top, path)

        with mock.patch.object(scratch, "_remove_overlay_work", swap):
            [act] = heal.heal_scratch(self.m, "wsl", False, **self.kw())
        self.assertEqual(act["status"], "failed")
        self.assertTrue((outside / "work" / "work").is_dir())
        self.assertTrue(self.folder.is_dir())
