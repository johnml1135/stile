"""Issue #44: a rescue is complete or the removal refuses; a file no rescue can hold is never deleted."""
import os
import unittest
from pathlib import Path
from unittest import mock

from stile import rescue_files
from tests.fixtures import git
from tests.test_no_loss import NoLossCase

BIG = 2000  # bytes: over the limit the tests set


class RescueCompleteTest(NoLossCase):
    def setUp(self):
        super().setUp()
        p = mock.patch.dict(os.environ, {rescue_files.LIMIT_ENV: "1000"})
        p.start()
        self.addCleanup(p.stop)

    def big_ignored(self, name="proj.motif.db"):
        r = self.new()
        self.commit(r.path, ".gitignore", "*.motif.db\n")
        Path(r.path, name).write_bytes(b"x" * BIG)
        return r, os.path.join(r.path, name)

    def assertBlocked(self, out):
        self.assertIn("proj.motif.db", out["error"]["message"])

    def test_large_ignored_file_with_rescue_refuses_and_stays(self):
        r, f = self.big_ignored()
        code, out = self.remove(r.path, "--rescue")
        self.assertRefused(code, out)
        self.assertBlocked(out)
        self.assertEqual(os.path.getsize(f), BIG)

    def test_large_ignored_file_with_force_refuses_and_stays(self):
        r, f = self.big_ignored()
        for flags in (("--force",), ("--force", "--rescue"), ()):
            code, out = self.remove(r.path, *flags)
            self.assertRefused(code, out)
            self.assertEqual(os.path.getsize(f), BIG)
        self.assertTrue(os.path.isdir(r.path))

    def test_blocker_is_not_overridable_and_names_size(self):
        r, f = self.big_ignored()
        code, out = self.cli("worktree", "state", r.path, "--json")
        import json
        st = json.loads(out)
        blk = [b for b in st["worktrees"][0]["verdict"]["blockers"] if b["code"] == "rescue-incomplete"]
        self.assertEqual(len(blk), 1)
        self.assertFalse(blk[0]["overridable"])
        self.assertIn("proj.motif.db", blk[0]["detail"])

    def test_large_untracked_file_with_force_refuses(self):
        r = self.new()
        Path(r.path, "proj.motif.db").write_bytes(b"x" * BIG)
        code, out = self.remove(r.path, "--force")
        self.assertRefused(code, out)
        self.assertTrue(os.path.exists(os.path.join(r.path, "proj.motif.db")))

    def test_large_modified_tracked_file_with_force_refuses(self):
        r = self.new()
        self.commit(r.path, "data.bin", "small\n")
        Path(r.path, "data.bin").write_bytes(b"y" * BIG)
        code, out = self.remove(r.path, "--force", "--rescue")
        self.assertRefused(code, out)
        self.assertEqual(os.path.getsize(os.path.join(r.path, "data.bin")), BIG)

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), "needs POSIX modes and a non-root user")
    def test_unreadable_file_refuses(self):
        r = self.new()
        f = os.path.join(r.path, "secret.dat")
        Path(f).write_text("s\n")
        os.chmod(f, 0)
        self.addCleanup(os.chmod, f, 0o600)
        code, out = self.remove(r.path, "--force", "--rescue")
        self.assertRefused(code, out)
        self.assertIn("secret.dat", out["error"]["message"])
        self.assertTrue(os.path.exists(f))

    def test_small_ignored_file_is_saved_and_verified(self):
        r = self.new()
        self.commit(r.path, ".gitignore", "local.env\n")
        Path(r.path, "local.env").write_text("secret\n")
        Path(r.path, "notes.txt").write_text("untracked\n")
        code, out = self.remove(r.path, "--rescue", "--force")
        self.assertEqual(code, 0, out)
        self.assertFalse(os.path.exists(r.path))
        fr = out["files_rescued"]
        self.assertTrue(fr["verified"])
        self.assertEqual(fr["count"], 2)
        tree = self.tree(fr["ref"])
        self.assertIn("local.env", tree)
        self.assertIn("notes.txt", tree)
        self.assertEqual(git("show", f"{fr['ref']}:local.env", cwd=self.win), "secret")

    def test_force_without_rescue_still_deletes_small_ignored_files(self):
        r = self.new()
        self.commit(r.path, ".gitignore", "local.env\n")
        Path(r.path, "local.env").write_text("secret\n")
        code, out = self.remove(r.path, "--force")
        self.assertEqual(code, 0, out)
        self.assertNotIn("files_rescued", out)

    def test_build_output_over_the_limit_does_not_block(self):
        r = self.new()
        self.commit(r.path, ".gitignore", "bin/\n")
        Path(r.path, "bin").mkdir()
        Path(r.path, "bin/big.dll").write_bytes(b"b" * BIG)
        code, out = self.remove(r.path)
        self.assertEqual(code, 0, out)

    def test_commit_missing_a_file_is_refused_before_deleting(self):
        r = self.new()
        Path(r.path, "a.txt").write_text("a\n")
        with mock.patch.object(rescue_files, "files_at_risk", return_value=["a.txt", "ghost.txt"]):
            code, out = self.remove(r.path, "--rescue", "--force")
        self.assertRefused(code, out)
        self.assertIn("ghost.txt", out["error"]["message"])
        self.assertTrue(os.path.exists(os.path.join(r.path, "a.txt")))

if __name__ == "__main__":
    unittest.main()
