"""Heal releases admit leases whose holder is stopped or a zombie, and leaves a running holder's lease alone."""
import contextlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from stile import admit, heal

SLEEP = "import time; time.sleep(300)"


@unittest.skipUnless(os.path.isdir("/proc/self"), "needs /proc")
class StuckLeaseHeal(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.procs = []
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        for p in self.procs:
            with contextlib.suppress(OSError):
                p.kill()
            p.wait()

    def holder(self, code=SLEEP, age=0.0):
        p = subprocess.Popen([sys.executable, "-c", code])
        self.procs.append(p)
        for _ in range(100):
            if admit.process_start(p.pid):
                break
            time.sleep(0.02)
        path = os.path.join(self.tmp.name, f"lease.{p.pid}.json")
        with open(path, "w") as f:
            json.dump({"pid": p.pid, "start": admit.process_start(p.pid), "jobs": 4, "repo": "r", "cwd": "/x",
                       "time": time.time() - age}, f)
        return p, path

    def settle(self, pid):
        """Poll until the tree's activity reads equal twice 0.2 s apart (interpreter start-up is done)."""
        last = None
        for _ in range(100):
            cur = admit.tree_activity(pid)
            if cur is not None and cur == last:
                return
            last = cur
            time.sleep(0.2)
        self.fail("holder never settled")

    def wait_state(self, pid, states):
        for _ in range(200):
            if admit.process_state(pid) in states:
                return
            time.sleep(0.02)
        self.fail(f"pid {pid} never reached {states}: {admit.process_state(pid)}")

    def heal(self, dry=False, now=1000.0):
        return heal.heal_admit_leases("wsl", dry, state_dir=self.tmp.name,
                                      stopped_path=os.path.join(self.tmp.name, "stopped.json"),
                                      idle_path=os.path.join(self.tmp.name, "idle.json"), now=lambda: now)

    def test_stopped_holder_is_released_only_after_fifteen_minutes_seen_stopped(self):
        p, path = self.holder()
        os.kill(p.pid, signal.SIGSTOP)
        self.wait_state(p.pid, "T")
        self.assertEqual(self.heal(now=1000), [])  # first seen: recorded, kept
        self.assertTrue(os.path.exists(path))
        self.assertEqual(self.heal(now=1000 + 14 * 60), [])
        acts = self.heal(dry=True, now=1000 + 15 * 60)
        self.assertEqual([a["status"] for a in acts], ["would"])
        self.assertTrue(os.path.exists(path))
        acts = self.heal(now=1000 + 15 * 60)
        self.assertEqual([a["status"] for a in acts], ["fixed"])
        self.assertIn("stopped for 15 min", acts[0]["detail"])
        self.assertFalse(os.path.exists(path))

    def test_resumed_holder_clears_the_stopped_record(self):
        p, path = self.holder()
        os.kill(p.pid, signal.SIGSTOP)
        self.wait_state(p.pid, "T")
        self.heal(now=1000)
        os.kill(p.pid, signal.SIGCONT)
        self.wait_state(p.pid, "SRD")
        self.assertEqual(self.heal(now=1100), [])
        os.kill(p.pid, signal.SIGSTOP)
        self.wait_state(p.pid, "T")
        self.assertEqual(self.heal(now=1000 + 20 * 60), [])  # a fresh stop: the clock restarted at the last run
        self.assertTrue(os.path.exists(path))

    def test_ptrace_stopped_holder_is_left_alone(self):
        p, path = self.holder()
        with mock.patch("stile.admit.process_state", return_value="t"):
            self.assertEqual(self.heal(now=1000), [])
            self.assertEqual(self.heal(now=1000 + 3600), [])
        self.assertTrue(os.path.exists(path))

    def test_release_tolerates_an_already_released_lease(self):
        p, path = self.holder()
        self.assertTrue(admit.release_lease("wsl", p.pid, state_dir=self.tmp.name))
        self.assertFalse(admit.release_lease("wsl", p.pid, state_dir=self.tmp.name))  # no error, reports none held

    def test_zombie_holder_lease_is_released(self):
        p, path = self.holder("pass")  # exits at once; never waited on, so it stays a zombie
        self.wait_state(p.pid, "Z")
        acts = self.heal()
        self.assertEqual([a["status"] for a in acts], ["fixed"])
        self.assertIn("zombie", acts[0]["detail"])
        self.assertFalse(os.path.exists(path))

    def test_running_holder_lease_is_untouched(self):
        p, path = self.holder()
        self.assertEqual(self.heal(), [])
        self.assertTrue(os.path.exists(path))

    # long-idle holders: past the lease ttl AND no CPU in its tree between heal runs 15 min apart
    def test_idle_holder_past_ttl_is_released_with_the_reason(self):
        p, path = self.holder(age=3 * 3600)
        self.settle(p.pid)
        t0 = time.time()
        self.assertEqual(self.heal(now=t0), [])  # first look: ticks recorded
        self.assertEqual(self.heal(now=t0 + 14 * 60), [])
        acts = self.heal(now=t0 + 15 * 60)
        self.assertEqual([a["status"] for a in acts], ["fixed"])
        self.assertIn("idle", acts[0]["detail"])
        self.assertIn("no CPU or I/O used by it", acts[0]["detail"])
        self.assertIn("ttl", acts[0]["detail"])
        self.assertFalse(os.path.exists(path))

    def test_idle_holder_inside_its_ttl_is_kept(self):
        p, path = self.holder(age=60)
        t0 = time.time()
        self.heal(now=t0)
        self.assertEqual(self.heal(now=t0 + 3 * 3600), [])
        self.assertTrue(os.path.exists(path))

    def test_busy_holder_past_ttl_is_never_released(self):
        p, path = self.holder("while True: pass", age=3 * 3600)
        t0 = time.time()
        self.heal(now=t0)
        time.sleep(0.5)
        self.assertEqual(self.heal(now=t0 + 15 * 60), [])
        time.sleep(0.5)
        self.assertEqual(self.heal(now=t0 + 30 * 60), [])
        self.assertTrue(os.path.exists(path))

    def test_idle_holder_with_a_busy_child_is_never_released(self):
        code = ("import subprocess, sys, time\n"
                "subprocess.Popen([sys.executable, '-c', 'while True: pass'])\n"
                "time.sleep(300)")
        p, path = self.holder(code, age=3 * 3600)
        time.sleep(0.3)
        t0 = time.time()
        self.heal(now=t0)
        time.sleep(0.5)
        self.assertEqual(self.heal(now=t0 + 15 * 60), [])
        self.assertTrue(os.path.exists(path))
        for q in subprocess.run(["pgrep", "-P", str(p.pid)], capture_output=True, text=True).stdout.split():
            os.kill(int(q), signal.SIGKILL)

    def test_idle_holder_with_an_idle_live_child_is_kept(self):
        code = ("import subprocess, sys, time\n"
                "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)'])\n"
                "time.sleep(300)")
        p, path = self.holder(code, age=3 * 3600)
        time.sleep(0.5)
        t0 = time.time()
        self.heal(now=t0)
        self.assertEqual(self.heal(now=t0 + 30 * 60), [])
        self.assertTrue(os.path.exists(path))
        for q in subprocess.run(["pgrep", "-P", str(p.pid)], capture_output=True, text=True).stdout.split():
            os.kill(int(q), signal.SIGKILL)

    def test_io_only_activity_is_kept(self):
        # no CPU worth counting, but the holder keeps writing and syncing to disk
        code = ("import os, time\n"
                f"f = open({os.path.join(self.tmp.name, 'io.dat')!r}, 'wb')\n"
                "while True:\n"
                "    f.write(b'x' * 1048576); f.flush(); os.fsync(f.fileno()); f.truncate(0); f.seek(0); time.sleep(0.05)")
        p, path = self.holder(code, age=3 * 3600)
        time.sleep(0.5)
        t0 = time.time()
        self.heal(now=t0)
        time.sleep(0.5)
        self.assertEqual(self.heal(now=t0 + 15 * 60), [])
        self.assertTrue(os.path.exists(path))

    def test_unreadable_io_is_not_idle(self):
        p, path = self.holder(age=3 * 3600)
        real = admit._read

        def read(f):
            if f.endswith("/io"):
                raise OSError("denied")
            return real(f)
        with mock.patch.object(admit, "_read", side_effect=read):
            self.assertIsNone(admit.tree_activity(p.pid))

    def test_unreadable_cpu_never_releases(self):
        p, path = self.holder(age=3 * 3600)
        kw = dict(state_dir=self.tmp.name, stopped_path=os.path.join(self.tmp.name, "s.json"),
                  idle_path=os.path.join(self.tmp.name, "i.json"), activity_of=lambda pid: None)
        heal.heal_admit_leases("wsl", False, now=lambda: 1.0, **kw)
        self.assertEqual(heal.heal_admit_leases("wsl", False, now=lambda: 9e5, **kw), [])
        self.assertTrue(os.path.exists(path))

    def test_lease_records_carry_a_ttl_and_old_records_get_the_default(self):
        lease = admit.grant_lease("wsl", os.getpid(), 2, 5.0, "/x", state_dir=self.tmp.name)
        self.assertEqual(lease.ttl, admit.LEASE_TTL_S)
        with open(os.path.join(self.tmp.name, f"lease.{os.getpid()}.json")) as f:
            self.assertEqual(json.load(f)["ttl"], admit.LEASE_TTL_S)
        old = admit.parse_lease('{"pid": 1, "jobs": 1, "time": 1}')
        self.assertEqual(old.ttl, admit.LEASE_TTL_S)


if __name__ == "__main__":
    unittest.main()
