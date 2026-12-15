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

FACTS = AdmitFacts(reserve_mem_gb=6.0, per_job_mem_mb=500, max_jobs=999, load_per_core=2.5, grant_interval_s=0)
CORES = 20


def psi(c10=5.0, c60=5.0, m10=0.0, **kw):
    return reading(cores=CORES, cpu_some10=c10, cpu_some60=c60, mem_full10=m10, **kw)


class Gate:
    def __init__(self, test, alive=lambda pid: True):
        self.d = tempfile.mkdtemp(dir=test.tmp)
        self.now = 1000.0
        self.alive = alive
        self.c10, self.c60 = 5.0, 5.0

    def ask(self, key, jobs, pid=1, kind="plain"):
        with mock.patch.object(admit, "_pid_alive", self.alive):
            v, waited = admit.ticketed_decide(psi(self.c10, self.c60), FACTS, DISKS, jobs, d=self.d, key=key, pid=pid,
                                              now=self.now, kind=kind)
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
        return admit.decide(psi(**kw), FACTS, DISKS, 4, urgent)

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

    def test_without_psi_the_load_average_gates_as_before(self):
        v = admit.decide(reading(load1=50.5, cores=CORES), FACTS, DISKS, 1)
        self.assertEqual(v.reason, "load 50.5 > 2.5 x 20 cores = 50")
        self.assertTrue(admit.decide(reading(load1=50.0, cores=CORES), FACTS, DISKS, 12).start)
        self.assertTrue(admit.decide(reading(load1=99.0, cores=CORES), FACTS, DISKS, 1, True).start)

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
        self.assertFalse(g.ask("big", 12)[0].start)
        g.now += 1
        g.c10 = 30.0  # a dip under the gate but not clearly: the small newcomer would fit, but the older ask goes first
        v, _ = g.ask("small", 2)
        self.assertFalse(v.start)
        self.assertTrue(v.reason.startswith("cpu pressure queue"), v.reason)
        self.assertTrue(g.ask("big", 12)[0].start)
        self.assertTrue(g.ask("small", 2)[0].start)

    def waiting_head(self, jobs=13):
        g = Gate(self)
        g.c10 = 60.0
        self.assertFalse(g.ask("big", jobs)[0].start)
        return g

    def test_calm_pressure_grants_whatever_the_queue_holds(self):
        g = self.waiting_head()
        g.now += 10
        g.keep_head_seen()
        g.c10, g.c60 = 0.2, 0.3  # the 2026-12 incident: calm, yet "an older ask goes first"
        self.assertTrue(g.ask("mid", 4)[0].start)
        self.assertTrue(g.ask("another", 13)[0].start)
        self.assertEqual([t.key for t in g.tickets()], ["big"])

    def test_the_queue_holds_between_calm_and_the_gate_while_the_head_is_fresh(self):
        g = self.waiting_head()
        g.now += 10
        g.keep_head_seen()
        g.c10 = 20.0
        self.assertFalse(g.ask("mid", 4)[0].start)
        g.c10, g.c60 = 5.0, 20.0  # calm needs both averages low
        self.assertFalse(g.ask("mid", 4)[0].start)

    def test_a_head_not_seen_for_three_minutes_blocks_nobody(self):
        g = self.waiting_head()
        g.c10 = 20.0
        g.now += admit.HEAD_FRESH_S - 1
        self.assertFalse(g.ask("mid", 4)[0].start)  # still fresh
        g.now += 2  # head last seen past HEAD_FRESH_S ago (not refreshed: its holder is between polls)
        self.assertTrue(g.ask("mid", 4)[0].start)

    def test_a_small_ask_backfills_past_a_waiting_head_while_pressure_is_clearly_under_the_gate(self):
        g = self.waiting_head()
        g.now += 10
        g.c10, g.c60 = 24.9, 34.9
        self.assertTrue(g.ask("small", 2)[0].start)  # 2 jobs
        g.now += 10
        self.assertTrue(g.ask("two", 1)[0].start)
        self.assertEqual([t.key for t in g.tickets()], ["big"])  # the head keeps its place

    def test_a_share_of_the_head_counts_as_small(self):
        g = self.waiting_head(jobs=16)
        g.c10 = 20.0  # not calm (15), well under the gate
        self.assertTrue(g.ask("four", 4)[0].start)  # 25% of 16
        self.assertFalse(g.ask("five", 5)[0].start)

    def test_backfill_needs_a_small_ask_and_a_margin_on_both_averages(self):
        g = self.waiting_head()
        g.c10 = 20.0
        v, _ = g.ask("mid", 4)  # more than 2 jobs and more than 25% of 13
        self.assertTrue(v.reason.startswith("cpu pressure queue"), v.reason)
        for c10, c60 in ((25.0, 5.0), (5.0, 35.0)):  # either average inside the margin keeps the queue
            g.c10, g.c60 = c10, c60
            self.assertFalse(g.ask("small", 1)[0].start, (c10, c60))
        g.c10, g.c60 = 24.9, 34.9
        self.assertTrue(g.ask("small", 1)[0].start)

    def test_the_head_is_not_passed_after_it_has_waited_five_minutes(self):
        g = self.waiting_head()
        g.c10 = 20.0
        g.now += admit.BACKFILL_HEAD_MAX_S - 1
        g.keep_head_seen()
        self.assertTrue(g.ask("early", 1)[0].start)
        g.now += 2
        g.keep_head_seen()
        v, _ = g.ask("late", 1)
        self.assertFalse(v.start)
        self.assertTrue(v.reason.startswith("cpu pressure queue"), v.reason)
        self.assertTrue(g.ask("big", 13)[0].start)  # the head goes as soon as the gate allows
        self.assertTrue(g.ask("late", 1)[0].start)

    def test_a_backfilled_ask_still_meets_the_gate_and_the_grant_interval(self):
        g = self.waiting_head()
        g.c10 = 45.0
        self.assertFalse(g.ask("small", 1)[0].start)  # over the gate: refused for pressure, not backfilled
        v, _ = admit.ticketed_decide(psi(24.0, 5.0, since_grant_s=1.0, last_grant_jobs=14), AdmitFacts(6.0, 500, 999, 2.5, 15.0), DISKS, 1,
                                     d=g.d, key="small2", pid=1, now=g.now)
        self.assertFalse(v.start)
        self.assertTrue(v.reason.startswith("a run was admitted"), v.reason)

    def test_an_old_ticket_is_first_in_line_with_no_ramp(self):
        g = Gate(self)
        g.c10 = 60.0
        g.ask("big", 12)
        for _ in range(100):  # however long it waits (polling), pressure alone decides: no relaxation, no free pass
            g.now += 30
            self.assertFalse(g.ask("big", 12)[0].start)
        g.c10 = 39.0
        v, waited = g.ask("big", 12)
        self.assertTrue(v.start)
        self.assertAlmostEqual(waited, 3000.0)

    def test_a_job_cap_waiter_does_not_hold_up_asks_that_fit(self):
        g = Gate(self)
        r = psi(build_jobs=999)
        v, _ = admit.ticketed_decide(r, FACTS, DISKS, 12, d=g.d, key="big", pid=1, now=g.now)
        self.assertFalse(v.start)
        self.assertEqual(len(g.tickets()), 1)
        self.assertTrue(g.ask("small", 1)[0].start)  # its ticket is not for CPU: the queue rule does not apply

    def test_release_blocker_and_seed_asks_never_hold_a_ticket_or_wait_in_line(self):
        g = Gate(self)
        g.c10 = 60.0
        g.ask("old", 4)
        for kind in ("release-blocker", "seed"):
            g.c10 = 95.0
            self.assertFalse(g.ask(kind, 4, kind=kind)[0].start)
        self.assertEqual([t.key for t in g.tickets()], ["old"])
        g.c10 = 5.0
        self.assertTrue(g.ask("rb", 4, kind="release-blocker")[0].start)  # not behind "old", which waits for a dip the blocker need not wait for

    def test_the_log_gets_the_wait(self):
        g = Gate(self)
        g.c10 = 60.0
        g.ask("big", 12)
        g.now += 100
        self.assertAlmostEqual(g.ask("big", 12)[1], 100.0)


class ExpiryTest(Base):
    def test_a_ticket_whose_process_died_is_dropped_after_the_grace(self):
        g = Gate(self, alive=lambda pid: False)
        g.c10 = 60.0
        self.assertFalse(g.ask("big", 12, pid=99)[0].start)
        g.now += ticket.TICKET_GRACE_S - 1
        self.assertEqual(len(g.tickets()), 1)
        g.now += 2
        self.assertEqual(g.tickets(), [])
        self.assertEqual(os.listdir(g.d).count(f"{ticket.TICKET_PREFIX}big.json"), 0)

    def test_a_dead_head_does_not_hold_others_up(self):
        procs = {99: True, 1: True}
        g = Gate(self, alive=lambda pid: procs.get(pid, False))
        g.c10 = 60.0
        g.ask("big", 12, pid=99)
        procs[99] = False
        g.c10 = 5.0
        g.now += ticket.TICKET_GRACE_S + 1
        self.assertTrue(g.ask("small", 2, pid=1)[0].start)

    def test_a_live_pid_that_stopped_asking_expires_at_the_ttl(self):
        g = Gate(self)
        g.c10 = 60.0
        g.ask("big", 12, pid=99)
        g.now += ticket.TICKET_TTL_S - 1
        self.assertEqual(len(g.tickets()), 1)
        g.now += 2
        self.assertEqual(g.tickets(), [])

    def test_asking_again_keeps_the_arrival_time(self):
        g = Gate(self)
        g.c10 = 60.0
        g.ask("big", 12)
        g.now += 30
        g.ask("big", 12)
        self.assertEqual(g.tickets()[0].time, 1000.0)
        self.assertEqual(g.tickets()[0].seen, 1030.0)
        self.assertEqual(g.tickets()[0].why, ticket.WHY_CPU)

    def test_a_grant_drops_the_ticket(self):
        g = Gate(self)
        g.c10 = 60.0
        g.ask("big", 12)
        g.c10 = 10.0
        self.assertTrue(g.ask("big", 12)[0].start)
        self.assertEqual(g.tickets(), [])

    def test_a_memory_refusal_gives_up_the_place_in_line(self):
        g = Gate(self)
        g.c10 = 60.0
        g.ask("big", 12)
        v, _ = admit.ticketed_decide(psi(mem_available_gb=1.0), FACTS, DISKS, 12, d=g.d, key="big", pid=1, now=g.now)
        self.assertFalse(v.start)
        self.assertEqual(g.tickets(), [])


class FailureTest(Base):
    def test_any_failure_inside_the_queue_falls_back_to_the_gate_alone_and_is_logged(self):
        g = Gate(self)
        with mock.patch.object(ticket, "read_tickets", side_effect=OverflowError("boom")):
            v, waited = admit.ticketed_decide(psi(), FACTS, DISKS, 12, d=g.d, key="k", pid=1, now=g.now)
        self.assertTrue(v.start)
        self.assertEqual(waited, 0.0)
        rows = [json.loads(x) for x in open(os.path.join(g.d, admit.QUEUE_ERRORS_FILE))]
        self.assertIn("OverflowError", rows[0]["error"])
        with mock.patch.object(ticket, "read_tickets", side_effect=KeyError("x")):
            self.assertFalse(admit.ticketed_decide(psi(c10=70.0), FACTS, DISKS, 1, d=g.d, key="k", pid=1, now=g.now)[0].start)

    def test_a_stuck_queue_lock_times_out_into_the_gate_alone(self):
        g = Gate(self)
        with admit._flock(g.d, "wait.lock"), mock.patch.object(admit, "QUEUE_LOCK_S", 0.2):
            v, _ = admit.ticketed_decide(psi(), FACTS, DISKS, 2, d=g.d, key="k", pid=1, now=g.now)
        self.assertTrue(v.start)

    def test_the_key_is_stable_across_a_fresh_shell_per_poll(self):
        self.assertEqual(admit.ask_key("/w", "build.sh", 4), admit.ask_key("/w", "build.sh", 4))
        self.assertNotEqual(admit.ask_key("/w", "build.sh", 4), admit.ask_key("/w", "build.sh", 5))


class HolderKeyTest(Base):
    def test_one_holder_is_one_key_whatever_the_jobs(self):
        keys = {admit.ask_key("/w", "pwsh pg.ps1", j, 4092043) for j in (14, 7, 3, 2)}
        self.assertEqual(len(keys), 1)
        self.assertNotEqual(admit.ask_key("/w", "x", 2, 1), admit.ask_key("/w", "x", 2, 2))
        self.assertNotEqual(admit.ask_key("/w", "x", 2, None), admit.ask_key("/w", "x", 2, 1))

    def test_a_ladder_from_one_holder_holds_one_ticket_with_the_largest_jobs_and_never_queues_behind_itself(self):
        g = Gate(self)
        g.c10, g.c60 = 45.0, 45.0
        key = admit.ask_key("/w", "pwsh pg.ps1", 14, 99)
        for jobs in (14, 7, 3, 2):
            self.assertFalse(g.ask(admit.ask_key("/w", "pwsh pg.ps1", jobs, 99), jobs, pid=99, kind="lease")[0].start)
        (t,) = g.tickets()
        self.assertEqual((t.key, t.jobs), (key, 14))
        g.c10, g.c60 = 5.0, 5.0  # pressure clears: the process is first in line, not behind its own 14-job ticket
        self.assertTrue(g.ask(key, 2, pid=99, kind="lease")[0].start)
        self.assertEqual(g.tickets(), [])


    def test_old_tickets_of_the_same_holder_under_other_keys_merge_into_the_holders_ticket(self):
        g = Gate(self)
        g.c10, g.c60 = 45.0, 45.0
        for jobs in (13, 6, 3):  # per-jobs keys written by a stile before the holder key
            g.ask(f"old{jobs}", jobs, pid=99, kind="lease")
            g.now += 1
        key = admit.ask_key("/w", "x", 2, 99)
        self.assertFalse(g.ask(key, 2, pid=99, kind="lease")[0].start)
        (t,) = g.tickets()
        self.assertEqual((t.key, t.jobs, t.time), (key, 13, 1000.0))

    def test_merging_into_an_existing_holder_ticket_keeps_the_earliest_time_and_largest_jobs(self):
        g = Gate(self)
        g.c10, g.c60 = 45.0, 45.0
        key = admit.ask_key("/w", "x", 2, 99)
        g.ask("old13", 13, pid=99, kind="lease")  # arrival 1000
        g.now += 5
        g.ask(key, 3, pid=99, kind="lease")  # merges (new key written after the old one)
        g.now += 5
        g.ask("old20", 20, pid=99, kind="lease")  # an old-key ask again: the tickets merge under whichever key asks
        g.now += 5
        g.ask(key, 2, pid=99, kind="lease")
        (t,) = g.tickets()
        self.assertEqual((t.key, t.jobs, t.time), (key, 20, 1000.0))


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
    F = AdmitFacts(reserve_mem_gb=6.0, per_job_mem_mb=500, max_jobs=999, load_per_core=2.5, grant_interval_s=15)

    def second(self, c10, c60, first_jobs, gap):
        d = tempfile.mkdtemp(dir=self.tmp)
        r = psi(c10, c60)
        self.assertTrue(admit.ticketed_decide(r, self.F, DISKS, first_jobs, d=d, key="a", pid=1, now=1000.0)[0].start)
        admit.settle_grant(d, "a", 1000.0, first_jobs)  # a plain grant: no lease
        return admit.ticketed_decide(r, self.F, DISKS, 8, d=d, key="b", pid=2, now=1000.0 + gap)[0]

    def test_a_calm_machine_has_no_grant_interval(self):
        self.assertTrue(self.second(14.9, 19.9, 14, 0.5).start)

    def test_under_pressure_the_wait_is_one_second_per_granted_job_up_to_the_interval(self):
        v = self.second(25.0, 25.0, 1, 0.4)
        self.assertFalse(v.start)
        self.assertIn("waiting 1 s", v.reason)
        self.assertTrue(self.second(25.0, 25.0, 1, 1.5).start)  # a 1-job grant holds the next ask for 1 s only
        v = self.second(25.0, 25.0, 14, 5.0)
        self.assertFalse(v.start)
        self.assertTrue(v.reason.startswith("a run was admitted 5 s ago; waiting 9 s"), v.reason)
        self.assertTrue(self.second(25.0, 25.0, 14, 15.0).start)
        self.assertIn("waiting 15 s", self.second(25.0, 25.0, 40, 0.0).reason)  # capped at the configured interval

    def test_avg60_alone_above_calm_keeps_the_interval(self):
        self.assertFalse(self.second(5.0, 20.0, 4, 1.0).start)

    def test_without_psi_the_full_interval_applies(self):
        d = tempfile.mkdtemp(dir=self.tmp)
        admit.settle_grant(d, "a", 1000.0, 1)
        r = reading(cores=CORES)
        v, _ = admit.ticketed_decide(r, self.F, DISKS, 2, d=d, key="b", pid=2, now=1005.0)
        self.assertFalse(v.start)
        self.assertIn("waiting 10 s", v.reason)

    def test_own_reask_and_old_format_files_are_ignored(self):
        d = tempfile.mkdtemp(dir=self.tmp)
        admit.settle_grant(d, "a", 1000.0, 14)
        self.assertTrue(admit.ticketed_decide(psi(25.0, 25.0), self.F, DISKS, 8, d=d, key="a", pid=1, now=1001.0)[0].start)
        with open(os.path.join(d, admit.LAST_GRANT_FILE), "w") as f:
            json.dump([1000.0, "a"], f)  # the two-element form of round 2
        self.assertTrue(admit.ticketed_decide(psi(25.0, 25.0), self.F, DISKS, 8, d=d, key="b", pid=2, now=1001.0)[0].start)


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


class UsedCoresTest(Base):
    """with_leases charges a lease its measured cores once the sampler has a reading (issue 106)."""

    def setUp(self):
        super().setUp()
        p = mock.patch.object(admit, "_holder_alive", return_value=True)
        p.start()
        self.addCleanup(p.stop)

    def lease(self, pid, jobs):
        return admit.Lease(pid=pid, start="s", jobs=jobs, repo="r", cwd="/w", time=100.0)

    def committed(self, used, now=1000.0, read=950.0):
        r = reading(build_jobs=0)
        leases = [self.lease(10, 14), self.lease(11, 10), self.lease(12, 6)]
        used = {k: (v, read) for k, v in used.items()}  # read after the grant at t=100
        return admit.with_leases(r, leases, now, ppid_of=lambda p: None, used=used).committed_jobs

    def test_a_reading_from_before_the_grant_is_not_this_leases(self):
        r = reading(build_jobs=0)
        leases = [admit.Lease(pid=10, start="s", jobs=14, repo="r", cwd="/w", time=100.0, asked=150.0)]  # re-asked at t=150, key kept
        old = {"10:s": (0.2, 140.0)}
        self.assertEqual(admit.with_leases(r, leases, 1000.0, ppid_of=lambda p: None, used=old).committed_jobs, 14)
        new = {"10:s": (0.7, 951.0)}
        self.assertEqual(admit.with_leases(r, leases, 1000.0, ppid_of=lambda p: None, used=new).committed_jobs, 1)

    def test_declared_jobs_count_before_a_first_reading(self):
        self.assertEqual(self.committed({}), 30)

    def test_measured_cores_replace_declared_jobs_capped_at_declared(self):
        # 14 declared / 0.4 used -> 0; 10 declared / 0.9 used -> 1; 6 declared / 9 used -> capped at 6
        self.assertEqual(self.committed({"10:s": 0.4, "11:s": 0.9, "12:s": 9.0}), 0 + 1 + 6)

    def test_an_idle_measured_lease_counts_nothing(self):
        # 10 idle -> 0; 11 under half a core -> 0; 12 at 0.6 -> 1 (round, not ceil)
        self.assertEqual(self.committed({"10:s": 0.0, "11:s": 0.49, "12:s": 0.6}), 1)

    def test_a_young_lease_charges_at_least_half_its_declared_jobs(self):
        # age 100 s (< LEASE_RAMP_S): idle ones floor at ceil(declared/2); 12 measured 9 stays capped at 6
        self.assertEqual(self.committed({"10:s": 0.0, "11:s": 0.0, "12:s": 9.0}, now=200.0, read=150.0), 7 + 5 + 6)
        self.assertEqual(self.committed({"10:s": 0.0, "11:s": 0.0, "12:s": 9.0}, now=401.0, read=390.0), 0 + 0 + 6)  # 301 s old: measured only

    def test_an_unread_lease_is_declared_for_the_fresh_interval_and_after_while_its_holder_lives(self):
        r = reading(build_jobs=0)
        leases = [self.lease(10, 14), self.lease(11, 10)]  # granted at t=100
        def at(now):
            used = {"11:s": (3.0, now - 5)}  # the sampler is running and has read 11, not 10
            return admit.with_leases(r, leases, now, ppid_of=lambda p: None, used=used).committed_jobs
        self.assertEqual(at(600.0), 14 + 3)  # alive, unmeasurable: declared
        with mock.patch.object(admit, "_holder_alive", return_value=False):
            self.assertEqual(at(240.0), 14 + 5)  # (11 is young: floor 5) 140 s old, inside the fresh interval (150 s): declared even if gone
            self.assertEqual(at(600.0), 0 + 3)  # gone: nothing

    def test_no_reading_from_anyone_means_the_sampler_is_down_and_all_count_declared(self):
        self.assertEqual(self.committed({}), 30)

    def test_nested_holders_are_charged_once_by_the_sampler_measure(self):
        from stile import promfiles
        P = promfiles
        class Proc:
            def __init__(s, ppid, ticks, cticks=0): s.ppid, s.ticks, s.cticks = ppid, ticks, cticks
        # parent holder 10 runs holder 11 which runs a 300-tick worker; parent has 100 ticks of its own
        snap = {10: Proc(1, 100), 11: Proc(10, 0), 12: Proc(11, 300)}
        self.assertEqual(P.tree_total_ticks(10, snap), 400)
        self.assertEqual(P.tree_total_ticks(10, snap, {11}), 100)
        self.assertEqual(P.tree_total_ticks(11, snap, {10}), 300)


class CliTest(Base):
    """Through `stile admit`: the log records waited_s, a release blocker does not queue, and every start is counted."""

    def setUp(self):
        super().setUp()
        self.m = machine_from_raw(min_raw())
        self.state = os.path.join(self.tmp, "admit")
        self.now = [5000.0]
        for patch in (mock.patch("stile.cli.detect", return_value="wsl"), mock.patch("stile.cli.load", return_value=self.m),
                      mock.patch("stile.admit._admit_dir", return_value=self.state),
                      mock.patch("stile.admit.repo_of", side_effect=lambda cwd: "example-app"),
                      mock.patch("stile.admit.safe_cwd", return_value="/work/example-app.worktrees/x"),
                      mock.patch("stile.admit.caller_cmd", return_value="build.sh"),
                      mock.patch("time.time", side_effect=lambda: self.now[0])):
            patch.start()
            self.addCleanup(patch.stop)

    def admit(self, *argv, **kw):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch("stile.admit.gather", return_value=reading(cores=20, **kw)):
            code = cli.main(["admit", "--json", *argv])
        return code, json.loads(out.getvalue())

    def test_a_refusal_waits_in_line_and_the_log_records_the_wait_and_the_psi(self):
        self.assertEqual(self.admit("--jobs", "12", cpu_some10=45.0, cpu_some60=30.0, mem_full10=0.0)[0], 10)
        self.now[0] += 90
        code, payload = self.admit("--jobs", "12", cpu_some10=45.0, cpu_some60=30.0, mem_full10=0.0)
        self.assertEqual(code, 10)
        self.assertEqual(payload["waited_s"], 90.0)
        self.assertTrue(payload["reason"].startswith("cpu pressure some avg10 45%"), payload["reason"])
        self.now[0] += 10
        code, payload = self.admit("--jobs", "12", cpu_some10=12.0, cpu_some60=20.0, mem_full10=0.0, load1=90.0)
        self.assertEqual(code, 0)
        self.assertEqual(payload["waited_s"], 100.0)
        self.assertEqual(ticket.read_tickets(self.state, self.now[0], lambda pid: True), [])
        rows = [json.loads(x) for x in open(os.path.join(self.state, admit.DECISIONS_FILE))]
        self.assertEqual(rows[0]["cpu_some10"], 45.0)
        self.assertEqual(rows[-1]["waited_s"], 100.0)
        self.assertEqual((rows[-1]["cpu_some10"], rows[-1]["cpu_some60"], rows[-1]["load1"]), (12.0, 20.0, 90.0))

    def test_a_release_blocker_does_not_queue_behind_a_waiter(self):
        self.assertEqual(self.admit("--jobs", "12", cpu_some10=45.0, cpu_some60=30.0)[0], 10)  # a waiter holds a ticket
        code, payload = self.admit("--jobs", "4", "--release-blocker", "main is broken", cpu_some10=45.0, cpu_some60=30.0)
        self.assertEqual(code, 0)
        self.assertTrue(payload["release_blocker"])


if __name__ == "__main__":
    unittest.main()
