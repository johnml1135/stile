"""Issue #44: a rescue is complete or the removal refuses; a file no rescue can hold is never deleted."""
import os
import unittest
from pathlib import Path
from unittest import mock

from stile import rescue_files, worktree_state as ws
from tests.fixtures import git
from tests.test_no_loss import NoLossCase

class HiddenCounter:
    n = 0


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

    def test_plain_force_never_deletes_a_small_ignored_store(self):  # review P1-1
        r = self.new()
        self.commit(r.path, ".gitignore", "*.motif.db\n")
        f = os.path.join(r.path, "proj.motif.db")
        Path(f).write_bytes(b"x" * 500)
        code, out = self.remove(r.path, "--force")
        self.assertRefused(code, out)
        self.assertIn("--rescue", out["error"]["message"])
        self.assertNotIn("use --force", out["error"]["message"])
        self.assertTrue(os.path.exists(f))

    def test_plain_force_never_deletes_untracked_or_modified_work(self):
        r = self.new()
        self.commit(r.path, "tracked.txt", "one\n")
        Path(r.path, "tracked.txt").write_text("two\n")
        Path(r.path, "new.txt").write_text("n\n")
        code, out = self.remove(r.path, "--force")
        self.assertRefused(code, out)
        self.assertEqual(Path(r.path, "tracked.txt").read_text(), "two\n")
        self.assertTrue(os.path.exists(os.path.join(r.path, "new.txt")))

    def test_force_still_overrides_a_non_content_blocker(self):
        r = self.new()
        self.commit(r.path, "x.txt")
        code, out = self.remove(r.path, "--force")  # nothing to save: clean tree
        self.assertEqual(code, 0, out)

    def test_data_file_in_a_build_named_dir_blocks_with_no_flags(self):  # review P1-2
        r = self.new()
        self.commit(r.path, ".gitignore", "out/\nbin/\n")
        for d in ("out", "bin"):
            Path(r.path, d).mkdir()
            Path(r.path, d, "proj.motif.db").write_bytes(b"x" * 500)
        code, out = self.remove(r.path)
        self.assertRefused(code, out)
        self.assertTrue(os.path.exists(os.path.join(r.path, "out/proj.motif.db")))
        code, out = self.remove(r.path, "--force")
        self.assertRefused(code, out)
        self.assertTrue(os.path.exists(os.path.join(r.path, "bin/proj.motif.db")))

    def test_out_dir_is_not_build_output_by_default(self):
        r = self.new()
        self.commit(r.path, ".gitignore", "out/\ncoverage/\n")
        Path(r.path, "out").mkdir()
        Path(r.path, "out/notes.txt").write_text("keep me\n")
        code, out = self.remove(r.path)
        self.assertRefused(code, out)
        self.assertTrue(os.path.exists(os.path.join(r.path, "out/notes.txt")))

    def test_manifest_declared_output_and_data(self):
        r = self.new()
        self.commit(r.path, ".gitignore", "out/\n")
        Path(r.path, "out").mkdir()
        Path(r.path, "out/log.txt").write_text("x\n")
        with mock.patch.object(ws, "build_rules", return_value=(frozenset({"out"}), ())):
            code, out = self.remove(r.path)
            self.assertEqual(code, 0, out)
        r = self.new("b")
        self.commit(r.path, ".gitignore", "out/\n")
        Path(r.path, "out").mkdir()
        Path(r.path, "out/log.txt").write_text("x\n")
        with mock.patch.object(ws, "build_rules", return_value=(frozenset({"out"}), ("*.txt",))):
            code, out = self.remove(r.path)
            self.assertRefused(code, out)

    def test_manifest_build_keys_are_schema_checked(self):
        from stile import manifest
        from stile.errors import MachineError
        repo = self.m.repo("r")
        mf = manifest.parse('schema = 1\n[build]\noutputs = ["out", "dist"]\ndata = ["*.dat"]\n', repo)
        self.assertEqual((mf.build_outputs, mf.build_data), (("out", "dist"), ("*.dat",)))
        for bad in ('outputs = ["a/b"]', 'outputs = ["*"]', 'outputs = "out"', 'data = ["a/*.db"]', 'outputs = [1]'):
            with self.assertRaises(MachineError):
                manifest.parse(f"schema = 1\n[build]\n{bad}\n", repo)

    def test_nested_repo_with_a_big_untracked_store_blocks_even_forced(self):  # review P1-3
        r = self.new()
        self.commit(r.path, ".gitignore", "vendor/\n")
        n = os.path.join(r.path, "vendor")
        os.makedirs(n)
        git("init", "-q", cwd=n)
        Path(n, "proj.motif.db").write_bytes(b"x" * BIG)
        for flags in (("--force", "--rescue"), ("--force",), ("--rescue",), ()):
            code, out = self.remove(r.path, *flags)
            self.assertRefused(code, out)
            self.assertTrue(os.path.exists(os.path.join(n, "proj.motif.db")))

    def test_untracked_embedded_repo_with_work_blocks(self):
        r = self.new()
        n = os.path.join(r.path, "nested")
        os.makedirs(n)
        git("init", "-q", cwd=n)
        Path(n, "w.txt").write_text("work\n")
        code, out = self.remove(r.path, "--force", "--rescue")
        self.assertRefused(code, out)
        self.assertTrue(os.path.exists(os.path.join(n, "w.txt")))

    def test_dirty_submodule_blocks_and_is_never_verified(self):
        r = self.new()
        src = os.path.join(self.tmp.name, "subsrc")
        git("init", "-q", "-b", "main", src, cwd=self.tmp.name)
        self.commit(src, "f.txt", "f\n")
        git("-c", "protocol.file.allow=always", "submodule", "add", "-q", src, "sub", cwd=r.path)
        self.raw_commit(r.path, "add sub")
        Path(r.path, "sub", "f.txt").write_text("changed\n")
        code, out = self.remove(r.path, "--force", "--rescue")
        self.assertRefused(code, out)
        self.assertEqual(Path(r.path, "sub", "f.txt").read_text(), "changed\n")

    @unittest.skipIf(os.name == "nt", "needs names that are not UTF-8")
    def test_non_utf8_names(self):  # review P2-1
        r = self.new()
        big = os.path.join(os.fsencode(r.path), b"caf\xe9.db")
        with open(big, "wb") as f:
            f.write(b"x" * BIG)
        code, out = self.remove(r.path, "--force", "--rescue")
        self.assertRefused(code, out)
        self.assertTrue(os.path.exists(big))
        os.unlink(big)
        small = os.path.join(os.fsencode(r.path), b"caf\xe9.txt")
        with open(small, "wb") as f:
            f.write(b"x" * 10)
        code, out = self.remove(r.path, "--force")
        self.assertRefused(code, out)
        self.assertTrue(os.path.exists(small))
        code, out = self.remove(r.path, "--force", "--rescue")
        self.assertEqual(code, 0, out)
        self.assertEqual(out["files_rescued"]["count"], 1)
        self.assertIn("caf\\351.txt", git("ls-tree", "-r", "--name-only", out["files_rescued"]["ref"], cwd=self.win).replace('"', ""))

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), "needs POSIX modes and a non-root user")
    def test_unreadable_directory_blocks_and_nothing_is_half_deleted(self):  # review P2-2, P2-3
        r = self.new()
        self.commit(r.path, ".gitignore", "notes/\n")
        d = Path(r.path, "notes", "sub")
        d.mkdir(parents=True)
        Path(d, "proj.motif.db").write_bytes(b"x" * BIG)
        os.chmod(d, 0)
        self.addCleanup(lambda: os.path.exists(d) and os.chmod(d, 0o700))
        for flags in (("--force",), ("--force", "--rescue"), ()):
            code, out = self.remove(r.path, *flags)
            self.assertRefused(code, out)
            self.assertNotEqual(out["error"].get("kind"), "internal", out)
            self.assertTrue(os.path.isdir(r.path))
            self.assertEqual(len(__import__("glob").glob(r.path + ".stile-removing-*")), 0)
        os.chmod(d, 0o700)
        self.assertTrue(os.path.exists(os.path.join(d, "proj.motif.db")))

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), "needs POSIX modes and a non-root user")
    def test_delete_tree_survives_an_unreadable_directory(self):  # review P2-3: the 3.12 onexc handler
        t = os.path.join(self.tmp.name, "del")
        os.makedirs(os.path.join(t, "a", "b"))
        Path(t, "a", "b", "f").write_text("x")
        os.chmod(os.path.join(t, "a", "b"), 0)
        ws._delete_tree(t)
        self.assertFalse(os.path.exists(t))

    def test_the_rescue_runs_git_with_fsync_on(self):  # review P2-4
        r = self.new()
        Path(r.path, "a.txt").write_text("a\n")
        seen = []
        real = rescue_files.gitx.run_git

        def spy(m, p, repo, *args, **kw):
            seen.append(args)
            return real(m, p, repo, *args, **kw)
        with mock.patch.object(rescue_files.gitx, "run_git", side_effect=spy):
            code, out = self.remove(r.path, "--rescue", "--force")
        self.assertEqual(code, 0, out)
        for verb in ("hash-object", "commit-tree", "update-ref"):
            call = next(a for a in seen if verb in a)
            self.assertIn("core.fsync=all", call, verb)

    def test_a_twin_removal_saves_ignored_work_before_deleting(self):  # review P2-5
        from stile import twin
        self.assertIn("ignored-files", twin.REMOVE_ALLOW)
        r = self.new()
        self.commit(r.path, ".gitignore", "notes.txt\n")
        Path(r.path, "notes.txt").write_text("n\n")
        with self.assertRaises(ws.RemovalRefused):  # what the twin remover would hit without saving
            ws.remove(self.m, "windows", r.path, allow=twin.REMOVE_ALLOW)
        self.assertTrue(os.path.exists(os.path.join(r.path, "notes.txt")))
        out = ws.remove(self.m, "windows", r.path, allow=twin.REMOVE_ALLOW, rescue_work=True)
        self.assertIn("notes.txt", self.tree(out.files_rescued[0]))

    def test_state_reads_ignored_files_once_per_worktree(self):  # review P2-6
        r = self.new()
        self.commit(r.path, ".gitignore", "*.motif.db\n")
        Path(r.path, "p.motif.db").write_bytes(b"x" * 10)
        calls = []
        real = ws._ignored
        with mock.patch.object(ws, "_ignored", side_effect=lambda *a, **k: calls.append(a) or real(*a, **k)):
            code, out = self.cli("worktree", "state", r.path, "--json")
        self.assertEqual(len(calls), 1, calls)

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
        with mock.patch.object(rescue_files, "files_at_risk", return_value=(["a.txt", "ghost.txt"], [], [], [])):
            code, out = self.remove(r.path, "--rescue", "--force")
        self.assertRefused(code, out)
        self.assertIn("ghost.txt", out["error"]["message"])
        self.assertTrue(os.path.exists(os.path.join(r.path, "a.txt")))
    def blob(self, ref, name):
        import subprocess
        from tests import fixtures
        return subprocess.run([fixtures.GIT, "cat-file", "blob", f"{ref}:{name}"], cwd=self.win, capture_output=True,
                              check=True).stdout

    def test_saved_bytes_are_raw_whatever_the_attributes_and_filters_say(self):  # round 2, gap 1
        r = self.new()
        git("config", "filter.up.clean", "tr a-z A-Z", cwd=r.path)
        self.commit(r.path, ".gitattributes", "*.txt text eol=lf\n*.dat filter=up\n*.bin text=auto\n")
        raw = {"crlf.txt": b"a\r\nb\r\n", "lower.dat": b"lowercase\n", "mixed.bin": b"x\r\ny\n", "plain.md": b"p\r\n"}
        for name, data in raw.items():
            Path(r.path, name).write_bytes(data)
        code, out = self.remove(r.path, "--rescue", "--force")
        self.assertEqual(code, 0, out)
        for name, data in raw.items():
            self.assertEqual(self.blob(out["files_rescued"]["ref"], name), data, name)

    @unittest.skipIf(os.name == "nt", "needs symlinks and exec bits")
    def test_symlinks_and_exec_bits_are_saved_as_they_are(self):
        r = self.new()
        os.symlink("target/elsewhere", os.path.join(r.path, "lnk"))
        Path(r.path, "run.sh").write_text("#!/bin/sh\n")
        os.chmod(os.path.join(r.path, "run.sh"), 0o755)
        code, out = self.remove(r.path, "--rescue", "--force")
        self.assertEqual(code, 0, out)
        ls = git("ls-tree", out["files_rescued"]["ref"], cwd=self.win)
        self.assertIn("120000", ls.split("lnk")[0].splitlines()[-1])
        self.assertIn("100755", ls.split("run.sh")[0].splitlines()[-1])
        self.assertEqual(self.blob(out["files_rescued"]["ref"], "lnk"), b"target/elsewhere")

    def test_a_file_changed_after_the_rescue_refuses_and_stays_intact(self):
        r = self.new()
        f = os.path.join(r.path, "w.txt")
        Path(f).write_text("first\n")
        real = rescue_files.save

        def save_then_edit(*a, **k):
            res = real(*a, **k)
            Path(f).write_text("second, after the rescue\n")
            return res
        with mock.patch.object(rescue_files, "save", side_effect=save_then_edit), \
                mock.patch.object(ws, "_fingerprint", return_value={}):  # as if the stat check could not see it
            code, out = self.remove(r.path, "--rescue", "--force")
        self.assertRefused(code, out)
        self.assertIn("changed since", out["error"]["message"])
        self.assertEqual(Path(f).read_text(), "second, after the rescue\n")
        self.assertTrue(os.path.isdir(r.path))

    def hidden_case(self, flag):
        HiddenCounter.n += 1
        r = self.new(f"h{HiddenCounter.n}")
        self.commit(r.path, "tracked.txt", "one\n")
        git("update-index", flag, "tracked.txt", cwd=r.path)
        return r, os.path.join(r.path, "tracked.txt")

    def test_hidden_tracked_changes_are_work(self):  # round 2, gap 2
        for flag in ("--assume-unchanged", "--skip-worktree"):
            with self.subTest(flag):
                r, f = self.hidden_case(flag)
                Path(f).write_bytes(b"edited behind git's back\n")
                self.assertEqual(git("status", "--porcelain", cwd=r.path), "")
                for flags in ((), ("--force",)):
                    code, out = self.remove(r.path, *flags)
                    self.assertRefused(code, out)
                    self.assertEqual(Path(f).read_bytes(), b"edited behind git's back\n")
                code, out = self.remove(r.path, "--force", "--rescue")
                self.assertEqual(code, 0, out)
                self.assertEqual(self.blob(out["files_rescued"]["ref"], "tracked.txt"), b"edited behind git's back\n")

    def test_hidden_but_unchanged_tracked_files_do_not_block(self):
        for flag in ("--assume-unchanged", "--skip-worktree"):
            with self.subTest(flag):
                r, f = self.hidden_case(flag)
                code, out = self.remove(r.path)
                self.assertEqual(code, 0, out)


if __name__ == "__main__":
    unittest.main()
