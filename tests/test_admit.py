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
from stile.machine import AdmitFacts, DiskFact
from tests.fixtures import machine_from_raw, min_raw

FACTS = AdmitFacts(reserve_mem_gb=6.0, per_job_mem_mb=500, max_jobs=30, load_per_core=2.5)
DISKS = (DiskFact("root", "/", warn_gb=75, block_gb=25),)


def reading(**kw):
    base = dict(mem_available_gb=40.0, mem_total_gb=64.0, load1=1.0, cores=8,
                disks_free_gb={"root": 200.0}, build_jobs=0, readonly_root=False)
    base.update(kw)
    return AdmitReading(**base)


class DecideTest(unittest.TestCase):
    def decide(self, jobs=1, facts=FACTS, **kw):
        return admit.decide(reading(**kw), facts, DISKS, jobs)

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
        # 6 reserve + 4 jobs * 500 MB = 7.95 GB needed
        self.assertTrue(self.decide(jobs=4, mem_available_gb=8.0).start)
        v = self.decide(jobs=4, mem_available_gb=7.9, build_jobs=99)
        self.assertFalse(v.start)
        self.assertIn("memory", v.reason)

    def test_rule_4_build_jobs(self):
        self.assertTrue(self.decide(jobs=5, build_jobs=25).start)
        v = self.decide(jobs=5, build_jobs=26, load1=999.0)
        self.assertFalse(v.start)
        self.assertIn("build jobs", v.reason)

    def test_memory_refusal_names_the_resource_and_the_numbers(self):
        v = self.decide(jobs=4, mem_available_gb=4.1)
        self.assertEqual(v.reason, "memory 4.1 GB free < 6 GB reserve + 4x500 MB")

    def test_build_jobs_refusal_names_the_top_holders(self):
        v = self.decide(jobs=1, build_jobs=30, holders=((4242, "dotnet"), (7, "cargo")))
        self.assertEqual(v.reason, "build jobs 31/30 (30 busy + 1 new; top holders: 4242 dotnet, 7 cargo)")

    def test_build_jobs_refusal_without_pids_lists_names_only(self):
        v = self.decide(build_jobs=30, holders=((0, "node.exe"),))
        self.assertIn("top holders: node.exe)", v.reason)

    def test_load_refusal_shows_the_limit(self):
        self.assertIn("load 20.5 > 2.5 x 8 cores = 20", self.decide(load1=20.5).reason)

    def test_the_gate_is_load1_alone_load5_and_recent_grants_are_only_recorded(self):
        self.assertTrue(self.decide(load1=20.0, load5=50.0, recent_grant_jobs=30).start)
        self.assertFalse(self.decide(load1=20.5, load5=1.0).start)

    def test_with_leases_counts_only_recent_grants_of_other_holders(self):
        mk = lambda pid, jobs, t: admit.Lease(pid=pid, start="s", jobs=jobs, repo="r", cwd="/", time=t)  # noqa: E731
        r = admit.with_leases(reading(), [mk(1, 8, 990.0), mk(2, 5, 800.0), mk(3, 7, 995.0)], 1000.0, exclude_pid=3,
                              ppid_of=lambda pid: None)
        self.assertEqual(r.recent_grant_jobs, 8)

    def test_rule_5_load(self):
        self.assertTrue(self.decide(load1=20.0).start)
        v = self.decide(load1=20.5)
        self.assertFalse(v.start)
        self.assertIn("load", v.reason)

    def test_unknown_load_skips_rule_5(self):
        self.assertTrue(self.decide(load1=None).start)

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
                    process_names=lambda: ["cargo", "bash", "rustc", "node"],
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
        self.assertEqual(r.build_jobs, 3)
        self.assertTrue(r.readonly_root)
        self.assertGreaterEqual(r.cores, 1)

    def test_windows_counts_exe_names_and_ignores_root_mount(self):
        m = machine_from_raw(min_raw())
        m = dataclasses.replace(m, placements={**m.placements, "windows": dataclasses.replace(
            m.placements["windows"], disks=())})
        r = admit.gather(m, "windows", readers=self.readers(
            loadavg=lambda: None, process_names=lambda: ["MSBuild.exe", "cargo", "dotnet.exe", "Code.exe"]))
        self.assertEqual(r.build_jobs, 2)
        self.assertIsNone(r.load1)
        self.assertFalse(r.readonly_root)

    def test_busy_names_counts_only_processes_with_cpu_over_the_window(self):
        before = {1: ("dotnet", 1000), 2: ("dotnet", 500), 3: ("node", 10), 4: ("MSBuild", 7), 5: ("cargo", 0)}
        # 0.5 s window: 100 ticks/s -> 50 ticks per core-window; threshold 5% of a core = 2.5 ticks
        after = {1: ("dotnet", 1040), 2: ("dotnet", 500), 3: ("node", 12), 4: ("MSBuild", 10)}  # 5 exited
        self.assertEqual(sorted(admit.busy_names(before, after, 0.5, 100)), ["MSBuild", "dotnet"])

    def test_busy_holders_orders_busiest_first_with_pids(self):
        before = {1: ("dotnet", 0), 2: ("cargo", 0), 3: ("node", 0)}
        after = {1: ("dotnet", 10), 2: ("cargo", 90), 3: ("node", 1)}
        self.assertEqual(admit.busy_holders(before, after, 0.5, 100), [(2, "cargo"), (1, "dotnet")])

    def test_gather_records_holders_and_counts_only_job_names(self):
        m = machine_from_raw(min_raw())
        r = admit.gather(m, "wsl", readers=self.readers(
            holders=lambda: [(11, "cargo"), (12, "bash"), (13, "node")]))
        self.assertEqual((r.build_jobs, r.holders), (2, ((11, "cargo"), (13, "node"))))

    def test_parse_ps_samples_splits_two_samples_and_adds_exe(self):
        text = "10,dotnet,100\r\n11,node,5\r\n--\r\n10,dotnet,400\r\n11,node,5\r\n"
        before, after = admit.parse_ps_samples(text)
        self.assertEqual(before, {10: ("dotnet.exe", 100), 11: ("node.exe", 5)})
        self.assertEqual(admit.busy_holders(before, after, 0.5, 1000), [(10, "dotnet.exe")])

    def test_parse_ps_samples_is_none_without_the_separator(self):
        self.assertIsNone(admit.parse_ps_samples("10,dotnet,100\n"))

    def _windows_holders(self, run_result=None, run_error=None, tasklist=()):
        def fake_run(argv, **kw):
            if run_error:
                raise run_error
            return run_result
        with mock.patch("subprocess.run", fake_run), mock.patch("stile.admit._windows_tasklist", lambda: list(tasklist)):
            return admit._windows_holders()

    def test_windows_idle_dotnet_does_not_count(self):
        out = type("R", (), {"returncode": 0, "stdout": "1,dotnet,500\n2,dotnet,500\n--\n1,dotnet,500\n2,dotnet,900\n"})()
        self.assertEqual(self._windows_holders(out), [(2, "dotnet.exe")])

    def test_windows_falls_back_to_resident_count_when_powershell_fails(self):
        procs = [(1, "dotnet.exe"), (2, "Code.exe")]
        self.assertEqual(self._windows_holders(run_error=FileNotFoundError(), tasklist=procs), [(1, "dotnet.exe")])
        bad = type("R", (), {"returncode": 1, "stdout": ""})()
        self.assertEqual(self._windows_holders(bad, tasklist=procs), [(1, "dotnet.exe")])

    def test_busy_names_ignores_a_process_that_appeared_between_samples(self):
        self.assertEqual(admit.busy_names({}, {9: ("dotnet", 900)}, 0.5, 100), [])

    def test_parse_stat_ticks_handles_spaces_and_parens_in_comm(self):
        stat = "42 (my (odd) proc) S 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18"
        self.assertEqual(admit.parse_stat(stat), ("my (odd) proc", 23))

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


class AdmitCommandTest(unittest.TestCase):
    def setUp(self):
        self.m = machine_from_raw(min_raw())
        self.state = tempfile.TemporaryDirectory()
        self.addCleanup(self.state.cleanup)
        for patch in (mock.patch("stile.cli.detect", return_value="wsl"),
                      mock.patch("stile.cli.load", return_value=self.m),
                      mock.patch("stile.admit._admit_dir", return_value=self.state.name)):
            patch.start()
            self.addCleanup(patch.stop)

    def run_main(self, *argv, reading_=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch("stile.admit.gather", return_value=reading_ or reading()):
            code = cli.main(list(argv))
        return code, out.getvalue()

    def test_exit_10_when_not_starting(self):
        code, out = self.run_main("admit", "--json", reading_=reading(readonly_root=True))
        self.assertEqual(code, 10)
        payload = json.loads(out)
        self.assertFalse(payload["start"])
        self.assertIn("reading", payload)
        self.assertNotIn("_exit", payload)

    def test_refusal_text_is_one_waiting_line(self):
        code, out = self.run_main("admit", reading_=reading(mem_available_gb=4.1))
        self.assertEqual(code, 10)
        self.assertEqual(out, "waiting: memory 4.1 GB free < 6 GB reserve + 1x500 MB\n")

    def test_exit_0_when_starting(self):
        code, out = self.run_main("admit", "--jobs", "2", "--json")
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)["start"])

    def test_jobs_equals_form(self):
        code, _ = self.run_main("admit", "--jobs=2", "--json")
        self.assertEqual(code, 0)

    def test_placement_other_exits_with_other_sides_code(self):
        relayed = cli.Relayed({"ok": True, "start": False, "reason": "x", "reading": {}}, 10)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch("stile.cli.run_other", return_value=relayed):
            code = cli.main(["admit", "--placement", "windows", "--json"])
        self.assertEqual(code, 10)
        self.assertFalse(json.loads(out.getvalue())["start"])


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
                      mock.patch("stile.admit._admit_dir", return_value=self.state.name),
                      mock.patch("stile.admit.caller_argv0", return_value="build.sh")):
            patch.start()
            self.addCleanup(patch.stop)

    def run_main(self, *argv, **kw):
        with contextlib.redirect_stdout(io.StringIO()), mock.patch("stile.admit.gather", return_value=reading(**kw)):
            return cli.main(["admit", "--json", *argv])

    def lines(self):
        with open(os.path.join(self.state.name, admit.DECISIONS_FILE), encoding="utf-8") as f:
            return [json.loads(x) for x in f]

    def test_a_grant_and_a_refusal_are_each_logged_with_the_numbers(self):
        self.assertEqual(self.run_main("--jobs", "2", load1=3.0, load5=2.0, load15=1.0, build_jobs=4), 0)
        self.assertEqual(self.run_main(load1=3.0, load5=2.5, load15=1.5, mem_available_gb=4.1), 10)
        (ok,) = self.lines()  # the refusal is still being counted for its caller
        (no,) = admit.pending_entries(self.state.name)
        self.assertEqual((ok["start"], ok["jobs"], ok["reason"], ok["kind"]), (True, 2, "ok", "plain"))
        self.assertEqual((ok["load1"], ok["load5"], ok["load15"], ok["counted_jobs"]), (3.0, 2.0, 1.0, 4))
        self.assertEqual((ok["argv0"], ok["placement"], ok["cwd"]), ("build.sh", "wsl", os.getcwd()))
        self.assertEqual(ok["mem_available_gb"], 40.0)
        self.assertEqual(ok["disks_free_gb"], {"root": 200.0})
        self.assertIn("recent_grant_jobs", ok)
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
        base = {"time": time.time(), "cwd": "/w", "caller_cmd": "bash poll.sh", "jobs": 1, "start": False, "reason": "load 60 > 50",
                "placement": "wsl"}
        return dict(base, **kw)

    def test_50_refusals_from_50_fresh_shells_collapse_to_one_row(self):
        with mock.patch("stile.admit.caller_cmd", return_value="bash poll.sh"):
            for shell in range(1000, 1050):  # each poll runs in a new subshell: a new parent pid
                with mock.patch("os.getppid", return_value=shell):
                    self.assertEqual(self.run_main(mem_available_gb=4.1), 10)
            self.assertEqual(self.run_main(), 0)
        no, ok = self.lines()
        self.assertEqual((no["count"], no["caller_pid"], no["caller_cmd"]), (50, 1000, "bash poll.sh"))
        self.assertTrue(ok["start"])

    def test_another_command_or_directory_or_jobs_is_another_run(self):
        for kw in ({}, {"caller_cmd": "bash other.sh"}, {"cwd": "/v"}, {"jobs": 2}):
            admit.record_decision(self.state.name, self.entry(**kw))
        self.assertEqual(len(admit.pending_entries(self.state.name)), 4)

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

    def test_a_release_does_not_log(self):
        with mock.patch("os.getppid", return_value=os.getpid()):
            self.run_main("--release")
        self.assertFalse(os.path.exists(os.path.join(self.state.name, admit.DECISIONS_FILE)))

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


class ReleaseBlockerTest(unittest.TestCase):
    """cores=8, normal 2.5/core = 20, release-blocker ceiling 40."""
    def setUp(self):
        self.m = machine_from_raw(min_raw())
        self.state = tempfile.TemporaryDirectory()
        self.addCleanup(self.state.cleanup)
        self.repo = "example-app"
        self.real = admit.repo_of
        for patch in (mock.patch("stile.cli.detect", return_value="wsl"),
                      mock.patch("stile.cli.load", return_value=self.m),
                      mock.patch("stile.admit._admit_dir", return_value=self.state.name),
                      mock.patch("stile.admit.repo_of", side_effect=lambda cwd: self.repo),
                      mock.patch("os.getppid", return_value=os.getpid())):  # a live holder
            patch.start()
            self.addCleanup(patch.stop)

    def run_main(self, *argv, **kw):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch("stile.admit.gather", return_value=reading(**kw)):
            code = cli.main(["admit", "--json", *argv])
        return code, json.loads(out.getvalue())

    def lease_files(self):
        return [n for n in os.listdir(self.state.name) if n != admit.DECISIONS_FILE and not n.startswith(admit.PENDING_PREFIX)
                and not n.startswith((ticket.TICKET_PREFIX, ticket.GRANTS_FILE))]  # the queue's files are not leases

    def log(self):
        with open(os.path.join(self.state.name, "release-blocker.jsonl"), encoding="utf-8") as f:
            return [json.loads(line) for line in f]

    def test_normal_behaviour_unchanged_without_the_flag(self):
        code, payload = self.run_main(load1=30.0)
        self.assertEqual(code, 10)
        self.assertNotIn("release_blocker", payload)
        self.assertEqual(self.lease_files(), [])

    def test_admits_between_1x_and_2x_and_logs(self):
        code, payload = self.run_main("--release-blocker", "example-app#515 evicts merge queue", load1=30.0)
        self.assertEqual(code, 0)
        self.assertTrue(payload["start"])
        self.assertIs(payload["release_blocker"], True)
        self.assertEqual(payload["release_blocker_reason"], "example-app#515 evicts merge queue")
        (entry,) = self.log()
        self.assertEqual((entry["pid"], entry["reason"], entry["load1"]), (os.getpid(), "example-app#515 evicts merge queue", 30.0))
        self.assertIn("cwd", entry)
        self.assertIn("time", entry)

    def test_refuses_above_2x(self):
        code, payload = self.run_main("--release-blocker", "r", load1=41.0)
        self.assertEqual(code, 10)
        self.assertFalse(payload["start"])
        self.assertIs(payload["release_blocker"], False)
        self.assertEqual(self.lease_files(), [])

    def test_under_normal_limit_does_not_take_the_lease(self):
        code, _ = self.run_main("--release-blocker", "r", load1=1.0)
        self.assertEqual(code, 0)
        self.assertEqual(self.lease_files(), [])

    def test_memory_floor_still_refuses(self):
        code, payload = self.run_main("--release-blocker", "r", load1=30.0, mem_available_gb=6.2)
        self.assertEqual(code, 10)
        self.assertIn("memory", payload["reason"])

    def test_relaxed_check_refusal_reports_its_own_reason(self):
        code, payload = self.run_main("--release-blocker", "r", load1=41.0)
        self.assertEqual(code, 10)
        self.assertIn("needs load <= 19", payload["reason"])  # the decision's own reason is the plain verdict, unchanged
        self.assertEqual(payload["release_blocker_refused"], "relaxed-check")
        self.assertIn("needs load <= 39", payload["release_blocker_reason_detail"])  # the doubled ceiling, 40, less the 1 job asked
        self.assertEqual(payload["release_blocker_repo"], "example-app")

    def test_release_blocker_over_the_jobs_cap_is_granted(self):
        code, payload = self.run_main("--release-blocker", "r", load1=30.0, build_jobs=41)
        self.assertEqual(code, 0)
        self.assertIs(payload["release_blocker"], True)
        self.assertIn("job cap skipped", payload["reason"])

    def test_release_blocker_over_the_cap_still_needs_memory_disk_and_double_load(self):
        for kw in ({"mem_available_gb": 6.2}, {"disks_free_gb": {"root": 10.0}}, {"load1": 41.0}):
            kw = {"load1": 30.0, **kw, "build_jobs": 41}
            code, payload = self.run_main("--release-blocker", "r", **kw)
            self.assertEqual(code, 10, kw)
            self.assertEqual(payload["release_blocker_refused"], "relaxed-check")
            self.assertNotIn("build jobs", payload["reason"])
            self.assertNotIn("build jobs", payload["release_blocker_reason_detail"])

    def test_lease_held_refusal_over_the_cap_does_not_cite_the_jobs_cap(self):
        self.assertEqual(self.run_main("--release-blocker", "first", load1=30.0, build_jobs=41)[0], 0)
        code, payload = self.run_main("--release-blocker", "second", load1=30.0, build_jobs=41)
        self.assertEqual(code, 10)
        self.assertEqual(payload["release_blocker_refused"], "lease-held")
        self.assertNotIn("build jobs", payload["reason"])

    def test_live_other_holder_reports_lease_held_with_its_pid(self):
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
        self.addCleanup(sleeper.wait)
        self.addCleanup(sleeper.kill)
        with open(os.path.join(self.state.name, "release-blocker.example-app.lease"), "w", encoding="utf-8") as f:
            json.dump({"pid": sleeper.pid, "reason": "first", "start": time.time()}, f)
        code, payload = self.run_main("--release-blocker", "second", load1=30.0)
        self.assertEqual(code, 10)
        self.assertEqual(payload["release_blocker_refused"], "lease-held")
        self.assertIn(str(sleeper.pid), payload["release_blocker_reason_detail"])
        self.assertIn("first", payload["release_blocker_reason_detail"])
        self.assertEqual(payload["release_blocker_repo"], "example-app")

    def test_text_output_says_why_the_blocker_was_not_granted(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch("stile.admit.gather", return_value=reading(load1=41.0)):
            cli.main(["admit", "--release-blocker", "r"])
        self.assertIn("release-blocker not granted: relaxed-check:", out.getvalue())

    def test_plain_allowed_and_granted_paths_carry_no_refusal_fields(self):
        for kw in ({"load1": 1.0}, {"load1": 30.0}):
            code, payload = self.run_main("--release-blocker", "r", **kw)
            self.assertEqual(code, 0)
            self.assertNotIn("release_blocker_refused", payload)
            self.assertNotIn("release_blocker_repo", payload)
            for n in os.listdir(self.state.name):
                if n.endswith(".lease"):
                    os.remove(os.path.join(self.state.name, n))

    def test_plain_admit_at_the_jobs_cap_still_waits(self):
        code, payload = self.run_main(load1=1.0, build_jobs=40)
        self.assertEqual(code, 10)
        self.assertIn("build jobs", payload["reason"])

    def seed(self, holder=os.getpid(), jobs=4, **kw):
        with mock.patch("stile.admit.gather", return_value=reading(**kw)):
            return admit.admit_seed_priority(self.m, "wsl", "example-app", jobs, holder, "follow-main seed example-app@abc",
                                             state_dir=self.state.name)

    def test_seed_over_the_job_cap_is_admitted_and_says_so(self):
        ok, why, elevated = self.seed(build_jobs=29)  # 29 + 4 = 33/30, load and memory fine
        self.assertEqual((ok, elevated), (True, True))
        self.assertIn("job cap exempt: 33/30", why)
        self.assertTrue(self.log()[-1]["jobs_cap_exempt"])

    def test_seed_above_the_normal_load_ceiling_is_refused_with_a_load_reason(self):
        ceiling = FACTS.load_per_core * 8  # the seed gets the normal ceiling, not the release blocker's 2x
        ok, why, elevated = self.seed(build_jobs=29, load1=ceiling * 1.4)
        self.assertEqual((ok, elevated), (False, False))
        self.assertIn("load ", why)
        self.assertNotIn("build jobs", why)
        ok, why, _ = self.seed(build_jobs=29, load1=ceiling - 4 - 1)  # room for its 4 jobs: granted though the count is full
        self.assertTrue(ok)
        self.assertIn("job cap exempt: 33/30", why)

    def test_scan_deferral_is_a_load_above_the_admit_limit(self):
        limit = FACTS.load_per_core * (os.cpu_count() or 1)
        self.assertIsNone(admit.scan_deferral(self.m, "wsl", load1=limit))
        self.assertIn("above the admit load limit", admit.scan_deferral(self.m, "wsl", load1=limit + 0.5))
        with mock.patch("stile.admit.default_readers", return_value=mock.Mock(loadavg=lambda: None)):
            self.assertIsNone(admit.scan_deferral(self.m, "wsl"))  # load unknown: not a reason to wait

    def test_seed_rows_log_the_projected_load(self):
        admit.settle_grant(self.state.name, "other", time.time() - 1, 6)  # a grant not yet in load1
        self.assertTrue(self.seed(load1=10.0, build_jobs=29)[0])  # over the job count: the seed path's own grant, logged
        self.assertAlmostEqual(self.log()[-1]["projected_load"], 10.0 + 6 * (1 - 1 / ticket.LOAD_LAG_S), delta=0.2)

    def test_plain_admit_over_the_cap_waits_a_release_blocker_does_not(self):
        code, payload = self.run_main("--jobs", "4", build_jobs=29)
        self.assertEqual(code, 10)
        self.assertIn("build jobs 33/30", payload["reason"])
        code, payload = self.run_main("--release-blocker", "r", "--jobs", "4", build_jobs=29)
        self.assertEqual(code, 0)  # a release blocker skips the cap

    def test_seed_over_the_cap_still_needs_memory_disk_load_and_its_one_slot(self):
        self.assertFalse(self.seed(build_jobs=29, mem_available_gb=6.2)[0])
        self.assertFalse(self.seed(build_jobs=29, disks_free_gb={"root": 10.0})[0])
        self.assertFalse(self.seed(build_jobs=29, load1=41.0)[0])
        self.assertTrue(self.seed(build_jobs=29)[0])
        self.assertFalse(self.seed(holder=1, build_jobs=29)[0])  # the slot is held: a second seed waits

    def test_a_refused_seed_names_its_real_blocker_not_the_job_cap(self):
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])  # a live process that is not the seed's holder
        self.addCleanup(sleeper.wait)
        self.addCleanup(sleeper.kill)
        other = sleeper.pid
        admit.grant_lease("wsl", other, 1, time.time(), "/", state_dir=self.state.name)  # another run was just granted
        ok, why, _ = self.seed(build_jobs=29)
        self.assertFalse(ok)
        self.assertIn("grant interval", why)
        self.assertNotIn("build jobs", why)
        ok, why, _ = self.seed(build_jobs=29, load1=41.0)
        self.assertFalse(ok)
        self.assertIn("load 41", why)
        self.assertNotIn("build jobs", why)
        ok, why, _ = self.seed(build_jobs=29, mem_available_gb=6.2)
        self.assertFalse(ok)
        self.assertIn("memory", why)
        self.assertNotIn("build jobs", why)
        ok, why, _ = self.seed(build_jobs=29, disks_free_gb={"root": 10.0})
        self.assertFalse(ok)
        self.assertIn("disk root", why)
        self.assertNotIn("build jobs", why)
        os.remove(admit._lease_path(self.state.name, other))
        self.assertTrue(self.seed(build_jobs=29)[0])
        os.remove(admit._lease_path(self.state.name, os.getpid()))  # keep the grant interval out of it
        ok, why, _ = self.seed(holder=1, build_jobs=29)
        self.assertFalse(ok)
        self.assertIn("seed slot", why)
        self.assertNotIn("build jobs", why)

    def test_a_held_seed_lease_counts_in_a_workers_job_total(self):
        self.assertTrue(self.seed(build_jobs=29)[0])  # leases 4 jobs to this process
        with mock.patch("os.getppid", return_value=1):  # the worker is another holder
            code, payload = self.run_main("--jobs", "27", build_jobs=0)
        self.assertEqual(code, 10)
        self.assertIn("4 leased", payload["reason"])

    def test_two_repos_can_each_hold_a_slot(self):
        self.assertEqual(self.run_main("--release-blocker", "a", load1=30.0)[0], 0)
        self.repo = "example-lib"
        self.assertEqual(self.run_main("--release-blocker", "b", load1=30.0)[0], 0)
        self.assertEqual(len(self.log()), 2)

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

    def test_second_concurrent_lease_in_same_repo_falls_back_to_normal_rule(self):
        self.assertEqual(self.run_main("--release-blocker", "first", load1=30.0)[0], 0)
        code, payload = self.run_main("--release-blocker", "second", load1=30.0)
        self.assertEqual(code, 10)
        self.assertIs(payload["release_blocker"], False)
        self.assertEqual(len(self.log()), 1)

    def test_lease_is_taken_over_when_holder_is_dead_or_expired(self):
        lease = os.path.join(self.state.name, "release-blocker.example-app.lease")
        for rec in ({"pid": 2 ** 22 + 12345, "reason": "x", "start": time.time()},
                    {"pid": os.getpid(), "reason": "x", "start": time.time() - admit.LEASE_SECONDS - 1}):
            with open(lease, "w", encoding="utf-8") as f:
                json.dump(rec, f)
            with mock.patch("stile.admit._pid_alive", lambda pid: pid == os.getpid()):
                self.assertEqual(self.run_main("--release-blocker", "r", load1=30.0)[0], 0)
            os.remove(lease)

    def test_empty_reason_rejected(self):
        for reason in ("", "   "):
            code, _ = self.run_main("--release-blocker", reason, load1=1.0)
            self.assertNotEqual(code, 0)
            self.assertEqual(self.lease_files(), [])


class LeaseTest(unittest.TestCase):
    """Leases: jobs reserved by a live holder, counted by later admits. cores=8 (limit 20 load), max_jobs 30,
    grant interval 15 s."""
    def setUp(self):
        self.m = machine_from_raw(min_raw())
        self.state = tempfile.TemporaryDirectory()
        self.addCleanup(self.state.cleanup)
        self.holder = 4242
        self.alive = {4242: "s1", 4343: "s2"}  # pid -> process start identity
        self.clock = [1000.0]
        for patch in (mock.patch("stile.cli.detect", return_value="wsl"),
                      mock.patch("stile.cli.load", return_value=self.m),
                      mock.patch("stile.admit._admit_dir", return_value=self.state.name),
                      mock.patch("stile.admit.repo_of", side_effect=lambda cwd: "example-app"),
                      mock.patch("stile.admit.process_start", side_effect=lambda pid: self.alive.get(pid)),
                      mock.patch("stile.admit._pid_alive", side_effect=lambda pid: pid in self.alive),
                      mock.patch("time.time", side_effect=lambda: self.clock[0])):
            patch.start()
            self.addCleanup(patch.stop)

    def run_main(self, *argv, **kw):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch("stile.admit.gather", return_value=reading(**kw)):
            code = cli.main(["admit", "--json", *argv])
        return code, json.loads(out.getvalue())

    def leases(self):
        return sorted(n for n in os.listdir(self.state.name) if n.startswith("lease."))

    def test_without_lease_flag_nothing_is_recorded(self):
        self.assertEqual(self.run_main("--jobs", "12")[0], 0)
        self.assertEqual(self.leases(), [])

    def test_lease_is_recorded_for_the_hold_pid(self):
        code, payload = self.run_main("--jobs", "12", "--lease", "--hold-pid", "4242")
        self.assertEqual(code, 0)
        self.assertEqual(payload["lease"]["pid"], 4242)
        self.assertEqual(payload["lease"]["jobs"], 12)
        self.assertEqual(payload["lease"]["start"], "s1")
        self.assertEqual(payload["lease"]["repo"], "example-app")
        self.assertEqual(self.leases(), ["lease.4242.json"])

    def test_default_holder_is_the_parent_pid(self):
        with mock.patch("os.getppid", return_value=4343):
            self.run_main("--lease")
        self.assertEqual(self.leases(), ["lease.4343.json"])

    def test_orphaned_parent_needs_hold_pid(self):
        with mock.patch("os.getppid", return_value=1):
            code, _ = self.run_main("--lease")
        self.assertNotEqual(code, 0)
        self.assertEqual(self.leases(), [])

    def test_live_leases_add_up_against_max_jobs(self):
        self.assertEqual(self.run_main("--jobs", "12", "--lease", "--hold-pid", "4242")[0], 0)
        self.clock[0] += 60
        code, _ = self.run_main("--jobs", "12", "--lease", "--hold-pid", "4343")
        self.assertEqual(code, 0)
        self.clock[0] += 60
        self.alive[5555] = "s3"
        code, payload = self.run_main("--jobs", "12", "--lease", "--hold-pid", "5555", build_jobs=3)
        self.assertEqual(code, 10)  # 24 leased + 12 > 30 although only 3 jobs are busy yet
        self.assertEqual(payload["reason"], "build jobs 36/30 (3 busy, 24 leased + 12 new)")
        self.assertEqual(len(self.leases()), 2)

    def test_a_lease_does_not_double_count_the_busy_jobs_it_causes(self):
        self.assertEqual(self.run_main("--jobs", "12", "--lease", "--hold-pid", "4242")[0], 0)
        self.clock[0] += 60
        self.assertEqual(self.run_main("--jobs", "12", build_jobs=12)[0], 0)  # max(12 busy, 12 leased) + 12 = 24

    def tree(self, parents):
        return mock.patch("stile.admit.default_ppid", return_value=lambda pid: parents.get(pid))

    def test_unleased_busy_jobs_add_to_a_big_lease(self):
        self.assertEqual(self.run_main("--jobs", "24", "--lease", "--hold-pid", "4242", cores=24)[0], 0)
        self.clock[0] += 60
        parents = {pid: 1 for pid in range(100, 120)}  # 20 busy jobs under no holder
        with self.tree(parents):
            code, payload = self.run_main("--jobs", "6", build_jobs=20, busy_pids=tuple(parents))
        self.assertEqual(code, 10)  # 24 leased + 20 unleased + 6 > 30
        self.assertEqual(payload["reading"]["committed_jobs"], 44)

    def test_a_leased_runs_own_busy_processes_are_not_counted_twice(self):
        self.assertEqual(self.run_main("--jobs", "12", "--lease", "--hold-pid", "4242")[0], 0)
        self.clock[0] += 60
        parents = {100: 4242, 101: 100, 102: 101, 103: 4242}  # 4 busy jobs in the holder's tree
        with self.tree(parents):
            code, payload = self.run_main("--jobs", "12", build_jobs=4, busy_pids=tuple(parents))
        self.assertEqual((code, payload["reading"]["committed_jobs"]), (0, 12))  # 12 + 12 <= 30, not 16 + 12 + ...
        parents = {pid: 4242 for pid in range(100, 114)}  # 14 under a 12-job lease: the overshoot counts
        with self.tree(parents):
            _, payload = self.run_main("--jobs", "12", build_jobs=14, busy_pids=tuple(parents))
        self.assertEqual(payload["reading"]["committed_jobs"], 14)

    def test_a_reasking_holder_keeps_its_first_grant_time(self):
        self.run_main("--jobs", "2", "--lease", "--hold-pid", "4242")
        for _ in range(3):
            self.clock[0] += 20
            self.assertEqual(self.run_main("--jobs", "2", "--lease", "--hold-pid", "4242")[0], 0)
        self.clock[0] += 1  # 61 s after the first grant (interval 60), 1 s after the last re-ask
        self.assertEqual(self.run_main("--jobs", "2", "--lease", "--hold-pid", "4343")[0], 0)

    def test_a_new_holders_grant_still_starts_the_interval(self):
        self.run_main("--jobs", "2", "--lease", "--hold-pid", "4242")
        self.clock[0] += 65
        self.assertEqual(self.run_main("--jobs", "2", "--lease", "--hold-pid", "4343")[0], 0)
        self.clock[0] += 5
        self.alive[5555] = "s3"
        self.assertEqual(self.run_main("--jobs", "2", "--lease", "--hold-pid", "5555")[0], 10)

    def test_release_blocker_is_exempt_from_the_grant_interval(self):
        self.run_main("--jobs", "2", "--lease", "--hold-pid", "4242")
        self.clock[0] += 3
        with mock.patch("os.getppid", return_value=4343):
            self.assertEqual(self.run_main("--jobs", "1", load1=1.0)[0], 10)  # a plain ask waits
        with mock.patch("os.getppid", return_value=4343):
            code, payload = self.run_main("--jobs", "1", "--release-blocker", "example-app#1", load1=30.0)
        self.assertEqual((code, payload["release_blocker"]), (0, True))

    def test_stale_tmp_files_are_pruned(self):
        old = os.path.join(self.state.name, "lease.9.json.9.tmp")
        fresh = os.path.join(self.state.name, "lease.8.json.8.tmp")
        for f in (old, fresh):
            open(f, "w").close()
        os.utime(old, (1, 1))
        admit.read_leases(self.state.name)
        self.assertEqual(os.listdir(self.state.name), ["lease.8.json.8.tmp"])

    def test_lock_timeout_is_a_wait_not_a_crash(self):
        with mock.patch("stile.admit._state_lock", side_effect=admit.LockBusy("timeout")):
            code, payload = self.run_main("--jobs", "1", "--lease", "--hold-pid", "4242")
        self.assertEqual(code, 10)
        self.assertFalse(payload["start"])

    def test_asking_again_replaces_the_holders_own_lease(self):
        for _ in range(3):
            self.assertEqual(self.run_main("--jobs", "20", "--lease", "--hold-pid", "4242", cores=24)[0], 0)  # 20 jobs need room under the ceiling
            self.clock[0] += 1  # inside the grant interval, yet not blocked by its own grant
        self.assertEqual(self.leases(), ["lease.4242.json"])

    def test_dead_pid_lease_is_pruned_and_not_counted(self):
        self.run_main("--jobs", "28", "--lease", "--hold-pid", "4242")
        del self.alive[4242]
        self.clock[0] += 60
        code, _ = self.run_main("--jobs", "5")
        self.assertEqual(code, 0)
        self.assertEqual(self.leases(), [])

    def test_reused_pid_with_a_new_start_time_is_not_counted(self):
        self.run_main("--jobs", "28", "--lease", "--hold-pid", "4242")
        self.alive[4242] = "other-process"  # same pid, a different process
        self.clock[0] += 60
        self.assertEqual(self.run_main("--jobs", "5", cores=24)[0], 0)
        self.assertEqual(self.leases(), [])

    def test_burst_interval_refuses_a_second_admit_on_the_same_snapshot(self):
        self.assertEqual(self.run_main("--jobs", "1", "--lease", "--hold-pid", "4242")[0], 0)
        self.clock[0] += 5
        code, payload = self.run_main("--jobs", "1", "--lease", "--hold-pid", "4343")
        self.assertEqual(code, 10)
        self.assertIn("admitted 5 s ago", payload["reason"])
        self.assertEqual(self.leases(), ["lease.4242.json"])
        self.clock[0] += 56  # 61 s after the first grant
        self.assertEqual(self.run_main("--jobs", "1", "--lease", "--hold-pid", "4343")[0], 0)

    def decisions(self):
        path = os.path.join(self.state.name, "decisions.jsonl")
        with open(path, encoding="utf-8") as f:
            return [json.loads(x) for x in f if x.strip()]

    def read_lease(self, pid=4242):
        with open(os.path.join(self.state.name, f"lease.{pid}.json"), encoding="utf-8") as f:
            return json.load(f)

    def test_shrink_succeeds_under_over_limit_load_and_keeps_identity_and_expiry(self):
        self.run_main("--jobs", "12", "--lease", "--hold-pid", "4242")
        before = self.read_lease()
        self.clock[0] += 500
        code, payload = self.run_main("--jobs", "6", "--lease", "--shrink", "--hold-pid", "4242", load1=99.0)
        self.assertEqual((code, payload["shrunk"]), (0, True))
        after = self.read_lease()
        self.assertEqual(after["jobs"], 6)
        for k in ("pid", "start", "time", "ttl", "repo", "cwd"):
            self.assertEqual(after[k], before[k])
        self.assertEqual(self.leases(), ["lease.4242.json"])

    def test_shrink_to_the_same_jobs_is_a_no_op_success(self):
        self.run_main("--jobs", "12", "--lease", "--hold-pid", "4242")
        before = self.read_lease()
        code, payload = self.run_main("--jobs", "12", "--lease", "--shrink", "--hold-pid", "4242", load1=99.0)
        self.assertEqual((code, payload["shrunk"]), (0, True))
        self.assertEqual(self.read_lease(), before)

    def test_shrink_cannot_grow_a_lease(self):
        self.run_main("--jobs", "4", "--lease", "--hold-pid", "4242")
        code, payload = self.run_main("--jobs", "5", "--lease", "--shrink", "--hold-pid", "4242")
        self.assertNotEqual(code, 0)
        self.assertIn("cannot grow", payload["reason"])
        self.assertEqual(self.read_lease()["jobs"], 4)

    def test_shrink_refuses_a_pid_with_no_lease_and_leaves_other_leases_alone(self):
        self.run_main("--jobs", "4", "--lease", "--hold-pid", "4242")
        for pid in ("4343", "9999"):  # a live pid without a lease, and an unknown pid
            code, payload = self.run_main("--jobs", "1", "--lease", "--shrink", "--hold-pid", pid)
            self.assertNotEqual(code, 0)
            self.assertIn("no live lease", payload["reason"])
        self.assertEqual(self.leases(), ["lease.4242.json"])
        self.assertEqual(self.read_lease()["jobs"], 4)

    def test_shrink_needs_the_lease_flag(self):
        code, _ = self.run_main("--jobs", "1", "--shrink", "--hold-pid", "4242")
        self.assertNotEqual(code, 0)

    def test_shrink_frees_capacity_and_the_admit_log_records_the_resize(self):
        self.run_main("--jobs", "12", "--lease", "--hold-pid", "4242")
        self.run_main("--jobs", "5", "--lease", "--shrink", "--hold-pid", "4242")
        row = [d for d in self.decisions() if d["kind"] == "lease-shrink"][-1]
        self.assertEqual((row["jobs"], row["start"]), (5, True))
        self.assertIn("12 -> 5", row["reason"])

    def test_release_drops_the_lease_and_is_idempotent(self):
        self.run_main("--jobs", "12", "--lease", "--hold-pid", "4242")
        code, payload = self.run_main("--release", "--hold-pid", "4242")
        self.assertEqual((code, payload["released"]), (0, True))
        self.assertEqual(self.leases(), [])
        code, payload = self.run_main("--release", "--hold-pid", "4242")
        self.assertEqual((code, payload["released"]), (0, False))

    def test_refused_admit_records_no_lease(self):
        code, _ = self.run_main("--jobs", "1", "--lease", "--hold-pid", "4242", load1=99.0)
        self.assertEqual(code, 10)
        self.assertEqual(self.leases(), [])

    def test_memory_and_load_floors_still_apply_with_leases(self):
        self.assertEqual(self.run_main("--jobs", "1", "--lease", "--hold-pid", "4242")[0], 0)
        self.clock[0] += 60
        self.assertEqual(self.run_main("--jobs", "1", "--lease", "--hold-pid", "4343", mem_available_gb=3.0)[0], 10)
        self.assertEqual(self.run_main("--jobs", "1", load1=30.0)[0], 10)

    def test_release_blocker_keeps_its_semantics_with_a_lease(self):
        with mock.patch("os.getppid", return_value=4242):
            code, payload = self.run_main("--release-blocker", "example-app#1", "--lease", "--jobs", "1", load1=30.0)
        self.assertEqual(code, 0)
        self.assertIs(payload["release_blocker"], True)
        self.assertEqual(self.leases(), ["lease.4242.json"])

    def test_heal_prunes_dead_leases_and_dry_run_keeps_them(self):
        from stile import heal
        self.run_main("--jobs", "2", "--lease", "--hold-pid", "4242")
        del self.alive[4242]
        acts = heal.heal_admit_leases("wsl", True)
        self.assertEqual([a["status"] for a in acts], ["would"])
        self.assertEqual(len(self.leases()), 1)
        self.assertEqual([a["status"] for a in heal.heal_admit_leases("wsl", False)], ["fixed"])
        self.assertEqual(self.leases(), [])

    def test_process_start_is_stable_for_this_process_and_none_for_a_missing_one(self):
        mock.patch.stopall()
        self.assertEqual(admit.process_start(os.getpid()), admit.process_start(os.getpid()))
        self.assertIsNotNone(admit.process_start(os.getpid()))
        self.assertIsNone(admit.process_start(2 ** 22 + 99999))


class SeedProducerTest(unittest.TestCase):
    """STILE_SEED_PRODUCER=1 in a follow_main worktree: the seed rules (job cap exempt; memory/load floors stay)."""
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
                      mock.patch("os.getcwd", side_effect=lambda: self.cwd),
                      mock.patch("os.getppid", return_value=os.getpid())):
            patch.start()
            self.addCleanup(patch.stop)

    def run_main(self, env=None, **kw):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.dict(os.environ, self.env if env is None else env), \
                mock.patch("stile.admit.gather", return_value=reading(**kw)):
            code = cli.main(["admit", "--json"])
        return code, json.loads(out.getvalue()) if out.getvalue().strip().startswith("{") else out.getvalue()

    def test_seed_worktree_is_exempt_from_the_job_cap_and_says_why(self):
        code, payload = self.run_main(build_jobs=40)
        self.assertEqual(code, 0)
        self.assertEqual(payload["seed_producer"], "example-app")
        self.assertIn("job cap exempt", payload["reason"])
        self.assertIn("seed producer example-app", payload["reason"])

    def test_memory_floor_still_blocks(self):
        code, payload = self.run_main(build_jobs=40, mem_available_gb=4.0)
        self.assertEqual(code, 10)
        self.assertIn("memory", payload["reason"])

    def test_load_above_twice_the_ceiling_still_blocks(self):
        self.assertEqual(self.run_main(load1=41.0)[0], 10)

    def test_env_set_elsewhere_is_a_normal_admit(self):
        self.cwd = "/home/you/work/example-app.worktrees/feature"
        code, payload = self.run_main(build_jobs=40)
        self.assertEqual(code, 10)
        self.assertIn("build jobs", payload["reason"])
        self.assertNotIn("seed_producer", payload)

    def test_seed_priority_alone_does_not_qualify(self):
        raw = min_raw()
        raw["repos"][0]["name"] = "example-app"
        raw["repos"][0]["follow_main"] = {"command": ["x"], "seed_priority": True}
        with mock.patch("stile.cli.load", return_value=machine_from_raw(raw)):
            code, _ = self.run_main(build_jobs=40)
        self.assertEqual(code, 10)

    def test_same_named_worktree_in_another_repo_is_normal(self):
        self.cwd = "/home/you/work/other.worktrees/seed-main/src"
        with mock.patch("stile.admit.repo_of", side_effect=lambda cwd: "other"):
            code, _ = self.run_main(build_jobs=40)
        self.assertEqual(code, 10)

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
            code, _ = self.run_main(build_jobs=40)
        self.assertEqual(code, 10)

    def test_env_unset_or_zero_is_off(self):
        for env in ({"STILE_SEED_PRODUCER": ""}, {"STILE_SEED_PRODUCER": "0"}):
            self.assertEqual(self.run_main(env=env, build_jobs=40)[0], 10)

    def test_bad_env_value_is_an_error(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.dict(os.environ, {"STILE_SEED_PRODUCER": "yes"}), \
                mock.patch("stile.admit.gather", return_value=reading()):
            code = cli.main(["admit", "--json"])
        self.assertNotIn(code, (0, 10))
        self.assertIn("STILE_SEED_PRODUCER", out.getvalue())


if __name__ == "__main__":
    unittest.main()
