import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace as N
from unittest import mock

from tests.fixtures import disk_tmp
from stile import admit, results, runclass
from stile.admit import AdmitReading
from stile.errors import Usage
from stile.machine import AdmitFacts, DiskFact

POSIX = os.name == "posix"
LINUX = sys.platform.startswith("linux")
FACTS = AdmitFacts(reserve_mem_gb=6.0, load_per_core=2.5)
M = N(placements={"wsl": N(admit=FACTS, disks=(DiskFact("root", "/", warn_gb=75, block_gb=25),), background_memory_max=8 * 1024 ** 3)})


def reading(**kw):
    base = dict(mem_available_gb=40.0, mem_total_gb=64.0, load1=1.0, cores=8, disks_free_gb={"root": 200.0},
                readonly_root=False)
    base.update(kw)
    return AdmitReading(**base)


class NameTests(unittest.TestCase):
    def test_parts_hold_only_letters_digits_and_underscore(self):
        self.assertEqual(runclass.part("w1:p7V"), "w1_p7V")
        self.assertEqual(runclass.part("a b-c.d/e\\f\"g"), "a_b_c_d_e_f_g")
        self.assertEqual(runclass.part("--"), "x")
        self.assertEqual(len(runclass.part("z" * 100)), runclass.PART_MAX)

    def test_unit_name_carries_class_repo_worktree_pane_kind_and_suffix(self):
        n = runclass.unit_name("normal", "my-repo", "run-class-102", "w1:p7V", "probe", "ab12cd")
        self.assertEqual(n, "stile-normal-my_repo-run_class_102-w1_p7V-probe-ab12cd.scope")
        self.assertEqual(runclass.unit_name("urgent", "r", "w", None, "k", "s"), "stile-urgent-r-w-nopane-k-s.scope")

    def test_kind_is_the_label_else_the_command_name(self):
        self.assertEqual(runclass.kind_of(None, ["/usr/bin/cargo", "build"]), "cargo")
        self.assertEqual(runclass.kind_of("my label!", ["x"]), "my_label")

    def test_kind_drops_a_trailing_counter(self):
        for label, kind in (("review_1785", "review"), ("review-1786", "review"), ("review 12 ", "review"),
                            ("a_b_7_", "a_b"), ("python3", "python3"), ("pangloss_linux_x64", "pangloss_linux_x64"), ("motif_build_1621", "motif_build"),
                            ("a.7.8", "a"), ("x86", "x86"), ("review", "review"), ("1785", "x"), ("_-9", "x")):
            self.assertEqual(runclass.kind_of(label, ["c"]), kind, label)
        self.assertEqual(runclass.kind_of(None, ["/usr/bin/build_42", "x"]), "build")

    def test_kind_drops_a_counter_from_a_windows_program_path(self):
        import ntpath
        with mock.patch.object(runclass.os, "path", ntpath):
            self.assertEqual(runclass.kind_of(None, ["C:\\tools\\review_1785"]), "review")
            self.assertEqual(runclass.kind_of(None, ["C:\\tools\\cargo.exe", "build"]), "cargo_exe")
            self.assertEqual(runclass.kind_of(None, ["C:\\tools\\2024"]), "x")

    def test_parse_size_takes_k_m_g_suffixes_and_refuses_junk(self):
        self.assertEqual([runclass.parse_size(x) for x in ("64K", "512m", "8G", "1.5G", "1000")],
                         [65536, 512 * 1024 ** 2, 8 * 1024 ** 3, 1610612736, 1000])
        for bad in ("", "0", "-1G", "8X", "G"):
            with self.assertRaises(Usage):
                runclass.parse_size(bad)

    def test_scope_argv_carries_memory_max_only_when_given(self):
        self.assertNotIn("MemorySwapMax", " ".join(runclass.scope_argv("u", "normal", ["x"])))
        a = runclass.scope_argv("u", "normal", ["x"], 8 * 1024 ** 3)
        self.assertIn("--property=MemoryMax=8589934592", a)
        self.assertLess(a.index("--property=MemoryMax=8589934592"), a.index("--"))
        self.assertIn("--property=MemorySwapMax=0", a)  # a hard cap: no swap
        self.assertIn("--property=OOMPolicy=continue", a)  # one killed process does not stop the rest of the run
        self.assertNotIn("OOMPolicy", " ".join(runclass.scope_argv("u", "normal", ["x"])))

    def test_scope_argv(self):
        a = runclass.scope_argv("u.scope", "background", ["echo", "hi"])
        self.assertEqual(a[:5], ["systemd-run", "--user", "--scope", "--slice=stile-background.slice", "--unit=u.scope"])
        self.assertIn("--collect", a)
        self.assertEqual(a[-3:], ["--", "echo", "hi"][-3:])
        self.assertFalse(any("CPUQuota" in x for x in a))

    def test_dollars_are_doubled_because_systemd_run_expands_them(self):
        d = chr(36)
        a = runclass.scope_argv("u.scope", "normal", ["sh", "-c", f"echo {d}{d} {d}{{X}} 100%"])
        self.assertEqual(a[-1], f"echo {d * 4} {d * 2}{{X}} 100%")

    def test_systemd_unavailable_cases(self):
        patcher = mock.patch.object(runclass, "is_windows", return_value=False)  # the Linux cases, on any host
        patcher.start()
        self.addCleanup(patcher.stop)
        self.assertFalse(runclass.systemd_available(which=lambda n: None, environ={}))
        self.assertFalse(runclass.systemd_available(which=lambda n: "/x", environ={"XDG_RUNTIME_DIR": "/r"}, exists=lambda p: False))
        self.assertTrue(runclass.systemd_available(which=lambda n: "/x", environ={"XDG_RUNTIME_DIR": "/r"}, exists=lambda p: p == "/r/bus"))


class AdmitWaitTests(unittest.TestCase):
    def test_normal_asks_keyed_by_this_process(self):
        seen = []

        def admit_fn(m, p, **kw):
            seen.append(kw)
            return {"start": True, "reason": "ok", "_exit": 0}
        runclass.admit_wait(M, "wsl", "normal", "why", admit_fn=admit_fn)
        self.assertEqual((seen[0]["key"], seen[0]["pid"], seen[0]["urgent"]), (f"pid{os.getpid()}", os.getpid(), False))

    def test_normal_waits_on_a_refusal_then_starts(self):
        answers = [{"start": False, "reason": "cpu pressure high", "_exit": 10}, {"start": True, "reason": "ok"}]
        slept, warned = [], []
        runclass.admit_wait(M, "wsl", "normal", "w", admit_fn=lambda m, p, **kw: answers.pop(0), sleep=slept.append,
                            warn=warned.append)
        self.assertEqual(slept, [runclass.POLL_S])
        self.assertIn("cpu pressure high", warned[0])

    def test_a_missing_pressure_signal_is_an_error_not_a_wait(self):
        from stile.errors import Refused
        for klass in ("normal", "gpu", "background"):
            with self.assertRaises(Refused) as cm:
                runclass.admit_wait(M, "wsl", klass, "w", admit_fn=lambda m, p, **kw: {"start": False, "reason": runclass.admit.NO_PSI},
                                    floors_fn=lambda m, p: N(start=False, reason=runclass.admit.NO_PSI), sleep=lambda s: self.fail("waited"),
                                    state_dir=tempfile.mkdtemp())
            self.assertIn("stile doctor", str(cm.exception))

    def test_urgent_without_pressure_warns_on_stderr_and_starts(self):
        warned = []
        runclass.admit_wait(M, "wsl", "urgent", "w", admit_fn=lambda m, p, **kw: {"start": True, "reason": "ok", "warning": "no CPU pressure signal"},
                            warn=warned.append)
        self.assertTrue(any("no CPU pressure signal" in w for w in warned))

    def test_urgent_asks_with_the_urgent_limits(self):
        seen = []
        runclass.admit_wait(M, "wsl", "urgent", "stile run urgent x", admit_fn=lambda m, p, **kw: (seen.append(kw), {"start": True})[1])
        self.assertTrue(seen[0]["urgent"])

    def test_background_checks_only_floors(self):
        def boom(*a, **k):
            raise AssertionError("background must not take the queued gate")
        calls = []
        v = N(start=True, reason="ok")
        runclass.admit_wait(M, "wsl", "background", "w", admit_fn=boom, floors_fn=lambda m, p: (calls.append(1), v)[1])
        self.assertEqual(calls, [1])

    def test_gpu_checks_floors_and_spacing_without_cpu_queue(self):
        def boom(*a, **k):
            raise AssertionError("gpu must not take the queued CPU gate")
        calls = []
        v = N(start=True, reason="ok")
        with tempfile.TemporaryDirectory() as d:
            runclass.admit_wait(M, "wsl", "gpu", "w", admit_fn=boom, floors_fn=lambda m, p: (calls.append(1), v)[1],
                                state_dir=d)
        self.assertEqual(calls, [1])

    def test_floors_ignore_pressure_and_grant_interval_but_not_memory_or_disk(self):
        busy = reading(load1=999.0, cpu_some10=99.0, cpu_some60=99.0, since_grant_s=1.0)
        self.assertTrue(admit.admit_floors(M, "wsl", reading=busy).start)
        self.assertFalse(admit.admit_floors(M, "wsl", reading=reading(mem_available_gb=2.0)).start)
        self.assertFalse(admit.admit_floors(M, "wsl", reading=reading(disks_free_gb={"root": 10.0})).start)
        self.assertFalse(admit.admit_floors(M, "wsl", reading=reading(readonly_root=True)).start)


class BackgroundSpacingTests(unittest.TestCase):
    def test_second_start_inside_the_spacing_waits_then_reads_the_floors_afresh(self):
        reads = []
        floors = lambda m, p: (reads.append(1), N(start=True, reason="ok"))[1]
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(runclass.background_gate(M, "wsl", floors_fn=floors, state_dir=d, clock=lambda: 100.0), (True, "ok"))
            ok, why = runclass.background_gate(M, "wsl", floors_fn=floors, state_dir=d, clock=lambda: 103.0)
            self.assertFalse(ok)
            self.assertIn("spacing", why)
            self.assertEqual(len(reads), 1)  # no floor read while inside the spacing
            self.assertTrue(runclass.background_gate(M, "wsl", floors_fn=floors, state_dir=d, clock=lambda: 100.0 + runclass.BACKGROUND_SPACING_S)[0])
            self.assertEqual(len(reads), 2)

    def test_a_failed_floor_does_not_stamp_a_start(self):
        with tempfile.TemporaryDirectory() as d:
            no = lambda m, p: N(start=False, reason="memory")
            self.assertEqual(runclass.background_gate(M, "wsl", floors_fn=no, state_dir=d, clock=lambda: 5000.0), (False, "memory"))
            self.assertFalse(os.path.exists(d + "/background-start"))

    def test_gpu_spacing_message_names_gpu_class(self):
        floors = lambda m, p: N(start=True, reason="ok")
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(runclass.background_gate(M, "wsl", floors_fn=floors, state_dir=d, clock=lambda: 100.0, klass="gpu"), (True, "ok"))
            ok, why = runclass.background_gate(M, "wsl", floors_fn=floors, state_dir=d, clock=lambda: 103.0, klass="gpu")
            self.assertFalse(ok)
            self.assertIn("another gpu run", why)

    def test_gpu_in_nested_outer_and_run_in_place(self):
        with tempfile.TemporaryDirectory() as d:
            cg = os.path.join(d, "cgroup")
            with open(cg, "w", encoding="utf-8") as f:
                f.write("0::/user.slice/stile.slice/stile-gpu.slice/stile-gpu-r-w-nopane-k-abc123.scope\n")
            outer = runclass.nested_outer({runclass.SCOPE_ENV: "gpu:abc123:0"}, d, proc_cgroup=cg, windows=False)
            self.assertEqual(outer, ("gpu", False))
            popped = []
            class FakeProc:
                def __init__(self, argv, **k):
                    popped.append(argv)
                def wait(self):
                    return 0
            with mock.patch("sys.stderr") as err:
                rc = runclass.run_in_place(outer, "normal", ["echo", "ok"], None, cwd=d, environ={}, popen=FakeProc)
            self.assertEqual((rc, popped), (0, [["echo", "ok"]]))
            self.assertTrue(any("keeping gpu (not normal)" in str(c) for c in err.write.call_args_list))


class TextfileWriterTests(unittest.TestCase):
    def fake_module(self, fn):
        mod = type(sys)("stile.textfile")
        mod.write_metrics = fn
        return mock.patch.dict(sys.modules, {"stile.textfile": mod})

    def test_calls_issue_101_with_directory_keyword(self):
        calls = []

        def write_metrics(name, lines, *, directory):  # the signature on stile-textfile-101
            calls.append((name, list(lines), directory))
            return True
        with self.fake_module(write_metrics), tempfile.TemporaryDirectory() as d:
            runclass._write_textfile(d, ["a 1"])
            self.assertEqual(calls, [("stile_run", ["a 1"], d)])
            self.assertEqual(os.listdir(d), [])  # the shared writer did the work, no local file

    def test_false_return_falls_back_to_the_local_writer_and_creates_the_folder(self):
        with self.fake_module(lambda name, lines, *, directory: False), tempfile.TemporaryDirectory() as d:
            tf = d + "/new/textfile"
            runclass._write_textfile(tf, ["a 1"])
            self.assertEqual(open(tf + "/stile_run.prom").read(), "a 1\n")

    def test_a_type_error_is_logged_once_and_falls_back(self):
        runclass._warned.clear()
        with self.fake_module(lambda name, lines: True), tempfile.TemporaryDirectory() as d, mock.patch("sys.stderr") as err:
            runclass._write_textfile(d, ["a 1"])
            runclass._write_textfile(d, ["a 2"])
            warned = [c for c in err.write.call_args_list if "write_metrics" in str(c)]
            self.assertEqual(len(warned), 1)
            self.assertEqual(open(d + "/stile_run.prom").read(), "a 2\n")


class AggregateTests(unittest.TestCase):
    def _run(self, agg, repo, kind, end, cpu=1):
        runclass.update_aggregate(agg, "normal", repo, kind, exit_code=0, cpu_usec=cpu, mem_peak=1, scoped=True, end=end)

    def test_full_table_drops_the_least_recently_used_key_not_folding_into_other(self):
        agg = {}
        for i in range(runclass.MAX_KEYS):
            self._run(agg, "r", f"k{i}", end=float(i + 1))
        self._run(agg, "r", "k0", end=1000.0)  # k0 is now the most recent; k1 the oldest
        self._run(agg, "r", "fresh", end=1001.0)
        self.assertEqual(len(agg), runclass.MAX_KEYS)
        self.assertIn("normal|r|fresh", agg)
        self.assertNotIn("normal|r|k1", agg)
        self.assertEqual(agg["normal|r|k0"]["runs"], 2)
        self.assertFalse([k for k in agg if k.endswith("|other")])

    def test_kept_keys_never_go_backwards_while_others_are_dropped(self):
        agg, seen = {}, 0
        for i in range(runclass.MAX_KEYS * 3):
            self._run(agg, "r", "steady", end=float(2 * i), cpu=5)
            self._run(agg, "r", f"churn{i}", end=float(2 * i + 1))
            now = agg["normal|r|steady"]["cpu_usec"]
            self.assertGreater(now, seen)
            seen = now
        self.assertEqual(agg["normal|r|steady"]["runs"], runclass.MAX_KEYS * 3)

    def test_aggregate_is_bounded_by_class_repo_kind_not_by_run(self):
        agg = {}
        for i in range(50):
            runclass.update_aggregate(agg, "normal", "r", "cargo", exit_code=i % 2, cpu_usec=1_000_000, mem_peak=100 + i, scoped=True, end=1.0)
        self.assertEqual(list(agg), ["normal|r|cargo"])
        a = agg["normal|r|cargo"]
        self.assertEqual((a["runs"], a["failed"], a["cpu_usec"], a["mem_peak_max"]), (50, 25, 50_000_000, 149))
        self.assertEqual(len(runclass.render(agg)), len(runclass.render({"normal|r|cargo": a})))

    def test_table_over_the_limit_shrinks_back(self):
        agg = {}
        for i in range(runclass.MAX_KEYS + 21):
            agg[f"normal|r|k{i}"] = {"runs": 1, "last_end": float(i)}
        self._run(agg, "r", "fresh", end=1e6)
        self.assertEqual(len(agg), runclass.MAX_KEYS)
        self.assertIn("normal|r|fresh", agg)
        self.assertNotIn("normal|r|k21", agg)
        self.assertIn("normal|r|k22", agg)

    def test_key_count_is_capped(self):
        agg = {}
        for i in range(runclass.MAX_KEYS + 30):
            self._run(agg, "r", f"k{i}", end=float(i))
        self.assertEqual(len(agg), runclass.MAX_KEYS)

    def test_render_lines(self):
        agg = {}
        runclass.update_aggregate(agg, "background", "r", "probe", exit_code=3, cpu_usec=2_500_000, mem_peak=4096, scoped=False, end=5.0)
        text = "\n".join(runclass.render(agg))
        self.assertIn('stile_run_total{class="background",repo="r",kind="probe"} 1', text)
        self.assertIn('stile_run_failed_total{class="background",repo="r",kind="probe"} 1', text)
        self.assertIn('stile_run_unscoped_total{class="background",repo="r",kind="probe"} 1', text)
        self.assertIn('stile_run_cpu_seconds_total{class="background",repo="r",kind="probe"} 2.5', text)
        self.assertIn('stile_run_last_exit_code{class="background",repo="r",kind="probe"} 3', text)
        self.assertIn('stile_run_last_memory_peak_bytes{class="background",repo="r",kind="probe"} 4096', text)

    def test_record_exit_accumulates_across_calls_and_writes_the_textfile(self):
        with tempfile.TemporaryDirectory() as d:
            st, tf = os.path.join(d, "s"), os.path.join(d, "tf")
            for code in (0, 2):
                runclass.record_exit(st, tf, "normal", "r", "k", exit_code=code, cpu_usec=1_000_000, mem_peak=10, scoped=True, end=1.0)
            body = open(os.path.join(tf, "stile_run.prom")).read()
            self.assertIn('stile_run_total{class="normal",repo="r",kind="k"} 2', body)
            self.assertIn('stile_run_cpu_seconds_total{class="normal",repo="r",kind="k"} 2', body)
            self.assertEqual([f for f in os.listdir(tf)], ["stile_run.prom"])  # no tmp left behind


@unittest.skipUnless(LINUX, "the wrapper runs inside a systemd scope: Linux only (cgroups, resource, SIGKILL)")
class ScopeMainTests(unittest.TestCase):
    def run_main(self, cmd, unscoped=True):
        d = tempfile.mkdtemp()
        argv = ["--class", "normal", "--repo", "r", "--kind", "k", "--state", d + "/s", "--textfile", d + "/t"]
        argv += (["--unscoped"] if unscoped else []) + ["--", *cmd]
        code = runclass.scope_main(argv, cgroup=lambda: None)
        return code, d

    def test_exit_code_passes_through_and_is_recorded(self):
        code, d = self.run_main([sys.executable, "-c", "raise SystemExit(7)"])
        self.assertEqual(code, 7)
        body = open(d + "/t/stile_run.prom").read()
        self.assertIn('stile_run_last_exit_code{class="normal",repo="r",kind="k"} 7', body)
        self.assertIn('stile_run_unscoped_total{class="normal",repo="r",kind="k"} 1', body)

    def test_a_signal_death_is_128_plus_the_signal(self):
        code, _ = self.run_main([sys.executable, "-c", "import os,signal; os.kill(os.getpid(), signal.SIGKILL)"])
        self.assertEqual(code, 137)

    def test_a_missing_program_is_127(self):
        code, _ = self.run_main(["/nonexistent/prog"])
        self.assertEqual(code, 127)

    def test_scope_numbers_come_from_the_cgroup_files(self):
        with tempfile.TemporaryDirectory() as cg:
            open(cg + "/cpu.stat", "w").write("usage_usec 1234567\nuser_usec 1\n")
            open(cg + "/memory.peak", "w").write("987654\n")
            self.assertEqual(runclass.read_scope(cg), (1234567, 987654))
            self.assertEqual(runclass.read_scope(cg + "/missing"), (None, None))
            d = tempfile.mkdtemp()
            runclass.scope_main(["--class", "normal", "--repo", "r", "--kind", "k", "--state", d + "/s", "--textfile", d + "/t",
                                 "--", sys.executable, "-c", "pass"], cgroup=lambda: cg)
            body = open(d + "/t/stile_run.prom").read()
            self.assertIn('stile_run_cpu_seconds_total{class="normal",repo="r",kind="k"} 1.234567', body)
            self.assertIn('stile_run_memory_peak_max_bytes{class="normal",repo="r",kind="k"} 987654', body)
            self.assertIn('stile_run_unscoped_total{class="normal",repo="r",kind="k"} 0', body)


class RunIoTests(unittest.TestCase):
    def test_io_stat_is_summed_over_devices(self):
        with tempfile.TemporaryDirectory() as cg:
            open(cg + "/io.stat", "w").write("8:0 rbytes=10 wbytes=100 rios=1 wios=2\n8:16 rbytes=5 wbytes=50 rios=1 wios=1\n")
            self.assertEqual(runclass.read_scope_io(cg), (15, 150))
            self.assertIsNone(runclass.read_scope_io(cg + "/missing"))
            self.assertIsNone(runclass.read_scope_io(None))

    def test_an_empty_io_stat_is_not_a_zero_reading(self):
        with tempfile.TemporaryDirectory() as cg:
            open(cg + "/io.stat", "w").write("")
            self.assertIsNone(runclass.read_scope_io(cg))

    def test_exit_record_carries_exact_io_from_the_scope(self):
        with tempfile.TemporaryDirectory() as cg, tempfile.TemporaryDirectory() as d:
            open(cg + "/io.stat", "w").write("8:0 rbytes=7 wbytes=4096 rios=1 wios=2\n")
            runclass.scope_main(["--class", "normal", "--repo", "r", "--kind", "k", "--state", d + "/s", "--textfile", d + "/t",
                                 "--", sys.executable, "-c", "pass"], cgroup=lambda: cg)
            body = open(d + "/t/stile_run.prom").read()
            self.assertIn('stile_run_write_bytes_total{class="normal",repo="r",kind="k"} 4096', body)
            self.assertIn('stile_run_read_bytes_total{class="normal",repo="r",kind="k"} 7', body)
            self.assertIn('stile_run_io_estimated_total{class="normal",repo="r",kind="k"} 0', body)

    def test_without_io_stat_proc_self_io_delta_is_the_exact_source(self):
        with tempfile.TemporaryDirectory() as cg, tempfile.TemporaryDirectory() as d:
            with mock.patch.object(runclass, "proc_io", side_effect=[(100, 1000), (700, 5096)]), \
                    mock.patch.object(runclass, "rusage_io", return_value=(512, 2048)):
                runclass.scope_main(["--class", "normal", "--repo", "r", "--kind", "k", "--state", d + "/s", "--textfile", d + "/t",
                                     "--", sys.executable, "-c", "pass"], cgroup=lambda: cg)
            body = open(d + "/t/stile_run.prom").read()
            self.assertIn('stile_run_write_bytes_total{class="normal",repo="r",kind="k"} 4096', body)
            self.assertIn('stile_run_read_bytes_total{class="normal",repo="r",kind="k"} 600', body)
            self.assertIn('stile_run_io_estimated_total{class="normal",repo="r",kind="k"} 0', body)

    def test_proc_io_parses_and_is_none_when_unreadable(self):
        with tempfile.TemporaryDirectory() as d:
            open(d + "/io", "w").write("rchar: 1\nread_bytes: 7\nwrite_bytes: 9\ncancelled_write_bytes: 0\n")
            self.assertEqual(runclass.proc_io(d + "/io"), (7, 9))
            self.assertIsNone(runclass.proc_io(d + "/missing"))

    @unittest.skipUnless(LINUX, "real /proc/self/io")
    def test_a_child_that_writes_shows_in_the_proc_io_delta(self):
        with disk_tmp(self) as d:
            runclass.scope_main(["--class", "normal", "--repo", "r", "--kind", "k", "--state", d + "/s", "--textfile", d + "/t", "--unscoped",
                                 "--", sys.executable, "-c", f"open({d!r}+'/x','wb').write(b'x'*(1<<20))"])
            body = open(d + "/t/stile_run.prom").read()
            w = [float(l.split()[-1]) for l in body.splitlines() if l.startswith("stile_run_write_bytes_total")][0]
            self.assertGreaterEqual(w, 1 << 20)

    def test_without_proc_io_the_record_falls_back_to_rusage_and_says_estimated(self):
        with tempfile.TemporaryDirectory() as cg, tempfile.TemporaryDirectory() as d:
            with mock.patch.object(runclass, "proc_io", return_value=None), mock.patch.object(runclass, "rusage_io", return_value=(512, 2048)):
                runclass.scope_main(["--class", "normal", "--repo", "r", "--kind", "k", "--state", d + "/s", "--textfile", d + "/t",
                                     "--", sys.executable, "-c", "pass"], cgroup=lambda: cg)
            body = open(d + "/t/stile_run.prom").read()
            self.assertIn('stile_run_write_bytes_total{class="normal",repo="r",kind="k"} 2048', body)
            self.assertIn('stile_run_io_estimated_total{class="normal",repo="r",kind="k"} 1', body)

    def test_io_accumulates_per_key(self):
        agg: dict = {}
        for _ in range(2):
            runclass.update_aggregate(agg, "normal", "r", "k", exit_code=0, cpu_usec=1, mem_peak=1, scoped=True, end=1.0,
                                      io=(1, 10, True))
        self.assertEqual((agg["normal|r|k"]["read_bytes"], agg["normal|r|k"]["write_bytes"]), (2, 20))

    @unittest.skipUnless(LINUX, "getrusage blocks")
    def test_rusage_io_is_block_multiples_of_512(self):
        r, w = runclass.rusage_io()
        self.assertEqual((r % 512, w % 512), (0, 0))


class LeftoverIoTests(unittest.TestCase):
    SCOPE = "stile-normal-r-w-nopane-k-ab12cd.scope"

    def fake(self, d, procs, ios):
        """A scope with cgroup.procs per relative directory in `procs`, and /proc/<pid> per `ios` (None: no io file)."""
        scope = os.path.join(d, self.SCOPE)
        for rel, pids in procs.items():
            os.makedirs(os.path.join(scope, rel), exist_ok=True)
            with open(os.path.join(scope, rel, "cgroup.procs"), "w") as f:
                f.write("".join(f"{p}\n" for p in pids))
        for pid, io in ios.items():
            os.makedirs(os.path.join(d, "proc", str(pid)))
            if io:
                with open(os.path.join(d, "proc", str(pid), "io"), "w") as f:
                    f.write(f"read_bytes: {io[0]}\nwrite_bytes: {io[1]}\n")
        return scope, os.path.join(d, "proc")

    def test_other_processes_are_summed_with_descendant_cgroups_and_without_the_wrapper(self):
        me = os.getpid()
        with tempfile.TemporaryDirectory() as d:
            scope, proc = self.fake(d, {".": [me, 11], "sub": [], "sub/deeper": [12]}, {me: (1000, 1000), 11: (1, 20), 12: (2, 300)})
            self.assertEqual(runclass.leftover_io(scope, proc), (3, 320, False))

    def test_a_gone_pid_is_skipped_and_an_unreadable_one_marks_the_figure(self):
        with tempfile.TemporaryDirectory() as d:
            scope, proc = self.fake(d, {".": [11, 12]}, {11: (1, 20)})
            self.assertEqual(runclass.leftover_io(scope, proc), (1, 20, False))
            os.makedirs(os.path.join(proc, "12"))  # still there, but its io cannot be read
            self.assertEqual(runclass.leftover_io(scope, proc), (1, 20, True))

    def test_only_the_runs_own_scope_is_read(self):
        env = {runclass.SCOPE_ENV: "normal:ab12cd:0"}
        own = "/cg/stile-normal.slice/" + self.SCOPE
        self.assertEqual(runclass.own_scope(own, "normal", env), own)
        for d, klass, e in ((None, "normal", env), ("/cg/stile-normal.slice", "normal", env), (own, "urgent", env),
                            (own, "normal", {}), (own.replace("ab12cd", "ffffff"), "normal", env)):
            self.assertIsNone(runclass.own_scope(d, klass, e), (d, klass, e))
        self.assertEqual(runclass.leftover_io(None), (0, 0, False))

    def record(self, d, scope, extra=()):
        """(read, write, estimated runs) of one run whose own /proc/self/io grew by (600, 4096)."""
        real_io, real_leftover = runclass.proc_io, runclass.leftover_io
        own = iter([(100, 1000), (700, 5096)])
        with mock.patch.object(runclass, "proc_io", lambda path="/proc/self/io":
                               next(own) if path == "/proc/self/io" else real_io(path)), \
                mock.patch.object(runclass, "leftover_io", lambda s: real_leftover(s, os.path.join(d, "proc"))), \
                mock.patch.dict(os.environ, {runclass.SCOPE_ENV: "normal:ab12cd:0"}):
            runclass.scope_main(["--class", "normal", "--repo", "r", "--kind", "k", "--state", d + "/s", "--textfile", d + "/t",
                                 *extra, "--", sys.executable, "-c", "pass"], cgroup=lambda: scope)
        with open(os.path.join(d, "s", "run-class.json")) as f:
            a = json.load(f)["normal|r|k"]
        return a["read_bytes"], a["write_bytes"], a["io_estimated"]

    @unittest.skipUnless(LINUX, "the wrapper is Linux only")
    def test_the_record_adds_leftovers_unless_io_stat_or_unscoped(self):
        for io_stat, extra, want in ((None, (), (601, 4116, 0)), (None, ("--unscoped",), (600, 4096, 0)),
                                     ("8:0 rbytes=5 wbytes=6\n", (), (5, 6, 0))):
            with tempfile.TemporaryDirectory() as d:
                scope, _ = self.fake(d, {".": [11]}, {11: (1, 20)})
                if io_stat:
                    with open(os.path.join(scope, "io.stat"), "w") as f:
                        f.write(io_stat)
                self.assertEqual(self.record(d, scope, extra), want, (io_stat, extra))

    @unittest.skipUnless(LINUX, "the wrapper is Linux only")
    def test_a_leftover_that_cannot_be_read_marks_the_run_estimated(self):
        with tempfile.TemporaryDirectory() as d:
            scope, _ = self.fake(d, {".": [11]}, {11: None})
            self.assertEqual(self.record(d, scope), (600, 4096, 1))


# The command starts a detached writer, waits until its data is on disk, and exits; the writer stays alive.
LEAVE_WRITER = """
import os, subprocess, sys, time
d = sys.argv[1]
writer = '''
import os, sys, time
d = sys.argv[1]
with open(d + "/data", "wb") as f:
    for _ in range(512):
        f.write(os.urandom(1024))
    f.flush()
    os.fsync(f.fileno())
with open("/proc/self/io") as f:
    io = f.read()
with open(d + "/ready.tmp", "w") as f:
    f.write(io)
os.rename(d + "/ready.tmp", d + "/ready")
time.sleep(120)
'''
p = subprocess.Popen([sys.executable, "-c", writer, d], start_new_session=True, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
with open(d + "/pid", "w") as f:
    f.write(str(p.pid))
end = time.monotonic() + 60
while not os.path.exists(d + "/ready") and time.monotonic() < end and p.poll() is None:
    time.sleep(0.05)
os._exit(0)
"""


@unittest.skipUnless(LINUX and runclass.systemd_available() and os.path.exists(runclass.CGROUP_ROOT + "/cgroup.controllers"),
                     "needs a systemd user manager and cgroup v2")
class RealLeftoverIoTests(unittest.TestCase):
    def test_writes_of_a_process_that_outlives_the_command_are_recorded(self):
        with disk_tmp(self) as d:
            env = {k: v for k, v in os.environ.items() if k != runclass.SCOPE_ENV}
            try:
                code, _ = runclass.run_classed(M, "wsl", "normal", [sys.executable, "-c", LEAVE_WRITER, d], label="leftover",
                                               state_dir=d + "/s", textfile_dir=d + "/t", environ=env,
                                               admit_wait_fn=lambda *a: None, proc_cgroup=d + "/none")
                if code != 0 and not os.path.exists(d + "/pid"):
                    self.skipTest("the user manager refused a scope")
                self.assertTrue(os.path.exists(d + "/ready"), "the writer did not finish")
                if runclass.proc_io(d + "/ready")[1] < 512 * 1024:
                    self.skipTest("/var/tmp does not count writes")
                with open(d + "/s/run-class.json") as f:
                    (a,) = json.load(f).values()
                print(f"recorded write_bytes={a['write_bytes']}", file=sys.stderr)
                self.assertGreaterEqual(a["write_bytes"], 512 * 1024)
            finally:  # stop the writer this test left behind, by its own pid
                if os.path.exists(d + "/pid"):
                    with open(d + "/pid") as f:
                        pid = int(f.read())
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass


class CgroupParseTests(unittest.TestCase):
    def test_cgroup_dir_reads_the_v2_line(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "cgroup")
            with open(path, "w") as f:
                f.write("0::/user.slice/x.scope\n")
            self.assertEqual(runclass.cgroup_dir(path, "/sys/fs/cgroup"), "/sys/fs/cgroup/user.slice/x.scope")


class CallerServiceTests(unittest.TestCase):
    MANAGER = "/user.slice/user-1000.slice/user@1000.service"

    def service_of(self, text):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "cgroup")
            with open(p, "w", encoding="utf-8") as f:
                f.write(text)
            return runclass.caller_service(p)

    def test_a_user_service_is_named_through_slices_and_sub_cgroups(self):
        for below, unit in (("app.slice/example.service", "example.service"),
                            ("example.service", "example.service"),
                            ("app.slice/example.service/payload/deeper", "example.service"),
                            ("app.slice/app-follow\\x2dmain.slice/follow-main@x.service", "follow-main@x.service"),
                            ("app.slice/example\\x2dcheck.service", "example\\x2dcheck.service"),
                            ("app.slice/_cpu.service", "cpu.service")):
            self.assertEqual(self.service_of(f"0::{self.MANAGER}/{below}\n"), unit, below)

    def test_a_scope_a_system_service_or_the_manager_is_no_service(self):
        for path in (f"{self.MANAGER}", f"{self.MANAGER}/init.scope", f"{self.MANAGER}/app.slice",
                     f"{self.MANAGER}/stile.slice/stile-agents.slice/pane-w1-p1.scope",
                     f"{self.MANAGER}/app.slice/pane.scope/inner.service",
                     "/user.slice/user-1000.slice/session-3.scope", "/system.slice/example.service", "/", ""):
            self.assertIsNone(self.service_of(f"0::{path}\n"), path)

    def test_an_unreadable_or_v1_cgroup_is_no_service(self):
        self.assertIsNone(runclass.caller_service(os.path.join("no", "such", "file")))
        self.assertIsNone(self.service_of(f"1:name=systemd:{self.MANAGER}/example.service\n"))

    def test_part_of_is_added_only_for_a_service_and_keeps_backslashes(self):
        plain = runclass.scope_argv("u.scope", "normal", ["x"])
        self.assertFalse([a for a in plain if "PartOf" in a])
        self.assertEqual(runclass.scope_argv("u.scope", "normal", ["x"], part_of=None), plain)
        argv = runclass.scope_argv("u.scope", "normal", ["x"], part_of="a\\x2db.service")
        self.assertIn("--property=PartOf=a\\\\x2db.service", argv[:argv.index("--")])
        self.assertEqual([a for a in argv if "PartOf" not in a], plain)


@unittest.skipUnless(LINUX and runclass.systemd_available(), "needs a systemd user manager")
class ServiceStopTests(unittest.TestCase):
    """Real units: a service runs `run_classed`, which starts a real scope. Only the units made here are stopped."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        # a backslash and an @ in the name: both must reach PartOf= unchanged
        self.service = f"stiletest\\x2d{secrets.token_hex(4)}@x.service"

    def systemctl(self, *args):
        return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=30, check=False).stdout.strip()

    def until(self, check, what):
        end = time.monotonic() + 15
        while not check():
            if time.monotonic() > end:
                self.fail(f"timed out waiting for {what}")
            time.sleep(0.1)

    def start(self, script):
        """Start the service; its run writes its cgroup to a file, then does `script`. Return the run's scope unit."""
        seen = os.path.join(self.dir, "cgroup")
        cmd = ["sh", "-c", f'cat /proc/self/cgroup > "{seen}.tmp" && mv "{seen}.tmp" "{seen}"; {script}']
        driver = ("from stile import runclass\n"
                  f"runclass.run_classed(None, None, 'background', {cmd!r}, memory_max=0, state_dir={self.dir!r},\n"
                  f"                     textfile_dir={self.dir!r}, cwd={self.dir!r}, admit_wait_fn=lambda *a: None)\n")
        self.addCleanup(self.systemctl, "stop", self.service)
        r = subprocess.run(["systemd-run", "--user", "--quiet", "--collect", f"--unit={self.service}",
                            f"--setenv=PYTHONPATH={os.path.dirname(os.path.dirname(os.path.abspath(runclass.__file__)))}",
                            "--", sys.executable, "-c", driver], capture_output=True, text=True, timeout=30, check=False)
        if r.returncode:
            self.skipTest(f"the user manager refused a service: {r.stderr.strip()}")
        self.until(lambda: os.path.exists(seen), "the run to start")
        with open(seen, encoding="utf-8") as f:
            scope = f.read().strip().rsplit("/", 1)[1]
        self.assertTrue(scope.startswith("stile-background-") and scope.endswith(".scope"), scope)
        self.addCleanup(self.systemctl, "stop", scope)
        return scope

    def test_stopping_the_service_stops_the_runs_scope(self):
        scope = self.start("sleep 20")
        self.systemctl("stop", self.service)
        self.until(lambda: self.systemctl("is-active", scope) != "active", f"{scope} to stop")

    def test_a_run_that_ends_normally_leaves_its_daemon_running(self):
        scope = self.start("sleep 20 >/dev/null 2>&1 &")
        self.until(lambda: self.systemctl("is-active", self.service) not in ("active", "deactivating"), "the service to end")
        time.sleep(0.5)  # a propagated stop would have been queued by now
        self.assertEqual(self.systemctl("is-active", scope), "active")


@unittest.skipUnless(LINUX and runclass.systemd_available(), "needs a systemd user manager")
class StopTests(unittest.TestCase):
    """Real scopes: a `run_classed` caller in its own process is signalled. Only processes and scopes made here are stopped."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.env = {k: v for k, v in os.environ.items() if k != runclass.SCOPE_ENV}  # the suite may itself run in a scope
        self.env["PYTHONPATH"] = os.path.dirname(os.path.dirname(os.path.abspath(runclass.__file__)))

    def driver(self, script):
        """Python source of a `stile run` caller running `script` in bash, `$D` being the test's directory."""
        cmd = ["bash", "-c", f"D='{self.dir}'; {script}"]
        short = ("import sys; from stile import runclass as r; r.STOP_GRACE_S, r.STOP_KILL_S = 1.0, 2.0; "
                 "sys.exit(r.scope_main(sys.argv[1:]))")  # the wrapper, with short stop times
        return ("import subprocess, sys\nfrom stile import runclass\n"
                "def popen(argv, **k):\n"
                "    if 'stile.runclass' in argv:  # a nested run starts its command itself\n"
                "        i = argv.index('stile.runclass')\n"
                f"        argv = [*argv[:i - 1], '-c', {short!r}, *argv[i + 1:]]\n"
                "    return subprocess.Popen(argv, **k)\n"
                f"sys.exit(runclass.run_classed(None, None, 'background', {cmd!r}, memory_max=0, state_dir={self.dir!r}, popen=popen,\n"
                f"    textfile_dir={self.dir!r}, cwd={self.dir!r}, admit_wait_fn=lambda *a: None)[0])\n")

    def start(self, script):
        p = subprocess.Popen([sys.executable, "-c", self.driver("cat /proc/self/cgroup > $D/cgroup; " + script)], env=self.env)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return p

    def pid(self, name):
        """The pid a script wrote to $D/<name> (written whole: tmp file then rename); it is killed at cleanup."""
        path = os.path.join(self.dir, name)
        end = time.monotonic() + 30
        while not os.path.exists(path):
            self.assertLess(time.monotonic(), end, f"no {name}")
            time.sleep(0.05)
        with open(path, encoding="utf-8") as f:
            pid = int(f.read())
        fd = os.pidfd_open(pid)  # a pidfd, so cleanup can never hit a reused pid
        self.addCleanup(os.close, fd)
        self.addCleanup(self.kill, fd)
        return pid

    def kill(self, fd):
        try:
            signal.pidfd_send_signal(fd, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def alive(self, pid):
        try:
            with open(f"/proc/{pid}/stat", encoding="utf-8") as f:
                return f.read().rsplit(")", 1)[1].split()[0] != "Z"
        except OSError:
            return False

    def scope_dir(self):
        with open(os.path.join(self.dir, "cgroup"), encoding="utf-8") as f:
            return runclass.CGROUP_ROOT + f.read().strip().split("::", 1)[1]

    @staticmethod
    def mark(name, pid="$!"):
        return f"echo {pid} > $D/{name}.tmp; mv $D/{name}.tmp $D/{name}"

    def test_term_ends_grandchildren_and_writes_the_record(self):
        # one plain, one that ignores TERM (needs the KILL), one in its own session
        p = self.start(f"sleep 100 & {self.mark('plain')}; (trap '' TERM; exec sleep 100) & {self.mark('deaf')}; "
                       f"setsid sleep 100 & {self.mark('detached')}; {self.mark('main', '$$')}; exec sleep 100")
        pids = [self.pid(n) for n in ("main", "plain", "deaf", "detached")]
        scope = self.scope_dir()
        p.send_signal(signal.SIGTERM)
        self.assertEqual(p.wait(timeout=60), 128 + signal.SIGTERM)
        self.assertEqual([pid for pid in pids if self.alive(pid)], [])
        self.assertEqual(runclass.scope_pids(scope)[0], set())
        self.assertTrue(os.path.exists(os.path.join(self.dir, "run-class.json")))

    def test_a_command_that_ignores_the_signal_is_ended_after_the_grace_time(self):
        p = self.start(f"trap '' HUP TERM; sleep 100 & {self.mark('child')}; {self.mark('main', '$$')}; wait")
        pids = [self.pid("main"), self.pid("child")]
        t = time.monotonic()
        p.send_signal(signal.SIGHUP)
        self.assertEqual(p.wait(timeout=60), 128 + signal.SIGKILL)
        self.assertGreaterEqual(time.monotonic() - t, 1.0)  # the grace time the driver set
        self.assertEqual([pid for pid in pids if self.alive(pid)], [])

    def test_a_normal_exit_leaves_a_background_process_alive(self):
        p = self.start(f"sleep 100 >/dev/null 2>&1 & {self.mark('daemon')}")
        daemon = self.pid("daemon")  # first, so it is stopped even when an assert fails
        self.assertEqual(p.wait(timeout=60), 0)
        self.assertTrue(self.alive(daemon))

    def test_stopping_a_nested_run_leaves_the_outer_runs_processes(self):
        with open(os.path.join(self.dir, "inner.py"), "w", encoding="utf-8") as f:
            f.write(self.driver(f"sleep 100 & {self.mark('inner_child', '$$')}; wait"))
        p = self.start(f"sleep 100 & {self.mark('sibling')}; {sys.executable} $D/inner.py & {self.mark('inner')}; "
                       f"wait $!; {self.mark('inner_rc', '$?')}; wait")
        sibling, inner, child = self.pid("sibling"), self.pid("inner"), self.pid("inner_child")
        os.kill(inner, signal.SIGTERM)
        end = time.monotonic() + 30
        while not os.path.exists(os.path.join(self.dir, "inner_rc")):
            self.assertLess(time.monotonic(), end, "the inner run did not end")
            time.sleep(0.05)
        self.assertFalse(self.alive(child))
        self.assertTrue(self.alive(sibling))
        self.assertIsNone(p.poll())
        p.send_signal(signal.SIGTERM)
        p.wait(timeout=60)
        self.assertFalse(self.alive(sibling))


class RunClassedTests(unittest.TestCase):
    def run_it(self, klass, rc, available=True, cmd=("echo", "hi"), **kw):
        popped, released, waits = [], [], []
        patcher = mock.patch.object(runclass, "is_windows", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.signals = signals = []

        class P:
            pid = 777

            def __init__(self, argv, **k):
                popped.append((argv, k))
                for s in kw.get("during_spawn", ()):
                    os.kill(os.getpid(), s)

            def send_signal(self, n):
                signals.append(n)

            def wait(self):
                return rc

        code, info = runclass.run_classed(
            M, "wsl", klass, list(cmd), state_dir="/s", textfile_dir="/t", cwd="/tmp", environ={"HERDR_PANE_ID": "w1:p2", "PATH": "/usr/bin"},
            popen=P, available=available, suffix="abc123", label=kw.get("label"),
            admit_wait_fn=lambda *a, **k: waits.append(a))
        return code, info, popped, released, waits

    def test_scoped_run_builds_the_systemd_run_command_and_passes_the_exit_code(self):
        code, info, popped, released, waits = self.run_it("background", 5, label="probe")
        argv, kw = popped[0]
        self.assertEqual(code, 5)
        self.assertEqual(argv[:4], ["systemd-run", "--user", "--scope", "--slice=stile-background.slice"])
        self.assertTrue(info["unit"].startswith("stile-background-") and info["unit"].endswith("-w1_p2-probe-abc123.scope"))
        self.assertIn(f"--unit={info['unit']}", argv)
        self.assertEqual(argv[argv.index("-m") + 1], "stile.runclass")
        self.assertEqual(argv[-3:], ["--", "echo", "hi"][-3:])
        self.assertNotIn("--unscoped", argv)
        self.assertEqual(waits[0][2], "background")
        for key, val in runclass.DEFAULT_CHILD_ENV.items():
            self.assertEqual(kw["env"][key], val)

    def test_dotnet_daemon_env_defaults_and_overrides(self):
        class P:
            pid = 777

            def __init__(self, argv, **k):
                popped.append(k.get("env", {}))

            def send_signal(self, n):
                pass

            def wait(self):
                return 0

        overrides = {
            "MSBUILDDISABLENODEREUSE": "0",
            "UseSharedCompilation": "true",
            "DOTNET_CLI_USE_MSBUILD_SERVER": "1",
        }
        with mock.patch.object(runclass, "is_windows", return_value=False):
            for available in (True, False):
                for caller_env, expected in (
                    ({"PATH": "/usr/bin"}, runclass.DEFAULT_CHILD_ENV),
                    ({"PATH": "/usr/bin", **overrides}, overrides),
                ):
                    popped = []
                    with mock.patch("sys.stderr"):
                        runclass.run_classed(
                            M, "wsl", "normal", ["echo", "hi"],
                            state_dir="/s", textfile_dir="/t", cwd="/tmp",
                            environ=caller_env, popen=P, available=available,
                            admit_wait_fn=lambda *a, **k: None,
                        )
                    for key, val in expected.items():
                        self.assertEqual(popped[0][key], val, (available, key, caller_env))
                    if expected is runclass.DEFAULT_CHILD_ENV:
                        for key in runclass.DEFAULT_CHILD_ENV:
                            self.assertNotIn(key, caller_env)

        # Nested run_in_place also defaults dotnet daemon env vars and preserves overrides.
        for caller_env, expected in (({}, runclass.DEFAULT_CHILD_ENV), (overrides, overrides)):
            popped = []
            runclass.run_in_place(
                ("normal", False), "normal", ["echo", "hi"], None,
                cwd=None, environ=caller_env, popen=P,
            )
            for key, val in expected.items():
                self.assertEqual(popped[0][key], val, (key, caller_env))

    def test_gpu_class_uses_stile_gpu_slice(self):
        code, info, popped, _, waits = self.run_it("gpu", 0, label="infer")
        self.assertEqual(code, 0)
        self.assertEqual(popped[0][0][:4], ["systemd-run", "--user", "--scope", "--slice=stile-gpu.slice"])
        self.assertTrue(info["unit"].startswith("stile-gpu-") and info["unit"].endswith("-w1_p2-infer-abc123.scope"))
        self.assertEqual(waits[0][2], "gpu")

    @unittest.skipUnless(POSIX, "sends a real signal to this process")
    def test_a_signal_during_the_spawn_is_forwarded_once_the_child_exists(self):
        old = signal.getsignal(signal.SIGTERM)
        self.run_it("normal", 0, during_spawn=(signal.SIGTERM, signal.SIGQUIT))
        self.assertEqual(self.signals, [signal.SIGTERM, signal.SIGQUIT])
        self.assertEqual(signal.getsignal(signal.SIGTERM), old)  # handlers restored

    def test_sigint_is_forwarded_only_without_a_terminal(self):
        f = runclass.Forwarder(isatty=lambda: True)
        try:
            f.attach(N(send_signal=lambda n: self.fail("forwarded")))
            f._on(signal.SIGINT, None)
        finally:
            f.restore()
        got = []
        f = runclass.Forwarder(isatty=lambda: False)
        try:
            f.attach(N(send_signal=got.append))
            f._on(signal.SIGINT, None)
        finally:
            f.restore()
        self.assertEqual(got, [signal.SIGINT])

    def test_a_terminals_sigint_is_not_a_stop(self):
        stops = []
        for isatty, sigint_stops in ((True, False), (False, True)):
            f = runclass.Forwarder(isatty=lambda: isatty, on_stop=lambda: stops.append(1))
            try:
                f._on(signal.SIGINT, None)
                self.assertEqual((f.stopped, f.tty_int), (sigint_stops, not sigint_stops))
            finally:
                f.restore()
        self.assertEqual(stops, [1])

    def test_signal_death_of_the_child_is_128_plus_signal(self):
        code, *_ = self.run_it("normal", -signal.SIGTERM)
        self.assertEqual(code, 128 + signal.SIGTERM)

    def test_fallback_without_systemd_runs_the_wrapper_unscoped_and_warns(self):
        with mock.patch("sys.stderr") as err:
            code, info, popped, released, _ = self.run_it("normal", 0, available=False)
        argv = popped[0][0]
        self.assertEqual(argv[0], sys.executable)
        self.assertIn("--unscoped", argv)
        self.assertFalse(info["scoped"])
        self.assertIn("without a scope", info["fallback"])
        self.assertTrue(any("warning" in str(c) for c in err.write.call_args_list))

    def test_bad_arguments(self):
        with self.assertRaises(Usage):
            runclass.run_classed(M, "wsl", "weird", ["x"], state_dir="/s", textfile_dir="/t")
        with self.assertRaises(Usage):
            runclass.run_classed(M, "wsl", "normal", [], state_dir="/s", textfile_dir="/t")

    @unittest.skipUnless(LINUX, "runs the wrapper with getrusage and sh")
    def test_end_to_end_unscoped_exit_code_and_stdio(self):
        # the real wrapper in a real subprocess, no systemd: stdout stays attached, the exit code comes back
        with tempfile.TemporaryDirectory() as d:
            env = dict(os.environ, PYTHONPATH=os.getcwd())
            r = subprocess.run([sys.executable, "-m", "stile.runclass", "--class", "background", "--repo", "r", "--kind", "k",
                                "--state", d + "/s", "--textfile", d + "/t", "--unscoped", "--", "sh", "-c", "echo out; exit 9"],
                               capture_output=True, text=True, env=env)
            self.assertEqual((r.returncode, r.stdout.strip()), (9, "out"))
            self.assertTrue(os.path.exists(d + "/t/stile_run.prom"))


class NestedRunTests(unittest.TestCase):
    """A `stile run --class` inside an admitted run runs in place: no admission, scope or record."""
    RID = "abc123"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cg = os.path.join(self.tmp.name, "cgroup")
        self.state = os.path.join(self.tmp.name, "state")
        self.set_cgroup(f"stile-normal-r-w-nopane-k-{self.RID}.scope")
        p = mock.patch.object(runclass, "is_windows", return_value=False)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(runclass, "nested_outer", wraps=lambda env, sd, **k: self.real(env, sd, proc_cgroup=self.cg, **k))
        self.real = runclass.nested_outer
        p.start()
        self.addCleanup(p.stop)

    def set_cgroup(self, scope):
        with open(self.cg, "w") as f:
            f.write(f"0::/user.slice/user-1000.slice/user@1000.service/stile-normal.slice/{scope}\n")

    def run_nested(self, klass, marker, rc=0, **kw):
        waits, popped = [], []

        class P:
            pid = 5

            def __init__(self, argv, **k):
                popped.append((argv, k))

            def send_signal(self, n):
                pass

            def wait(self):
                return rc

        env = {"PATH": "/usr/bin"}
        if marker:
            env[runclass.SCOPE_ENV] = marker
        with mock.patch("sys.stderr") as err:
            code, info = runclass.run_classed(M, "wsl", klass, ["echo", "hi"], state_dir=self.state, textfile_dir=self.tmp.name + "/t",
                                              cwd="/tmp", environ=env, popen=P, available=True, suffix="def456",
                                              admit_wait_fn=lambda *a, **k: waits.append(a),
                                              **kw)
        return code, info, popped, waits, "".join(str(c.args[0]) for c in err.write.call_args_list)

    def assert_in_place(self, popped, waits):
        self.assertEqual(waits, [])  # no admission
        self.assertEqual([a for a, _ in popped], [["echo", "hi"]])  # the command itself, no systemd-run or wrapper
        self.assertFalse(os.path.exists(self.state))  # no record
        self.assertFalse(os.path.exists(self.tmp.name + "/t"))

    def test_same_class_runs_in_place_and_passes_the_exit_code(self):
        code, info, popped, waits, err = self.run_nested("normal", f"normal:{self.RID}:0", rc=7)
        self.assertEqual(code, 7)
        self.assert_in_place(popped, waits)
        self.assertEqual(err, "")
        self.assertTrue(info["nested"])

    def test_lower_class_runs_in_place_silently(self):
        code, _, popped, waits, err = self.run_nested("background", f"normal:{self.RID}:0")
        self.assert_in_place(popped, waits)
        self.assertEqual((code, err), (0, ""))

    def test_higher_class_runs_in_place_with_one_note(self):
        code, _, popped, waits, err = self.run_nested("urgent", f"normal:{self.RID}:0", rc=3)
        self.assert_in_place(popped, waits)
        self.assertEqual(code, 3)
        self.assertEqual(err.count("keeping normal"), 1)

    def test_memory_max_is_ignored_with_a_note(self):
        _, _, popped, waits, err = self.run_nested("normal", f"normal:{self.RID}:0", memory_max=1 << 30)
        self.assert_in_place(popped, waits)
        self.assertIn("outer run has no cap", err)
        _, _, _, _, err = self.run_nested("normal", f"normal:{self.RID}:1", memory_max=1 << 30)
        self.assertIn("outer run's cap governs", err)
        _, _, _, _, err = self.run_nested("background", f"normal:{self.RID}:0", memory_max=0)
        self.assertEqual(err, "")  # --memory-max none where nothing caps: nothing was ignored
        _, _, _, _, err = self.run_nested("background", f"normal:{self.RID}:1", memory_max=0)
        self.assertIn("outer run's cap governs", err)

    def test_a_stale_marker_in_another_cgroup_gets_normal_admission(self):
        self.set_cgroup("some-daemon.service")
        code, info, popped, waits, _ = self.run_nested("normal", f"normal:{self.RID}:0")
        self.assertEqual(waits[0][2], "normal")  # admitted again
        self.assertEqual(popped[0][0][0], "systemd-run")
        self.assertNotIn("nested", info)

    def test_a_marker_for_another_run_id_or_class_does_not_match(self):
        for marker in (f"normal:ffffff:0", f"urgent:{self.RID}:0", "junk", "normal:abc123"):
            _, _, _, waits, _ = self.run_nested("normal", marker)
            self.assertEqual(waits[0][2], "normal", marker)

    def test_outer_run_exports_the_marker_to_its_command(self):
        _, _, popped, _, _ = self.run_nested("normal", None, memory_max=1 << 30)
        self.assertEqual(popped[0][1]["env"][runclass.SCOPE_ENV], "normal:def456:1")

    def test_windows_needs_a_live_run_record(self):
        env = {runclass.SCOPE_ENV: f"normal:{self.RID}:0"}
        self.assertIsNone(runclass.nested_outer(env, self.state, windows=True))
        os.makedirs(self.state + "/live")
        live = self.state + f"/live/{self.RID}"
        open(live, "w").close()
        self.assertIsNone(runclass.nested_outer(env, self.state, windows=True))  # an unreadable record is no record
        with open(live, "w") as f:
            f.write(runclass.live_record(os.getpid()))
        self.assertEqual(runclass.nested_outer(env, self.state, windows=True), ("normal", False))

    def test_windows_live_record_must_name_the_same_live_process(self):
        env = {runclass.SCOPE_ENV: f"normal:{self.RID}:0"}
        os.makedirs(self.state + "/live")
        live = self.state + f"/live/{self.RID}"
        for rec in (runclass.live_record(os.getpid(), lambda pid: 111),  # the pid has been reused: another start stamp
                    json.dumps({"pid": 2 ** 22 + 12345, "start": 5}),    # gone
                    json.dumps({"pid": os.getpid(), "start": None})):    # the writer could not stamp it
            with open(live, "w") as f:
                f.write(rec)
            self.assertIsNone(runclass.nested_outer(env, self.state, windows=True), rec)

    def test_windows_job_membership_is_required_when_the_run_has_a_job(self):
        env = {runclass.SCOPE_ENV: f"normal:{self.RID}:0"}
        os.makedirs(self.state + "/live")
        with open(self.state + f"/live/{self.RID}", "w") as f:
            f.write(runclass.live_record(os.getpid()))
        from stile import winjob
        for in_job, want in ((False, None), (True, ("normal", False)), (None, ("normal", False))):  # None: the run had no job
            with mock.patch.object(winjob, "in_named_job", return_value=in_job) as m:
                self.assertEqual(runclass.nested_outer(env, self.state, windows=True), want, in_job)
                m.assert_called_with(f"stile-run-{self.RID}")

    def test_sweep_removes_dead_live_files_and_keeps_live_ones(self):
        live = self.state + "/live"
        os.makedirs(live)
        with open(live + "/alive1", "w") as f:
            f.write(runclass.live_record(os.getpid()))
        with open(live + "/dead01", "w") as f:
            f.write(json.dumps({"pid": 2 ** 22 + 12345, "start": 5}))
        with open(live + "/junk01", "w") as f:
            f.write("77")
        runclass.sweep_live(live)
        self.assertEqual(sorted(os.listdir(live)), ["alive1"])

    def test_forwarder_survives_windows_refusing_sigint(self):
        class Child:
            def send_signal(self, n):
                raise ValueError("Unsupported signal: 2")
        fwd = runclass.Forwarder(isatty=lambda: False)
        self.addCleanup(fwd.restore)
        fwd.attach(Child())
        fwd._on(signal.SIGINT, None)  # must not raise

    @unittest.skipUnless(LINUX, "real subprocess")
    def test_real_command_exit_code_and_output_pass_through(self):
        os.makedirs(self.state, exist_ok=True)
        real = runclass.run_in_place(("normal", False), "background", ["sh", "-c", "echo out; exit 9"], None, cwd=None,
                                     environ=os.environ)
        self.assertEqual(real, 9)


class MemoryCapTests(unittest.TestCase):
    """A background run without --memory-max gets the machine file's background_memory_max (issue 233)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = self.tmp.name

    def run_linux(self, klass, cap=8 * 1024 ** 3, available=True, environ=None, **kw):
        popped = []

        class P:
            pid = 5

            def __init__(self, argv, **k):
                popped.append((argv, k))

            def send_signal(self, n):
                pass

            def wait(self):
                return 0
        m = N(placements={"wsl": N(admit=FACTS, disks=(), background_memory_max=cap)})
        with mock.patch.object(runclass, "is_windows", return_value=False), mock.patch("sys.stderr") as err:
            runclass.run_classed(m, "wsl", klass, ["echo", "hi"], state_dir=self.d + "/s", textfile_dir=self.d + "/t",
                                 cwd="/tmp", environ=environ or {}, popen=P, available=available, suffix="def456",
                                 admit_wait_fn=lambda *a, **k: None, **kw)
        return popped[0], "".join(str(c.args[0]) for c in err.write.call_args_list)

    def capped(self, argv):
        return [a for a in argv if a.startswith("--property=Memory")]  # MemoryMax and MemorySwapMax

    def test_background_gets_the_machine_default_and_says_so(self):
        (argv, k), err = self.run_linux("background")
        self.assertEqual(self.capped(argv), ["--property=MemoryMax=8589934592", "--property=MemorySwapMax=0"])
        self.assertEqual(k["env"][runclass.SCOPE_ENV], "background:def456:1")
        self.assertIn("memory cap 8G (default for background; --memory-max to change)", err)
        (argv, _), err = self.run_linux("background", cap=1536 * 1024 ** 2)
        self.assertEqual(self.capped(argv)[0], "--property=MemoryMax=1610612736")
        self.assertIn("memory cap 1536M (default", err)

    def test_other_classes_get_no_default_and_no_line(self):
        for klass in ("urgent", "normal", "gpu"):
            (argv, k), err = self.run_linux(klass)
            self.assertEqual((self.capped(argv), err), ([], ""), klass)
            self.assertEqual(k["env"][runclass.SCOPE_ENV], f"{klass}:def456:0")
            (argv, _), err = self.run_linux(klass, memory_max=1 << 30)
            self.assertEqual((len(self.capped(argv)), err), (2, ""), klass)

    def test_a_given_size_overrides_and_none_removes_the_cap(self):
        (argv, _), err = self.run_linux("background", memory_max=16 * 1024 ** 3)
        self.assertEqual(self.capped(argv)[0], "--property=MemoryMax=17179869184")
        self.assertIn("memory cap 16G (--memory-max)", err)
        for kw in ({"memory_max": 0}, {"cap": None}):
            (argv, k), err = self.run_linux("background", **kw)
            self.assertEqual((self.capped(argv), err), ([], ""), kw)
            self.assertEqual(k["env"][runclass.SCOPE_ENV], "background:def456:0")

    def test_without_a_scope_the_default_is_reported_as_not_applied(self):
        _, err = self.run_linux("background", available=False)
        self.assertIn("memory cap 8G needs a systemd scope and is not applied", err)
        self.assertNotIn("default for background", err)

    def run_win(self, klass, rc, job, interrupt=False, cap=8 * 1024 ** 3, **kw):
        class P:
            def __init__(self, argv, **k):
                pass

            def wait(self, timeout=None):
                if interrupt and timeout is None:
                    raise KeyboardInterrupt
                return rc
        m = N(placements={"wsl": N(admit=FACTS, disks=(), background_memory_max=cap)})
        with mock.patch.object(runclass, "is_windows", return_value=True), mock.patch("sys.stderr") as err, \
                mock.patch("stile.winjob.Job.open", return_value=job) as opened:
            runclass.run_classed(m, "wsl", klass, ["tool"], state_dir=self.d + "/s", textfile_dir=self.d + "/t",
                                 cwd=os.getcwd(), environ={}, popen=P, admit_wait_fn=lambda *a, **k: None, **kw)
        return opened.call_args.args[1], "".join(str(c.args[0]) for c in err.write.call_args_list)

    def test_windows_gives_the_job_the_default_a_given_size_or_no_limit(self):
        for klass, kw, limit, line in (
                ("background", {}, 8 * 1024 ** 3, "memory cap 8G (default for background; --memory-max to change)"),
                ("background", {"memory_max": 16 * 1024 ** 3}, 16 * 1024 ** 3, "memory cap 16G (--memory-max)"),
                ("background", {"memory_max": 0}, None, ""), ("background", {"cap": None}, None, ""),
                ("normal", {}, None, ""), ("normal", {"memory_max": 1 << 30}, 1 << 30, "")):
            cap, err = self.run_win(klass, 0, FakeJob(), **kw)
            self.assertEqual(cap, limit, (klass, kw))
            self.assertEqual(err, f"stile run: {line}\n" if line else "", (klass, kw))

    def test_windows_caps_the_job_and_names_the_cap_when_the_run_dies_at_it(self):
        hit = FakeJob(figures=(1, 8 * 1024 ** 3 - 1, 1, 2))
        cap, err = self.run_win("background", 1, hit)
        self.assertEqual(cap, 8 * 1024 ** 3)
        self.assertIn("peak memory was 8.0G of the cap 8G", err)  # what is known: Windows does not say the cap was hit
        self.assertNotIn("hit its memory cap", err)
        self.assertIn("--memory-max none", err)
        cap, err = self.run_win("background", 1, FakeJob(figures=(1, 100, 1, 2)))
        self.assertNotIn("peak memory", err)
        _, err = self.run_win("background", 1, hit, interrupt=True)
        self.assertNotIn("peak memory", err)
        cap, err = self.run_win("background", 0, FakeJob(), memory_max=0)
        self.assertEqual((cap, err), (None, ""))
        cap, err = self.run_win("background", 0, None)
        self.assertIn("the memory cap of 8G is not applied", err)

    def run_wrapper(self, rc, events, limit="2147483648", rid=None):
        scope = self.d + "/stile-background-r-w-nopane-k-def456.scope"
        os.makedirs(scope, exist_ok=True)
        for name, text in (("memory.max", limit), ("memory.events", events)):
            with open(os.path.join(scope, name), "w") as f:
                f.write(text + "\n")

        class P:
            stdout = stderr = None

            def __init__(self, argv, **k):
                pass

            def wait(self):
                return rc
        argv = ["--class", "background", "--repo", "r", "--kind", "k", "--state", self.d + "/s", "--textfile",
                self.d + "/t", *(["--run-id", rid] if rid else []), "--", "x"]
        with mock.patch.dict(os.environ, {runclass.SCOPE_ENV: "background:def456:1"}), mock.patch("sys.stderr") as err, \
                mock.patch.object(results.Tee, "__init__", return_value=None), mock.patch.object(results.Tee, "close"), \
                mock.patch.object(results, "update"), mock.patch.object(results, "finish"):
            runclass.scope_main(argv, popen=P, cgroup=lambda: scope)
        return "".join(str(c.args[0]) for c in err.write.call_args_list)

    @unittest.skipUnless(LINUX, "cgroups")
    def test_a_run_the_kernel_killed_at_its_cap_says_so(self):
        err = self.run_wrapper(-9, "oom 1\noom_kill 1")
        self.assertIn("hit its memory cap of 2G", err)
        self.assertIn("--memory-max none", err)
        for rc, events, limit in ((1, "oom 0\noom_kill 1", "2147483648"),  # the machine ran out, not the cap
                                  (1, "oom 0\noom_kill 0", "2147483648"), (0, "oom 1\noom_kill 0", "2147483648"),
                                  (1, "oom 1\noom_kill 1", "max")):
            self.assertNotIn("memory cap", self.run_wrapper(rc, events, limit), (rc, events, limit))

    @unittest.skipUnless(LINUX, "cgroups")
    def test_a_run_that_exits_0_after_a_kill_at_the_cap_says_so_and_is_no_pass(self):
        os.makedirs(results.results_dir(self.d + "/s"), exist_ok=True)
        err = self.run_wrapper(0, "oom 1\noom_kill 1", rid="r1")
        self.assertIn("a process in the run was killed at the memory cap of 2G; the run itself exited 0", err)
        self.assertNotIn("the run hit", err)
        self.assertTrue(results.voided(self.d + "/s", "r1"))
        self.assertFalse(results.voided(self.d + "/s", "r2"))
        outer = self.d + "/outer.void"
        with mock.patch.dict(os.environ, {results.VOID_ENV: outer}):
            self.run_wrapper(0, "oom 1\noom_kill 1")
        self.assertTrue(os.path.exists(outer))  # a run without a key voids the keyed run around it

    @unittest.skipUnless(LINUX, "cgroups")
    def test_a_nested_keyed_run_with_a_kill_at_the_cap_is_no_pass(self):
        scope = self.d + "/scope"
        os.makedirs(scope)
        os.makedirs(results.results_dir(self.d + "/s"))

        def events(text):
            with open(scope + "/memory.events", "w") as f:
                f.write(text)
        with open(scope + "/memory.max", "w") as f:
            f.write("2147483648\n")

        class P:
            stdout = stderr = None
            kill = True

            def __init__(self, argv, **k):
                pass

            def wait(self):
                if self.kill:
                    events("oom 2\noom_kill 2\n")
                return 0
        for rid, kill in (("r1", True), ("r2", False)):
            events("oom 1\noom_kill 1\n")  # an earlier stage's kill is not this one's
            P.kill = kill
            with mock.patch.object(runclass, "cgroup_dir", return_value=scope), mock.patch.object(results, "update"), \
                    mock.patch.object(results.Tee, "__init__", return_value=None), mock.patch.object(results.Tee, "close"), \
                    mock.patch.object(results, "finish"):
                runclass.run_in_place(("normal", True), "normal", ["x"], None, cwd=None, environ={}, popen=P,
                                      state_dir=self.d + "/s", run_id=rid)
            self.assertEqual(results.voided(self.d + "/s", rid), kill, rid)

    @unittest.skipUnless(LINUX, "cgroups")
    def test_a_keyed_run_killed_at_its_cap_says_so_in_its_log(self):
        os.makedirs(os.path.dirname(results.log_path(self.d + "/s", "r1")), exist_ok=True)
        self.run_wrapper(-9, "oom 1\noom_kill 1", rid="r1")
        with open(results.log_path(self.d + "/s", "r1"), encoding="utf-8") as f:
            self.assertIn("hit its memory cap of 2G", f.read())


class FakeJob:
    def __init__(self, ok=True, figures=(2_000_000, 5_000, 111, 222)):
        self.ok, self.figures, self.assigned, self.closed = ok, figures, [], False

    def assign(self, child):
        self.assigned.append(child)
        return self.ok

    def usage(self):
        return self.figures

    def resume(self, proc):
        self.resumed = getattr(self, "resumed", 0) + 1
        return getattr(self, "resume_ok", True)

    def terminate(self):
        self.terminated = True
        return True

    def close(self):
        self.closed = True


class WindowsPathTests(unittest.TestCase):
    """After admission the command runs directly at the class's priority, in a job object that gives the exit record."""

    def run_win(self, klass, rc, job=None, environ=None, cwd=None, interrupt=False, memory_max=None):
        popped, released, waits = [], [], []

        class P:
            def __init__(self, argv, **k):
                popped.append((argv, k))

            def wait(self, timeout=None):
                if interrupt and timeout is None:
                    raise KeyboardInterrupt
                return rc
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        job = job or FakeJob()
        with mock.patch.object(runclass, "is_windows", return_value=True):
            code, info = runclass.run_classed(M, "wsl", klass, ["tool", "arg"], state_dir=d + "/s", textfile_dir=d + "/t",
                                              cwd=cwd or os.getcwd(), environ=environ or {}, popen=P,
                                              admit_wait_fn=lambda *a, **k: waits.append(a), job_factory=lambda: job, memory_max=memory_max)
        return code, info, popped, released, waits, d, job

    def test_live_file_exists_while_the_command_runs_and_is_gone_after(self):
        seen = []
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        live = d + "/s/live"

        class P:
            def __init__(self, argv, env=None, **k):
                rid = env[runclass.SCOPE_ENV].split(":")[1]
                seen.append((rid, os.path.exists(f"{live}/{rid}"), runclass.live_is_alive(f"{live}/{rid}")))

            def wait(self, timeout=None):
                return 0
        os.makedirs(live)
        with open(live + "/stale1", "w") as f:  # a hard-killed outer run's leftover is swept
            f.write(json.dumps({"pid": 2 ** 22 + 12345, "start": 5}))
        with mock.patch.object(runclass, "is_windows", return_value=True):
            runclass.run_classed(M, "wsl", "normal", ["tool"], state_dir=d + "/s", textfile_dir=d + "/t", cwd=os.getcwd(),
                                 environ={}, popen=P, admit_wait_fn=lambda *a, **k: None, job_factory=lambda: FakeJob())
        self.assertEqual([(e, a) for _, e, a in seen], [(True, True)])
        self.assertEqual(os.listdir(live), [])

    def test_live_file_is_removed_on_ctrl_c_and_on_an_error(self):
        for how in ("interrupt", "error"):
            d = tempfile.mkdtemp()
            self.addCleanup(shutil.rmtree, d, True)

            class P:
                def __init__(self, argv, **k):
                    if how == "error":
                        raise RuntimeError("boom")

                def wait(self, timeout=None):
                    if timeout is None:
                        raise KeyboardInterrupt
                    return 0
            with mock.patch.object(runclass, "is_windows", return_value=True), mock.patch.object(runclass, "INTERRUPT_GRACE_S", 0.01):
                try:
                    runclass.run_classed(M, "wsl", "normal", ["tool"], state_dir=d + "/s", textfile_dir=d + "/t", cwd=os.getcwd(),
                                         environ={}, popen=P, admit_wait_fn=lambda *a, **k: None, job_factory=lambda: FakeJob())
                except RuntimeError:
                    pass
            self.assertEqual(os.listdir(d + "/s/live"), [], how)

    def test_priority_per_class_and_exit_code_passes_through(self):
        for klass, flag, name in (("urgent", 0x8000, "above-normal"), ("normal", 0x4000, "below-normal"),
                                  ("gpu", 0x4000, "below-normal"), ("background", 0x40, "idle")):
            code, info, popped, released, waits, _, _ = self.run_win(klass, 6)
            self.assertEqual(code, 6)
            self.assertEqual(popped[0][0], ["tool", "arg"])
            self.assertEqual(popped[0][1]["creationflags"], flag | 0x4)  # suspended until in the job
            self.assertEqual(info["priority"], name)
            self.assertEqual(waits[0][2], klass)  # admitted first

    def test_memory_max_hit_is_recorded_as_the_exit_reason(self):
        job = FakeJob(figures=(1_000_000, 7_500, 1, 2))  # under the limit, as a failed allocation leaves it, but within 90%
        code, info, _, _, _, d, _ = self.run_win("normal", 1, job=job, memory_max=8_000)
        self.assertEqual(info["exit_reason"], "memory-max")
        with open(d + "/s/run-class.json", encoding="utf-8") as f:
            self.assertEqual(next(iter(json.load(f).values()))["last_exit_reason"], "memory-max")
        _, info, *_ = self.run_win("normal", 1, job=FakeJob(figures=(1, 100, 1, 2)), memory_max=8_000)
        self.assertNotIn("exit_reason", info)
        _, info, *_ = self.run_win("normal", 0, job=FakeJob(figures=(1, 7_900, 1, 2)), memory_max=8_000)
        self.assertNotIn("exit_reason", info)  # near the limit but it succeeded

    def test_ctrl_c_timeout_terminates_the_job_not_just_the_child(self):
        popped = []

        class P:
            terminated = False

            def __init__(self, argv, **k):
                pass

            def wait(self, timeout=None):
                if timeout is None:
                    raise KeyboardInterrupt
                if not P.terminated and not job.terminated_flag():
                    raise subprocess.TimeoutExpired("x", timeout)
                return 1

            def terminate(self):
                P.terminated = True
                popped.append("child")
        job = FakeJob()
        job.terminated_flag = lambda: getattr(job, "terminated", False)
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        with mock.patch.object(runclass, "is_windows", return_value=True), mock.patch.object(runclass, "INTERRUPT_GRACE_S", 0.01):
            code, _ = runclass.run_classed(M, "wsl", "normal", ["t"], state_dir=d + "/s", textfile_dir=d + "/t", cwd=os.getcwd(),
                                           environ={}, popen=P, admit_wait_fn=lambda *a, **k: None, job_factory=lambda: job)
        self.assertEqual(code, 130)
        self.assertTrue(job.terminated)
        self.assertEqual(popped, [])  # the job did it; child.terminate() is only the no-job fallback

    def test_failed_resume_and_unapplied_limits_warn_and_are_in_the_record(self):
        job = FakeJob()
        job.resume_ok, job.limits_ok = False, False
        import io
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            _, info, *_ = self.run_win("normal", 0, job=job)
        self.assertTrue(info["resume_failed"])
        self.assertTrue(info["limits_unapplied"])
        self.assertIn("could not be resumed", err.getvalue())
        self.assertIn("could not be set", err.getvalue())

    @unittest.skipUnless(os.name == "nt", "job objects: Windows only")
    def test_a_job_memory_limit_stops_a_command_that_allocates_past_it(self):
        from stile import winjob
        job = winjob.Job.open(0x4000, 512 * 1024 ** 2)
        self.assertIsNotNone(job)
        proc = subprocess.Popen([sys.executable, "-c", "b = bytearray(1500 * 1024 * 1024)"], stderr=subprocess.PIPE,
                                creationflags=0x4000 | 0x4)
        self.addCleanup(proc.kill)
        self.assertTrue(job.assign(proc))
        job.resume(proc)
        proc.communicate(timeout=120)
        self.assertNotEqual(proc.returncode, 0)  # MemoryError
        job.close()

    def test_started_suspended_assigned_then_resumed(self):
        _, _, popped, _, _, _, job = self.run_win("normal", 0)
        self.assertEqual(popped[0][1]["creationflags"], 0x4000 | 0x4)
        self.assertEqual((len(job.assigned), job.resumed), (1, 1))

    def test_ctrl_c_still_writes_the_record_closes_the_job_and_exits_130(self):
        code, info, _, released, _, d, job = self.run_win("normal", 0, interrupt=True)
        self.assertEqual(code, 130)
        self.assertTrue(job.closed)
        with open(d + "/s/run-class.json", encoding="utf-8") as f:
            self.assertEqual(next(iter(json.load(f).values()))["runs"], 1)

    def test_argv0_is_resolved_through_path_and_pathext(self):
        with mock.patch.object(runclass.shutil, "which", return_value="C:\\bin\\code.cmd") as w:
            _, _, popped, _, _, _, _ = self.run_win("normal", 0, environ={"PATH": "P"})
        w.assert_called_once_with("tool", path="P")
        self.assertEqual(popped[0][0], ["C:\\bin\\code.cmd", "arg"])

    @unittest.skipUnless(os.name == "nt", "a .cmd shim and PATHEXT: Windows only")
    def test_a_cmd_shim_without_its_extension_runs(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        with open(d + "\\shim138.cmd", "w") as f:
            f.write("@exit /b 5\r\n")
        env = {**os.environ, "PATH": d + os.pathsep + os.environ["PATH"]}
        code, _ = runclass.run_classed(M, "wsl", "normal", ["shim138"], state_dir=d + "/s", textfile_dir=d + "/t", cwd=os.getcwd(),
                                       environ=env, admit_wait_fn=lambda *a, **k: None)
        self.assertEqual(code, 5)

    @unittest.skipUnless(os.name == "nt", "job objects: Windows only")
    def test_a_suspended_start_puts_the_grandchild_in_the_job_with_the_class_priority(self):
        from stile import winjob
        job = winjob.Job.open(0x8000)  # ABOVE_NORMAL, which a grandchild does not inherit by itself
        self.assertIsNotNone(job)
        grand = ("import ctypes;k=ctypes.windll.kernel32;k.GetCurrentProcess.restype=ctypes.c_void_p;"
                 "k.GetPriorityClass.argtypes=[ctypes.c_void_p];print(k.GetPriorityClass(k.GetCurrentProcess()))")
        child = "import subprocess,sys;sys.stdout.write(subprocess.run([sys.executable,'-c',%r],capture_output=True,text=True).stdout)" % grand
        proc = subprocess.Popen([sys.executable, "-c", child], stdout=subprocess.PIPE, text=True, creationflags=0x8000 | 0x4)
        self.assertTrue(job.assign(proc))
        job.resume(proc)
        out = proc.communicate()[0]
        self.assertGreaterEqual(job.total_processes(), 2)  # the grandchild is counted
        self.assertEqual(int(out), 0x8000)
        job.close()

    def test_environment_and_cwd_pass_through(self):
        _, _, popped, _, _, _, _ = self.run_win("normal", 0, environ={"A": "1"}, cwd="/some/where")
        env = {k: v for k, v in popped[0][1]["env"].items() if k != runclass.SCOPE_ENV}
        self.assertEqual((env, popped[0][1]["cwd"]), ({"A": "1", **runclass.DEFAULT_CHILD_ENV}, "/some/where"))

        overrides = {
            "MSBUILDDISABLENODEREUSE": "0",
            "UseSharedCompilation": "true",
            "DOTNET_CLI_USE_MSBUILD_SERVER": "1",
        }
        _, _, popped_override, _, _, _, _ = self.run_win(
            "normal", 0, environ={"A": "1", **overrides}, cwd="/some/where",
        )
        for key, val in overrides.items():
            self.assertEqual(popped_override[0][1]["env"][key], val)

    def test_windows_env_overrides_match_case_insensitively_without_duplicates(self):
        _, _, popped, _, _, _, _ = self.run_win(
            "normal", 0,
            environ={"USESHAREDCOMPILATION": "true", "msbuilddisablenodereuse": "0"},
            cwd="/some/where",
        )
        env = popped[0][1]["env"]
        self.assertEqual(env["USESHAREDCOMPILATION"], "true")
        self.assertNotIn("UseSharedCompilation", env)
        self.assertEqual(env["msbuilddisablenodereuse"], "0")
        self.assertNotIn("MSBUILDDISABLENODEREUSE", env)
        self.assertEqual(env["DOTNET_CLI_USE_MSBUILD_SERVER"], "0")

    def test_job_figures_are_recorded_like_a_scope(self):
        code, info, _, _, _, d, job = self.run_win("background", 3)
        self.assertTrue(info["scoped"])
        self.assertEqual(len(job.assigned), 1)
        self.assertTrue(job.closed)
        with open(d + "/s/run-class.json", encoding="utf-8") as f:
            a = next(iter(json.load(f).values()))
        self.assertEqual((a["runs"], a["failed"], a["cpu_usec"], a["mem_peak_max"], a["read_bytes"], a["write_bytes"]),
                         (1, 1, 2_000_000, 5_000, 111, 222))
        with open(d + "/t/stile_run.prom", encoding="utf-8") as f:
            self.assertIn('class="background"', f.read())

    def test_a_job_that_cannot_be_assigned_is_unaccounted_but_the_run_goes_on(self):
        code, info, _, _, _, d, job = self.run_win("normal", 0, job=FakeJob(ok=False))
        self.assertEqual(code, 0)
        self.assertFalse(info["scoped"])
        with open(d + "/s/run-class.json", encoding="utf-8") as f:
            a = next(iter(json.load(f).values()))
        self.assertEqual((a["runs"], a["unscoped"]), (1, 1))

    def test_no_job_at_all_still_runs(self):
        with mock.patch.object(runclass, "is_windows", return_value=True):
            d = tempfile.mkdtemp()
            self.addCleanup(shutil.rmtree, d, True)

            class P:
                def __init__(self, *a, **k):
                    pass

                def wait(self, timeout=None):
                    return 0
            code, info = runclass.run_classed(M, "wsl", "normal", ["x"], state_dir=d, textfile_dir=d, cwd=os.getcwd(), environ={},
                                              popen=P, admit_wait_fn=lambda *a, **k: None, job_factory=lambda: None)
        self.assertEqual((code, info["scoped"]), (0, False))

    def test_a_missing_program_is_127(self):
        def boom(*a, **k):
            raise FileNotFoundError("nope")
        with mock.patch.object(runclass, "is_windows", return_value=True):
            code, _ = runclass.run_classed(M, "wsl", "normal", ["x"], state_dir="/s", textfile_dir="/t", cwd=os.getcwd(),
                                           environ={}, popen=boom, admit_wait_fn=lambda *a, **k: None, job_factory=lambda: FakeJob())
        self.assertEqual(code, 127)

    def test_usage_from_converts_job_units(self):
        from stile import winjob
        if os.name != "nt":
            self.skipTest("ctypes wintypes structures need Windows")
        b, e = winjob._BasicAndIo(), winjob._ExtendedLimit()
        b.Basic.TotalUserTime, b.Basic.TotalKernelTime, b.Io.ReadTransferCount, b.Io.WriteTransferCount = 30, 20, 7, 9
        e.PeakJobMemoryUsed = 4096
        self.assertEqual(winjob.usage_from(b, e), (5, 4096, 7, 9))

    def test_job_open_is_none_off_windows(self):
        from stile import winjob
        if os.name == "nt":
            self.skipTest("Windows has jobs")
        self.assertIsNone(winjob.Job.open())

    @unittest.skipUnless(os.name == "nt", "a real process with creationflags: Windows only")
    def test_real_process_on_windows_exit_code(self):
        for klass in ("background", "normal"):
            d = tempfile.mkdtemp()
            self.addCleanup(shutil.rmtree, d, True)
            code, info = runclass.run_classed(M, "wsl", klass, [sys.executable, "-c", "raise SystemExit(4)"], state_dir=d + "/s",
                                              textfile_dir=d + "/t", cwd=os.getcwd(), admit_wait_fn=lambda *a, **k: None)
            self.assertEqual(code, 4)
            self.assertTrue(info["scoped"])  # the job object accounted it

    def test_forwarder_signals_omit_sighup_and_sigquit_off_posix(self):
        with mock.patch.object(os, "name", "nt"):
            self.assertEqual(runclass.forward_signals(), [signal.SIGTERM, signal.SIGINT])
        if POSIX:
            self.assertIn(signal.SIGHUP, runclass.forward_signals())


if __name__ == "__main__":
    unittest.main()
