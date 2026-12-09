"""scripts/install-smoke.sh must refuse to run anywhere but CI and write nothing when it refuses."""
import os
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "install-smoke.sh")


@unittest.skipUnless(shutil.which("bash") and os.name == "posix", "needs bash")
class InstallSmokeRefusal(unittest.TestCase):
    def test_refuses_outside_ci_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as home:
            env = {k: v for k, v in os.environ.items() if k != "CI"}
            env["HOME"] = home
            r = subprocess.run(["bash", SCRIPT], env=env, text=True, capture_output=True)
            self.assertEqual(r.returncode, 2, r.stderr)
            self.assertIn("only in CI", r.stderr)
            self.assertEqual(os.listdir(home), [])

    def test_refuses_when_wsl_exe_is_reachable(self):
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as bindir:
            fake = os.path.join(bindir, "wsl.exe")
            with open(fake, "w") as f:
                f.write("#!/bin/sh\nexit 0\n")
            os.chmod(fake, 0o755)
            env = dict(os.environ, CI="true", HOME=home, PATH=bindir + os.pathsep + os.environ["PATH"])
            r = subprocess.run(["bash", SCRIPT], env=env, text=True, capture_output=True)
            self.assertEqual(r.returncode, 2, r.stderr)
            self.assertIn("wsl.exe is reachable", r.stderr)
            self.assertEqual(os.listdir(home), [])


if __name__ == "__main__":
    unittest.main()
