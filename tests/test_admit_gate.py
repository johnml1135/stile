"""The admit load gate's queue (issue 35): projection, FIFO head-of-line reservation, age relaxation, ticket expiry,
and a big ask against a stream of small ones."""
import contextlib
import dataclasses
import io
import json
import os
import tempfile
import unittest

from unittest import mock

from stile import admit, cli, ticket
from stile.machine import AdmitFacts, DiskFact
from tests.fixtures import machine_from_raw, min_raw
from tests.test_admit import DISKS, reading

FACTS = AdmitFacts(reserve_mem_gb=6.0, per_job_mem_mb=500, max_jobs=999, load_per_core=2.5, grant_interval_s=0)
CORES = 20  # ceiling 50


class Gate:
    """A machine whose outside load is `outside` and whose granted jobs show in load1 `lag` seconds after the grant."""

    def __init__(self, test, outside=30.0, alive=lambda pid: True, hold=1e9):
        self.hold = hold
        self.d = tempfile.mkdtemp(dir=test.tmp)
        self.outside = outside
        self.now = 1000.0
        self.granted = []  # (time, jobs)
        self.alive = alive

    def load1(self):
        return self.outside + sum(j for t, j in self.granted if ticket.LOAD_LAG_S <= self.now - t < self.hold)

    def ask(self, key, jobs, pid=1):
        r = reading(load1=self.load1(), cores=CORES)
        from unittest import mock
        with mock.patch.object(admit, "_pid_alive", self.alive):
            v, waited = admit.ticketed_decide(r, FACTS, DISKS, jobs, d=self.d, key=key, pid=pid, now=self.now)
        if v.start:
            admit.settle_grant(self.d, key, self.now, jobs)
            self.granted.append((self.now, jobs))
        return v, waited

    def tickets(self):
        from unittest import mock
        with mock.patch.object(admit, "_pid_alive", self.alive):
            return ticket.read_tickets(self.d, self.now, self.alive)


class Base(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.tmp = self._t.name
        self.addCleanup(self._t.cleanup)


class ProjectionTest(Base):
    def test_a_grant_counts_until_it_shows_in_load1(self):
        g = Gate(self, outside=32)
        self.assertTrue(g.ask("a", 10)[0].start)  # 32 + 10 <= 50
        v, _ = g.ask("b", 10)  # load1 still 32; the grant is not in it yet: 32 + 10 unshown + 10 > 50
        self.assertFalse(v.start)
        self.assertIn("needs load <= 40", v.reason)
        self.assertIn("granted, not shown yet", v.reason)
        g.now += 30  # half faded: 32 + 5 unshown + 10 = 47 <= 50
        self.assertTrue(g.ask("b", 10)[0].start)

    def test_unshown_fades_linearly_to_nothing_at_the_lag(self):
        self.assertAlmostEqual(ticket.unshown_jobs([(100.0, 10)], 100.0), 10.0)
        self.assertAlmostEqual(ticket.unshown_jobs([(100.0, 10)], 130.0), 5.0)
        self.assertEqual(ticket.unshown_jobs([(100.0, 10)], 160.0), 0.0)
        self.assertEqual(ticket.unshown_jobs([(100.0, 10)], 99.0), 0.0)

    def test_after_the_lag_the_grant_is_in_load1_and_counted_once(self):
        g = Gate(self, outside=30)
        g.ask("a", 10)
        g.now += 61
        self.assertEqual(g.load1(), 40)
        v, _ = g.ask("b", 10)  # 40 + 0 + 10 <= 50
        self.assertTrue(v.start)

    def test_reason_says_what_it_needs(self):
        g = Gate(self, outside=45)
        v, _ = g.ask("big", 12)
        self.assertFalse(v.start)
        self.assertTrue(v.reason.startswith("load 45 > 38: needs load <= 38"), v.reason)


class QueueTest(Base):
    def test_a_newcomer_leaves_room_for_the_oldest_waiter(self):
        g = Gate(self, outside=40)
        self.assertFalse(g.ask("big", 12)[0].start)  # needs <= 38: ticket
        g.now += 1
        v, _ = g.ask("small", 2)  # 40 + 2 fits alone, not with the 12 held: 40 + 14 > 50
        self.assertFalse(v.start)
        self.assertIn("12 held for an older waiter", v.reason)
        g.outside, g.now = 37, g.now + 1
        self.assertFalse(g.ask("small", 2)[0].start)  # 37 + 14 = 51: still no room beside the head
        self.assertTrue(g.ask("big", 12)[0].start)  # 37 + 12 = 49: the older waiter goes first

    def test_fits_with_the_head_added_passes(self):
        g = Gate(self, outside=45)
        self.assertFalse(g.ask("big", 12)[0].start)
        g.outside = 30
        v, _ = g.ask("small", 2)  # 30 + 12 + 2 = 44 <= 50: both fit, the small one need not wait for the head
        self.assertTrue(v.start)

    def stream(self, queue: bool):
        """Seconds until a 12-job ask starts against a 2-job ask every 10 s, each held 120 s, outside load 30 (ceiling 50,
        so 2-job asks alone can keep the load near 48 where the 12 never fits); None when it did not start in 15 min."""
        g = Gate(self, outside=30, hold=120)
        asked_big = None
        for i in range(90):
            g.now += 10
            if g.now - 1000 >= 200:  # the stream has filled the machine; now the big ask arrives
                asked_big = asked_big or g.now
                if queue:
                    if g.ask("big", 12)[0].start:
                        return g.now - asked_big
                else:
                    r = dataclasses.replace(reading(load1=g.load1(), cores=CORES),
                                            projected_load=g.load1() + ticket.unshown_jobs([(t, j) for t, j in g.granted], g.now))
                    if admit.decide(r, FACTS, DISKS, 12, load_room=12).start:
                        return g.now - asked_big
            if queue:
                g.ask(f"s{i}", 2)
            else:
                r = reading(load1=g.load1(), cores=CORES)
                r = dataclasses.replace(r, projected_load=g.load1() + ticket.unshown_jobs(g.granted, g.now))
                if admit.decide(r, FACTS, DISKS, 2, load_room=2).start:
                    g.granted.append((g.now, 2))
        return None

    def test_a_12_job_ask_is_not_starved_by_a_stream_of_2_job_grants(self):
        waited = self.stream(queue=True)
        self.assertIsNotNone(waited, "the 12-job ask never started")
        self.assertLess(waited, ticket.WAIT_RELAX_S)  # it starts on the reservation, before the age relaxation

    def test_without_the_queue_the_stream_keeps_the_big_ask_out(self):
        self.assertIsNone(self.stream(queue=False))


class RelaxTest(Base):
    def test_the_head_is_judged_by_todays_rule_after_waiting(self):
        g = Gate(self, outside=50)  # 12 needs <= 38; 50 <= 50 is today's rule
        self.assertFalse(g.ask("big", 12)[0].start)
        g.now += ticket.WAIT_RELAX_S - 1
        self.assertFalse(g.ask("big", 12)[0].start)
        g.now += 2
        v, waited = g.ask("big", 12)
        self.assertTrue(v.start)
        self.assertGreaterEqual(waited, ticket.WAIT_RELAX_S)

    def test_relaxation_ramps_the_asks_own_jobs_down(self):
        g = Gate(self, outside=44)  # 12 jobs: needs <= 38 at first, <= 44 after half the wait
        self.assertFalse(g.ask("big", 12)[0].start)
        g.now += ticket.WAIT_RELAX_S / 2 - 1
        self.assertFalse(g.ask("big", 12)[0].start)
        g.now += 2
        self.assertTrue(g.ask("big", 12)[0].start)

    def test_relaxed_head_still_waits_when_load_is_over_the_ceiling(self):
        g = Gate(self, outside=60)
        g.ask("big", 12)
        g.now += ticket.WAIT_RELAX_S + 10
        self.assertFalse(g.ask("big", 12)[0].start)

    def test_the_log_gets_the_wait(self):
        g = Gate(self, outside=48)
        g.ask("big", 12)
        g.now += 100
        _, waited = g.ask("big", 12)
        self.assertAlmostEqual(waited, 100.0)


class ExpiryTest(Base):
    def test_a_ticket_whose_process_died_is_dropped_after_the_grace(self):
        g = Gate(self, outside=48, alive=lambda pid: False)
        self.assertFalse(g.ask("big", 12, pid=99)[0].start)
        g.now += ticket.TICKET_GRACE_S - 1
        self.assertEqual(len(g.tickets()), 1)  # a fresh shell per poll: not seen again yet, still held
        g.now += 2
        self.assertEqual(g.tickets(), [])
        self.assertEqual(os.listdir(g.d).count(f"{ticket.TICKET_PREFIX}big.json"), 0)

    def test_a_dead_head_does_not_hold_others_up(self):
        procs = {99: True, 1: True}
        g = Gate(self, outside=40, alive=lambda pid: procs.get(pid, False))
        g.ask("big", 12, pid=99)
        procs[99] = False
        g.now += ticket.TICKET_GRACE_S + 1
        v, _ = g.ask("small", 2, pid=1)
        self.assertTrue(v.start)

    def test_a_live_pid_that_stopped_asking_expires_at_the_ttl(self):
        g = Gate(self, outside=48)
        g.ask("big", 12, pid=99)
        g.now += ticket.TICKET_TTL_S - 1
        self.assertEqual(len(g.tickets()), 1)
        g.now += 2
        self.assertEqual(g.tickets(), [])

    def test_asking_again_keeps_the_arrival_time(self):
        g = Gate(self, outside=48)
        g.ask("big", 12)
        g.now += 30
        g.ask("big", 12)
        self.assertEqual(g.tickets()[0].time, 1000.0)
        self.assertEqual(g.tickets()[0].seen, 1030.0)

    def test_a_grant_drops_the_ticket(self):
        g = Gate(self, outside=48)
        g.ask("big", 12)
        g.outside = 10
        self.assertTrue(g.ask("big", 12)[0].start)
        self.assertEqual(g.tickets(), [])

    def test_a_memory_refusal_gives_up_the_place_in_line(self):
        g = Gate(self, outside=48)
        g.ask("big", 12)
        r = reading(load1=10.0, cores=CORES, mem_available_gb=1.0)
        v, _ = admit.ticketed_decide(r, FACTS, DISKS, 12, d=g.d, key="big", pid=1, now=g.now)
        self.assertFalse(v.start)
        self.assertEqual(g.tickets(), [])


class DecideLoadRoomTest(Base):
    def test_no_room_given_is_todays_rule(self):
        v = admit.decide(reading(load1=50.0, cores=CORES), FACTS, DISKS, 12)
        self.assertTrue(v.start)
        v = admit.decide(reading(load1=50.5, cores=CORES), FACTS, DISKS, 1)
        self.assertEqual(v.reason, "load 50.5 > 2.5 x 20 cores = 50")


class ClockAndFailureTest(Base):
    def test_a_clock_stepped_back_does_not_inflate_the_asks_jobs(self):
        t = ticket.Ticket("k", 1, 12, time=5000.0, seen=5000.0)  # first refused an hour "in the future"
        self.assertEqual(ticket.load_room(12, t, None, 1400.0), 12)  # age clamps to 0: its own jobs, never more
        self.assertEqual(ticket.load_room(2, None, t, 1400.0), 2)  # a future-dated head reserves nothing

    def test_the_ramp_stays_between_the_floor_and_the_jobs(self):
        t = ticket.Ticket("k", 1, 12, time=1000.0, seen=1000.0)
        for now in (-1e6, 900.0, 1000.0, 1150.0, 1300.0, 1e9):
            self.assertTrue(0 <= ticket.load_room(12, t, None, now) <= 12, now)

    def test_any_failure_inside_the_queue_falls_back_to_todays_rule_and_is_logged(self):
        g = Gate(self, outside=30)
        r = reading(load1=30.0, cores=CORES)
        with mock.patch.object(ticket, "read_tickets", side_effect=OverflowError("boom")):
            v, waited = admit.ticketed_decide(r, FACTS, DISKS, 12, d=g.d, key="k", pid=1, now=g.now)
        self.assertTrue(v.start)  # 30 <= 50: today's rule, which ignores the jobs asked
        self.assertEqual(waited, 0.0)
        rows = [json.loads(x) for x in open(os.path.join(g.d, admit.QUEUE_ERRORS_FILE))]
        self.assertIn("OverflowError", rows[0]["error"])
        r = reading(load1=51.0, cores=CORES)
        with mock.patch.object(ticket, "read_tickets", side_effect=KeyError("x")):
            self.assertFalse(admit.ticketed_decide(r, FACTS, DISKS, 1, d=g.d, key="k", pid=1, now=g.now)[0].start)

    def test_a_stuck_queue_lock_times_out_into_todays_rule(self):
        import fcntl
        g = Gate(self, outside=30)
        with open(os.path.join(g.d, "wait.lock"), "a+b") as f, mock.patch.object(admit, "QUEUE_LOCK_S", 0.2):
            fcntl.flock(f, fcntl.LOCK_EX)
            v, _ = admit.ticketed_decide(reading(load1=30.0, cores=CORES), FACTS, DISKS, 2, d=g.d, key="k", pid=1, now=g.now)
            fcntl.flock(f, fcntl.LOCK_UN)
        self.assertTrue(v.start)

    def test_release_blocker_and_seed_asks_never_hold_a_ticket(self):
        g = Gate(self, outside=60)
        for kind in ("release-blocker", "seed"):
            v, _ = admit.ticketed_decide(reading(load1=60.0, cores=CORES), FACTS, DISKS, 4, d=g.d, key=kind, pid=1, now=g.now, kind=kind)
            self.assertFalse(v.start)
        self.assertEqual(g.tickets(), [])
        self.assertFalse(g.ask("plain", 4)[0].start)
        self.assertEqual([t.key for t in g.tickets()], ["plain"])

    def test_the_key_includes_the_calling_process(self):
        self.assertNotEqual(admit.ask_key("/w", "build.sh", 4, 100), admit.ask_key("/w", "build.sh", 4, 101))
        self.assertEqual(admit.ask_key("/w", "build.sh", 4, 100), admit.ask_key("/w", "build.sh", 4, 100))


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

    def test_a_refusal_waits_in_line_and_the_log_records_the_wait(self):
        self.assertEqual(self.admit("--jobs", "12", load1=45.0)[0], 10)
        self.now[0] += 90
        code, payload = self.admit("--jobs", "12", load1=45.0)
        self.assertEqual(code, 10)
        self.assertEqual(payload["waited_s"], 90.0)
        self.assertIn("needs load <= 41.6", payload["reason"])  # 38 at first, rising as the ask ages
        self.now[0] += 10
        code, payload = self.admit("--jobs", "12", load1=30.0)
        self.assertEqual(code, 0)
        self.assertEqual(payload["waited_s"], 100.0)
        self.assertEqual(ticket.read_tickets(self.state, self.now[0], lambda pid: True), [])
        last = [json.loads(x) for x in open(os.path.join(self.state, admit.DECISIONS_FILE))][-1]
        self.assertEqual(last["waited_s"], 100.0)
        self.assertEqual(last["projected_load"], 30.0)

    def test_a_start_counts_toward_the_projection_for_the_next_ask(self):
        self.assertEqual(self.admit("--jobs", "10", load1=35.0)[0], 0)
        code, payload = self.admit("--jobs", "9", load1=35.0)  # a different ask: 35 + 10 unshown + 9 > 50
        self.assertEqual(code, 10)
        self.assertIn("granted, not shown yet", payload["reason"])

    def test_a_release_blocker_does_not_queue_behind_a_waiter_but_is_counted(self):
        self.assertEqual(self.admit("--jobs", "12", load1=45.0)[0], 10)  # a waiter holds a ticket
        code, payload = self.admit("--jobs", "4", "--release-blocker", "main is broken", load1=45.0)
        self.assertEqual(code, 0)
        self.assertTrue(payload["release_blocker"])
        self.assertEqual(sum(j for _, j, _ in ticket.read_grants(self.state, self.now[0])), 4)


if __name__ == "__main__":
    unittest.main()
