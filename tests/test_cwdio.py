"""Per-repo writes, CPU and memory (stile/cwdio.py, issue 165) against a fake /proc."""
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from stile import cwdio, metrics
from tests.fixtures import min_raw, validate

POSIX = os.name == "posix"
HZ = os.sysconf("SC_CLK_TCK") if POSIX else 100
PAGE = os.sysconf("SC_PAGE_SIZE") if POSIX else 4096
REPO = "/home/you/work/r"
TREE = "/home/you/work/r.worktrees/topic/src"


@unittest.skipUnless(POSIX, "reads /proc; the sampler runs on WSL only")
class CwdIoTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.proc = Path(self.tmp.name) / "proc"
        self.state = os.path.join(self.tmp.name, "state")
        os.makedirs(os.path.join(self.state, "metrics", "textfile"))
        self.runtime = os.path.join(self.tmp.name, "run")
        os.makedirs(self.runtime)
        env = mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": self.runtime})
        env.start()
        self.addCleanup(env.stop)
        (self.proc / "sys" / "kernel" / "random").mkdir(parents=True)
        self.m = validate(min_raw())
        self.boot("a")
        self.uptime(1000)

    def boot(self, name):
        (self.proc / "sys/kernel/random/boot_id").write_text(name + "\n")

    def uptime(self, seconds):
        (self.proc / "uptime").write_text(f"{seconds}.00 0.00\n")

    def add(self, pid, cwd="/", ppid=0, start=1, wb=0, cancelled=0, cpu=(0, 0, 0, 0), rss=0, comm="sh", argv=None,
            readable=True, sigign=0):
        d = self.proc / str(pid)
        d.mkdir(exist_ok=True)
        tail = ["S", str(ppid)] + ["0"] * 9 + [str(c) for c in cpu] + ["0"] * 4 + [str(start * HZ), "0", str(rss)]
        (d / "stat").write_text(f"{pid} ({comm}) " + " ".join(tail) + "\n")
        (d / "cmdline").write_text("\0".join(argv or [comm]) + "\0")
        (d / "status").write_text(f"Name:\t{comm}\nSigIgn:\t{sigign:016x}\n")
        if readable:
            (d / "io").write_text(f"write_bytes: {wb}\ncancelled_write_bytes: {cancelled}\n")
        else:
            (d / "io").unlink(missing_ok=True)
        (d / "cwd").unlink(missing_ok=True)
        os.symlink(cwd, d / "cwd")

    def gone(self, *pids):
        for pid in pids:
            shutil.rmtree(self.proc / str(pid))

    def sample(self):
        return cwdio.collect(self.m, self.state, str(self.proc))

    def written(self, got=None):
        return {r: t[0] for r, t in (got or self.sample())["totals"].items() if t[0]}

    def test_the_first_sample_counts_nothing_of_the_past(self):
        self.add(10, REPO, wb=10**9)
        self.assertEqual(self.written(), {})
        self.add(10, REPO, wb=10**9 + 5)
        self.assertEqual(self.written(), {"r": 5})

    def test_a_reaped_child_is_counted_once(self):
        self.add(10, "/", wb=0)
        self.add(11, TREE, ppid=10, wb=0)
        self.sample()
        self.add(11, TREE, ppid=10, wb=100)
        self.assertEqual(self.written(), {"r": 100})
        # The child writes 40 more, exits and is reaped: the parent's counter jumps by all 140, and it wrote 7 itself.
        self.gone(11)
        self.add(10, "/", wb=147)
        self.assertEqual(self.written(), {"r": 100, "other": 47})
        self.assertEqual(self.written(), {"r": 100, "other": 47})

    def test_a_dead_chain_is_owed_by_the_nearest_living_ancestor(self):
        self.add(10, "/")
        self.add(11, TREE, ppid=10)
        self.add(12, TREE, ppid=11)
        self.sample()
        self.add(11, TREE, ppid=10, wb=20)
        self.add(12, TREE, ppid=11, wb=300)
        self.sample()
        self.gone(11, 12)
        self.add(10, "/", wb=320)
        self.assertEqual(self.written(), {"r": 320})

    def test_short_lived_children_land_on_the_parents_repo(self):
        self.add(10, REPO)
        self.sample()
        self.add(10, REPO, wb=5000, cancelled=2000, cpu=(1, 2, 30 * HZ, 4))  # a child came and went unseen
        got = self.sample()
        self.assertEqual(got["totals"]["r"], [5000, 2000, 30 * HZ + 7])
        self.assertIn(f'stile_cwd_cpu_seconds_total{{repo="r"}} {(30 * HZ + 7) / HZ:g}',
                      "\n".join(cwdio.render(got)))

    def test_a_process_born_between_samples_counts_whole_and_a_reused_pid_starts_over(self):
        self.add(10, REPO, wb=50, start=1)
        self.sample()
        self.uptime(1120)
        self.add(10, "/", wb=30, start=1050)  # another process under the old pid
        self.add(11, REPO, wb=7, start=1060)
        self.add(12, REPO, wb=900, start=2)  # old but never seen: a baseline only
        self.assertEqual(self.written(), {"other": 30, "r": 7})

    def test_a_parent_read_before_the_child_was_reaped_does_not_count_it_twice(self):
        self.add(10, REPO)
        self.add(11, REPO, ppid=10, wb=100)
        self.sample()
        self.add(11, REPO, ppid=10, wb=150)
        self.sample()
        self.gone(11)  # gone, but the parent's counter was read before the reap
        self.assertEqual(self.written(), {"r": 50})
        self.add(10, REPO, wb=150)
        self.assertEqual(self.written(), {"r": 50})
        self.add(10, REPO, wb=160)
        self.assertEqual(self.written(), {"r": 60})

    def test_a_parent_ignoring_sigchld_keeps_its_own_writes(self):
        self.add(10, REPO, sigign=1 << 16)
        self.add(11, REPO, ppid=10)
        self.sample()
        self.add(11, REPO, ppid=10, wb=100)
        self.sample()
        self.gone(11)
        self.add(10, REPO, wb=80, sigign=1 << 16)
        self.assertEqual(self.written(), {"r": 180})

    def test_a_cwd_change_moves_only_later_writes(self):
        self.add(10, REPO)
        self.sample()
        self.add(10, REPO, wb=10)
        self.sample()
        self.add(10, "/tmp/nowhere", wb=25)
        self.assertEqual(self.written(), {"r": 10, "other": 15})

    def test_unreadable_processes_neither_count_nor_lose_what_they_reaped(self):
        self.add(10, REPO)
        self.add(11, readable=False, ppid=10)  # not ours
        self.add(12, TREE, ppid=11)
        self.sample()
        self.add(12, TREE, ppid=11, wb=60)
        self.sample()
        self.gone(12)  # reaped by 11, whose counters we cannot see
        self.assertEqual(self.written(), {"r": 60})
        self.gone(11)  # and 11 by 10, which now holds the 60
        self.add(10, REPO, wb=65)
        self.assertEqual(self.written(), {"r": 65})

    def test_a_zombie_keeps_its_record_until_it_is_reaped(self):
        self.add(10, "/")
        self.add(11, REPO, ppid=10)
        self.sample()
        self.add(11, REPO, ppid=10, wb=40)
        self.sample()
        self.add(11, REPO, ppid=10, readable=False)
        self.sample()
        self.gone(11)
        self.add(10, "/", wb=40)
        self.assertEqual(self.written(), {"r": 40})

    def test_restarts_keep_totals_and_a_new_boot_only_takes_a_baseline(self):
        self.add(10, REPO)
        self.sample()
        self.add(10, REPO, wb=10)
        self.sample()  # every sample is a fresh start of the sampler
        self.boot("b")
        self.uptime(100)
        self.add(10, REPO, wb=5000, start=1)
        self.assertEqual(self.written(), {"r": 10})
        self.add(10, REPO, wb=5001, start=1)
        self.assertEqual(self.written(), {"r": 11})
        state = json.loads(Path(cwdio.state_path(self.state)).read_text())
        self.assertEqual(list(state["procs"]), [f"10:{HZ}"])

    def test_labels_are_the_repos_and_a_fixed_set(self):
        outside = Path(self.tmp.name) / "elsewhere"
        outside.mkdir()
        (outside / ".git").write_text(f"gitdir: {REPO}/.git/worktrees/elsewhere\n")
        self.add(1, "/")
        self.add(10, TREE, comm="sccache", rss=1)
        self.add(11, "/", comm="victoria-metric", rss=2)
        self.add(12, "/home/you", comm="claude", argv=["claude"], rss=3)
        self.add(13, "/tmp/x", ppid=12, rss=4)  # no repo anywhere above it: the agent's
        self.add(14, str(outside), rss=5)
        self.add(15, TREE, rss=6)
        self.add(16, "/tmp/y", ppid=15, rss=7)  # takes its ancestor's repo
        self.add(17, "/var/tmp", rss=8)
        self.add(18, "/home/you", comm="herdr", rss=9)
        self.add(19, "/tmp/z", ppid=18, rss=10)  # a shell under herdr outside every repo is not an agent's
        got = self.sample()
        self.assertEqual({r: v // PAGE for r, v in got["rss"].items()},
                         {"agents": 16, "dotnet": 0, "metrics": 2, "other": 18, "r": 18, "sccache": 1})

    def test_dotnet_build_servers_have_their_own_label(self):
        node = ["dotnet", "/sdk/MSBuild.dll", "/nodemode:1", "/nodeReuse:true"]
        self.add(1, "/")
        self.add(10, TREE, ppid=1, comm="dotnet", argv=node, rss=1)  # wherever it was started
        self.add(11, "/home/you/.dotnet", ppid=1, comm="VBCSCompiler", rss=2)
        self.add(12, "/home/you/.dotnet", ppid=1, comm="dotnet", argv=["dotnet", "/sdk/VBCSCompiler.dll"], rss=4)
        self.add(13, TREE, comm="dotnet", argv=[*node[:3], "/nodeReuse:false"], rss=8)  # a node of one build
        self.add(14, TREE, comm="dotnet", argv=["dotnet", "test"], rss=16)
        got = self.sample()
        self.assertEqual({r: v // PAGE for r, v in got["rss"].items() if v}, {"dotnet": 7, "r": 24})

    def test_a_state_of_the_wrong_shape_starts_again(self):
        self.add(10, REPO)
        self.sample()
        path = Path(cwdio.state_path(self.state))
        good = json.loads(path.read_text())
        for bad in ({**good, "totals": []}, {**good, "totals": {"r": 1}}, {**good, "procs": []},
                    {**good, "procs": {"x": {}}}, {**good, "at": "1"}, []):
            with self.subTest(bad=bad):
                path.write_text(json.dumps(bad))
                self.assertEqual(self.written(), {})
                self.add(10, REPO, wb=5)
                self.assertEqual(self.written(), {"r": 5})
                self.add(10, REPO, wb=0)

    def test_a_failed_state_write_leaves_no_temporary_file(self):
        self.add(10, REPO)
        self.sample()
        path = Path(cwdio.state_path(self.state))
        with mock.patch.object(cwdio.os, "replace", side_effect=OSError("full")), self.assertRaises(OSError):
            self.sample()
        self.assertEqual(os.listdir(path.parent), [path.name])

    def test_the_state_is_in_the_runtime_folder_and_else_with_the_metrics(self):
        self.add(10, REPO)
        self.sample()
        self.assertTrue(cwdio.state_path(self.state).startswith(self.runtime))
        self.assertFalse(os.path.exists(os.path.join(self.state, "metrics", cwdio.STATE_FILE)))
        with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": os.path.join(self.tmp.name, "none")}):
            self.sample()
        self.assertTrue(os.path.isfile(os.path.join(self.state, "metrics", cwdio.STATE_FILE)))

    def test_the_agent_sampler_writes_it_and_a_failure_never_raises(self):
        self.add(10, REPO)
        self.assertTrue(cwdio.write_metrics(self.state, str(self.proc), self.m))
        text = (Path(self.state) / "metrics" / "textfile" / "stile_cwd_io.prom").read_text()
        for name in ("write_bytes_total", "cancelled_write_bytes_total", "cpu_seconds_total", "rss_bytes"):
            self.assertIn(f'stile_cwd_{name}{{repo="r"}} 0', text)
        self.assertFalse(cwdio.write_metrics(self.state, str(self.proc / "nope"), self.m))
        self.assertTrue(metrics.write_agent_io_metrics(self.state, proc_root=str(self.proc)))


if __name__ == "__main__":
    unittest.main()
