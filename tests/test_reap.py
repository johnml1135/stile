import contextlib
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from argparse import Namespace
from types import SimpleNamespace
from unittest import mock

from stile import cli, reap
from stile.errors import Usage
from tests.fixtures import posix_only

SLEEP = "import time; time.sleep(300)"


def fake(pid, **kw):
    base = dict(pid=pid, ppid=1, sid=pid, uid=os.getuid(), user="me", start=1000.0, cwd="/elsewhere",
                argv=["worker", "--x"], comm="worker")
    base.update(kw)
    return reap.Proc(**base)


@posix_only
class ReapTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work = os.path.realpath(self.tmp.name)
        self.lane_a = os.path.join(self.work, "lane-a")
        self.lane_b = os.path.join(self.work, "lane-b")
        self.outside = os.path.join(self.work, "plain")
        for d in (self.lane_a, self.lane_b):
            os.makedirs(os.path.join(d, "sub"))
            subprocess.run(["git", "init", "-q", d], check=True)
        os.makedirs(self.outside)
        self.pids = []
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        for pid in self.pids:
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)

    def orphan(self, cwd, *extra):
        """A python sleeper in its own session, reparented away from this test process."""
        code = ("import subprocess,sys; p=subprocess.Popen([sys.executable,'-c',%r,*sys.argv[2:]],cwd=sys.argv[1],"
                "stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,stdin=subprocess.DEVNULL); print(p.pid)" % SLEEP)
        out = subprocess.run([sys.executable, "-c", code, cwd, *extra], capture_output=True, text=True, check=True,
                             start_new_session=True).stdout
        pid = int(out)
        self.pids.append(pid)
        for _ in range(250):  # until the child has finished exec: mid-exec its cmdline is briefly empty, and judge() refuses "no command line"
            pr = reap.read_proc(pid)
            if pr and pr.argv and SLEEP in pr.argv:
                break
            time.sleep(0.02)
        return pid

    def caller(self, cwd=None, pid_file=None):
        return reap.make_caller(pid_file, self.work, cwd or self.lane_a)

    def run_reap(self, pids, c, dry=False, sig="TERM"):
        return reap.reap(pids, c, sig, dry)

    def gone(self, pid):
        for _ in range(100):
            pr = reap.read_proc(pid)
            if pr is None or os.path.exists(f"/proc/{pid}/stat") and open(f"/proc/{pid}/stat").read().split(")")[1].split()[0] == "Z":
                return True
            time.sleep(0.02)
        return False

    # ---- allow paths
    def test_allows_cwd_inside_tree(self):
        pid = self.orphan(os.path.join(self.lane_a, "sub"))
        r, = self.run_reap([pid], self.caller())
        self.assertEqual((r["status"], r["via"]), ("reaped", "cwd"))
        self.assertTrue(self.gone(pid))

    def test_allows_root_argument(self):
        pid = self.orphan(self.outside, "--root", self.lane_a)
        r, = self.run_reap([pid], self.caller())
        self.assertEqual((r["status"], r["via"]), ("reaped", "path-arg"))

    def test_allows_project_equals_form_relative_to_its_cwd(self):
        pid = self.orphan(self.lane_a, "--project=sub/x.csproj")
        c = self.caller(self.lane_a)
        self.assertEqual(reap.root_args(reap.read_proc(pid).argv, self.lane_a), [os.path.join(self.lane_a, "sub/x.csproj")])
        r, = self.run_reap([pid], c, dry=True)
        self.assertEqual(r["status"], "would-reap")

    def test_allows_pid_file_in_tree(self):
        pid = self.orphan(self.outside)
        pf = os.path.join(self.lane_a, "run.pid")
        with open(pf, "w") as f:
            f.write(f"{pid}\n")
        c = self.caller(pid_file=pf)
        r, = self.run_reap([pid], c)
        self.assertEqual((r["status"], r["via"]), ("reaped", "pid-file"))
        self.assertTrue(self.gone(pid))

    def test_allows_descendant_of_caller(self):
        p = subprocess.Popen([sys.executable, "-c", SLEEP], cwd=self.outside, start_new_session=True)
        self.addCleanup(p.wait)
        self.pids.append(p.pid)
        r, = self.run_reap([p.pid], self.caller())
        self.assertEqual((r["status"], r["via"]), ("reaped", "descendant"))
        p.wait(timeout=5)

    def test_allows_deep_descendant(self):
        c = self.caller()
        procs = {600: fake(600, ppid=601), 601: fake(601, ppid=c.ppid)}
        self.assertEqual(reap.judge(procs[600], c, procs.get)[0], "descendant")

    def test_refuses_sibling_lane_in_the_same_session(self):
        # two lanes of one Claude session: same sid, each with its own worktree; the other lane's process is
        # neither a descendant of this shell nor inside this tree
        c = self.caller(self.lane_a)
        theirs = fake(650, sid=c.sid, ppid=999, cwd=os.path.join(self.lane_b, "sub"),
                      argv=["w", "--root", self.lane_b])
        via, why = reap.judge(theirs, c, lambda p: None)
        self.assertIsNone(via)
        self.assertIn("(b)", " ".join(why))
        self.assertIn("(c)", " ".join(why))
        # and a real one: same session as this test, working in lane-b
        pid = self.orphan(os.path.join(self.lane_b, "sub"), "--root", self.lane_b)
        me = reap.read_proc(os.getpid())
        pr = reap.read_proc(pid)
        pr.sid = me.sid
        self.assertIsNone(reap.judge(pr, c)[0])
        os.kill(pid, 0)

    # ---- refusals
    def test_refuses_sibling_lane(self):
        pid = self.orphan(os.path.join(self.lane_b, "sub"), "--root", self.lane_b)
        r, = self.run_reap([pid], self.caller())
        self.assertEqual(r["status"], "refused")
        self.assertIn("(c)", " ".join(r["failed"]))
        self.assertEqual(r["owner"]["cwd"], os.path.join(self.lane_b, "sub"))
        os.kill(pid, 0)  # still alive

    def test_refuses_root_arg_in_sibling_even_when_cwd_unrelated(self):
        c = self.caller()
        pr = fake(700, cwd=self.outside, argv=["w", "--root", self.lane_b])
        self.assertIsNone(reap.judge(pr, c, lambda p: None)[0])
        # a lane directory that merely shares a name prefix is not inside the tree
        pr = fake(701, cwd=self.lane_a + "-old")
        self.assertIsNone(reap.judge(pr, c, lambda p: None)[0])

    def test_refuses_pid_reuse(self):
        pid = self.orphan(self.outside)
        pf = os.path.join(self.lane_a, "run.pid")
        with open(pf, "w") as f:
            f.write(f"{pid}\n")
        old = time.time() - 3600
        os.utime(pf, (old, old))  # the file predates the process: the pid now belongs to something else
        r, = self.run_reap([pid], self.caller(pid_file=pf))
        self.assertEqual(r["status"], "refused")
        self.assertIn("reused", " ".join(r["failed"]))
        os.kill(pid, 0)

    def test_refuses_pid_file_outside_tree_and_unlisted_pid(self):
        pid = self.orphan(self.outside)
        for where, body, word in ((self.lane_b, f"{pid}", "not inside"), (self.lane_a, "1 2 3", "not listed")):
            pf = os.path.join(where, "x.pid")
            with open(pf, "w") as f:
                f.write(body)
            r, = self.run_reap([pid], self.caller(pid_file=pf))
            self.assertEqual(r["status"], "refused")
            self.assertIn(word, " ".join(r["failed"]))
        os.kill(pid, 0)

    def test_non_git_lane_folder_is_the_lane_root(self):
        c = self.caller(cwd=self.outside)
        self.assertEqual(c.tree, self.outside)
        sub = os.path.join(self.outside, "deep", "er")
        os.makedirs(sub)
        self.assertEqual(self.caller(cwd=sub).tree, self.outside)
        # still refuses a process that only touches another lane
        r, = self.run_reap([self.orphan(os.path.join(self.lane_a, "sub"))], c, dry=True)
        self.assertEqual(r["status"], "refused")
        self.assertIn("lane root", " ".join(r["failed"]))
        # a git tree outside the work root is no lane
        with tempfile.TemporaryDirectory() as other:
            subprocess.run(["git", "init", "-q", other], check=True)
            self.assertIsNone(reap.make_caller(None, self.work, other).tree)

    def test_allows_process_in_non_git_lane_folder(self):
        pid = self.orphan(self.work, "--root", os.path.join(self.outside, "wr"))
        r, = self.run_reap([pid], self.caller(cwd=self.outside))
        self.assertEqual((r["status"], r["via"]), ("reaped", "path-arg"))

    def test_non_git_lane_with_dated_output_subfolder_is_a_lane(self):
        """lane-20261116 shape: a non-git lane holding hist-corpus-20261120; the orphan's --root is inside it."""
        lane = os.path.join(self.work, "lane-20261116")
        sub = os.path.join(lane, "hist-corpus-20261120", "wr")
        os.makedirs(sub)
        os.makedirs(os.path.join(lane, ".git"))
        self.assertEqual(reap.lane_of(lane, self.work), lane)
        pid = self.orphan(self.work, "--root", sub)
        r, = self.run_reap([pid], self.caller(cwd=lane))
        self.assertEqual((r["status"], r["via"]), ("reaped", "path-arg"))

    def test_refusal_names_the_shared_rule(self):
        c = self.caller(cwd=os.path.join(self.work, "sw-lanes"))
        os.makedirs(c.cwd, exist_ok=True)
        c = self.caller(cwd=c.cwd)
        via, why = reap.judge(fake(1500, argv=["w", self.lane_a]), c, lambda p: None)
        self.assertIsNone(via)
        self.assertIn("-lanes", " ".join(why))

    def test_work_root_home_and_slash_are_never_a_lane(self):
        self.assertIsNone(self.caller(cwd=self.work).tree)
        self.assertIsNone(reap.lane_of("/", self.work))
        self.assertIsNone(reap.lane_of(os.path.expanduser("~"), self.work))
        c = self.caller(cwd=self.work)
        pr = fake(1200, cwd=self.lane_a, argv=["w", "--root", self.lane_a])
        via, why = reap.judge(pr, c, lambda p: None)
        self.assertIsNone(via)
        self.assertIn("no lane root", " ".join(why))
        # a work root that is home or / would make every top folder a lane: refused
        with mock.patch.dict(os.environ, {"HOME": self.work}):
            self.assertIsNone(reap.lane_of(self.outside, self.work))
        self.assertIsNone(reap.lane_of("/usr/lib", "/"))

    def test_allows_unflagged_and_wake_project_path_args(self):
        """The Swahili orphan: a shared-bin binary with --root and --wake-project inside the lane, cwd elsewhere."""
        c = self.caller()
        argv = ["/shared/tools/bin/example-app-1/Example.App.Worker", "--root", self.lane_a + "/wr", "--parser", "/shared/p",
                "--wake-project", self.lane_a + "/wr/x.example-app"]
        self.assertEqual(reap.judge(fake(1000, cwd="/elsewhere", argv=argv), c, lambda p: None)[0], "path-arg")
        only_wake = ["/shared/tools/bin/w", "--wake-project", self.lane_a + "/wr/x.example-app"]
        self.assertEqual(reap.judge(fake(1001, argv=only_wake), c, lambda p: None)[0], "path-arg")
        eq = ["/shared/tools/bin/w", "--data=" + self.lane_a + "/d"]
        self.assertEqual(reap.judge(fake(1002, argv=eq), c, lambda p: None)[0], "path-arg")

    def test_parent_lane_path_does_not_grant_a_child(self):
        """gate_stage.py in the shared rig carries a lane path and parents an example-app trial from another lane."""
        c = self.caller()
        parent = fake(1101, ppid=1, argv=["python3", "/shared/tools/tools/gate_stage.py", self.lane_a + "/gate"],
                      cwd="/shared/tools")
        child = fake(1100, ppid=1101, argv=["/shared/tools/bin/example-app", "trial"], cwd="/elsewhere")
        via, why = reap.judge(child, c, {1101: parent}.get)
        self.assertIsNone(via)
        self.assertIn("(c)", " ".join(why))
        self.assertFalse(hasattr(reap, "ancestors_of"))

    def test_container_and_shared_folders_are_not_lanes(self):
        def mk(name, *sub):
            d = os.path.join(self.work, name, *sub)
            os.makedirs(d, exist_ok=True)
            return d
        # container of checkouts at depth 1 and depth 2
        deep = mk("sw-box", "lang", "work")
        os.makedirs(os.path.join(mk("sw-box", "lang"), ".git"))
        self.assertIsNone(reap.lane_of(deep, self.work))
        mk("box2", "a", "b", ".git")
        self.assertIsNone(reap.lane_of(os.path.join(self.work, "box2", "a"), self.work))
        # dated lane folders, -lanes suffix, worktrees, dot-dirs, shared names
        mk("sw-lanes", "lang-20261116", "x")
        self.assertIsNone(reap.lane_of(os.path.join(self.work, "sw-lanes", "lang-20261116", "x"), self.work))
        for name in ("my.worktrees", ".claude", "tmp", "accum-bin", ".orphans", "_briefs", "bin", "lib",
                     "alloc2-bin", "bin-pp-further", "bible-data", "x-build"):
            lane, why = reap.lane_check(mk(name, "x"), self.work)
            self.assertIsNone(lane, name)
            self.assertIn("not a lane", why)
        extra = mk("Cache", "x")
        self.assertEqual(reap.lane_check(extra, self.work)[0], os.path.join(self.work, "Cache"))  # a plain folder is a lane...
        lane, why = reap.lane_check(extra, self.work, ("Cache",))  # ...until the machine file names it shared
        self.assertIsNone(lane)
        self.assertIn("Cache is a shared folder", why)
        self.assertIn("-lanes", reap.lane_check(os.path.join(self.work, "sw-lanes"), self.work)[1])
        self.assertIn("checkouts", reap.lane_check(deep, self.work)[1])
        # a plain folder, and one whose own .git is a stub (stub style), still qualify
        stub = mk("lane-x", ".git")
        self.assertEqual(reap.lane_of(os.path.join(stub, ".."), self.work), os.path.join(self.work, "lane-x"))
        self.assertEqual(reap.lane_of(mk("lane-x", "sub"), self.work), os.path.join(self.work, "lane-x"))

    def test_refuses_shared_bin_and_other_lane_paths(self):
        c = self.caller()
        for argv in (["/shared/tools/bin/w", "--root", self.lane_b + "/wr", "--wake-project", self.lane_b + "/x"],
                     ["/shared/tools/bin/w", "--parser", "/shared/tools/p"],
                     ["/shared/tools/bin/w", "--root=" + self.lane_a + "-old"]):
            via, why = reap.judge(fake(1300, argv=argv), c, lambda p: None)
            self.assertIsNone(via, argv)
            text = " ".join(why)
            self.assertIn("(c)", text)
            self.assertIn("shared bin", text)
            self.assertIn(self.lane_a, text)  # names the lane root that would satisfy it

    def test_protected_names_refused_even_with_lane_paths(self):
        c = self.caller()
        for comm, argv in (("sshd", ["/usr/sbin/sshd", self.lane_a]), ("node", ["node", "claude", self.lane_a]),
                           ("systemd", ["systemd", "--root", self.lane_a]), ("init", ["init", self.lane_a])):
            via, why = reap.judge(fake(1400, comm=comm, argv=argv), c, lambda p: None)
            self.assertIsNone(via, comm)
            self.assertTrue(why[0].startswith("never"), why)

    def test_never_kills_protected_other_users_or_self(self):
        c = self.caller()
        inside_cwd = os.path.join(self.lane_a, "sub")
        cases = [
            fake(800, cwd=inside_cwd, comm="earlyoom", argv=["/usr/bin/earlyoom"]),
            fake(801, cwd=inside_cwd, comm="herdr", argv=["/home/u/.local/bin/herdr", "serve"]),
            fake(802, cwd=inside_cwd, comm="node", argv=["node", "/x/bin/claude", "-p"]),
            fake(803, cwd=inside_cwd, comm="codex", argv=["codex"]),
            fake(807, cwd=inside_cwd, comm="agy", argv=["/home/u/.local/bin/agy"]),
            fake(804, cwd=inside_cwd, comm="systemd", argv=["/lib/systemd/systemd-logind"]),
            fake(805, cwd=inside_cwd, uid=os.getuid() + 1, user="other"),
            fake(806, cwd=inside_cwd, argv=[], comm="kworker"),
            fake(1, cwd=inside_cwd),
            fake(c.pid, cwd=inside_cwd),
            fake(c.ppid, cwd=inside_cwd),
        ]
        for pr in cases:
            via, why = reap.judge(pr, c, lambda p: None)
            self.assertIsNone(via, pr)
            self.assertTrue(why[0].startswith("never"), (pr, why))

    def test_missing_pid_is_gone(self):
        r, = self.run_reap([2 ** 22 + 12345], self.caller())
        self.assertEqual(r["status"], "gone")

    # ---- signals, dry run, log, cli
    def test_term_default_and_kill_only_on_request(self):
        sent = []
        pr = fake(900, cwd=self.lane_a)
        c = self.caller()
        kw = dict(reader=lambda p: pr, killer=lambda p, s: sent.append(s), grace=0.05)
        reap.reap([900], c, "TERM", False, **kw)  # the fake never dies: TERM escalates to KILL after the grace period
        self.assertEqual(sent, [signal.SIGTERM, signal.SIGKILL])
        del sent[:]
        reap.reap([900], c, "KILL", False, **kw)
        self.assertEqual(sent, [signal.SIGKILL])
        del sent[:]
        reap.reap([900], c, "KILL", True, **kw)
        self.assertEqual(sent, [])

    def test_dry_run_signals_nothing(self):
        pid = self.orphan(self.lane_a)
        r, = self.run_reap([pid], self.caller(), dry=True)
        self.assertEqual(r["status"], "would-reap")
        os.kill(pid, 0)

    def test_command_logs_and_reports_refusal(self):
        m = SimpleNamespace(placements={"wsl": SimpleNamespace(repos_root=self.work, shared_dirs=())})
        pid = self.orphan(os.path.join(self.lane_b, "sub"))
        state = os.path.join(self.work, "home")
        args = Namespace(pids=[pid], signal="TERM", dry_run=False, pid_file=None, grace=reap.GRACE_S)
        with mock.patch.dict(os.environ, {"HOME": state}), \
                mock.patch("os.getcwd", return_value=self.lane_a):
            out = reap.cmd_reap(m, "wsl", args)
            log = [json.loads(line) for line in open(reap.log_path("wsl"))]
        self.assertEqual(out["_exit"], 1)
        self.assertFalse(out["ok"])
        self.assertIn("refused", out["text"])
        self.assertEqual((log[0]["status"], log[0]["pid"], log[0]["tree"]), ("refused", pid, self.lane_a))
        self.assertEqual(log[0]["owner"]["user"], reap.read_proc(pid).user)
        with self.assertRaises(Usage):
            reap.cmd_reap(m, "windows", args)

    def state_of(self, pid):
        pr = reap.read_proc(pid)
        return pr.state if pr else None

    def test_reaps_a_stopped_process(self):
        pid = self.orphan(os.path.join(self.lane_a, "sub"))
        os.kill(pid, signal.SIGSTOP)
        for _ in range(100):
            if self.state_of(pid) in ("T", "t"):
                break
            time.sleep(0.02)
        self.assertIn(self.state_of(pid), ("T", "t"))
        r, = self.run_reap([pid], self.caller())
        self.assertEqual(r["status"], "reaped")
        self.assertTrue(self.gone(pid))

    def test_reports_survivor_with_its_state_when_nothing_kills_it(self):
        pid = self.orphan(os.path.join(self.lane_a, "sub"))
        r, = reap.reap([pid], self.caller(), "TERM", False, killer=lambda p, s: None, grace=0.1)  # escalates (to nothing)
        self.assertEqual((r["status"], r["state"]), ("survived", self.state_of(pid)))
        self.assertTrue(r["escalated"])
        m = SimpleNamespace(placements={"wsl": SimpleNamespace(repos_root=self.work, shared_dirs=())})
        with mock.patch.object(reap, "make_caller", return_value=self.caller()), \
                mock.patch.object(reap, "reap", return_value=[r]), mock.patch.object(reap, "log_results"):
            payload = reap.cmd_reap(m, "wsl", Namespace(pid_file=None, pids=[pid], signal="TERM", dry_run=False, grace=1))
        self.assertEqual(payload["_exit"], 7)
        self.assertEqual(payload["error"]["kind"], "not-gone")
        self.assertIn(f"pid {pid} still in state", payload["error"]["message"])
        self.assertIn("SIGTERM/SIGKILL", payload["error"]["message"])

    def test_sigterm_ignorer_is_escalated_to_sigkill(self):
        code = "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(300)"
        p = subprocess.Popen([sys.executable, "-c", code], cwd=os.path.join(self.lane_a, "sub"), start_new_session=True)
        self.addCleanup(p.wait)
        self.pids.append(p.pid)
        time.sleep(0.3)
        r, = reap.reap([p.pid], self.caller(), "TERM", False, grace=0.3)
        self.assertEqual(r["status"], "reaped")
        self.assertTrue(r["escalated"])
        self.assertEqual(r["sent"], ["TERM", "KILL"])
        self.assertTrue(self.gone(p.pid))

    def test_grace_zero_never_escalates(self):
        code = "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(300)"
        p = subprocess.Popen([sys.executable, "-c", code], cwd=os.path.join(self.lane_a, "sub"), start_new_session=True)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        self.pids.append(p.pid)
        time.sleep(0.3)
        r, = reap.reap([p.pid], self.caller(), "TERM", False, grace=0, settle=0.2)
        self.assertEqual((r["status"], r["escalated"], r["sent"]), ("survived", False, ["TERM"]))
        self.assertIn("after SIGTERM", r["message"])
        self.assertNotIn("SIGKILL", r["message"])

    def test_kill_message_names_only_the_signal_sent(self):
        pid = self.orphan(os.path.join(self.lane_a, "sub"))
        r, = reap.reap([pid], self.caller(), "KILL", False, killer=lambda p, s: None, grace=0.05)
        self.assertEqual(r["sent"], ["KILL"])
        self.assertEqual(r["message"], f"still running in state {r['state']} after SIGKILL")

    def test_reused_pid_is_not_signalled(self):
        sent = []
        pr = fake(900, cwd=self.lane_a)
        other = fake(900, cwd=self.lane_a)
        other.start = pr.start + 1000
        calls = iter([pr, pr, other])  # judged as pr; the second look (before TERM) is pr; then the pid changes hands
        r, = reap.reap([900], self.caller(), "TERM", False, reader=lambda p: next(calls, other),
                       killer=lambda p, s: sent.append(s), grace=0.05)
        self.assertEqual(sent, [signal.SIGTERM])
        self.assertEqual(r["status"], "gone")
        self.assertIn("changed hands", r["message"])

    def test_reused_pid_before_first_signal_sends_nothing(self):
        sent = []
        pr = fake(900, cwd=self.lane_a)
        other = fake(900, cwd=self.lane_a)
        other.start = pr.start + 1000
        calls = iter([pr])
        r, = reap.reap([900], self.caller(), "TERM", False, reader=lambda p: next(calls, other),
                       killer=lambda p, s: sent.append(s), grace=0.05)
        self.assertEqual((sent, r["status"]), ([], "gone"))

    def test_registered_with_cli(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            cli.build_parser().parse_args(["reap", "--help"])
        self.assertIn("--pid-file", out.getvalue())
        self.assertIn("--dry-run", out.getvalue())


if __name__ == "__main__":
    unittest.main()
