import argparse
import os
import stat
import tempfile
import unittest
from unittest import mock

from stile import confine, doctor, heal
from tests.fixtures import machine_from_raw, min_raw


class ConfineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(self.tmp.name, "state")
        os.makedirs(self.state)
        self.m = machine_from_raw(min_raw())

    def test_a_lane_jail_or_codex_sandbox_is_confined(self):
        self.assertIn("cli-q1b", confine.confined("wsl", {"EXAMPLE_LANE_NAME": "cli-q1b"}, self.state, lane_env="EXAMPLE_LANE_NAME"))
        self.assertIn("Codex sandbox", confine.confined("wsl", {"CODEX_SANDBOX": "seccomp"}, self.state))

    def test_a_lane_variable_nobody_configured_means_nothing(self):
        self.assertIsNone(confine.confined("wsl", {"EXAMPLE_LANE_NAME": "cli-q1b"}, self.state))
        self.assertIsNone(confine.confined("wsl", {"EXAMPLE_LANE_NAME": "cli-q1b"}, self.state, lane_env="OTHER_NAME"))
        self.assertIsNone(confine.confined("wsl", {"EXAMPLE_LANE_NAME": ""}, self.state, lane_env="EXAMPLE_LANE_NAME"))
        self.assertIsNone(confine.confined("wsl", {"HERDR_LANE_NAME": "x"}, self.state))  # stile names no tool's variable

    def test_a_writable_state_folder_outside_any_jail_is_not(self):
        self.assertIsNone(confine.confined("wsl", {}, self.state))
        self.assertIsNone(confine.confined("wsl", {}, os.path.join(self.tmp.name, "missing")))

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), "POSIX non-root only")
    def test_a_read_only_state_folder_is_confined(self):
        os.chmod(self.state, stat.S_IRUSR | stat.S_IXUSR)
        self.addCleanup(os.chmod, self.state, stat.S_IRWXU)
        self.assertIn("read-only", confine.confined("wsl", {}, self.state))

    def test_heal_and_doctor_explain_instead_of_failing_when_confined(self):
        with mock.patch("stile.confine.confined", return_value="inside the lane jail of cli-q1b"):
            out = heal.cmd_heal(self.m, "wsl", argparse.Namespace(digest=False, dry_run=False, repo=[]))
            self.assertIn("does not run here", out["text"])
            self.assertEqual(out["actions"], [])
            payload = doctor.cmd_doctor(self.m, "wsl", argparse.Namespace(only=None, local=False, placement="wsl"))
            self.assertIn("Ask your lead", payload["text"])
            self.assertNotIn("_exit", payload)


if __name__ == "__main__":
    unittest.main()
