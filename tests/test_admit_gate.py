"""The admit gate (issues 35, 106): the CPU-pressure (PSI) gate with fakes for /proc/pressure, the queue behind an older
waiter, ticket expiry, and the failure fallbacks. There is no age ramp and no load projection."""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest

from unittest import mock

from stile import admit, cli, ticket
from stile.machine import AdmitFacts
from tests.fixtures import machine_from_raw, min_raw
from tests.test_admit import DISKS, reading

FACTS = AdmitFacts(reserve_mem_gb=6.0, load_per_core=2.5, grant_interval_s=0)
CORES = 20


def psi(c10=5.0, c60=5.0, m10=0.0, **kw):
    return reading(cores=CORES, cpu_some10=c10, cpu_some60=c60, mem_full10=m10, **kw)


class Gate:
    def __init__(self, test, alive=lambda pid: True):
        self.d = tempfile.mkdtemp(dir=test.tmp)
        self.now = 1000.0
        self.alive = alive
        self.c10, self.c60 = 5.0, 5.0

    def ask(self, key, pid=1, kind="plain", urgent=False):
        with mock.patch.object(admit, "_pid_alive", self.alive):
            v, waited = admit.ticketed_decide(psi(self.c10, self.c60), FACTS, DISKS, d=self.d, key=key, pid=pid,
                                              now=self.now, kind=kind, urgent=urgent)
        if v.start:
            admit.settle_grant(self.d, key, self.now)
        return v, waited

    def keep_head_seen(self):  # the head's holder polled just now
        for t in self.tickets():
            ticket.write_ticket(self.d, ticket.Ticket(**{**t.to_json(), "seen": self.now}))

    def tickets(self):
        return ticket.read_tickets(self.d, self.now, self.alive)


class Base(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.tmp = self._t.name
        self.addCleanup(self._t.cleanup)


class PressureTest(Base):
    def decide(self, urgent=False, **kw):
        return admit.decide(psi(**kw), FACTS, DISKS, urgent)

    def test_a_quiet_machine_admits_whatever_the_load_average_says(self):
        self.assertTrue(self.decide(load1=500.0).start)  # load1 counts IO wait and lags: logged, never a gate here

    def test_cpu_some_avg10_at_the_limit_refuses_with_the_new_reason(self):
        v = self.decide(c10=40.0)
        self.assertFalse(v.start)
        self.assertTrue(v.reason.startswith("cpu pressure some avg10 40%"), v.reason)
        self.assertEqual(admit.promfiles.reason_class(v.reason, False), "cpu_pressure")
        self.assertTrue(self.decide(c10=39.9).start)

    def test_a_long_stall_holds_the_gate_through_one_quiet_window(self):
        self.assertFalse(self.decide(c10=10.0, c60=50.0).start)
        self.assertTrue(self.decide(c10=10.0, c60=49.9).start)

    def test_urgent_waits_only_for_a_hard_stall(self):
        self.assertFalse(self.decide(c10=60.0).start)
        self.assertTrue(self.decide(urgent=True, c10=60.0, c60=70.0).start)
        self.assertFalse(self.decide(urgent=True, c10=80.0).start)
        self.assertFalse(self.decide(urgent=True, c10=10.0, c60=90.0).start)

    def test_memory_full_stall_with_short_memory_refuses_and_keeps_the_memory_class(self):
        short = dict(mem_available_gb=10.0, mem_total_gb=31.0)  # short below 6 + 25% of 31 = 13.75 GB
        v = self.decide(m10=10.0, **short)
        self.assertFalse(v.start)
        self.assertEqual(admit.promfiles.reason_class(v.reason, False), "memory")
        self.assertTrue(self.decide(urgent=True, m10=10.0, **short).start)
        self.assertFalse(self.decide(urgent=True, m10=25.0, **short).start)

    def test_a_stall_with_plenty_of_memory_does_not_refuse(self):  # the 2026-12 incident: 10.3% stall, 22 of 31 GB available
        plenty = dict(mem_available_gb=22.0, mem_total_gb=31.0)
        self.assertTrue(self.decide(m10=10.31, **plenty).start)
        self.assertTrue(self.decide(m10=60.0, **plenty).start)
        self.assertTrue(self.decide(urgent=True, m10=60.0, **plenty).start)
        self.assertFalse(self.decide(m10=10.0, mem_available_gb=13.7, mem_total_gb=31.0).start)  # just under the margin
        self.assertTrue(self.decide(m10=10.0, mem_available_gb=13.8, mem_total_gb=31.0).start)

    def test_the_floors_still_apply_under_low_pressure(self):
        self.assertFalse(self.decide(disks_free_gb={"root": 1.0}).start)
        self.assertFalse(self.decide(mem_available_gb=1.0).start)

    def test_without_psi_the_load_average_does_not_gate(self):
        self.assertTrue(admit.decide(reading(load1=500.0, cores=CORES), FACTS, DISKS).start)
        self.assertFalse(admit.decide(reading(load1=500.0, cores=CORES, mem_available_gb=1.0), FACTS, DISKS).start)

    def test_pressure_files_parse(self):
        self.assertEqual(admit.parse_pressure("some avg10=12.50 avg60=3.00 avg300=1.00 total=9\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n", "some"), (12.5, 3.0))
        self.assertEqual(admit.parse_pressure("some avg10=1 avg60=2 total=3\nfull avg10=7.5 avg60=1.0 total=3\n", "full"), (7.5, 1.0))
        self.assertIsNone(admit.parse_pressure("some avg10=x avg60=1", "some"))
        self.assertIsNone(admit.parse_pressure("", "some"))

    def test_read_pressure_combines_cpu_some_and_memory_full(self):
        files = {"/proc/pressure/cpu": "some avg10=31.0 avg60=22.0 avg300=1 total=1\n",
                 "/proc/pressure/memory": "some avg10=9 avg60=9 avg300=9 total=1\nfull avg10=2.5 avg60=1 avg300=1 total=1\n"}
        with mock.patch.object(admit, "cgroup_roots", return_value=[]), mock.patch.object(admit, "_read", side_effect=lambda p: files[p]):
            self.assertEqual(admit.read_pressure(), (31.0, 22.0, 2.5))
        with mock.patch.object(admit, "_read", side_effect=OSError):
            self.assertIsNone(admit.read_pressure())


class QueueTest(Base):
    def test_a_refusal_for_pressure_takes_a_ticket_and_a_newcomer_waits_behind_it(self):
        g = Gate(self)
        g.c10 = 60.0
        self.assertFalse(g.ask("big")[0].start)
        g.now += 1
        g.c10 = 30.0  # a dip under the gate but not clearly: the small newcomer would fit, but the older ask goes first
        v, _ = g.ask("small")
        self.assertFalse(v.start)
        self.assertTrue(v.reason.startswith("cpu pressure queue"), v.reason)
        self.assertTrue(g.ask("big")[0].start)
        self.assertTrue(g.ask("small")[0].start)

    def waiting_head(self):
        g = Gate(self)
        g.c10 = 60.0
        self.assertFalse(g.ask("big")[0].start)
        return g

    def test_calm_pressure_grants_whatever_the_queue_holds(self):
        g = self.waiting_head()
        g.now += 10
        g.keep_head_seen()
        g.c10, g.c60 = 0.2, 0.3  # the 2026-12 incident: calm, yet "an older ask goes first"
        self.assertTrue(g.ask("mid")[0].start)
        self.assertTrue(g.ask("another")[0].start)
        self.assertEqual([t.key for t in g.tickets()], ["big"])

    def test_the_queue_holds_between_calm_and_the_gate_while_the_head_is_fresh(self):
        g = self.waiting_head()
        g.now += 10
        g.keep_head_seen()
        g.c10 = 20.0
        self.assertFalse(g.ask("mid")[0].start)
        g.c10, g.c60 = 5.0, 20.0  # calm needs both averages low
        self.assertFalse(g.ask("mid")[0].start)

    def test_a_head_not_seen_for_three_minutes_blocks_nobody(self):
        g = self.waiting_head()
        g.c10 = 20.0
        g.now += admit.HEAD_FRESH_S - 1
        self.assertFalse(g.ask("mid")[0].start)  # still fresh
        g.now += 2  # head last seen past HEAD_FRESH_S ago (not refreshed: its holder is between polls)
        self.assertTrue(g.ask("mid")[0].start)

    def test_an_old_ticket_is_first_in_line_with_no_ramp(self):
        g = Gate(self)
        g.c10 = 60.0
        g.ask("big")
        for _ in range(100):  # however long it waits (polling), pressure alone decides: no relaxation, no free pass
            g.now += 30
            self.assertFalse(g.ask("big")[0].start)
        g.c10 = 39.0
        v, waited = g.ask("big")
        self.assertTrue(v.start)
        self.assertAlmostEqual(waited, 3000.0)

    def test_seed_and_urgent_asks_never_hold_a_ticket_or_wait_in_line(self):
        g = Gate(self)
        g.c10 = 60.0
        g.ask("old")
        g.c10 = 95.0
        self.assertFalse(g.ask("seed", kind="seed")[0].start)
        self.assertFalse(g.ask("urgent", urgent=True)[0].start)
        self.assertEqual([t.key for t in g.tickets()], ["old"])
        g.c10 = 70.0  # over the normal gate, under the urgent one: the older ask still waits, the urgent one starts
        self.assertTrue(g.ask("urgent2", urgent=True)[0].start)

    def test_the_log_gets_the_wait(self):
        g = Gate(self)
        g.c10 = 60.0
        g.ask("big")
        g.now += 100
        self.assertAlmostEqual(g.ask("big")[1], 100.0)


class ExpiryTest(Base):
    def test_a_ticket_whose_process_died_is_dropped_after_the_grace(self):
        g = Gate(self, alive=lambda pid: False)
        g.c10 = 60.0
        self.assertFalse(g.ask("big", pid=99)[0].start)
        g.now += ticket.TICKET_GRACE_S - 1
        self.assertEqual(len(g.tickets()), 1)
        g.now += 2
        self.assertEqual(g.tickets(), [])
        self.assertEqual(os.listdir(g.d).count(f"{ticket.TICKET_PREFIX}big.json"), 0)

    def test_a_dead_head_does_not_hold_others_up(self):
        procs = {99: True, 1: True}
        g = Gate(self, alive=lambda pid: procs.get(pid, False))
        g.c10 = 60.0
        g.ask("big", pid=99)
        procs[99] = False
        g.c10 = 5.0
        g.now += ticket.TICKET_GRACE_S + 1
        self.assertTrue(g.ask("small", pid=1)[0].start)

    def test_a_live_pid_that_stopped_asking_expires_at_the_ttl(self):
        g = Gate(self)
        g.c10 = 60.0
        g.ask("big", pid=99)
        g.now += ticket.TICKET_TTL_S - 1
        self.assertEqual(len(g.tickets()), 1)
        g.now += 2
        self.assertEqual(g.tickets(), [])

    def test_asking_again_keeps_the_arrival_time(self):
        g = Gate(self)
        g.c10 = 60.0
        g.ask("big")
        g.now += 30
        g.ask("big")
        self.assertEqual(g.tickets()[0].time, 1000.0)
        self.assertEqual(g.tickets()[0].seen, 1030.0)
        self.assertEqual(g.tickets()[0].why, ticket.WHY_CPU)

    def test_a_grant_drops_the_ticket(self):
        g = Gate(self)
        g.c10 = 60.0
        g.ask("big")
        g.c10 = 10.0
        self.assertTrue(g.ask("big")[0].start)
        self.assertEqual(g.tickets(), [])

    def test_a_memory_refusal_gives_up_the_place_in_line(self):
        g = Gate(self)
        g.c10 = 60.0
        g.ask("big")
        v, _ = admit.ticketed_decide(psi(mem_available_gb=1.0), FACTS, DISKS, d=g.d, key="big", pid=1, now=g.now)
        self.assertFalse(v.start)
        self.assertEqual(g.tickets(), [])


class FailureTest(Base):
    def test_any_failure_inside_the_queue_falls_back_to_the_gate_alone_and_is_logged(self):
        g = Gate(self)
        with mock.patch.object(ticket, "read_tickets", side_effect=OverflowError("boom")):
            v, waited = admit.ticketed_decide(psi(), FACTS, DISKS, d=g.d, key="k", pid=1, now=g.now)
        self.assertTrue(v.start)
        self.assertEqual(waited, 0.0)
        rows = [json.loads(x) for x in open(os.path.join(g.d, admit.QUEUE_ERRORS_FILE))]
        self.assertIn("OverflowError", rows[0]["error"])
        with mock.patch.object(ticket, "read_tickets", side_effect=KeyError("x")):
            self.assertFalse(admit.ticketed_decide(psi(c10=70.0), FACTS, DISKS, d=g.d, key="k", pid=1, now=g.now)[0].start)

    def test_a_stuck_queue_lock_times_out_into_the_gate_alone(self):
        g = Gate(self)
        with admit._flock(g.d, "wait.lock"), mock.patch.object(admit, "QUEUE_LOCK_S", 0.2):
            v, _ = admit.ticketed_decide(psi(), FACTS, DISKS, d=g.d, key="k", pid=1, now=g.now)
        self.assertTrue(v.start)


class CgroupMemoryPressureTest(Base):
    def test_max_full_over_the_competing_groups_and_observability_units_are_left_out(self):
        base = tempfile.mkdtemp(dir=self.tmp)
        vals = {"run-p1.scope": 3.0, "stile-metrics-vm.service": 10.1, "stile-digest.service": 40.0, "stile-adopt.timer": 40.0,
                "app-stile-follow-main.slice": 40.0}
        for n, v in vals.items():
            os.makedirs(os.path.join(base, "app.slice", n))
            with open(os.path.join(base, "app.slice", n, "memory.pressure"), "w") as f:
                f.write(f"some avg10=0 avg60=0 avg300=0 total=1\nfull avg10={v} avg60=2 avg300=0 total=1\n")
        roots = admit.cgroup_roots(1000, base)
        self.assertEqual(sorted(os.path.basename(r) for r in roots if "app.slice" in r), ["run-p1.scope"])
        self.assertEqual(admit.read_cgroup_memory_pressure(roots), (3.0, 2.0))

    def test_read_pressure_takes_the_memory_figure_from_the_slices_before_the_system(self):
        root = tempfile.mkdtemp(dir=self.tmp)
        os.makedirs(os.path.join(root, "stile-normal.slice"))
        with open(os.path.join(root, "stile-normal.slice", "cpu.pressure"), "w") as f:
            f.write("some avg10=1 avg60=1 avg300=0 total=1\n")
        with open(os.path.join(root, "stile-normal.slice", "memory.pressure"), "w") as f:
            f.write("full avg10=2.5 avg60=1 avg300=0 total=1\n")
        sysfiles = {"/proc/pressure/cpu": "some avg10=90 avg60=90 avg300=1 total=1\n",
                    "/proc/pressure/memory": "full avg10=30 avg60=30 avg300=1 total=1\n"}
        with mock.patch.object(admit, "cgroup_roots", return_value=[os.path.join(root, "stile-normal.slice")]), \
                mock.patch.object(admit, "_read", side_effect=lambda p: sysfiles[p] if p in sysfiles else open(p).read()):
            self.assertEqual(admit.read_pressure(), (1.0, 1.0, 2.5))


class GrantIntervalTest(Base):
    F = AdmitFacts(reserve_mem_gb=6.0, load_per_core=2.5, grant_interval_s=15)

    def second(self, c10, c60, gap):
        d = tempfile.mkdtemp(dir=self.tmp)
        r = psi(c10, c60)
        self.assertTrue(admit.ticketed_decide(r, self.F, DISKS, d=d, key="a", pid=1, now=1000.0)[0].start)
        admit.settle_grant(d, "a", 1000.0)
        return admit.ticketed_decide(r, self.F, DISKS, d=d, key="b", pid=2, now=1000.0 + gap)[0]

    def test_a_calm_machine_has_no_grant_interval(self):
        self.assertTrue(self.second(14.9, 19.9, 0.5).start)

    def test_avg60_alone_above_calm_keeps_the_interval(self):
        self.assertFalse(self.second(5.0, 20.0, 1.0).start)

    def test_without_psi_the_full_interval_applies(self):
        d = tempfile.mkdtemp(dir=self.tmp)
        admit.settle_grant(d, "a", 1000.0)
        r = reading(cores=CORES, cpu_some10=None, cpu_some60=None, mem_full10=None)  # Windows: no PSI
        v, _ = admit.ticketed_decide(r, self.F, DISKS, d=d, key="b", pid=2, now=1005.0)
        self.assertFalse(v.start)
        self.assertIn("waiting 10 s", v.reason)


class CgroupPressureTest(Base):
    def files(self, **groups):
        root = tempfile.mkdtemp(dir=self.tmp)
        paths = []
        for name, (a10, a60) in groups.items():
            os.makedirs(os.path.join(root, name))
            with open(os.path.join(root, name, "cpu.pressure"), "w") as f:
                f.write(f"some avg10={a10} avg60={a60} avg300=0 total=1\nfull avg10=0 avg60=0 avg300=0 total=1\n")
        for n in ("stile-urgent.slice", "stile-normal.slice", "stile-agents.slice", "non-systemd", "stile-background.slice"):
            paths.append(os.path.join(root, n))
        return root, paths

    def test_max_over_the_competing_slices_and_background_is_left_out(self):
        root, paths = self.files(**{"stile-normal.slice": (12.0, 9.0), "stile-agents.slice": (30.0, 5.0),
                                    "stile-background.slice": (99.0, 99.0)})
        self.assertEqual(admit.read_cgroup_cpu_pressure(paths[:4]), (30.0, 9.0))
        with mock.patch.object(admit, "cgroup_roots", return_value=paths[:4]):
            self.assertNotIn("background", " ".join(admit.cgroup_roots()))

    def test_idle_follow_main_child_names_are_recognised_after_unescaping(self):  # pure string: runs everywhere
        self.assertTrue(admit.idle_app_child("app-stile\\x2dfollow\\x2dmain.slice"))
        self.assertTrue(admit.idle_app_child("app-stile-follow-main.slice"))
        self.assertFalse(admit.idle_app_child("run-p1.scope"))
        self.assertTrue(admit.idle_app_child("stile-metrics-vm.service"))  # stile's own observability units are left out too
        self.assertTrue(admit.idle_app_child("stile-digest.service"))
        self.assertFalse(admit.idle_app_child("herdr-x-pump.service"))

    @unittest.skipUnless(sys.platform == "linux", "cgroup trees are Linux only; the escaped name holds a backslash")
    def test_app_slice_children_count_except_follow_main_and_background_is_left_out(self):
        base = tempfile.mkdtemp(dir=self.tmp)
        vals = {"run-p1.scope": 55.0, "app-stile\\x2dfollow\\x2dmain.slice": 99.0, "herdr-x-pump.service": 7.0}
        for n, v in vals.items():
            os.makedirs(os.path.join(base, "app.slice", n))
            with open(os.path.join(base, "app.slice", n, "cpu.pressure"), "w") as f:
                f.write(f"some avg10={v} avg60=20 avg300=0 total=1\n")
        with open(os.path.join(base, "app.slice", "cpu.pressure"), "w") as f:  # the whole slice is not read
            f.write("some avg10=98 avg60=98 avg300=0 total=1\n")
        roots = admit.cgroup_roots(1000, base)
        self.assertEqual(sorted(os.path.basename(r) for r in roots if "app.slice" in r), ["herdr-x-pump.service", "run-p1.scope"])
        self.assertFalse([r for r in roots if "background" in r])
        self.assertEqual(admit.read_cgroup_cpu_pressure(roots), (55.0, 20.0))

    def test_read_pressure_uses_the_slices_not_the_system_figure_when_they_exist(self):
        root, paths = self.files(**{"stile-normal.slice": (12.0, 9.0)})
        sysfiles = {"/proc/pressure/cpu": "some avg10=90.0 avg60=90.0 avg300=1 total=1\n",
                    "/proc/pressure/memory": "some avg10=0 avg60=0 avg300=0 total=1\nfull avg10=1.5 avg60=1 avg300=1 total=1\n"}
        with mock.patch.object(admit, "cgroup_roots", return_value=paths[:4]), \
                mock.patch.object(admit, "_read", side_effect=lambda p: sysfiles[p] if p in sysfiles else open(p).read()):
            self.assertEqual(admit.read_pressure(), (12.0, 9.0, 1.5))

    def test_unreadable_slices_fall_back_to_the_system_figure(self):
        sysfiles = {"/proc/pressure/cpu": "some avg10=33.0 avg60=22.0 avg300=1 total=1\n",
                    "/proc/pressure/memory": "full avg10=0.5 avg60=1 avg300=1 total=1\n"}
        with mock.patch.object(admit, "cgroup_roots", return_value=["/nonexistent/a", "/nonexistent/b"]), \
                mock.patch.object(admit, "_read", side_effect=lambda p: sysfiles[p] if p in sysfiles else open(p).read()):
            self.assertEqual(admit.read_pressure(), (33.0, 22.0, 0.5))


class CliTest(Base):
    """Through `admit.request`: the log records waited_s and the pressure, and every start is counted."""

    def setUp(self):
        super().setUp()
        self.m = machine_from_raw(min_raw())
        self.state = os.path.join(self.tmp, "admit")
        self.now = [5000.0]
        for patch in (mock.patch("stile.cli.detect", return_value="wsl"), mock.patch("stile.cli.load", return_value=self.m),
                      mock.patch("stile.admit._admit_dir", return_value=self.state),
                      mock.patch("stile.admit.repo_of", side_effect=lambda cwd: "example-app"),
                      mock.patch("stile.admit.safe_cwd", return_value="/work/example-app.worktrees/x"),
                      mock.patch("time.time", side_effect=lambda: self.now[0])):
            patch.start()
            self.addCleanup(patch.stop)

    def admit(self, **kw):
        with mock.patch("stile.admit.gather", return_value=reading(cores=20, **kw)):
            p = admit.request(self.m, "wsl", key="k", pid=os.getpid(), argv0="build.sh", cmd="build.sh")
        return p["_exit"], p

    def test_a_refusal_waits_in_line_and_the_log_records_the_wait_and_the_psi(self):
        self.assertEqual(self.admit(cpu_some10=45.0, cpu_some60=30.0, mem_full10=0.0)[0], 10)
        self.now[0] += 90
        code, payload = self.admit(cpu_some10=45.0, cpu_some60=30.0, mem_full10=0.0)
        self.assertEqual(code, 10)
        self.assertEqual(payload["waited_s"], 90.0)
        self.assertTrue(payload["reason"].startswith("cpu pressure some avg10 45%"), payload["reason"])
        self.now[0] += 10
        code, payload = self.admit(cpu_some10=12.0, cpu_some60=20.0, mem_full10=0.0, load1=90.0)
        self.assertEqual(code, 0)
        self.assertEqual(payload["waited_s"], 100.0)
        self.assertEqual(ticket.read_tickets(self.state, self.now[0], lambda pid: True), [])
        rows = [json.loads(x) for x in open(os.path.join(self.state, admit.DECISIONS_FILE))]
        self.assertEqual(rows[0]["cpu_some10"], 45.0)
        self.assertEqual(rows[-1]["waited_s"], 100.0)
        self.assertEqual((rows[-1]["cpu_some10"], rows[-1]["cpu_some60"], rows[-1]["load1"]), (12.0, 20.0, 90.0))

