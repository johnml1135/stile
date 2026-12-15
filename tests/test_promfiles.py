import os
import tempfile
import unittest
from unittest import mock

from stile import admit, builds, load, promfiles, textfile


class Base(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.state = d.name
        self.admit_dir = os.path.join(self.state, "admit")
        os.makedirs(self.admit_dir)
        self.tdir = textfile.dir_for(self.state)
        os.makedirs(self.tdir)

    def prom(self, name):
        with open(os.path.join(self.tdir, f"{name}.prom"), encoding="utf-8") as f:
            return f.read()


def entry(**kw):
    return dict({"kind": "plain", "start": True, "reason": "ok", "waited_s": 0.0}, **kw)


class AdmitCounters(Base):
    def test_reason_classes(self):
        for text, want in (("cpu pressure some avg10 45% (limit 40%)", "cpu_pressure"), ("memory stall 12% (full avg10) >= 10%", "memory"), ("memory 1.0 GB free < 2", "memory"),
                           ("disk C has 1 GB free, at", "disk"), ("a run was admitted 3 s ago", "grant_interval"),
                           ("another admission holds the admit lock; wait", "lock_busy"), ("load 60 > 50", "other"), ("weird", "other"),
                           ("the working directory is read-only here", "readonly")):
            self.assertEqual(promfiles.reason_class(text, False), want)
        self.assertEqual(promfiles.reason_class("load 1", True), "none")

    def test_counters_accumulate_by_kind_result_reason(self):
        for e in (entry(kind="lease"), entry(kind="lease"), entry(start=False, reason="cpu pressure some avg10 60%", waited_s=None),
                  entry(kind="seed", start=False, reason="memory 1 GB")):
            promfiles.record_admit(self.admit_dir, e)
        out = self.prom("stile_admit")
        self.assertIn('stile_admit_decisions_total{kind="lease",reason="none",result="granted"} 2', out)
        self.assertIn('stile_admit_decisions_total{kind="plain",reason="cpu_pressure",result="refused"} 1', out)
        self.assertIn('stile_admit_decisions_total{kind="seed",reason="memory",result="refused"} 1', out)
        self.assertIn("# TYPE stile_admit_decisions_total counter", out)

    def test_queue_wait_histogram_is_cumulative(self):
        for w in (0.5, 4.0, 20.0, 5000.0):
            promfiles.record_admit(self.admit_dir, entry(waited_s=w))
        out = self.prom("stile_admit")
        self.assertIn('stile_admit_queue_wait_seconds_bucket{le="1"} 1', out)
        self.assertIn('stile_admit_queue_wait_seconds_bucket{le="5"} 2', out)
        self.assertIn('stile_admit_queue_wait_seconds_bucket{le="60"} 3', out)
        self.assertIn('stile_admit_queue_wait_seconds_bucket{le="+Inf"} 4', out)
        self.assertIn("stile_admit_queue_wait_seconds_sum 5024.5", out)
        self.assertIn("stile_admit_queue_wait_seconds_count 4", out)

    def test_nothing_is_written_when_the_stack_is_not_installed(self):
        os.rmdir(self.tdir)
        promfiles.record_admit(self.admit_dir, entry())
        self.assertEqual(os.listdir(self.admit_dir), [])

    def test_a_broken_counter_file_restarts_and_never_raises(self):
        with open(os.path.join(self.admit_dir, promfiles.COUNTERS_FILE), "w") as f:
            f.write("{nope")
        promfiles.record_admit(self.admit_dir, entry())
        self.assertIn("stile_admit_decisions_total", self.prom("stile_admit"))

    def test_a_waiting_ask_counts_once_at_its_first_refusal_and_once_at_its_start(self):
        ask = dict(cwd="/w", caller_cmd="make", jobs=13)
        for t in (100.0, 110.0, 120.0, 130.0):
            promfiles.record_admit(self.admit_dir, entry(start=False, reason="cpu pressure some avg10 50%", waited_s=None, time=t, **ask))
        out = self.prom("stile_admit")
        self.assertIn('stile_admit_decisions_total{kind="plain",reason="cpu_pressure",result="refused"} 1', out)
        self.assertIn('stile_admit_waiting{reason="cpu_pressure"} 1', out)
        promfiles.record_admit(self.admit_dir, entry(time=140.0, waited_s=40.0, **ask))
        out = self.prom("stile_admit")
        self.assertIn('stile_admit_decisions_total{kind="plain",reason="cpu_pressure",result="refused"} 1', out)
        self.assertIn('stile_admit_decisions_total{kind="plain",reason="none",result="granted"} 1', out)
        self.assertNotIn("stile_admit_waiting", out)
        self.assertIn('stile_admit_wait_seconds_count{outcome="start"} 1', out)
        self.assertIn('stile_admit_wait_seconds_sum{outcome="start"} 40', out)
        self.assertIn('stile_admit_wait_seconds_bucket{le="60",outcome="start"} 1', out)
        self.assertIn("stile_admit_wait_max_seconds 40", out)

    def test_the_waiting_gauge_follows_the_current_reason_by_ask(self):
        a, b = dict(cwd="/a", caller_cmd="x", jobs=1), dict(cwd="/b", caller_cmd="y", jobs=2)
        promfiles.record_admit(self.admit_dir, entry(start=False, reason="cpu pressure some", waited_s=None, time=1.0, **a))
        promfiles.record_admit(self.admit_dir, entry(start=False, reason="memory 1.0 GB free < 6 GB reserve", waited_s=None, time=2.0, **b))
        promfiles.record_admit(self.admit_dir, entry(start=False, reason="memory 1.0 GB free < 6 GB reserve", waited_s=None, time=3.0, **a))  # a's reason changed
        out = self.prom("stile_admit")
        self.assertIn('stile_admit_waiting{reason="memory"} 2', out)
        self.assertNotIn('stile_admit_waiting{reason="cpu_pressure"}', out)

    def test_an_ask_that_stops_polling_gave_up_and_is_counted_once(self):
        promfiles.record_admit(self.admit_dir, entry(start=False, reason="cpu pressure some", waited_s=None, time=100.0, cwd="/a", caller_cmd="x", jobs=1))
        promfiles.record_admit(self.admit_dir, entry(start=False, reason="cpu pressure some", waited_s=None, time=160.0, cwd="/a", caller_cmd="x", jobs=1))
        promfiles.record_admit(self.admit_dir, entry(time=1000.0, cwd="/other", caller_cmd="z", jobs=1))  # any later answer sweeps it
        out = self.prom("stile_admit")
        self.assertIn('stile_admit_decisions_total{kind="plain",reason="cpu_pressure",result="gave_up"} 1', out)
        self.assertIn('stile_admit_wait_seconds_sum{outcome="gave_up"} 60', out)
        self.assertNotIn("stile_admit_waiting", out)

    def test_the_sampler_sweep_clears_the_waiting_gauge_of_a_waiter_that_never_asks_again(self):
        promfiles.record_admit(self.admit_dir, entry(start=False, reason="cpu pressure some", waited_s=None, time=100.0, cwd="/a", caller_cmd="x", jobs=1))
        self.assertIn('stile_admit_waiting{reason="cpu_pressure"} 1', self.prom("stile_admit"))
        promfiles.sweep_admit(self.state, now=100.0 + promfiles.WAIT_IDLE_S)  # at the limit: still waiting
        self.assertIn("stile_admit_waiting", self.prom("stile_admit"))
        promfiles.sweep_admit(self.state, now=100.0 + promfiles.WAIT_IDLE_S + 1)
        out = self.prom("stile_admit")
        self.assertNotIn("stile_admit_waiting", out)  # no waiting series: the gauge reads 0
        self.assertIn('stile_admit_decisions_total{kind="plain",reason="cpu_pressure",result="gave_up"} 1', out)
        self.assertIn('stile_admit_wait_seconds_count{outcome="gave_up"} 1', out)

    def test_an_ask_refused_as_plain_and_granted_as_a_seed_started(self):
        ask = dict(cwd="/a", caller_cmd="x")
        promfiles.record_admit(self.admit_dir, entry(start=False, reason="cpu pressure some", waited_s=None, time=1.0, **ask))
        promfiles.record_admit(self.admit_dir, entry(kind="seed", time=5.0, **ask))
        promfiles.sweep_admit(self.state, now=5000.0)
        out = self.prom("stile_admit")
        self.assertIn('stile_admit_wait_seconds_count{outcome="start"} 1', out)
        self.assertNotIn("result=\"gave_up\"", out)
        self.assertNotIn("outcome=\"gave_up\"", out)
        self.assertNotIn("stile_admit_waiting", out)

    def test_record_decision_feeds_the_counters(self):
        admit.record_decision(self.admit_dir, {"time": 1.0, "cwd": "/w", "caller_cmd": "x", "jobs": 1, "kind": "lease", "start": True,
                                               "reason": "ok", "waited_s": 2.0})
        self.assertIn('kind="lease",reason="none",result="granted"} 1', self.prom("stile_admit"))


class FileStamps(Base):
    def test_every_file_carries_its_write_time(self):
        promfiles.record_admit(self.admit_dir, entry())
        self.assertIn('stile_textfile_last_write_timestamp_seconds{file="stile_admit"}', self.prom("stile_admit"))
        builds.record(self.state, repo="a", seed="s", check="noop", result="pass", work=0, duration=1, reason="")
        self.assertIn('stile_textfile_last_write_timestamp_seconds{file="stile_builds"}', self.prom("stile_builds"))

    def test_there_is_no_lease_file_any_more(self):
        self.assertFalse(hasattr(promfiles, "write_leases"))
        self.assertFalse(os.path.exists(os.path.join(self.tdir, "stile_leases.prom")))


class BuildGauges(Base):
    def test_last_result_duration_and_work_per_repo(self):
        builds.record(self.state, repo="a", seed="s1", check="noop", result="fail", work=3, duration=9.5, reason="x", now=100.0)
        builds.record(self.state, repo="a", seed="s2", check="noop", result="pass", work=0, duration=2.25, reason="", now=200.0)
        builds.record(self.state, repo="b", seed="s3", check="noop", result="error", work=None, duration=1.0, reason="y", now=150.0)
        out = self.prom("stile_builds")
        self.assertIn('stile_build_check_result{check="noop",repo="a",result="pass"} 1', out)
        self.assertNotIn('repo="a",result="fail"', out)
        self.assertIn('stile_build_check_last_duration_seconds{check="noop",repo="a"} 2.2', out)
        self.assertIn('stile_build_check_last_work{check="noop",repo="a"} 0', out)
        self.assertIn('stile_build_check_result{check="noop",repo="b",result="error"} 1', out)
        self.assertNotIn('stile_build_check_last_work{check="noop",repo="b"}', out)
        self.assertIn('stile_build_check_last_timestamp_seconds{check="noop",repo="a"} 200', out)


if __name__ == "__main__":
    unittest.main()
