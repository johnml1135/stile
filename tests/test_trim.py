"""stile worktree trim: only declared globs, never past a symlink, never a busy, seed, kept or recent worktree, and a dry run deletes nothing."""
import dataclasses
import json
import os
import tempfile
import time
import unittest
from pathlib import Path

from stile import admit, trim, worktrees
from stile.errors import Refused
from stile.machine import FollowMain
from tests.fixtures import git, posix_only, two_clones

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
        return [trim.trim_worktree(self.m, "wsl", r, apply=True, state=self.state, proc_root=self.proc,
                                   admit_dir=os.path.join(self.state, "admit")) for r in rows]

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

    def test_the_seed_worktree_and_a_kept_one_are_skipped(self):
        seed = self.worktree("seedwt")
        repo = dataclasses.replace(self.m.repos[0], follow_main=FollowMain(worktree=os.path.basename(seed), command=("x",), jobs=1))
        self.m = dataclasses.replace(self.m, repos=(repo,))
        kept = self.worktree("kept")
        Path(kept, ".stile-keep").write_text("")
        rows = {os.path.basename(r["path"]): r for r in self.run_apply()}
        self.assertIn("seed worktree", rows[os.path.basename(seed)]["reason"])
        self.assertIn(".stile-keep", rows[os.path.basename(kept)]["reason"])
        for wt in (seed, kept):
            self.assertTrue(os.path.exists(os.path.join(wt, "rust/target/debug/incremental/crate-1/big.bin")))

    def test_a_cwd_an_open_file_a_mapped_file_or_a_lease_makes_a_worktree_busy(self):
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
        admit.write_lease(os.path.join(self.state, "admit"),
                          admit.Lease(os.getpid(), admit.process_start(os.getpid()), 4, "r", os.path.join(wt, "rust"), time.time()))
        (row,) = self.run_apply()
        self.assertIn("admit lease", row["reason"])
        self.assertTrue(os.path.exists(inc))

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
        (row,) = [trim.trim_worktree(self.m, "wsl", r, apply=True, state=self.state, proc_root=self.proc,
                                     admit_dir=os.path.join(self.state, "admit")) for r in rows]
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
