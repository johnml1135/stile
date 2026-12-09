import json
import os
import tempfile
import unittest
from unittest import mock

from stile import admit, jsonlog, load
from stile.load import Proc

TCK = 100


def procs(**rows):
    return {int(k[1:]): v for k, v in rows.items()}


class UncountedTest(unittest.TestCase):
    def top(self, before, after, holders=(), **kw):
        return load.uncounted_top(before, after, 1.0, TCK, set(holders), cwd_of=lambda pid: f"/w/{pid}", **kw)

    def test_busiest_first_cut_to_five_with_cpu_and_cwd(self):
        before = {i: Proc(f"p{i}", 1, 0) for i in range(1, 9)}
        after = {i: Proc(f"p{i}", 1, 10 * i) for i in range(1, 9)}  # 10..80 % of a core
        rows = self.top(before, after)
        self.assertEqual([r["pid"] for r in rows], [8, 7, 6, 5, 4])
        self.assertEqual(rows[0], {"name": "p8", "pid": 8, "cpu_pct": 80.0, "cwd": "/w/8"})

    def test_a_lease_holder_and_its_tree_are_counted_not_listed(self):
        before = {10: Proc("sh", 1, 0), 11: Proc("cargo", 10, 0), 12: Proc("rustc", 11, 0), 20: Proc("find", 1, 0)}
        after = {10: Proc("sh", 1, 50), 11: Proc("cargo", 10, 50), 12: Proc("rustc", 11, 50), 20: Proc("find", 1, 50)}
        self.assertEqual([r["name"] for r in self.top(before, after, holders={10})], ["find"])

    def test_idle_new_and_skipped_processes_are_left_out(self):
        before = {1: Proc("idle", 1, 5), 2: Proc("me", 1, 0)}
        after = {1: Proc("idle", 1, 6), 2: Proc("me", 1, 90), 3: Proc("new", 1, 90)}
        self.assertEqual(self.top(before, after, skip={2}), [])


class SampleTest(unittest.TestCase):
    def test_a_sample_holds_the_load_leased_jobs_and_uncounted_busy(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        admit.write_lease(d.name, admit.Lease(pid=os.getpid(), start=admit.process_start(os.getpid()), jobs=3,
                                              repo="r", cwd="/x", time=1.0))
        snaps = iter([{7: Proc("bfs", 1, 0)}, {7: Proc("bfs", 1, 50)}])
        with mock.patch("stile.load._cwd_of", return_value="/"):
            s = load.take_sample("wsl", now=5.0, state_dir=d.name, avgs=(51.0, 52.0, 53.0), snap=lambda: next(snaps),
                                 sleep=lambda _: None, clk_tck=TCK)
        self.assertEqual((s["load1"], s["load5"], s["load15"], s["lease_jobs"]), (51.0, 52.0, 53.0, 3))
        self.assertEqual(s["uncounted"][0]["name"], "bfs")
        self.assertEqual(s["uncounted"][0]["cpu_pct"], 50.0)

    def test_no_load_average_means_no_sample(self):
        with mock.patch("stile.admit.load_averages", return_value=None):
            self.assertIsNone(load.take_sample("wsl"))

    def test_the_command_appends_to_a_rotated_log_under_state(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        fake = {"time": 1.0, "load1": 1.0, "load5": 1.0, "load15": 1.0, "lease_jobs": 0, "uncounted": []}
        with mock.patch.dict(os.environ, {"HOME": d.name}), mock.patch("stile.load.take_sample", return_value=fake):
            out = load.cmd_sample(None, "wsl", None)
            path = load.samples_path("wsl")
        self.assertTrue(out["sampled"])
        self.assertTrue(path.startswith(d.name))
        self.assertEqual(list(jsonlog.read(path)), [fake])
        self.assertTrue(path.endswith(os.path.join("load", "samples.jsonl")))


if __name__ == "__main__":
    unittest.main()
