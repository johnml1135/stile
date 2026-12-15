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
        for text, want in (("load 60 > 50", "load"), ("cpu pressure some avg10 45% (limit 40%)", "cpu_pressure"), ("memory stall 12% (full avg10) >= 10%", "memory"), ("build jobs 9/8 (x)", "build_jobs"), ("memory 1.0 GB free < 2", "memory"),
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
        promfiles.record_admit(self.admit_dir, entry(start=False, reason="build jobs 9/8", waited_s=None, time=2.0, **b))
        promfiles.record_admit(self.admit_dir, entry(start=False, reason="build jobs 9/8", waited_s=None, time=3.0, **a))  # a's reason changed
        out = self.prom("stile_admit")
        self.assertIn('stile_admit_waiting{reason="build_jobs"} 2', out)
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

    def test_an_ask_refused_as_plain_and_granted_as_a_release_blocker_started(self):
        ask = dict(cwd="/a", caller_cmd="x", jobs=4)
        promfiles.record_admit(self.admit_dir, entry(start=False, reason="cpu pressure some", waited_s=None, time=1.0, **ask))
        promfiles.record_admit(self.admit_dir, entry(kind="release-blocker", time=5.0, **ask))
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


class LeaseGauges(Base):
    def test_total_ticks_include_waited_children_of_live_tree_members(self):
        snap = {10: Proc("sh", 1, 10, 100), 11: Proc("cargo", 10, 50, 5), 20: Proc("other", 1, 500, 0)}
        self.assertEqual(promfiles.tree_total_ticks(10, snap), 165)
        self.assertIsNone(promfiles.tree_total_ticks(99, snap))

    def test_used_cores_is_the_growth_between_runs_over_wall_time(self):
        ls = admit.Lease(pid=10, start="s1", jobs=2, repo="r", cwd="/w/r.worktrees/a", time=1.0)
        rows, st = promfiles.lease_use([ls], {10: Proc("sh", 1, 0, 0)}, {}, 100.0, 100)
        self.assertIsNone(rows[0]["used_cores"])  # first sighting
        self.assertEqual(st, {"10:s1": [0, 100.0]})
        # a short-lived child ran 30 s of CPU and was waited for: it shows in cticks, not as a live process
        rows, st = promfiles.lease_use([ls], {10: Proc("sh", 1, 100, 3000)}, st, 160.0, 100)
        self.assertAlmostEqual(rows[0]["used_cores"], 31 / 60)
        self.assertEqual(st["10:s1"][:2], [3100, 160.0])
        self.assertAlmostEqual(st["10:s1"][2], 31 / 60)  # the measured cores, for admit (issue 106)
        # holder gone: no reading, no state kept
        rows, st = promfiles.lease_use([ls], {}, st, 220.0, 100)
        self.assertIsNone(rows[0]["used_cores"])
        self.assertEqual(st, {})

    def test_a_nested_holders_tree_is_measured_once(self):
        a = admit.Lease(pid=10, start="s", jobs=2, repo="r", cwd="/w/r.worktrees/a", time=1.0)
        b = admit.Lease(pid=11, start="s", jobs=2, repo="r", cwd="/w/r.worktrees/a", time=1.0)
        snap = {10: Proc("sh", 1, 100, 0), 11: Proc("sh", 10, 0, 0), 12: Proc("cc", 11, 300, 0)}
        _, st = promfiles.lease_use([a, b], snap, {}, 100.0, 100)
        self.assertEqual((st["10:s"][0], st["11:s"][0]), (100, 300))  # not 400 and 300

    def test_a_reused_pid_with_another_start_is_a_new_holder(self):
        ls = admit.Lease(pid=10, start="s2", jobs=1, repo="r", cwd="/w/r", time=1.0)
        rows, _ = promfiles.lease_use([ls], {10: Proc("sh", 1, 9999, 0)}, {"10:s1": [0, 1.0]}, 50.0, 100)
        self.assertIsNone(rows[0]["used_cores"])

    def test_worktree_label(self):
        self.assertEqual(promfiles.worktree_of("/h/work/app.worktrees/feat-x/src/sub"), "feat-x")
        self.assertEqual(promfiles.worktree_of("/h/work/app"), "app")
        self.assertEqual(promfiles.worktree_of(""), "")

    def test_gauges_by_repo_and_worktree(self):
        leases = [admit.Lease(pid=10, start=None, jobs=4, repo="app", cwd="/w/app.worktrees/a", time=1.0),
                  admit.Lease(pid=30, start=None, jobs=2, repo="app", cwd="/w/app.worktrees/b", time=1.0),
                  admit.Lease(pid=40, start=None, jobs=1, repo='we"ird', cwd="/w/x", time=1.0)]
        snap = {10: Proc("sh", 1, 200, 0), 30: Proc("sh", 1, 0, 0)}
        prev = {"10:": [0, 99.0], "30:": [0, 99.0]}
        rows, _ = promfiles.lease_use(leases, snap, prev, 100.0, 100)
        self.assertTrue(promfiles.write_leases(self.state, rows))
        out = self.prom("stile_leases")
        self.assertIn('stile_leases{repo="app"} 2', out)
        self.assertIn('stile_lease_jobs{repo="app"} 6', out)
        self.assertIn('stile_lease_declared_jobs{repo="app",worktree="a"} 4', out)
        self.assertIn('stile_lease_used_cpu_cores{repo="app",worktree="a"} 2', out)
        self.assertIn('stile_lease_used_cpu_cores{repo="app",worktree="b"} 0', out)
        self.assertIn('repo="we\\"ird"', out)
        self.assertNotIn('worktree="x"} ', out.split("stile_lease_used_cpu_cores")[1])  # holder 40 is gone: no usage sample

    def test_two_holders_in_one_worktree_give_one_series(self):
        rows = [{"repo": "app", "worktree": "a", "jobs": 4, "used_cores": 1.5},
                {"repo": "app", "worktree": "a", "jobs": 2, "used_cores": 0.5},
                {"repo": "app", "worktree": "a", "jobs": 1, "used_cores": None}]
        lines = promfiles.render_leases(rows)
        series = [x.split(" ")[0] for x in lines if not x.startswith("#")]
        self.assertEqual(len(series), len(set(series)), series)
        out = "\n".join(lines)
        self.assertIn('stile_leases{repo="app"} 3', out)
        self.assertIn('stile_lease_declared_jobs{repo="app",worktree="a"} 7', out)
        self.assertIn('stile_lease_used_cpu_cores{repo="app",worktree="a"} 2', out)

    def test_every_file_carries_its_write_time(self):
        promfiles.write_leases(self.state, [])
        self.assertRegex(self.prom("stile_leases"), r'stile_textfile_last_write_timestamp_seconds\{file="stile_leases"\} \d+')
        promfiles.record_admit(self.admit_dir, entry())
        self.assertIn('stile_textfile_last_write_timestamp_seconds{file="stile_admit"}', self.prom("stile_admit"))
        builds.record(self.state, repo="a", seed="s", check="noop", result="pass", work=0, duration=1, reason="")
        self.assertIn('stile_textfile_last_write_timestamp_seconds{file="stile_builds"}', self.prom("stile_builds"))

    def test_sampler_writes_the_file_and_keeps_it_out_of_the_log(self):
        fake = {"time": 1.0, "load1": 1.0, "load5": 1.0, "load15": 1.0, "lease_jobs": 0, "uncounted": [],
                "lease_use": [{"repo": "r", "worktree": "w", "jobs": 3, "used_cores": 1.5}], "lease_state": {"1:s": [5, 2.0]}}
        with mock.patch.dict(os.environ, {"HOME": self.state}), mock.patch("stile.load.take_sample", return_value=fake):
            os.makedirs(textfile.dir_for(load.paths_for("wsl", os.environ).state))
            out = load.cmd_sample(None, "wsl", None)
            tdir = textfile.dir_for(load.paths_for("wsl", os.environ).state)
        self.assertNotIn("lease_use", out["sample"])
        self.assertNotIn("lease_state", out["sample"])
        with open(os.path.join(tdir, "stile_leases.prom")) as f:
            self.assertIn('stile_lease_used_cpu_cores{repo="r",worktree="w"} 1.5', f.read())

    def test_no_leases_leaves_only_the_timestamp(self):
        promfiles.write_leases(self.state, [])
        self.assertNotIn("stile_lease_jobs", self.prom("stile_leases"))

    def test_lease_state_round_trips_and_needs_the_folder(self):
        promfiles.save_lease_state(self.state, {"1:s": [5, 2.0]})
        self.assertEqual(promfiles.read_lease_state(self.state), {"1:s": [5, 2.0]})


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
