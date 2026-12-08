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

    def heal(self, dry=False):
        return heal.heal_admit_leases("wsl", dry, state_dir=self.tmp.name)

    def test_stopped_holder_lease_is_released_with_the_reason(self):
        p, path = self.holder()
        os.kill(p.pid, signal.SIGSTOP)
        self.wait_state(p.pid, "Tt")
        acts = self.heal(dry=True)
        self.assertEqual([a["status"] for a in acts], ["would"])
        self.assertTrue(os.path.exists(path))
        acts = self.heal()
        self.assertEqual([a["status"] for a in acts], ["fixed"])
        self.assertIn("stopped", acts[0]["detail"])
        self.assertFalse(os.path.exists(path))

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
