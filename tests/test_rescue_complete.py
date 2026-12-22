"""Issue #44: a rescue is complete or the removal refuses; a file no rescue can hold is never deleted."""
import glob
import json
import os
import time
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
        blk = [b for b in st["worktrees"][0]["verdict"]["blockers"] if b["code"] == "project-data"]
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


@unittest.skipIf(os.name == "nt", "these names and races are POSIX")
class RoundTwoTest(NoLossCase):
    """Review round 2 of PR #46: every probe is a test."""
    blob = RescueCompleteTest.blob

    def setUp(self):
        super().setUp()
        p = mock.patch.dict(os.environ, {rescue_files.LIMIT_ENV: "1000"})
        p.start()
        self.addCleanup(p.stop)

    def test_status_config_cannot_hide_untracked_files(self):  # P1-1
        r = self.new()
        git("config", "status.showUntrackedFiles", "no", cwd=self.win)
        Path(r.path, "notes.txt").write_text("only copy\n")
        code, out = self.remove(r.path)
        self.assertRefused(code, out)
        self.assertEqual(Path(r.path, "notes.txt").read_text(), "only copy\n")
        code, out = self.cli("worktree", "state", r.path, "--json")
        self.assertIn('"dirty": 1', out.replace('": ', '": '))

    def test_names_with_cr_newline_dash_and_non_utf8_are_saved_exactly(self):  # P1-2
        r = self.new()
        names = {b"out.txt": b"AAA", b"out.txt\r": b"BBB only copy", b"a\nb.txt": b"nl", b"-dash": b"dash",
                 b"caf\xe9.txt": b"latin", b"cr\r\n.txt": b"crlf-name", b'"q".txt': b"quote"}
        for n, data in names.items():
            with open(os.path.join(os.fsencode(r.path), n), "wb") as f:
                f.write(data)
        code, out = self.remove(r.path, "--force", "--rescue")
        self.assertEqual(code, 0, out)
        self.assertEqual(out["files_rescued"]["count"], len(names))
        import subprocess
        from tests import fixtures
        ents = subprocess.run([fixtures.GIT, "ls-tree", "-r", "-z", out["files_rescued"]["ref"]], cwd=self.win,
                              capture_output=True, check=True).stdout.split(b"\0")
        got = {}
        for rec in ents:
            if rec:
                meta, _, name = rec.partition(b"\t")
                blob = subprocess.run([fixtures.GIT, "cat-file", "blob", meta.split()[2].decode()], cwd=self.win,
                                      capture_output=True, check=True).stdout
                got[name] = blob
        self.assertEqual({k: v for k, v in got.items() if k in names}, names)

    def test_a_cr_name_with_no_neighbour_is_saved_not_refused(self):  # P1-2
        r = self.new()
        Path(os.fsdecode(os.path.join(os.fsencode(r.path), b"only.txt\r"))).write_bytes(b"BBB only copy")
        code, out = self.remove(r.path, "--force", "--rescue")
        self.assertEqual(code, 0, out)
        self.assertEqual(out["files_rescued"]["count"], 1)

    def test_blob_ids_are_computed_here_and_match_git(self):  # P1-2
        import subprocess
        from tests import fixtures
        for data in (b"", b"a\r\nb\n", os.urandom(300)):
            want = subprocess.run([fixtures.GIT, "hash-object", "--stdin"], input=data, capture_output=True,
                                  check=True).stdout.decode().strip()
            self.assertEqual(rescue_files.blob_id(data, "sha1"), want)
        self.assertEqual(len(rescue_files.blob_id(b"x", "sha256")), 64)

    def test_a_disagreeing_git_refuses(self):  # P1-2: git's answer must equal the id computed from the bytes
        r = self.new()
        Path(r.path, "w.txt").write_text("work")
        with mock.patch.object(rescue_files, "blob_id", return_value="0" * 40):
            code, out = self.remove(r.path, "--force", "--rescue")
        self.assertRefused(code, out)
        self.assertTrue(os.path.exists(os.path.join(r.path, "w.txt")))

    def test_1800_data_files_in_a_build_dir_are_all_saved_or_refused(self):  # P1-3
        r = self.new()
        self.commit(r.path, ".gitignore", "target/\n")
        for d in "abc":
            os.makedirs(f"{r.path}/target/{d}")
            for i in range(600):
                Path(f"{r.path}/target/{d}/s{i}.db").write_bytes(b"d")
        code, out = self.remove(r.path)
        self.assertRefused(code, out)
        code, out = self.remove(r.path, "--force", "--rescue")
        self.assertRefused(code, out)
        self.assertIn("1800 project data", out["error"]["message"])
        self.assertEqual(len(glob.glob(f"{r.path}/target/*/*.db")), 1800)

    def test_the_secrets_walk_has_no_cap(self):  # P1-3
        r = self.new()
        os.makedirs(f"{r.path}/t")
        for i in range(1100):
            Path(f"{r.path}/t/s{i}.db").write_bytes(b"d")
        self.assertEqual(len(ws._secrets_in(r.path, "t/")), 1100)

    def late_write(self, r, rel, **kw):
        real = os.rename

        def rn(a, b, *k, **kk):
            if a == r.path:
                Path(r.path, rel).parent.mkdir(parents=True, exist_ok=True)
                Path(r.path, rel).write_bytes(b"late write")
            return real(a, b, *k, **kk)
        with mock.patch.object(ws.os, "rename", side_effect=rn):
            return self.remove(r.path, *kw.get("flags", ()))

    def test_a_data_file_written_into_a_build_dir_at_the_last_moment_refuses(self):  # P2-1
        r = self.new()
        self.commit(r.path, ".gitignore", "target/\n")
        os.makedirs(r.path + "/target")
        Path(r.path, "target/a.o").write_bytes(b"o")
        code, out = self.late_write(r, "target/late.sqlite")
        self.assertRefused(code, out)
        self.assertEqual(Path(r.path, "target/late.sqlite").read_bytes(), b"late write")

    def test_a_work_file_written_into_a_skipped_looking_dir_at_the_last_moment_refuses(self):  # P2-1
        r = self.new()
        self.commit(r.path, ".gitignore", "notes/\n")
        for flags in ((), ("--force", "--rescue")):
            os.makedirs(r.path + "/notes", exist_ok=True)
            code, out = self.late_write(r, "notes/late.txt", flags=flags)
            self.assertRefused(code, out)
            self.assertEqual(Path(r.path, "notes/late.txt").read_bytes(), b"late write")
            os.unlink(r.path + "/notes/late.txt")

    def test_twin_removal_notices_a_late_write(self):  # P2-1
        from stile import twin
        r = self.new()
        self.commit(r.path, ".gitignore", "notes/\n")
        os.makedirs(r.path + "/notes")
        Path(r.path, "notes/a.txt").write_text("w")
        real = os.rename

        def rn(a, b, *k, **kk):
            if a == r.path:
                Path(r.path, "notes/late.txt").write_bytes(b"late")
            return real(a, b, *k, **kk)
        with mock.patch.object(ws.os, "rename", side_effect=rn):
            with self.assertRaises(Exception):
                ws.remove(self.m, "windows", r.path, allow=twin.REMOVE_ALLOW, rescue_work=True)
        self.assertEqual(Path(r.path, "notes/late.txt").read_bytes(), b"late")

    def test_a_bin_inside_a_work_dir_is_work(self):  # P2-2
        r = self.new()
        self.commit(r.path, ".gitignore", "local/\n")
        os.makedirs(r.path + "/local/bin")
        Path(r.path, "local/notes.md").write_text("n")
        Path(r.path, "local/bin/helper.sh").write_text("echo mine\n")
        code, out = self.remove(r.path)
        self.assertRefused(code, out)
        code, out = self.remove(r.path, "--force", "--rescue")
        self.assertEqual(code, 0, out)
        tree = git("ls-tree", "-r", "--name-only", out["files_rescued"]["ref"], cwd=self.win)
        self.assertIn("local/bin/helper.sh", tree)
        self.assertIn("local/notes.md", tree)

    def test_a_bin_beside_a_project_file_is_still_build_output(self):  # P2-2
        r = self.new()
        self.commit(r.path, ".gitignore", "bin/\nobj/\n")
        self.commit(r.path, "src/App/App.csproj", "<Project/>\n")
        os.makedirs(r.path + "/src/App/bin")
        Path(r.path, "src/App/bin/App.dll").write_bytes(b"x" * BIG)
        Path(r.path, "bin").mkdir()
        Path(r.path, "bin/tool.dll").write_bytes(b"x" * BIG)
        code, out = self.remove(r.path)
        self.assertEqual(code, 0, out)

    def test_a_journal_file_is_data(self):  # P2-2
        r = self.new()
        self.commit(r.path, ".gitignore", "bin/\n")
        Path(r.path, "bin").mkdir()
        Path(r.path, "bin/x.db-journal").write_bytes(b"j")
        code, out = self.remove(r.path)
        self.assertRefused(code, out)
        self.assertTrue(os.path.exists(os.path.join(r.path, "bin/x.db-journal")))

    def test_a_declared_output_still_blocks_on_a_file_over_the_limit(self):  # P2-3
        r = self.new()
        self.commit(r.path, ".gitignore", "data/\n")
        Path(r.path, "data").mkdir()
        Path(r.path, "data/corpus.tsv").write_bytes(b"x" * BIG)
        with mock.patch.object(ws, "build_rules", return_value=(frozenset({"data"}), ())):
            code, out = self.remove(r.path)
            self.assertRefused(code, out)
            self.assertTrue(os.path.exists(os.path.join(r.path, "data/corpus.tsv")))
            os.unlink(os.path.join(r.path, "data/corpus.tsv"))
            Path(r.path, "data/small.tsv").write_bytes(b"x")
            code, out = self.remove(r.path)
            self.assertEqual(code, 0, out)

    def test_a_declared_output_keeps_its_data_files_blocked(self):  # P2-3
        r = self.new()
        self.commit(r.path, ".gitignore", "data/\n")
        os.makedirs(r.path + "/data/sub")
        Path(r.path, "data/sub/x.motif.db").write_bytes(b"x" * 10)
        with mock.patch.object(ws, "build_rules", return_value=(frozenset({"data"}), ())):
            code, out = self.remove(r.path)
            self.assertRefused(code, out)
            code, out = self.remove(r.path, "--force", "--rescue")
            self.assertRefused(code, out)
            self.assertTrue(os.path.exists(os.path.join(r.path, "data/sub/x.motif.db")))

    def test_total_rescue_size_is_bounded(self):  # P2-4
        r = self.new()
        for i in range(5):
            Path(r.path, f"f{i}.txt").write_bytes(b"x" * 400)
        with mock.patch.dict(os.environ, {rescue_files.TOTAL_ENV: "1500"}):
            code, out = self.remove(r.path, "--force", "--rescue")
            self.assertRefused(code, out)
            self.assertIn("total", out["error"]["message"])
            self.assertTrue(os.path.exists(os.path.join(r.path, "f0.txt")))
        with mock.patch.dict(os.environ, {rescue_files.TOTAL_ENV: "2500"}):
            code, out = self.remove(r.path, "--force", "--rescue")
            self.assertEqual(code, 0, out)
            self.assertEqual(out["files_rescued"]["count"], 5)

    def project_files(self, r, kind):
        name = {"tracked": "tracked.motif.db", "untracked": "untracked.motif.db", "ignored": "ignored.motif.db"}[kind]
        if kind == "tracked":
            self.commit(r.path, name, "db")
            Path(r.path, name).write_text("modified db")  # a tracked file that equals HEAD does not block
        else:
            if kind == "ignored":
                self.commit(r.path, ".gitignore", "*.motif.db\n")
            Path(r.path, name).write_bytes(b"db")
        return os.path.join(r.path, name)

    def test_project_data_blocks_every_way_tracked_untracked_ignored(self):
        for kind in ("tracked", "untracked", "ignored"):
            r = self.new(kind)
            f = self.project_files(r, kind)
            for flags in ((), ("--force",), ("--rescue",), ("--force", "--rescue")):
                code, out = self.remove(r.path, *flags)
                self.assertRefused(code, out)
                self.assertIn("project data", out["error"]["message"], (kind, flags))
                self.assertIn(os.path.basename(f), out["error"]["message"])
                self.assertTrue(os.path.exists(f), (kind, flags))

    def test_sidecars_and_other_data_names_block(self):
        r = self.new()
        names = ["p.motif.db-wal", "p.motif.db-shm", "p.motif.db-journal", "a.fwdata", "b.fwbackup", "c.sqlite3", "d.db"]
        for n in names:
            Path(r.path, "x").mkdir(exist_ok=True)
            Path(r.path, "x", n).write_bytes(b"1")
        code, out = self.remove(r.path, "--force", "--rescue")
        self.assertRefused(code, out)
        for n in names:
            self.assertIn(n, out["error"]["message"])

    def test_a_manifest_data_pattern_blocks(self):
        r = self.new()
        Path(r.path, "corpus.zzz").write_bytes(b"1")
        with mock.patch.object(ws, "build_rules", return_value=(frozenset(), ("*.zzz",))):
            code, out = self.remove(r.path, "--force", "--rescue")
        self.assertRefused(code, out)
        self.assertTrue(os.path.exists(os.path.join(r.path, "corpus.zzz")))

    def test_delete_data_names_one_file_and_others_still_block(self):
        r = self.new()
        Path(r.path, "keep.motif.db").write_bytes(b"1")
        Path(r.path, "go.motif.db").write_bytes(b"2")
        code, out = self.remove(r.path, "--force", "--rescue", "--delete-data", "go.motif.db")
        self.assertRefused(code, out)
        self.assertIn("keep.motif.db", out["error"]["message"])
        self.assertNotIn("go.motif.db", out["error"]["message"])
        self.assertTrue(os.path.exists(os.path.join(r.path, "go.motif.db")))
        code, out = self.remove(r.path, "--force", "--rescue", "--delete-data", "go.motif.db",
                                "--delete-data", "keep.motif.db")
        self.assertEqual(code, 0, out)
        self.assertFalse(os.path.exists(r.path))

    def data_worktree(self, *names, ignore="*.fwdata\n"):
        r = self.new()
        self.commit(r.path, ".gitignore", ignore)
        for n in names:
            Path(r.path, n).parent.mkdir(parents=True, exist_ok=True)
            Path(r.path, n).write_bytes(b"<xml/>")
        return r

    def assertKept(self, r, code, out, *names):
        self.assertRefused(code, out)
        for n in names:
            self.assertTrue(os.path.exists(os.path.join(r.path, n)), n)

    def test_delete_data_alone_removes_an_ignored_data_file(self):  # #155
        r = self.data_worktree("go.fwdata")
        code, out = self.remove(r.path, "--delete-data", "go.fwdata")
        self.assertEqual(code, 0, out)
        self.assertFalse(os.path.exists(r.path))

    def test_delete_data_leaves_the_other_ignored_data_file_blocking(self):  # #155
        r = self.data_worktree("go.fwdata", "stay.fwdata")
        code, out = self.remove(r.path, "--delete-data", "go.fwdata")
        self.assertKept(r, code, out, "go.fwdata", "stay.fwdata")
        self.assertIn("stay.fwdata", out["error"]["message"])
        self.assertNotIn("go.fwdata", out["error"]["message"])

    def test_delete_data_leaves_ordinary_ignored_work_blocking(self):  # #155
        r = self.data_worktree("go.fwdata", "notes.log", ignore="*.fwdata\n*.log\n")
        code, out = self.remove(r.path, "--delete-data", "go.fwdata")
        self.assertKept(r, code, out, "go.fwdata", "notes.log")
        self.assertIn("1 ignored path(s)", out["error"]["message"])
        self.assertIn("notes.log", out["error"]["message"])

    def test_delete_data_does_not_clear_an_ignored_directory(self):  # #155
        r = self.data_worktree("MyProject/go.fwdata", "MyProject/notes.txt", ignore="MyProject/\n")
        for named in ("MyProject/", "MyProject", "MyProject/go.fwdata"):
            code, out = self.remove(r.path, "--delete-data", named)
            self.assertKept(r, code, out, "MyProject/go.fwdata", "MyProject/notes.txt")
        self.assertIn("MyProject/notes.txt", out["error"]["message"])

    def test_delete_data_counts_past_the_listed_ignored_paths(self):  # #155: `ignored` is cut at MAX_LISTED
        names = [f"p{i:02}.fwdata" for i in range(ws.MAX_LISTED + 3)]
        r = self.data_worktree(*names, "zz.log", ignore="*.fwdata\n*.log\n")
        flags = [x for n in names for x in ("--delete-data", n)]
        code, out = self.remove(r.path, *flags)
        self.assertKept(r, code, out, "zz.log", *names)
        self.assertIn("1 ignored path(s)", out["error"]["message"])
        os.unlink(os.path.join(r.path, "zz.log"))
        code, out = self.remove(r.path, *flags)
        self.assertEqual(code, 0, out)

    def test_delete_data_alone_removes_an_untracked_data_file(self):  # #155
        r = self.new()
        Path(r.path, "go.fwdata").write_bytes(b"<xml/>")
        Path(r.path, "notes.txt").write_text("n\n")
        code, out = self.remove(r.path, "--delete-data", "go.fwdata")
        self.assertKept(r, code, out, "go.fwdata", "notes.txt")
        self.assertIn("1 uncommitted change(s)", out["error"]["message"])
        os.unlink(os.path.join(r.path, "notes.txt"))
        code, out = self.remove(r.path, "--delete-data", "go.fwdata")
        self.assertEqual(code, 0, out)
        self.assertFalse(os.path.exists(r.path))

    def test_delete_data_does_not_clear_a_tracked_change(self):  # #155
        for case in ("modified", "staged", "uncached"):
            r = self.new(case)
            if case != "staged":
                self.commit(r.path, f"{case}.fwdata", "<xml/>")
            Path(r.path, f"{case}.fwdata").write_text("<changed/>")
            if case == "staged":
                git("add", "staged.fwdata", cwd=r.path)
            elif case == "uncached":
                git("rm", "-q", "--cached", "-f", "uncached.fwdata", cwd=r.path)
            code, out = self.remove(r.path, "--delete-data", f"{case}.fwdata")
            self.assertKept(r, code, out, f"{case}.fwdata")
            self.assertIn("uncommitted change(s)", out["error"]["message"], case)

    @unittest.skipIf(os.name == "nt", "? is not allowed in a Windows file name")
    def test_delete_data_is_not_fooled_by_a_rename_source(self):  # #155: `-z` status gives a rename's source bare
        r = self.data_worktree()
        self.commit(r.path, "?? go.fwdata", "a\n" * 50)
        Path(r.path, "go.fwdata").write_bytes(b"<xml/>")
        git("mv", "?? go.fwdata", "new.txt", cwd=r.path)
        Path(r.path, "new.txt").write_text("a\n" * 50 + "unsaved\n")
        code, out = self.remove(r.path, "--delete-data", "go.fwdata")
        self.assertKept(r, code, out, "new.txt", "go.fwdata")
        self.assertIn("1 uncommitted change(s)", out["error"]["message"])

    def test_delete_data_counts_and_names_from_one_status_read(self):  # #155
        r = self.new()
        self.commit(r.path, "src.py", "a\n")
        exclude = Path(self.win, ".git", "info", "exclude")  # outside the tree, so no fingerprint sees it change
        exclude.write_text("*.fwdata\n")
        Path(r.path, "go.fwdata").write_bytes(b"<xml/>")
        Path(r.path, "src.py").write_text("unsaved\n")
        real_survey, real_data = ws.survey, ws.project_data

        def ignored_when_the_survey_starts(*a, **k):
            exclude.write_text("*.fwdata\n")
            return real_survey(*a, **k)

        def unignored_before_it_ends(*a, **k):
            exclude.write_text("")
            return real_data(*a, **k)

        with mock.patch.object(ws, "survey", ignored_when_the_survey_starts), \
                mock.patch.object(ws, "project_data", unignored_before_it_ends):
            code, out = self.remove(r.path, "--delete-data", "go.fwdata")
        self.assertKept(r, code, out, "src.py", "go.fwdata")
        self.assertEqual(self.read(os.path.join(r.path, "src.py")), "unsaved\n")

    def test_delete_data_does_not_clear_a_secret_name(self):  # #155: secrets stay ignored work
        r = self.data_worktree("credentials.fwdata")
        code, out = self.remove(r.path, "--delete-data", "credentials.fwdata")
        self.assertKept(r, code, out, "credentials.fwdata")

    def test_delete_data_with_other_work_saves_the_work_but_never_the_data(self):
        r = self.new()
        Path(r.path, "go.motif.db").write_bytes(b"2")
        Path(r.path, "notes.txt").write_text("n\n")
        code, out = self.remove(r.path, "--force", "--rescue", "--delete-data", "go.motif.db")
        self.assertEqual(code, 0, out)
        names = git("ls-tree", "-r", "--name-only", out["files_rescued"]["ref"], cwd=self.win)
        self.assertIn("notes.txt", names)
        self.assertNotIn("motif.db", names)

    def test_a_directory_holding_a_fwdata_blocks(self):
        r = self.new()
        os.makedirs(r.path + "/MyProject")
        Path(r.path, "MyProject/MyProject.fwdata").write_bytes(b"<xml/>")
        code, out = self.remove(r.path, "--force", "--rescue")
        self.assertRefused(code, out)
        self.assertIn("MyProject/MyProject.fwdata", out["error"]["message"])

    def test_a_twin_removal_cannot_delete_project_data(self):
        from stile import twin
        r = self.new()
        Path(r.path, "p.motif.db").write_bytes(b"1")
        with self.assertRaises(Exception):
            ws.remove(self.m, "windows", r.path, allow=twin.REMOVE_ALLOW, rescue_work=True)
        self.assertTrue(os.path.exists(os.path.join(r.path, "p.motif.db")))

    def test_project_data_in_a_package_tree_is_not_entered(self):
        r = self.new()
        self.commit(r.path, ".gitignore", "node_modules/\n")
        os.makedirs(r.path + "/node_modules/x")
        Path(r.path, "node_modules/x/t.db").write_bytes(b"1")
        code, out = self.remove(r.path)
        self.assertEqual(code, 0, out)

    def committed_fixtures(self, n=71):
        for i in range(n):
            Path(self.win, f"tests/fx{i}").mkdir(parents=True, exist_ok=True)
            Path(self.win, f"tests/fx{i}/project.fwdata").write_text("<xml/>\n")
        git("add", "-A", cwd=self.win)
        self.raw_commit(self.win, "fixtures")

    def test_tracked_unchanged_data_files_do_not_block(self):  # P1-4
        from stile import twin
        self.committed_fixtures()
        r = self.new()
        code, out = self.remove(r.path)
        self.assertEqual(code, 0, out)
        r = self.new("t")
        ws.remove(self.m, "windows", r.path, allow=twin.REMOVE_ALLOW, rescue_work=True)
        self.assertFalse(os.path.exists(r.path))

    def test_a_modified_or_hidden_modified_tracked_data_file_still_blocks(self):  # P1-4
        self.committed_fixtures(3)
        r = self.new()
        f = os.path.join(r.path, "tests/fx1/project.fwdata")
        Path(f).write_text("<changed/>")
        for flags in ((), ("--force", "--rescue")):
            code, out = self.remove(r.path, *flags)
            self.assertRefused(code, out)
            self.assertIn("fx1/project.fwdata", out["error"]["message"])
            self.assertNotIn("tests/fx0/", out["error"]["message"])
        git("update-index", "--assume-unchanged", "tests/fx1/project.fwdata", cwd=r.path)
        code, out = self.remove(r.path, "--force", "--rescue")
        self.assertRefused(code, out)
        self.assertEqual(Path(f).read_text(), "<changed/>")

    def clone_with_data(self, r):
        """A pushed clone inside an ignored folder, as PanGloss keeps `conformance/`: its HEAD tracks fixtures/p.fwdata."""
        self.commit(r.path, ".gitignore", "/conformance/\n")
        origin = os.path.join(os.path.dirname(r.path), "fpc-origin-" + os.path.basename(r.path))
        git("init", "-q", "--bare", "-b", "main", origin, cwd=r.path)
        n = os.path.join(r.path, "conformance")
        git("clone", "-q", origin, n, cwd=r.path)
        Path(n, "fixtures").mkdir()
        Path(n, "fixtures/p.fwdata").write_text("<xml/>\n")
        git("add", "-A", cwd=n)
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "fixtures", cwd=n)
        git("push", "-q", "origin", "HEAD:main", cwd=n)
        git("branch", "-q", "-u", "origin/main", cwd=n)
        return n

    def data_files(self, r):
        return [f for f, _ in ws.project_data(self.m, "windows", r.path)]

    def data_blocked(self, r):
        code, out = self.cli("worktree", "state", r.path, "--json", "--action", "remove")
        self.assertEqual(code, 0, out)
        return "project-data" in [b["code"] for b in json.loads(out)["worktrees"][0]["verdict"]["blockers"]]

    def test_a_data_file_tracked_and_unchanged_in_a_nested_clone_does_not_block(self):  # #86
        r = self.new()
        self.clone_with_data(r)
        self.assertEqual(self.data_files(r), [])
        self.assertFalse(self.data_blocked(r))
        code, out = self.remove(r.path)
        self.assertEqual(code, 0, out)

    def test_a_modified_staged_or_untracked_data_file_in_a_nested_clone_blocks(self):  # #86
        r = self.new()
        n = self.clone_with_data(r)
        want = ["conformance/fixtures/p.fwdata"]
        Path(n, "fixtures/p.fwdata").write_text("<changed/>\n")
        self.assertEqual(self.data_files(r), want)  # modified
        git("add", "fixtures/p.fwdata", cwd=n)
        self.assertEqual(self.data_files(r), want)  # staged
        code, out = self.remove(r.path, "--force", "--rescue")
        self.assertRefused(code, out)
        git("checkout", "-q", "HEAD", "--", "fixtures/p.fwdata", cwd=n)
        self.assertEqual(self.data_files(r), [])
        Path(n, "fixtures/new.fwdata").write_text("<xml/>\n")
        self.assertEqual(self.data_files(r), ["conformance/fixtures/new.fwdata"])  # untracked

    def test_a_staged_tracked_data_file_blocks(self):  # #86
        self.committed_fixtures(2)
        r = self.new()
        self.assertFalse(self.data_blocked(r))
        f = Path(r.path, "tests/fx0/project.fwdata")
        f.write_text("<changed/>")
        git("add", "tests/fx0/project.fwdata", cwd=r.path)
        self.assertTrue(self.data_blocked(r))

    def test_sidecars_backups_and_zips_of_data_are_data(self):
        r = self.new()
        for n in ("p.sqlite.bak", "p.fwdata.bak", "p.motif.db.zip", "x.fwbackup.1", "p.sqlite3-wal", "P.FWDATA"):
            Path(r.path, n).write_bytes(b"1")
        code, out = self.remove(r.path, "--force", "--rescue")
        self.assertRefused(code, out)
        for n in ("p.sqlite.bak", "p.fwdata.bak", "p.motif.db.zip", "x.fwbackup.1", "p.sqlite3-wal", "P.FWDATA"):
            self.assertIn(n, out["error"]["message"])

    def test_a_nested_repo_with_local_commits_inside_a_build_dir_blocks(self):  # P2-5
        r = self.new()
        self.commit(r.path, ".gitignore", "obj/\n")
        c = r.path + "/obj/clone"
        os.makedirs(c)
        git("init", "-q", cwd=c)
        Path(c, "f.txt").write_text("unpushed")
        git("add", ".", cwd=c)
        git("-c", "user.name=x", "-c", "user.email=x@x", "commit", "-qm", "local only", cwd=c)
        for flags in ((), ("--force", "--rescue")):
            code, out = self.remove(r.path, *flags)
            self.assertRefused(code, out)
            self.assertTrue(os.path.exists(c + "/f.txt"), flags)

    def test_autocrlf_checkout_of_tracked_data_is_unchanged(self):  # round 4, P1-4 on Windows
        git("config", "core.autocrlf", "true", cwd=self.win)
        self.committed_fixtures(3)
        r = self.new()
        f = os.path.join(r.path, "tests/fx1/project.fwdata")
        Path(f).write_bytes(b"<xml/>\r\n")  # CRLF on disk, an LF blob in HEAD: what a Windows checkout writes
        code, out = self.remove(r.path)
        self.assertEqual(code, 0, out)

    def test_a_real_edit_under_autocrlf_still_blocks(self):
        git("config", "core.autocrlf", "true", cwd=self.win)
        self.committed_fixtures(3)
        r = self.new()
        f = os.path.join(r.path, "tests/fx1/project.fwdata")
        Path(f).write_bytes(b"<edited/>\r\n")
        code, out = self.remove(r.path, "--force", "--rescue")
        self.assertRefused(code, out)
        self.assertIn("fx1/project.fwdata", out["error"]["message"])

    @unittest.skipIf(os.name == "nt", "the filter uses sed")
    def test_a_smudge_filtered_tracked_data_file_is_unchanged(self):
        git("config", "filter.up.smudge", "sed 's/^/>/'", cwd=self.win)
        git("config", "filter.up.clean", "sed 's/^>//'", cwd=self.win)
        self.commit(self.win, ".gitattributes", "*.fwdata filter=up\n")
        self.committed_fixtures(2)
        r = self.new()
        f = os.path.join(r.path, "tests/fx0/project.fwdata")
        self.assertTrue(Path(f).read_bytes().startswith(b">"))
        code, out = self.remove(r.path)
        self.assertEqual(code, 0, out)

    def test_staged_then_reverted_content_stays_reachable(self):  # round 4, P2-6
        r = self.new()
        self.commit(r.path, "t.txt", "original\n")
        Path(r.path, "t.txt").write_text("staged only\n")
        git("add", "t.txt", cwd=r.path)
        Path(r.path, "t.txt").write_text("original\n")
        code, out = self.remove(r.path)
        self.assertRefused(code, out)
        code, out = self.remove(r.path, "--rescue", "--force")
        self.assertEqual(code, 0, out)
        ref = out["files_rescued"]["ref"]
        self.assertEqual(self.blob(ref + "^1", "t.txt"), b"staged only\n")
        self.assertEqual(self.blob(ref, "t.txt"), b"original\n")

    def test_a_mid_merge_worktree_is_rescued_with_the_other_side_reachable(self):  # round 5, P2-8
        import subprocess
        from tests import fixtures
        r = self.new()
        self.commit(r.path, "t.txt", "base\n")
        git("branch", "other", cwd=r.path)
        self.commit(r.path, "t.txt", "ours\n")
        git("checkout", "-q", "other", cwd=r.path)
        self.commit(r.path, "t.txt", "theirs\n")
        theirs = git("rev-parse", "HEAD", cwd=r.path)
        git("checkout", "-q", "a", cwd=r.path)
        subprocess.run([fixtures.GIT, "merge", "other"], cwd=r.path, env={**os.environ, **fixtures._GIT_ENV},
                       capture_output=True)
        self.assertIn("UU", git("status", "--porcelain", cwd=r.path))
        marked = Path(r.path, "t.txt").read_bytes()
        self.assertIn(b"<<<<<<<", marked)
        code, out = self.remove(r.path)
        self.assertRefused(code, out)
        code, out = self.remove(r.path, "--rescue", "--force")
        self.assertEqual(code, 0, out)
        ref = out["files_rescued"]["ref"]
        self.assertEqual(self.blob(ref, "t.txt"), marked)
        self.assertIn(theirs, git("rev-list", ref, cwd=self.win).split())

    @unittest.skipIf(os.name == "nt", "the hung git is a shell script")
    def test_a_hung_cat_file_filter_keeps_the_block(self):  # round 5, P2-9
        from stile import gitx
        hung = os.path.join(self.tmp.name, "hung-git")
        Path(hung).write_text("#!/bin/sh\nsleep 30\n")
        os.chmod(hung, 0o755)
        self.committed_fixtures(1)
        r = self.new()
        f = os.path.join(r.path, "tests/fx0/project.fwdata")
        Path(f).write_bytes(b"<xml/>\r\n")
        real = ws.threading.Timer

        class Instant(real):
            def __init__(self, interval, fn, *a, **k):
                super().__init__(0, fn, *a, **k)
        with mock.patch.object(ws.threading, "Timer", Instant), \
                mock.patch.object(ws, "_GIT_TIMEOUT_S", 0), mock.patch.object(gitx, "real_git", return_value=hung):
            t = time.monotonic()
            self.assertFalse(ws._same_as_head(self.m, "windows", r.path, "tests/fx0/project.fwdata", f, 8,
                                              ("6", "0" * 40), "sha1"))
            self.assertLess(time.monotonic() - t, 10)


if __name__ == "__main__":
    unittest.main()
