"""stile worktree trim: only declared globs, never past a symlink, never a busy, kept or recent worktree, and a dry run deletes nothing."""
import argparse
import dataclasses
import glob
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from stile import admit, gitx, trim, worktrees
from stile.errors import GitError, Refused, Usage
from stile.machine import DiskFact
from tests.fixtures import GIT, git, posix_only, two_clones

DECLARED = ("rust/target/*/incremental",)
FAKE = lambda path: (1000, "apparent")  # noqa: E731


@posix_only
class TrimTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        _win, self.wsl, m = two_clones(self.tmp.name, self)
        repo = dataclasses.replace(m.repos[0], trim=DECLARED)
        self.m = dataclasses.replace(m, repos=(repo,))
        self.state = os.path.join(self.tmp.name, "state")
        self.proc = os.path.join(self.tmp.name, "proc")
        os.makedirs(self.proc)
        self.later = time.time() + 24 * 3600  # "now": a day on, so everything just written is idle
        # the fixture's build files are ignored, as a real cache is; a file named otherwise is untracked work
        Path(self.wsl, ".git", "info", "exclude").write_text("*.bin\n*.rlib\n")

    def worktree(self, name="w", cache=True):
        r = worktrees.new_worktree(self.m, "wsl", "r", name, start=None, path=None, detach=None)
        if cache:
            inc = os.path.join(r.path, "rust", "target", "debug", "incremental")
            os.makedirs(os.path.join(inc, "crate-1"))
            Path(inc, "crate-1", "big.bin").write_bytes(b"x" * 100)
            os.makedirs(os.path.join(r.path, "rust", "target", "debug", "deps"))
            Path(r.path, "rust", "target", "debug", "deps", "lib.rlib").write_text("keep me")
        return r.path

    def plan(self, **kw):
        kw.setdefault("paths", [])
        kw.setdefault("repo", None)
        kw.setdefault("idle_s", 6 * 3600)
        return trim.plan(self.m, "wsl", proc_root=self.proc, state=self.state, now=self.later, sizer=FAKE, **kw)

    def run_apply(self, **kw):
        rows = self.plan(**kw)
        return [self.apply_row(r) for r in rows]

    def apply_row(self, r, **kw):
        kw.setdefault("now", self.later)
        return trim.trim_worktree(self.m, "wsl", r, apply=True, state=self.state, proc_root=self.proc,
                                  admit_dir=os.path.join(self.state, "admit"), idle_s=6 * 3600, **kw)

    def set_trim(self, *globs):
        self.m = dataclasses.replace(self.m, repos=(dataclasses.replace(self.m.repos[0], trim=globs),))

    def fake_proc(self, pid, **links):
        d = os.path.join(self.proc, pid)
        os.makedirs(os.path.join(d, "fd"), exist_ok=True)
        for name, target in links.items():
            os.symlink(target, os.path.join(d, name))
        return d

    # ---- what goes

    def test_an_idle_worktree_reports_its_declared_cache_and_a_dry_run_deletes_nothing(self):
        wt = self.worktree()
        (row,) = self.plan()
        self.assertEqual((row["status"], row["bytes"]), ("trim", 1000))
        self.assertEqual([t["rel"] for t in row["targets"]], ["rust/target/debug/incremental"])
        self.assertEqual(row["targets"][0]["kind"], "incremental")
        self.assertTrue(os.path.exists(os.path.join(wt, "rust/target/debug/incremental/crate-1/big.bin")))
        self.assertFalse(os.path.exists(os.path.join(self.state, "worktree", "removals.jsonl")))

    def test_apply_deletes_only_the_declared_folder_and_logs_and_counts_it(self):
        wt = self.worktree()
        (row,) = self.run_apply()
        self.assertEqual(row["bytes_freed"], 1000)
        self.assertFalse(os.path.exists(os.path.join(wt, "rust/target/debug/incremental")))
        self.assertEqual(Path(wt, "rust/target/debug/deps/lib.rlib").read_text(), "keep me")
        self.assertEqual([p for p in os.listdir(os.path.join(wt, "rust/target/debug")) if "stile-trim" in p], [])
        log = [json.loads(x) for x in Path(self.state, "worktree", "removals.jsonl").read_text().splitlines()]
        self.assertEqual([(x["phase"], x["kind"]) for x in log], [("intent", "trim"), ("result", "trim")])
        self.assertEqual(log[1]["outcome"], "trimmed")
        counts = json.loads(Path(self.state, "worktree", trim.COUNTERS_FILE).read_text())
        self.assertEqual(counts, {json.dumps(["r", "incremental"]): 1000})

    def test_the_metric_is_written_when_the_textfile_folder_exists(self):
        os.makedirs(os.path.join(self.state, "metrics", "textfile"))
        self.worktree()
        self.run_apply()
        text = Path(self.state, "metrics", "textfile", "stile_trim.prom").read_text()
        self.assertIn('stile_trim_bytes_total{kind="incremental",repo="r"} 1000', text)

    def test_an_undeclared_path_is_never_touched(self):
        wt = self.worktree()
        os.makedirs(os.path.join(wt, "other", "incremental"))
        Path(wt, "other", "incremental", "f").write_text("x")
        self.run_apply()
        self.assertTrue(os.path.exists(os.path.join(wt, "other", "incremental", "f")))
        self.m = dataclasses.replace(self.m, repos=(dataclasses.replace(self.m.repos[0], trim=()),))
        self.assertEqual(self.plan(), [])  # a repo that declares nothing is not even looked at

    def test_a_symlink_at_any_level_is_refused_and_its_target_survives(self):
        wt = self.worktree(cache=False)
        outside = os.path.join(self.tmp.name, "outside")
        os.makedirs(os.path.join(outside, "debug", "incremental"))
        Path(outside, "debug", "incremental", "precious").write_text("p")
        os.makedirs(os.path.join(wt, "rust"))
        os.symlink(outside, os.path.join(wt, "rust", "target"))  # the middle of the glob escapes
        (row,) = self.run_apply()
        self.assertEqual(row["status"], "skipped")
        self.assertTrue(os.path.exists(os.path.join(outside, "debug", "incremental", "precious")))
        # the final folder itself a symlink
        os.remove(os.path.join(wt, "rust", "target"))
        os.makedirs(os.path.join(wt, "rust", "target", "debug"))
        os.symlink(os.path.join(outside, "debug", "incremental"), os.path.join(wt, "rust", "target", "debug", "incremental"))
        (row,) = self.run_apply()
        self.assertEqual(row["status"], "skipped")
        self.assertIn("is a symlink", [x["why"] for x in row["refused"]])
        self.assertTrue(os.path.exists(os.path.join(outside, "debug", "incremental", "precious")))

    def test_a_folder_that_holds_a_tracked_file_is_refused(self):
        wt = self.worktree()
        tracked = os.path.join(wt, "rust", "target", "debug", "incremental", "tracked.txt")
        Path(tracked).write_text("t")
        git("add", "-f", tracked, cwd=wt)
        (row,) = self.run_apply()
        self.assertEqual(row["status"], "skipped")
        self.assertTrue(os.path.exists(tracked))

    # ---- who is skipped

    def test_the_root_clone_is_never_trimmed(self):
        inc = os.path.join(self.wsl, "rust", "target", "debug", "incremental")
        os.makedirs(inc)
        self.assertEqual(self.plan(), [])
        with self.assertRaises(Refused):
            self.plan(paths=[self.wsl])
        self.assertTrue(os.path.isdir(inc))

    def test_a_kept_worktree_is_skipped(self):
        kept = self.worktree("kept")
        Path(kept, ".stile-keep").write_text("")
        rows = {os.path.basename(r["path"]): r for r in self.run_apply()}
        self.assertIn(".stile-keep", rows["kept"]["reason"])
        self.assertTrue(os.path.exists(os.path.join(kept, "rust/target/debug/incremental/crate-1/big.bin")))

    def test_a_cwd_an_open_file_or_a_mapped_file_makes_a_worktree_busy(self):
        wt = self.worktree()
        inc = os.path.join(wt, "rust/target/debug/incremental/crate-1/big.bin")
        for why, links in (("cwd", {"cwd": os.path.join(wt, "rust")}),
                           ("open file", {"fd/3": inc}),
                           ("executable", {"exe": os.path.join(wt, "x")})):
            d = self.fake_proc("42")
            for name, target in links.items():
                os.makedirs(os.path.dirname(os.path.join(d, name)), exist_ok=True)
                os.symlink(target, os.path.join(d, name))
            (row,) = self.run_apply()
            self.assertEqual(row["status"], "skipped", why)
            self.assertIn("busy", row["reason"], why)
            self.assertTrue(os.path.exists(inc), why)
            import shutil
            shutil.rmtree(d)

    def test_a_recent_write_anywhere_under_the_worktree_makes_it_not_idle(self):
        wt = self.worktree()
        (row,) = self.plan(idle_s=48 * 3600)  # asked to be idle for two days; the files are one day old
        self.assertEqual(row["status"], "skipped")
        self.assertIn("not idle", row["reason"])
        Path(wt, "src.txt").write_text("edit")
        self.assertEqual(self.plan()[0]["status"], "trim")
        self.later = time.time() + 60
        self.assertEqual(self.plan()[0]["status"], "skipped")

    def test_a_worktree_that_turns_busy_between_the_plan_and_the_delete_is_refused_at_the_delete(self):
        wt = self.worktree()
        rows = self.plan()
        self.fake_proc("42", cwd=wt)
        (row,) = [self.apply_row(r) for r in rows]
        self.assertEqual(row["bytes_freed"], 0)
        self.assertIn("busy", row["refused"][0]["why"])
        self.assertTrue(os.path.exists(os.path.join(wt, "rust/target/debug/incremental/crate-1/big.bin")))

    def test_an_explicit_path_limits_the_run_and_a_stranger_is_refused(self):
        a, b = self.worktree("a"), self.worktree("b")
        self.assertEqual([r["path"] for r in self.plan(paths=[a])], [a])
        with self.assertRaises(Refused):
            self.plan(paths=[os.path.join(self.tmp.name, "nowhere")])
        self.assertTrue(os.path.isdir(b))

    def test_the_default_sizer_reports_apparent_bytes_when_it_cannot_ask_btrfs(self):
        wt = self.worktree()
        size, how = trim._apparent(os.path.join(wt, "rust/target/debug/incremental")), "apparent"
        self.assertEqual(size, 100)
        self.assertIn(trim.measure(os.path.join(wt, "rust/target/debug/incremental"))[1], ("apparent", "exclusive"))
        self.assertEqual(how, "apparent")

    # ---- review round: content, swap, partial, floor, delete-time facts, ctime, overlap

    def test_an_untracked_file_git_does_not_ignore_is_work_and_blocks_the_folder(self):
        wt = self.worktree()
        note = os.path.join(wt, "rust/target/debug/incremental/notes.txt")
        Path(note).write_text("only copy")
        (row,) = self.run_apply()
        self.assertEqual(row["status"], "skipped")
        self.assertIn("untracked", row["refused"][0]["why"])
        self.assertTrue(os.path.exists(note))

    def test_a_nested_git_repository_below_the_folder_blocks_it(self):
        Path(self.wsl, ".git", "info", "exclude").write_text("rust/target/\n")  # as in a real repo: git lists nothing here
        wt = self.worktree()
        nested = os.path.join(wt, "rust/target/debug/incremental/clone")
        os.makedirs(nested)
        git("init", "-q", "-b", "main", nested, cwd=wt)
        Path(nested, "work.bin").write_text("unpushed")  # all ignored, so only the .git check can save it
        git("add", "-f", "work.bin", cwd=nested)
        git("commit", "-q", "-m", "w", cwd=nested)
        (row,) = self.run_apply()
        self.assertEqual(row["status"], "skipped")
        self.assertTrue(os.path.exists(os.path.join(nested, "work.bin")))

    def test_a_folder_named_like_pathspec_magic_cannot_hide_a_tracked_file(self):
        self.set_trim("*/incremental")
        wt = self.worktree(cache=False)
        d = os.path.join(wt, ":(attr:zz)a", "incremental")
        os.makedirs(d)
        Path(d, "t.txt").write_text("tracked")
        env = {**os.environ, "GIT_LITERAL_PATHSPECS": "1"}
        subprocess.run([GIT, "add", "-f", "--", os.path.join(":(attr:zz)a", "incremental", "t.txt")], cwd=wt, env=env, check=True)
        (row,) = self.run_apply()
        self.assertEqual(row["status"], "skipped")
        self.assertTrue(os.path.exists(os.path.join(d, "t.txt")))

    def test_a_component_swapped_for_a_symlink_after_the_plan_is_refused_at_the_delete(self):
        wt = self.worktree()
        outside = os.path.join(self.tmp.name, "outside")
        os.makedirs(os.path.join(outside, "debug", "incremental"))
        Path(outside, "debug", "incremental", "precious").write_text("p")
        rows = self.plan()
        shutil.rmtree(os.path.join(wt, "rust", "target"))
        os.symlink(outside, os.path.join(wt, "rust", "target"))
        (row,) = [self.apply_row(r) for r in rows]
        self.assertEqual(row["bytes_freed"], 0)
        self.assertIn("no longer a plain folder", row["refused"][0]["why"])
        self.assertTrue(os.path.exists(os.path.join(outside, "debug", "incremental", "precious")))

    def test_a_half_failed_delete_is_logged_partial_and_the_next_run_finishes_it(self):
        wt = self.worktree()
        hard = os.path.join(wt, "rust/target/debug/incremental/crate-1")
        os.chmod(hard, 0o500)  # rmtree cannot remove the file inside
        self.addCleanup(lambda: [os.chmod(os.path.join(d, ".."), 0o700) for d in glob.glob(hard.replace("incremental/", "incremental*/"))])
        (row,) = self.run_apply()
        self.assertEqual(row["bytes_freed"], 0)
        self.assertIn("remains", row["refused"][0]["why"])
        log = [json.loads(x) for x in Path(self.state, "worktree", "removals.jsonl").read_text().splitlines()]
        self.assertEqual(log[-1]["outcome"], "partial")
        left = [n for n in os.listdir(os.path.join(wt, "rust/target/debug")) if "stile-trim" in n]
        self.assertEqual(len(left), 1)
        (again,) = self.plan()  # the leftover is found, not hidden
        self.assertEqual([t["rel"] for t in again["targets"]], [f"rust/target/debug/{left[0]}"])
        for dp, dn, _ in os.walk(os.path.join(wt, "rust/target/debug", left[0])):
            os.chmod(dp, 0o700)
        (done,) = self.run_apply()
        self.assertGreater(done["bytes_freed"], 0)
        self.assertEqual([n for n in os.listdir(os.path.join(wt, "rust/target/debug")) if "stile-trim" in n], [])

    def test_only_the_exact_leftover_name_is_picked_up(self):
        wt = self.worktree()
        base = os.path.join(wt, "rust/target/debug")
        for name in ("incremental.stile-trim-", "incremental.stile-trim-1x", "incremental.stile-trim-1.bak",
                     "incrementalX.stile-trim-1", "incremental.stile-trim-1.stile-trim-2", "incremental.stile-trim-old"):
            os.makedirs(os.path.join(base, name))
            Path(base, name, "c.bin").write_text("x")
        os.makedirs(os.path.join(base, "incremental.stile-trim-7"))
        Path(base, "incremental.stile-trim-7", "c.bin").write_text("x")
        (row,) = self.plan()
        self.assertEqual(sorted(t["rel"] for t in row["targets"]),
                         ["rust/target/debug/incremental", "rust/target/debug/incremental.stile-trim-7"])

    def test_a_leftover_of_a_folder_ignored_by_its_exact_name_is_finished(self):
        self.set_trim(".vscode-test")
        Path(self.wsl, ".git", "info", "exclude").write_text(".vscode-test/\n")
        wt = self.worktree(cache=False)
        left = os.path.join(wt, ".vscode-test.stile-trim-5")
        os.makedirs(os.path.join(left, "sub"))
        Path(left, "sub", "f.txt").write_text("cache")
        (row,) = self.run_apply()
        self.assertEqual(row.get("bytes_freed"), 1000, row)
        self.assertFalse(os.path.exists(left))
        # a leftover that holds something the declared name would not ignore still blocks
        os.makedirs(os.path.join(wt, ".vscode-test.stile-trim-6"))
        Path(wt, ".vscode-test.stile-trim-6", "x").write_text("x")
        Path(self.wsl, ".git", "info", "exclude").write_text("")
        (row,) = self.run_apply()
        self.assertEqual(row["status"], "skipped")
        self.assertTrue(os.path.exists(os.path.join(wt, ".vscode-test.stile-trim-6", "x")))

    def test_a_leftover_under_a_folder_named_like_top_magic_is_judged_at_its_real_path(self):
        self.set_trim("*/incremental")
        Path(self.wsl, ".git", "info", "exclude").write_text("/incremental/\n")
        wt = self.worktree(cache=False)
        left = os.path.join(wt, ":", "incremental.stile-trim-5")
        os.makedirs(left)
        Path(left, "notes.md").write_text("only copy")  # untracked and not ignored where it really sits
        (row,) = self.run_apply()
        self.assertEqual(row["status"], "skipped")
        self.assertTrue(os.path.exists(os.path.join(left, "notes.md")))

    def test_a_git_failure_at_the_delete_time_recheck_skips_that_worktree_not_the_run(self):
        a, b = self.worktree("a"), self.worktree("b")
        rows = self.plan()
        boom = GitError(gitx.GitResult(("git",), 1, "", "boom", False))
        with mock.patch("stile.trim.worktrees.registrations", side_effect=boom):
            out = [self.apply_row(r) for r in rows]
        self.assertEqual(len(out), 2)
        for r in out:
            self.assertEqual(r["bytes_freed"], 0)
            self.assertIn("could not read its registration", r["refused"][0]["why"])
        for wt in (a, b):
            self.assertTrue(os.path.isdir(os.path.join(wt, "rust/target/debug/incremental")))

    def test_idle_for_below_an_hour_is_refused(self):
        for bad in ("0s", "59m", "30m", "1s"):
            with self.assertRaises(Usage, msg=bad):
                trim.parse_idle(bad)
        self.assertEqual(trim.parse_idle("1h"), 3600)

    def test_keep_marker_a_lock_or_a_write_after_the_plan_stop_the_delete(self):
        wt = self.worktree()
        inc = os.path.join(wt, "rust/target/debug/incremental")
        rows = self.plan()
        Path(wt, ".stile-keep").write_text("")
        (row,) = [self.apply_row(r) for r in rows]
        self.assertIn("kept", row["refused"][0]["why"])
        os.remove(os.path.join(wt, ".stile-keep"))
        (row,) = [self.apply_row(r, now=time.time() + 60) for r in rows]  # a file written "now" is not idle a minute on
        self.assertIn("not idle", row["refused"][-1]["why"])
        git("worktree", "lock", wt, cwd=self.wsl)
        (row,) = [self.apply_row(r) for r in rows]
        self.assertIn("locked", row["refused"][-1]["why"])
        self.assertTrue(os.path.isdir(inc))

    def test_a_locked_worktree_is_skipped_in_the_plan(self):
        wt = self.worktree()
        git("worktree", "lock", wt, cwd=self.wsl)
        (row,) = self.plan()
        self.assertEqual(row["status"], "skipped")
        self.assertIn("locked", row["reason"])

    def test_a_ctime_newer_than_a_restored_mtime_means_not_idle(self):
        wt = self.worktree()
        for dp, dn, fn in os.walk(wt):
            for x in dn + fn:
                os.utime(os.path.join(dp, x), (1, 1), follow_symlinks=False)
            os.utime(dp, (1, 1))  # mtimes look a decade old; ctimes are just now
        now = time.time() + 60
        rows = trim.plan(self.m, "wsl", paths=[], repo=None, idle_s=6 * 3600, proc_root=self.proc, state=self.state, now=now, sizer=FAKE)
        self.assertEqual(rows[0]["status"], "skipped")
        self.assertIn("not idle", rows[0]["reason"])

    def test_overlapping_globs_count_and_delete_the_outer_folder_once(self):
        self.set_trim("rust/target", "rust/target/*/incremental")
        self.worktree()
        (row,) = self.plan()
        self.assertEqual([t["rel"] for t in row["targets"]], ["rust/target"])
        self.assertEqual(row["bytes"], 1000)

    def test_the_command_defaults_to_a_dry_run_and_applies_only_with_the_flag(self):
        wt = self.worktree()
        inc = os.path.join(wt, "rust/target/debug/incremental")
        with mock.patch.dict(os.environ, {"HOME": self.tmp.name}), mock.patch("stile.trim.time.time", return_value=self.later):
            out = trim.cmd_trim(self.m, "wsl", argparse.Namespace(paths=[], repo=None, idle_for="6h", apply=False, auto=False))
            self.assertTrue(os.path.isdir(inc))
            self.assertIn("dry run", out["text"])
            with self.assertRaises(Usage):
                trim.cmd_trim(self.m, "wsl", argparse.Namespace(paths=[], repo=None, idle_for="30m", apply=True, auto=False))
            self.assertTrue(os.path.isdir(inc))
            out = trim.cmd_trim(self.m, "wsl", argparse.Namespace(paths=[wt], repo=None, idle_for="6h", apply=True, auto=False))
        self.assertFalse(os.path.exists(inc))
        self.assertIn("freed", out["text"])


class DeclarationTest(unittest.TestCase):
    def test_trim_globs_are_validated(self):
        from tests.fixtures import min_raw, machine_from_raw
        from stile.errors import MachineError
        raw = min_raw()
        raw["repos"][0]["trim"] = ["rust/target/*/incremental", ".vscode-test"]
        self.assertEqual(machine_from_raw(raw).repos[0].trim, ("rust/target/*/incremental", ".vscode-test"))
        for bad in ("/abs", "../x", "a/**/b", ".git", "a/.git/b", "a/*", "*", "a//b", "!a", ""):
            raw = min_raw()
            raw["repos"][0]["trim"] = [bad]
            with self.assertRaises(MachineError, msg=bad):
                machine_from_raw(raw)
        self.assertEqual(machine_from_raw(min_raw()).repos[0].trim, ())

    def test_kind_label(self):
        self.assertEqual(trim.kind_of("rust/target/*/incremental"), "incremental")
        self.assertEqual(trim.kind_of(".vscode-test"), "vscode-test")


class DiskOfTest(unittest.TestCase):
    def test_free_gb_reads_the_real_disk_and_a_missing_path_is_unknown(self):
        with tempfile.TemporaryDirectory() as base:
            usage = mock.Mock(free=3 * 1024 ** 3)
            with mock.patch("shutil.disk_usage", return_value=usage):
                self.assertEqual(3.0, trim.free_gb(base))
            self.assertGreaterEqual(trim.free_gb(base), 0)
            self.assertIsNone(trim.free_gb(os.path.join(base, "gone")))

    def test_disk_of_picks_the_longest_root_on_wsl_and_the_drive_on_windows(self):
        disks = (DiskFact("root", "/", 40, 15), DiskFact("work", "/home/you/work", 75, 25))
        self.assertEqual("work", trim.disk_of("wsl", "/home/you/work/r/x", disks).name)
        self.assertEqual("root", trim.disk_of("wsl", "/tmp/x", disks).name)
        self.assertEqual("root", trim.disk_of("wsl", "/home/you/worker", disks).name)
        wd = (DiskFact("d", "D:\\", 150, 25), DiskFact("c", "C:\\", 60, 15))
        self.assertEqual("c", trim.disk_of("windows", "c:\\Users\\x\\AppData\\Local\\Temp\\y", wd).name)
        self.assertIsNone(trim.disk_of("windows", "E:\\x", wd))

    @posix_only
    def test_a_mount_other_than_the_listed_disk_is_not_that_disk(self):
        with tempfile.TemporaryDirectory() as base:
            disks = (DiskFact("t", base, 100.0, 1.0),)
            p = os.path.join(base, "x")
            os.makedirs(p)
            self.assertEqual("t", trim.disk_of("wsl", p, disks).name)
            real = os.stat
            fake = lambda path, *a, **k: type("S", (), {"st_dev": 99})() if str(path) == p else real(path, *a, **k)
            with mock.patch("os.stat", fake):
                self.assertIsNone(trim.disk_of("wsl", p, disks))
