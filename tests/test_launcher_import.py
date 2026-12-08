"""The launchers run python -m, which puts the current directory first on sys.path unless -P is given. Run with the cwd in a
stile checkout, a launcher must still import the installed app, never that checkout's code (a branch would act as the guard)."""
import os
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


class LauncherImport(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "linux", "bin/stile's Linux branch")
    def test_bin_stile_imports_the_installed_app_not_the_cwd(self):
        with tempfile.TemporaryDirectory() as t:
            home, cwd = os.path.join(t, "home"), os.path.join(t, "checkout")
            main = "import stile, sys\nprint('IMPORTED', stile.__file__)\n"
            write(os.path.join(home, ".local/share/stile/app/current/stile/__init__.py"), "")
            write(os.path.join(home, ".local/share/stile/app/current/stile/__main__.py"), main)
            write(os.path.join(cwd, "stile/__init__.py"), "raise SystemExit('FAKE checkout imported')\n")
            write(os.path.join(cwd, "stile/__main__.py"), main)
            env = {**os.environ, "HOME": home, "STILE_PYTHON": sys.executable}
            env.pop("PYTHONPATH", None)
            r = subprocess.run(["/bin/sh", os.path.join(REPO, "bin", "stile")], cwd=cwd, env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn(os.path.join(home, ".local/share/stile/app/current/stile/__init__.py"), r.stdout)

    def test_every_launcher_text_passes_dash_P(self):
        for rel in ("bin/stile", "bin/stile.cmd", "stile/templates/git-shim.sh", "stile/templates/stile-bridge.xml",
                    "stile/templates/stile-heal.xml"):
            with open(os.path.join(REPO, rel)) as f:
                for line in f:
                    if "-m stile" in line:
                        self.assertIn("-P -m stile", line, rel)


if __name__ == "__main__":
    unittest.main()
