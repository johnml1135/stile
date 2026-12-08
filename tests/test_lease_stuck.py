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

    def holder(self, code=SLEEP):
        p = subprocess.Popen([sys.executable, "-c", code])
        self.procs.append(p)
        for _ in range(100):
            if admit.process_start(p.pid):
                break
            time.sleep(0.02)
        path = os.path.join(self.tmp.name, f"lease.{p.pid}.json")
        with open(path, "w") as f:
            json.dump({"pid": p.pid, "start": admit.process_start(p.pid), "jobs": 4, "repo": "r", "cwd": "/x",
                       "time": time.time()}, f)
        return p, path

    def wait_state(self, pid, states):
        for _ in range(200):
            if admit.process_state(pid) in states:
                return
            time.sleep(0.02)
        self.fail(f"pid {pid} never reached {states}: {admit.process_state(pid)}")

    def heal(self, dry=False, now=1000.0):
        return heal.heal_admit_leases("wsl", dry, state_dir=self.tmp.name,
                                      stopped_path=os.path.join(self.tmp.name, "stopped.json"), now=lambda: now)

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


if __name__ == "__main__":
    unittest.main()
