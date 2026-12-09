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


def sample(t, l1, l5, l15, unc=()):
    return {"time": t, "load1": l1, "load5": l5, "load15": l15, "cores": 20, "lease_jobs": 0, "uncounted": list(unc)}


class ReportTest(unittest.TestCase):
    def test_peak_and_percent_over_the_limit_for_each_average(self):
        bfs = {"name": "bfs", "pid": 1, "cpu_pct": 22.0, "cwd": "/"}
        scr = {"name": "screen", "pid": 2, "cpu_pct": 84.0, "cwd": "/w"}
        s = [sample(1, 40, 30, 20, [bfs]), sample(2, 60, 51, 20, [bfs, scr]), sample(3, 45, 55, 52, [scr]),
             sample(4, 10, 10, 10)]
        r = load.build_report(s, 2.5, since_s=86400, decisions=[{"start": True}, {"start": False}, {"start": False}])
        self.assertEqual(r["load"]["1 min"], {"peak": 60, "limit": 50.0, "over_pct": 25.0})
        self.assertEqual(r["load"]["5 min"]["over_pct"], 50.0)
        self.assertEqual((r["load"]["15 min"]["peak"], r["load"]["15 min"]["over_pct"]), (52, 25.0))
        self.assertEqual([u["name"] for u in r["uncounted"]], ["screen", "bfs"])
        self.assertEqual((r["uncounted"][0]["samples"], r["uncounted"][0]["avg_cpu_pct"]), (2, 84.0))
        self.assertEqual(r["decisions"], {"grants": 1, "refusals": 2})
        self.assertIn("1 min: peak 60, over the limit 50 for 25% of samples", load.report_text(r))

    def test_since_parses_units_and_rejects_the_rest(self):
        self.assertEqual(load.parse_since("24h"), 86400)
        self.assertEqual(load.parse_since("90m"), 5400)
        for bad in ("", "h", "24", "0h", "1w"):
            with self.assertRaises(Exception):
                load.parse_since(bad)

    def test_the_command_reads_the_window_only(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        now = __import__("time").time()
        with mock.patch.dict(os.environ, {"HOME": d.name}):
            path = load.samples_path("wsl")
            jsonlog.append(path, sample(now - 7200, 99, 99, 99))
            jsonlog.append(path, sample(now - 60, 10, 10, 10))
            from tests.fixtures import machine_from_raw, min_raw
            m = machine_from_raw(min_raw())
            out = load.cmd_report(m, "wsl", mock.Mock(since="1h"))
        self.assertEqual(out["samples"], 1)
        self.assertEqual(out["load"]["1 min"]["peak"], 10)

    def test_a_window_cut_by_rotation_is_said_so_and_counts_add_up(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        now = __import__("time").time()
        from tests.fixtures import machine_from_raw, min_raw
        with mock.patch.dict(os.environ, {"HOME": d.name}), mock.patch("stile.admit._admit_dir", return_value=d.name):
            path = load.samples_path("wsl")
            jsonlog.append(path, sample(now - 3600, 10, 10, 10), max_bytes=1, keep=3)  # the next write rotates it
            jsonlog.append(path, sample(now - 60, 10, 10, 10), max_bytes=1, keep=3)
            jsonlog.append(os.path.join(d.name, "decisions.jsonl"), {"time": now - 30, "start": False, "count": 4, "last_time": now - 20})
            out = load.cmd_report(machine_from_raw(min_raw()), "wsl", mock.Mock(since="24h"))
        self.assertIn("samples", out["truncated"])
        self.assertEqual(out["decisions"], {"grants": 0, "refusals": 4})
        self.assertIn("cut by rotation", out["text"])

    def test_an_empty_window_says_how_to_get_samples(self):
        r = load.build_report([], 2.5, since_s=3600)
        self.assertIn("no load samples", load.report_text(r))


if __name__ == "__main__":
    unittest.main()
