import os
import tempfile
import unittest
from unittest import mock

from stile import admit, builds, load, promfiles, textfile
from stile.load import Proc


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
        for text, want in (("load 60 > 50", "load"), ("build jobs 9/8 (x)", "build_jobs"), ("memory 1.0 GB free < 2", "memory"),
                           ("disk C has 1 GB free, at", "disk"), ("a run was admitted 3 s ago", "grant_interval"),
                           ("another admit holds the lease lock; wait", "lock_busy"), ("weird", "other"),
                           ("the working directory is read-only here", "readonly")):
            self.assertEqual(promfiles.reason_class(text, False), want)
        self.assertEqual(promfiles.reason_class("load 1", True), "none")

    def test_counters_accumulate_by_kind_result_reason(self):
        for e in (entry(kind="lease"), entry(kind="lease"), entry(start=False, reason="load 60 > 50", waited_s=None),
                  entry(kind="seed", start=False, reason="memory 1 GB")):
            promfiles.record_admit(self.admit_dir, e)
        out = self.prom("stile_admit")
        self.assertIn('stile_admit_decisions_total{kind="lease",reason="none",result="granted"} 2', out)
        self.assertIn('stile_admit_decisions_total{kind="plain",reason="load",result="refused"} 1', out)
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

    def test_record_decision_feeds_the_counters(self):
        admit.record_decision(self.admit_dir, {"time": 1.0, "cwd": "/w", "caller_cmd": "x", "jobs": 1, "kind": "lease", "start": True,
                                               "reason": "ok", "waited_s": 2.0})
        self.assertIn('kind="lease",reason="none",result="granted"} 1', self.prom("stile_admit"))


class LeaseGauges(Base):
    def test_tree_cpu_counts_live_descendants_only(self):
        before = {10: Proc("sh", 1, 0), 11: Proc("cargo", 10, 0), 20: Proc("other", 1, 0)}
        after = {10: Proc("sh", 1, 10), 11: Proc("cargo", 10, 150), 12: Proc("new", 11, 99), 20: Proc("other", 1, 500)}
        self.assertEqual(promfiles.tree_cpu_cores(10, before, after, 1.0, 100), 1.6)
        self.assertIsNone(promfiles.tree_cpu_cores(99, before, after, 1.0, 100))

    def test_worktree_label(self):
        self.assertEqual(promfiles.worktree_of("/h/work/app.worktrees/feat-x/src/sub"), "feat-x")
        self.assertEqual(promfiles.worktree_of("/h/work/app"), "app")
        self.assertEqual(promfiles.worktree_of(""), "")

    def test_gauges_by_repo_and_worktree(self):
        leases = [admit.Lease(pid=10, start=None, jobs=4, repo="app", cwd="/w/app.worktrees/a", time=1.0),
                  admit.Lease(pid=30, start=None, jobs=2, repo="app", cwd="/w/app.worktrees/b", time=1.0),
                  admit.Lease(pid=40, start=None, jobs=1, repo='we"ird', cwd="/w/x", time=1.0)]
        before = {10: Proc("sh", 1, 0), 30: Proc("sh", 1, 0)}
        after = {10: Proc("sh", 1, 200), 30: Proc("sh", 1, 0)}
        rows = promfiles.lease_use(leases, before, after, 1.0, 100)
        self.assertTrue(promfiles.write_leases(self.state, rows))
        out = self.prom("stile_leases")
        self.assertIn('stile_leases{repo="app"} 2', out)
        self.assertIn('stile_lease_jobs{repo="app"} 6', out)
        self.assertIn('stile_lease_declared_jobs{repo="app",worktree="a"} 4', out)
        self.assertIn('stile_lease_used_cpu_cores{repo="app",worktree="a"} 2', out)
        self.assertIn('stile_lease_used_cpu_cores{repo="app",worktree="b"} 0', out)
        self.assertIn('repo="we\\"ird"', out)
        self.assertNotIn('worktree="x"} ', out.split("stile_lease_used_cpu_cores")[1])  # holder 40 is gone: no usage sample

    def test_sampler_writes_the_file_and_keeps_it_out_of_the_log(self):
        fake = {"time": 1.0, "load1": 1.0, "load5": 1.0, "load15": 1.0, "lease_jobs": 0, "uncounted": [],
                "lease_use": [{"repo": "r", "worktree": "w", "jobs": 3, "used_cores": 1.5}]}
        with mock.patch.dict(os.environ, {"HOME": self.state}), mock.patch("stile.load.take_sample", return_value=fake):
            os.makedirs(textfile.dir_for(load.paths_for("wsl", os.environ).state))
            out = load.cmd_sample(None, "wsl", None)
            tdir = textfile.dir_for(load.paths_for("wsl", os.environ).state)
        self.assertNotIn("lease_use", out["sample"])
        with open(os.path.join(tdir, "stile_leases.prom")) as f:
            self.assertIn('stile_lease_used_cpu_cores{repo="r",worktree="w"} 1.5', f.read())

    def test_no_leases_leaves_an_empty_file(self):
        promfiles.write_leases(self.state, [])
        self.assertEqual(self.prom("stile_leases"), "")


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
