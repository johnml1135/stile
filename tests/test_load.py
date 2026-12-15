import json
import os
import tempfile
import unittest
from unittest import mock

from stile import admit, jsonlog, load

TCK = 100


def procs(**rows):
    return {int(k[1:]): v for k, v in rows.items()}


class SampleTest(unittest.TestCase):
    def test_a_sample_holds_the_load_and_the_cores(self):
        s = load.take_sample("wsl", now=5.0, avgs=(51.0, 52.0, 53.0))
        self.assertEqual((s["load1"], s["load5"], s["load15"]), (51.0, 52.0, 53.0))
        self.assertFalse([k for k in s if "lease" in k or "uncounted" in k])

    def test_no_load_average_means_no_sample(self):
        with mock.patch("stile.admit.load_averages", return_value=None):
            self.assertIsNone(load.take_sample("wsl"))

    def test_the_command_appends_to_a_rotated_log_under_state(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        fake = {"time": 1.0, "load1": 1.0, "load5": 1.0, "load15": 1.0}
        with mock.patch.dict(os.environ, {"HOME": d.name}), mock.patch("stile.load.take_sample", return_value=fake):
            out = load.cmd_sample(None, "wsl", None)
            path = load.samples_path("wsl")
        self.assertTrue(out["sampled"])
        self.assertTrue(path.startswith(d.name))
        self.assertEqual(list(jsonlog.read(path)), [fake])
        self.assertTrue(path.endswith(os.path.join("load", "samples.jsonl")))


def sample(t, l1, l5, l15):
    return {"time": t, "load1": l1, "load5": l5, "load15": l15, "cores": 20}


class ReportTest(unittest.TestCase):
    def test_peak_and_percent_over_the_limit_for_each_average(self):
        s = [sample(1, 40, 30, 20), sample(2, 60, 51, 20), sample(3, 45, 55, 52), sample(4, 10, 10, 10)]
        r = load.build_report(s, 2.5, since_s=86400, decisions=[{"start": True}, {"start": False}, {"start": False}])
        self.assertEqual(r["load"]["1 min"], {"peak": 60, "limit": 50.0, "over_pct": 25.0})
        self.assertEqual(r["load"]["5 min"]["over_pct"], 50.0)
        self.assertEqual((r["load"]["15 min"]["peak"], r["load"]["15 min"]["over_pct"]), (52, 25.0))
        self.assertNotIn("uncounted", r)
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
