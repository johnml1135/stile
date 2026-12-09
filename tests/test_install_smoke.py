"""scripts/install-smoke.sh must refuse to run anywhere but CI and write nothing when it refuses."""
import os
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "install-smoke.sh")


def runner_env(home, **extra):
    """An environment that looks like a GitHub runner (CI, GITHUB_ACTIONS, RUNNER_TEMP), never a real WSL machine."""
    env = {k: v for k, v in os.environ.items() if k not in ("CI", "GITHUB_ACTIONS", "RUNNER_TEMP", "WSL_DISTRO_NAME")}
    env.update(CI="true", GITHUB_ACTIONS="true", RUNNER_TEMP=home, HOME=home)
    env.update(extra)
    return env


@unittest.skipUnless(shutil.which("bash") and os.name == "posix", "needs bash")
class InstallSmokeRefusal(unittest.TestCase):
    def refuses(self, env, home, message):
        r = subprocess.run(["bash", SCRIPT], env=env, text=True, capture_output=True)
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn(message, r.stderr)
        self.assertEqual(os.listdir(home), [])  # it wrote nothing

    def test_refuses_outside_ci_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as home:
            env = runner_env(home)
            del env["CI"]
            self.refuses(env, home, "only in GitHub Actions")

    def test_refuses_when_ci_is_set_by_hand(self):
        for missing in ("GITHUB_ACTIONS", "RUNNER_TEMP"):
            with self.subTest(missing=missing), tempfile.TemporaryDirectory() as home:
                env = runner_env(home)
                del env[missing]
                self.refuses(env, home, "only in GitHub Actions")

    def test_refuses_when_wsl_distro_name_is_already_set(self):
        with tempfile.TemporaryDirectory() as home:
            self.refuses(runner_env(home, WSL_DISTRO_NAME="Ubuntu"), home, "WSL_DISTRO_NAME is set")

    def test_refuses_when_wsl_exe_is_reachable(self):
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as bindir:
            fake = os.path.join(bindir, "wsl.exe")
            with open(fake, "w") as f:
                f.write("#!/bin/sh\nexit 0\n")
            os.chmod(fake, 0o755)
            env = runner_env(home, PATH=bindir + os.pathsep + os.environ["PATH"])
            self.refuses(env, home, "wsl.exe is reachable")


if __name__ == "__main__":
    unittest.main()
