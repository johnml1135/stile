import contextlib
import dataclasses
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from stile import admit, cli, ticket
from stile.admit import AdmitReaders, AdmitReading
from stile.errors import Usage
from stile.machine import AdmitFacts, DiskFact
from tests.fixtures import posix_only, machine_from_raw, min_raw

FACTS = AdmitFacts(reserve_mem_gb=6.0, load_per_core=2.5)
DISKS = (DiskFact("root", "/", warn_gb=75, block_gb=25),)


def reading(**kw):
    base = dict(mem_available_gb=40.0, mem_total_gb=64.0, load1=1.0, cores=8,
                disks_free_gb={"root": 200.0}, readonly_root=False, cpu_some10=5.0, cpu_some60=5.0, mem_full10=0.0)
    base.update(kw)
    return AdmitReading(**base)


def run_admit(m, rd, *, urgent=False, cmd="bash a.sh", argv0="build.sh", **kw):
    """One admission ask as `stile run --class` makes it (admit.request); returns (exit code, payload). Askers differ by cmd."""
    with mock.patch("stile.admit.gather", return_value=rd):
        p = admit.request(m, "wsl", key=f"k:{cmd}", pid=os.getpid(), urgent=urgent, argv0=argv0, cmd=cmd, **kw)
    return p["_exit"], p


class DecideTest(unittest.TestCase):
    def decide(self, facts=FACTS, **kw):
        return admit.decide(reading(**kw), facts, DISKS)

    def test_healthy_starts(self):
        v = self.decide()
        self.assertTrue(v.start)
        self.assertEqual(v.reason, "ok")

    def test_rule_1_readonly_root(self):
        v = self.decide(readonly_root=True, mem_available_gb=0.0, disks_free_gb={"root": 1.0})
        self.assertFalse(v.start)
        self.assertIn("read-only", v.reason)

    def test_rule_2_disk_at_block(self):
        v = self.decide(disks_free_gb={"root": 25.0}, mem_available_gb=0.0)
        self.assertFalse(v.start)
        self.assertIn("root", v.reason)
        self.assertIn("25", v.reason)

    def test_rule_3_memory(self):
        self.assertTrue(self.decide(mem_available_gb=6.0).start)
        v = self.decide(mem_available_gb=5.9)
        self.assertFalse(v.start)
        self.assertIn("memory", v.reason)


    def test_memory_refusal_names_the_resource_and_the_numbers(self):
        v = self.decide(mem_available_gb=4.1)
        self.assertEqual(v.reason, "memory 4.1 GB free < 6 GB reserve")

    def test_load_does_not_gate(self):
        self.assertTrue(self.decide(load1=500.0).start)  # load is only logged; pressure is the CPU signal

    def test_no_pressure_means_memory_and_disk_only(self):
        self.assertTrue(self.decide(cpu_some10=None, cpu_some60=None).start)

    def test_urgent_gets_the_higher_pressure_limits(self):
        kw = dict(cpu_some10=60.0, cpu_some60=60.0)
        self.assertFalse(self.decide(**kw).start)
        self.assertTrue(admit.decide(reading(**kw), FACTS, DISKS, True).start)
        self.assertFalse(admit.decide(reading(cpu_some10=85.0, cpu_some60=60.0), FACTS, DISKS, True).start)

    def test_warn_disk_starts_with_reason(self):
        v = self.decide(disks_free_gb={"root": 60.0})
        self.assertTrue(v.start)
        self.assertTrue(v.reason.startswith("disk root"), v.reason)
        self.assertIn("60", v.reason)

    def test_unknown_disk_is_skipped(self):
        self.assertTrue(self.decide(disks_free_gb={"root": None}).start)


class GatherTest(unittest.TestCase):
    def readers(self, **kw):
        base = dict(meminfo=lambda: (30.0, 64.0), loadavg=lambda: 0.5,
                    disk_usage=lambda path: {"/": 111.0}.get(path),
                    mounts=lambda: True)
        base.update(kw)
        return AdmitReaders(**base)

    def test_wsl_gathers_through_readers(self):
        m = machine_from_raw(min_raw())
        m = dataclasses.replace(m, placements={**m.placements, "wsl": dataclasses.replace(
            m.placements["wsl"], disks=DISKS)})
        r = admit.gather(m, "wsl", readers=self.readers())
        self.assertEqual((r.mem_available_gb, r.mem_total_gb, r.load1), (30.0, 64.0, 0.5))
        self.assertEqual(r.disks_free_gb, {"root": 111.0})
        self.assertTrue(r.readonly_root)
        self.assertGreaterEqual(r.cores, 1)

    def test_windows_has_no_load_and_ignores_the_root_mount(self):
        m = machine_from_raw(min_raw())
        m = dataclasses.replace(m, placements={**m.placements, "windows": dataclasses.replace(
            m.placements["windows"], disks=())})
        r = admit.gather(m, "windows", readers=self.readers(loadavg=lambda: None))
        self.assertIsNone(r.load1)
        self.assertFalse(r.readonly_root)

    @unittest.skipUnless(hasattr(os, "statvfs"), "statvfs is POSIX")
    def test_cwd_readonly_reads_the_working_directorys_filesystem(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertFalse(admit.cwd_readonly(d))
        flags = type("V", (), {"f_flag": os.ST_RDONLY})()
        with mock.patch("os.statvfs", lambda p: flags):
            self.assertTrue(admit.cwd_readonly("/anywhere"))

    def test_parse_meminfo_and_mounts(self):
        gb = admit.parse_meminfo("MemTotal:  8388608 kB\nMemFree: 1 kB\nMemAvailable:  4194304 kB\n")
        self.assertEqual(gb, (4.0, 8.0))
        self.assertTrue(admit.root_readonly("/dev/sda / ext4 ro,relatime 0 0\nproc /proc proc rw 0 0\n"))
        self.assertFalse(admit.root_readonly("/dev/sda / ext4 rw,relatime 0 0\n/dev/x /data ext4 ro 0 0\n"))


class NoPsiAndUrgentTest(unittest.TestCase):
    def setUp(self):
        self.m = machine_from_raw(min_raw())
        self.state = tempfile.TemporaryDirectory()
        self.addCleanup(self.state.cleanup)
        p = mock.patch("stile.admit._admit_dir", return_value=self.state.name)
        p.start()
        self.addCleanup(p.stop)

    NOPSI = dict(cpu_some10=None, cpu_some60=None, mem_full10=None)

    def test_wsl_without_psi_refuses_normal_naming_doctor(self):
        code, payload = run_admit(self.m, reading(**self.NOPSI))
        self.assertEqual((code, payload["start"], payload["reason"]), (10, False, admit.NO_PSI))
        self.assertIn("stile doctor", payload["reason"])
        self.assertIn("D-X11", payload["reason"])

    def test_wsl_without_psi_lets_urgent_pass_with_a_warning(self):
        code, payload = run_admit(self.m, reading(**self.NOPSI), urgent=True)
        self.assertEqual((code, payload["start"]), (0, True))
        self.assertIn("D-X11", payload["warning"])

    def test_wsl_without_psi_refuses_the_background_floors(self):
        v = admit.admit_floors(self.m, "wsl", reading=reading(**self.NOPSI))
        self.assertEqual((v.start, v.reason), (False, admit.NO_PSI))

    def test_windows_without_psi_is_not_refused(self):
        self.assertFalse(admit.lacks_psi("windows", reading(**self.NOPSI)))
        self.assertTrue(admit.decide(reading(**self.NOPSI), FACTS, DISKS).start)

    def test_urgent_wins_over_a_waiting_normal_and_a_recent_grant(self):
        rd = reading(cpu_some10=30.0, cpu_some60=30.0, since_grant_s=5.0)  # between calm and the normal gate, grant 5 s ago
        facts_ok = machine_from_raw(min_raw())
        code, _ = run_admit(facts_ok, rd, cmd="normal-1")  # a normal asks first and waits (interval or queue)
        self.assertEqual(code, 10)
        code, payload = run_admit(facts_ok, rd, urgent=True, cmd="release")
        self.assertEqual((code, payload["start"]), (0, True))

    def test_urgent_still_obeys_the_memory_floor(self):
        code, _ = run_admit(self.m, reading(mem_available_gb=1.0), urgent=True)
        self.assertEqual(code, 10)


class RequestTest(unittest.TestCase):
    def setUp(self):
        self.m = machine_from_raw(min_raw())
        self.state = tempfile.TemporaryDirectory()
        self.addCleanup(self.state.cleanup)
        p = mock.patch("stile.admit._admit_dir", return_value=self.state.name)
        p.start()
        self.addCleanup(p.stop)

    def test_exit_10_when_not_starting(self):
        code, payload = run_admit(self.m, reading(readonly_root=True))
        self.assertEqual(code, 10)
        self.assertFalse(payload["start"])
        self.assertIn("reading", payload)

    def test_exit_0_when_starting(self):
        code, payload = run_admit(self.m, reading())
        self.assertEqual((code, payload["start"]), (0, True))

    def test_stile_admit_is_not_a_command(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch("stile.cli.detect", return_value="wsl"), mock.patch("stile.cli.load", return_value=self.m):
            code = cli.main(["admit", "--json"])
        self.assertNotIn(code, (0, 10))

    def test_a_start_names_no_job_count_and_the_reading_has_none(self):
        _, payload = run_admit(self.m, reading())
        self.assertFalse([k for k in payload["reading"] if "job" in k or "lease" in k])

    def test_urgent_passes_where_normal_waits(self):
        kw = dict(cpu_some10=60.0, cpu_some60=60.0)
        self.assertEqual(run_admit(self.m, reading(**kw))[0], 10)
        self.assertEqual(run_admit(self.m, reading(**kw), urgent=True, cmd="bash b.sh")[0], 0)


class IntervalTest(unittest.TestCase):
    def test_the_default_interval_stays_15_s(self):
        self.assertEqual(machine_from_raw(min_raw()).placements["wsl"].admit.grant_interval_s, 15.0)


class DecisionLogTest(unittest.TestCase):
    def setUp(self):
        self.m = machine_from_raw(min_raw())
        self.state = tempfile.TemporaryDirectory()
        self.addCleanup(self.state.cleanup)
        for patch in (mock.patch("stile.cli.detect", return_value="wsl"),
                      mock.patch("stile.cli.load", return_value=self.m),
                      mock.patch("stile.admit._admit_dir", return_value=self.state.name)):
            patch.start()
            self.addCleanup(patch.stop)

    def run_main(self, *argv, **kw):
        return run_admit(self.m, reading(**kw))[0]

    def lines(self):
        with open(os.path.join(self.state.name, admit.DECISIONS_FILE), encoding="utf-8") as f:
            return [json.loads(x) for x in f]

    def test_a_grant_and_a_refusal_are_each_logged_with_the_numbers(self):
        self.assertEqual(self.run_main(load1=3.0, load5=2.0, load15=1.0), 0)
        self.assertEqual(self.run_main(load1=3.0, load5=2.5, load15=1.5, mem_available_gb=4.1), 10)
        (ok,) = self.lines()  # the refusal is still being counted for its caller
        (no,) = admit.pending_entries(self.state.name)
        self.assertEqual((ok["start"], ok["reason"], ok["kind"]), (True, "ok", "plain"))
        self.assertEqual((ok["load1"], ok["load5"], ok["load15"]), (3.0, 2.0, 1.0))
        self.assertNotIn("jobs", ok)
        self.assertEqual((ok["argv0"], ok["placement"], ok["cwd"]), ("build.sh", "wsl", os.getcwd()))
        self.assertEqual(ok["mem_available_gb"], 40.0)
        self.assertEqual(ok["disks_free_gb"], {"root": 200.0})
        self.assertIn("time", ok)
        self.assertFalse(no["start"])
        self.assertIn("memory", no["reason"])

    def test_admit_from_a_deleted_directory_still_grants_and_logs_a_question_mark(self):
        with mock.patch("os.getcwd", side_effect=FileNotFoundError("gone")):  # Windows cannot delete a process's cwd
            self.assertEqual(self.run_main(), 0)
        (row,) = self.lines()
        self.assertEqual(row["cwd"], "?")

    @unittest.skipIf(os.name == "nt", "Windows will not delete a directory a process is in")
    def test_admit_from_a_really_deleted_directory_still_grants(self):
        gone = tempfile.mkdtemp()
        old = os.getcwd()
        os.chdir(gone)
        os.rmdir(gone)
        try:
            self.assertEqual(self.run_main(), 0)
            (row,) = self.lines()
        finally:
            os.chdir(old)
        self.assertEqual(row["cwd"], "?")

    def test_repeated_refusals_of_one_caller_are_one_row_with_a_count_flushed_on_the_grant(self):
        for _ in range(5):
            self.assertEqual(self.run_main(mem_available_gb=4.1), 10)
        self.assertFalse(os.path.exists(os.path.join(self.state.name, admit.DECISIONS_FILE)))
        (pend,) = admit.pending_entries(self.state.name)
        self.assertEqual(pend["count"], 5)
        self.assertLessEqual(pend["time"], pend["last_time"])
        self.assertEqual(self.run_main(), 0)
        no, ok = self.lines()
        self.assertEqual((no["count"], no["start"], ok["start"]), (5, False, True))
        self.assertEqual(admit.pending_entries(self.state.name), [])

    def test_another_reason_or_another_caller_starts_a_new_row(self):
        self.run_main(mem_available_gb=4.1)
        self.run_main(mem_available_gb=4.1)
        self.run_main(readonly_root=True)  # another reason flushes the first run
        (first,) = self.lines()
        self.assertEqual(first["count"], 2)
        (second,) = admit.pending_entries(self.state.name)
        self.assertEqual(second["count"], 1)

    def test_a_quiet_run_is_flushed_by_the_next_admit(self):
        entry = {"time": 1.0, "last_time": 5.0, "count": 9, "start": False, "reason": "x"}
        with open(os.path.join(self.state.name, "refusals.4242.json"), "w") as f:
            json.dump({"entry": entry}, f)
        self.run_main()  # last refusal at time 5.0: long past the idle window
        rows = self.lines()
        self.assertEqual([r.get("count") for r in rows], [9, None])
        self.assertFalse(os.path.exists(os.path.join(self.state.name, "refusals.4242.json")))

    def entry(self, **kw):
        base = {"time": time.time(), "cwd": "/w", "caller_cmd": "bash poll.sh", "start": False, "reason": "load 60 > 50",
                "placement": "wsl"}
        return dict(base, **kw)

    def test_50_refusals_from_50_fresh_shells_collapse_to_one_row(self):
        if True:
            for shell in range(1000, 1050):  # each poll runs in a new subshell: a new parent pid
                with mock.patch("os.getppid", return_value=shell):
                    self.assertEqual(self.run_main(mem_available_gb=4.1), 10)
            self.assertEqual(self.run_main(), 0)
        no, ok = self.lines()
        self.assertEqual((no["count"], no["caller_pid"], no["caller_cmd"]), (50, 1000, "bash a.sh"))
        self.assertTrue(ok["start"])

    def test_another_command_or_directory_is_another_run(self):
        for kw in ({}, {"caller_cmd": "bash other.sh"}, {"cwd": "/v"}):
            admit.record_decision(self.state.name, self.entry(**kw))
        self.assertEqual(len(admit.pending_entries(self.state.name)), 3)

    def test_parallel_admits_lose_no_count_and_flush_a_run_once(self):
        import threading
        d = self.state.name
        admit.record_decision(d, self.entry())
        old = self.entry(time=1.0)  # a quiet run for another asker, swept by everyone at once
        old["cwd"] = "/old"
        admit.record_decision(d, old)

        def hammer():
            for _ in range(40):
                admit.record_decision(d, self.entry())
        ts = [threading.Thread(target=hammer) for _ in range(8)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        (run,) = [e for e in admit.pending_entries(d) if e["cwd"] == "/w"]
        self.assertEqual(run["count"], 1 + 8 * 40)
        admit.record_decision(d, self.entry(start=True, reason="ok"))
        rows = self.lines()
        self.assertEqual(sorted((r["cwd"], r["count"]) for r in rows if not r["start"]), [("/old", 1), ("/w", 321)])
        self.assertEqual(len(rows), 3)  # each run once, plus the grant

    def test_a_day_of_polling_fits_the_cap(self):
        # 24 h of 5 s polls by a few waiters is a few rows, not 17,000 per waiter
        for _ in range(200):
            self.run_main(mem_available_gb=4.1)
        self.run_main()
        self.assertEqual(len(self.lines()), 2)


    def test_an_unwritable_log_does_not_stop_the_admit(self):
        with mock.patch("stile.jsonlog.os.makedirs", side_effect=OSError("read-only")):
            self.assertEqual(self.run_main(), 0)

    def test_the_log_rotates_at_its_size_cap(self):
        from stile import jsonlog
        path = os.path.join(self.state.name, "x.jsonl")
        for i in range(10):
            jsonlog.append(path, {"i": i, "pad": "x" * 100}, max_bytes=300, keep=3)
        self.assertEqual(sorted(n for n in os.listdir(self.state.name)), ["x.jsonl", "x.jsonl.1", "x.jsonl.2"])
        seen = [d["i"] for d in jsonlog.read(path, keep=3)]
        self.assertEqual(seen, sorted(seen))
        self.assertEqual(seen[-1], 9)
        self.assertLess(len(seen), 10)  # the oldest were dropped


class MiscTest(unittest.TestCase):
    def setUp(self):
        self.m = machine_from_raw(min_raw())
        self.real = admit.repo_of

    def test_scan_deferral_is_a_load_above_the_admit_limit(self):
        limit = FACTS.load_per_core * (os.cpu_count() or 1)
        self.assertIsNone(admit.scan_deferral(self.m, "wsl", load1=limit))
        self.assertIn("above the admit load limit", admit.scan_deferral(self.m, "wsl", load1=limit + 0.5))
        with mock.patch("stile.admit.default_readers", return_value=mock.Mock(loadavg=lambda: None)):
            self.assertIsNone(admit.scan_deferral(self.m, "wsl"))  # load unknown: not a reason to wait

    def test_repo_of_resolves_toplevel_and_worktrees(self):
        with tempfile.TemporaryDirectory() as d:
            repo = os.path.join(d, "ExampleApp")
            wt = os.path.join(d, "ExampleApp.worktrees", "feat")
            os.makedirs(os.path.join(repo, "sub"))
            os.makedirs(wt)
            import subprocess
            subprocess.run(["git", "init", "-q", repo], check=True)
            subprocess.run(["git", "init", "-q", wt], check=True)
            self.assertEqual(self.real(os.path.join(repo, "sub")), "ExampleApp")
            self.assertEqual(self.real(wt), "ExampleApp")


class GrantIntervalTest(unittest.TestCase):
    """The grant interval and the queue's lock, with a fake clock. cores=8 (limit 20 load), grant interval 15 s."""
    def setUp(self):
        self.m = machine_from_raw(min_raw())
        self.state = tempfile.TemporaryDirectory()
        self.addCleanup(self.state.cleanup)
        self.clock = [1000.0]
        self.cmd = ["bash a.sh"]
        for patch in (mock.patch("stile.cli.detect", return_value="wsl"),
                      mock.patch("stile.cli.load", return_value=self.m),
                      mock.patch("stile.admit._admit_dir", return_value=self.state.name),
                      mock.patch("stile.admit.repo_of", side_effect=lambda cwd: "example-app"),
                      mock.patch("stile.admit._pid_alive", return_value=True),
                      mock.patch("time.time", side_effect=lambda: self.clock[0])):
            patch.start()
            self.addCleanup(patch.stop)

    def run_main(self, *argv, **kw):
        kw = {"cpu_some10": 20.0, "cpu_some60": 25.0, **kw}  # between calm and the gate: the grant interval applies
        return run_admit(self.m, reading(**kw), cmd=self.cmd[0])

    def other_asker(self):
        self.cmd[0] = "bash b.sh"

    def test_lock_timeout_is_a_wait_not_a_crash(self):
        with mock.patch("stile.admit._state_lock", side_effect=admit.LockBusy("timeout")):
            code, payload = self.run_main()
        self.assertEqual(code, 10)
        self.assertFalse(payload["start"])

    def test_burst_interval_refuses_a_second_admit_on_the_same_snapshot(self):
        self.assertEqual(self.run_main()[0], 0)
        self.clock[0] += 5
        self.other_asker()
        code, payload = self.run_main()
        self.assertEqual(code, 10)
        self.assertIn("admitted 5 s ago", payload["reason"])
        self.clock[0] += 56  # 61 s after the first grant
        self.assertEqual(self.run_main()[0], 0)

    def test_the_same_asker_is_not_held_by_its_own_grant(self):
        for _ in range(3):
            self.assertEqual(self.run_main()[0], 0)
            self.clock[0] += 1

    def test_calm_pressure_has_no_interval_and_a_busy_one_has_the_whole_interval(self):
        self.assertEqual(self.run_main(cpu_some10=5.0, cpu_some60=5.0)[0], 0)
        self.clock[0] += 1
        self.other_asker()
        self.assertEqual(self.run_main(cpu_some10=5.0, cpu_some60=5.0)[0], 0)  # calm: no wait
        self.clock[0] += 1
        self.cmd[0] = "bash c.sh"
        code, payload = self.run_main(cpu_some10=30.0, cpu_some60=30.0)  # not calm, under the gate: the interval
        self.assertEqual(code, 10)
        self.assertIn("admitted", payload["reason"])
        self.clock[0] += 15
        self.assertEqual(self.run_main(cpu_some10=30.0, cpu_some60=30.0)[0], 0)



class QueueTest(unittest.TestCase):
    """The queue without sizes: below calm grant; between calm and the gate oldest first, one grant per interval; above wait."""
    def setUp(self):
        self.state = tempfile.TemporaryDirectory()
        self.addCleanup(self.state.cleanup)
        self.d = self.state.name

    def ask(self, key, now, **kw):
        v, waited = admit.ticketed_decide(reading(load1=None, **kw), FACTS, DISKS, d=self.d, key=key, pid=os.getpid(), now=now)
        if v.start:
            admit.settle_grant(self.d, key, now)
        return v, waited

    BUSY = dict(cpu_some10=30.0, cpu_some60=30.0)  # between calm (15 / 20) and the gate (40 / 50)

    def test_below_calm_everyone_is_granted_with_no_ticket(self):
        for i, now in enumerate((0.0, 0.5, 1.0)):
            self.assertTrue(self.ask(f"k{i}", now, cpu_some10=5.0, cpu_some60=5.0)[0].start)
        self.assertEqual(ticket.read_tickets(self.d, 2.0, lambda pid: True), [])

    def test_above_the_gate_all_wait_and_take_a_ticket(self):
        v, _ = self.ask("a", 0.0, cpu_some10=45.0, cpu_some60=45.0)
        self.assertFalse(v.start)
        self.assertTrue(v.reason.startswith("cpu pressure"))
        (t,) = ticket.read_tickets(self.d, 1.0, lambda pid: True)
        self.assertEqual((t.key, t.why), ("a", ticket.WHY_CPU))

    def test_between_calm_and_the_gate_the_oldest_ask_goes_first(self):
        self.ask("old", 0.0, cpu_some10=45.0, cpu_some60=45.0)
        self.ask("new", 5.0, cpu_some10=45.0, cpu_some60=45.0)
        v, _ = self.ask("new", 20.0, **self.BUSY)
        self.assertFalse(v.start)
        self.assertIn("an older ask", v.reason)
        v, waited = self.ask("old", 21.0, **self.BUSY)
        self.assertTrue(v.start)
        self.assertEqual(waited, 21.0)

    def test_one_grant_per_interval_between_calm_and_the_gate(self):
        self.assertTrue(self.ask("a", 0.0, **self.BUSY)[0].start)
        v, _ = self.ask("b", 5.0, **self.BUSY)
        self.assertFalse(v.start)
        self.assertIn("a run was admitted", v.reason)
        self.assertTrue(self.ask("b", 16.0, **self.BUSY)[0].start)

    def test_a_head_not_seen_for_180_s_blocks_nobody(self):
        self.ask("gone", 0.0, cpu_some10=45.0, cpu_some60=45.0)
        v, _ = self.ask("new", 150.0, **self.BUSY)
        self.assertIn("an older ask", v.reason)
        with mock.patch("stile.admit._pid_alive", return_value=True):
            v, _ = self.ask("new2", 200.0, **self.BUSY)
        self.assertTrue(v.start)

    def test_a_ticket_has_no_job_size(self):
        self.ask("a", 0.0, cpu_some10=45.0, cpu_some60=45.0)
        (t,) = ticket.read_tickets(self.d, 1.0, lambda pid: True)
        self.assertNotIn("jobs", t.to_json())


class RefusalNamesTest(unittest.TestCase):
    """A refusal now names only pressure memory or disk, never a job count."""
    def verdict(self, **kw):
        return admit.decide(reading(**kw), FACTS, DISKS)

    def test_every_refusal_is_one_of_the_named_resources(self):
        cases = {
            "cpu pressure": dict(cpu_some10=45.0, cpu_some60=30.0),
            "memory stall": dict(cpu_some10=1.0, cpu_some60=1.0, mem_full10=30.0, mem_available_gb=8.0),
            "memory 4.1": dict(mem_available_gb=4.1),
            "disk root": dict(disks_free_gb={"root": 20.0}),
        }
        for prefix, kw in cases.items():
            v = self.verdict(**kw)
            self.assertFalse(v.start, prefix)
            self.assertTrue(v.reason.startswith(prefix), (prefix, v.reason))
            for gone in ("job", "lease"):
                self.assertNotIn(gone, v.reason)

    def test_many_busy_build_tools_no_longer_refuse(self):
        self.assertTrue(self.verdict(cpu_some10=5.0, cpu_some60=5.0).start)


class SeedProducerTest(unittest.TestCase):
    """STILE_SEED_PRODUCER=1 in a follow_main worktree: a seed: no queue; memory, disk and load floors stay."""
    def setUp(self):
        raw = min_raw()
        raw["repos"][0]["name"] = "example-app"
        raw["repos"][0]["follow_main"] = {"command": ["x"], "producer_admits": True}
        self.m = machine_from_raw(raw)
        self.state = tempfile.TemporaryDirectory()
        self.addCleanup(self.state.cleanup)
        self.cwd = "/home/you/work/example-app.worktrees/seed-main/rust"
        self.env = {"STILE_SEED_PRODUCER": "1"}
        for patch in (mock.patch("stile.cli.detect", return_value="wsl"),
                      mock.patch("stile.cli.load", return_value=self.m),
                      mock.patch("stile.admit._admit_dir", return_value=self.state.name),
                      mock.patch("stile.admit.repo_of", side_effect=lambda cwd: "example-app"),
                      mock.patch("os.getcwd", side_effect=lambda: self.cwd)):
            patch.start()
            self.addCleanup(patch.stop)

    def run_main(self, env=None, **kw):
        with mock.patch.dict(os.environ, self.env if env is None else env):
            return run_admit(self.m, reading(**kw), cmd="seed step")

    def test_seed_worktree_is_a_seed_and_says_so(self):
        code, payload = self.run_main()
        self.assertEqual(code, 0)
        self.assertEqual(payload["seed_producer"], "example-app")
        self.assertIn("seed producer example-app", payload["reason"])

    @posix_only  # the CPU-pressure queue is a WSL feature: Windows has no PSI, so no ask ever takes a ticket there
    def test_a_seed_does_not_queue_behind_a_waiting_ask(self):
        ticket.write_ticket(self.state.name, ticket.Ticket(key="waiter", pid=os.getpid(), time=time.time() - 60, seen=time.time(),
                                                           why=ticket.WHY_CPU))
        busy = dict(cpu_some10=30.0, cpu_some60=30.0)
        self.cwd = "/home/you/work/example-app.worktrees/feature"
        code, payload = self.run_main(**busy)  # a plain ask waits behind the older one
        self.assertEqual(code, 10)
        self.assertIn("an older ask", payload["reason"])
        self.cwd = "/home/you/work/example-app.worktrees/seed-main/rust"
        code, payload = self.run_main(**busy)
        self.assertEqual((code, payload["seed_producer"]), (0, "example-app"))

    def test_memory_floor_still_blocks(self):
        code, payload = self.run_main(mem_available_gb=4.0)
        self.assertEqual(code, 10)
        self.assertIn("memory", payload["reason"])

    def test_pressure_above_the_gate_still_blocks(self):
        self.assertEqual(self.run_main(cpu_some10=50.0, cpu_some60=50.0)[0], 10)

    def test_env_set_elsewhere_is_a_normal_admit(self):
        self.cwd = "/home/you/work/example-app.worktrees/feature"
        code, payload = self.run_main()
        self.assertEqual(code, 0)
        self.assertNotIn("seed_producer", payload)

    def test_same_named_worktree_in_another_repo_is_normal(self):
        self.cwd = "/home/you/work/other.worktrees/seed-main/src"
        with mock.patch("stile.admit.repo_of", side_effect=lambda cwd: "other"):
            code, payload = self.run_main()
        self.assertEqual(code, 0)
        self.assertNotIn("seed_producer", payload)

    def test_containment_uses_native_separators(self):
        import ntpath
        root = ntpath.normcase(r"D:\repos\example-app.worktrees\seed-main")
        self.assertTrue(admit._within(root, ntpath.normcase(r"D:\repos\example-app.worktrees\seed-main\rust"), ntpath))
        self.assertTrue(admit._within(root, root, ntpath))
        self.assertFalse(admit._within(root, ntpath.normcase(r"D:\repos\example-app.worktrees\seed-main2"), ntpath))
        self.assertFalse(admit._within(root, ntpath.normcase(r"D:\x"), ntpath))

    def test_repo_without_seed_keys_is_a_normal_admit(self):
        raw = min_raw()
        raw["repos"][0]["name"] = "example-app"
        raw["repos"][0]["follow_main"] = {"command": ["x"]}
        self.m = machine_from_raw(raw)
        with mock.patch("stile.cli.load", return_value=self.m):
            code, payload = self.run_main()
        self.assertEqual(code, 0)
        self.assertNotIn("seed_producer", payload)

    def test_env_unset_or_zero_is_off(self):
        for env in ({"STILE_SEED_PRODUCER": ""}, {"STILE_SEED_PRODUCER": "0"}):
            self.assertNotIn("seed_producer", self.run_main(env=env)[1])

    def test_bad_env_value_is_an_error(self):
        with mock.patch.dict(os.environ, {"STILE_SEED_PRODUCER": "yes"}), self.assertRaises(Usage):
            run_admit(self.m, reading())


if __name__ == "__main__":
    unittest.main()
