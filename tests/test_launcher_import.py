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

    @unittest.skipUnless(os.name == "nt", "bin/stile.cmd")
    def test_stile_cmd_starts_no_python_before_a_model_call_while_no_warning_waits(self):
        with tempfile.TemporaryDirectory() as t:
            fake = os.path.join(t, "python.cmd")
            write(fake, "@echo ran\n")
            env = {**os.environ, "LOCALAPPDATA": t, "STILE_PYTHON": fake}

            def run():
                r = subprocess.run([os.path.join(REPO, "bin", "stile.cmd"), "hook", "pre-invocation", "--format", "agy"],
                                   env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                return r.stdout.strip()

            self.assertEqual(run(), "{}")
            write(os.path.join(t, "stile", "state", "guard", "agy-warnings", "x.jsonl"), "")
            self.assertEqual(run(), "ran")

    def test_every_launcher_text_passes_dash_P(self):
        for rel in ("bin/stile", "bin/stile.cmd", "stile/templates/git-shim.sh"):
            with open(os.path.join(REPO, rel)) as f:
                for line in f:
                    if "-m stile" in line:
                        self.assertIn("-P -m stile", line, rel)

    def test_task_commands_import_the_pinned_app_from_any_cwd(self):
        """The tasks run `python -P` with WorkingDirectory=app\\current, so the command itself must put the app on sys.path."""
        import dataclasses
        import shlex
        import xml.etree.ElementTree as ET
        from stile import install
        from tests.test_install import M, wsl_paths
        ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
        with tempfile.TemporaryDirectory() as t:
            app, cwd = os.path.join(t, "app", "current"), os.path.join(t, "elsewhere")
            write(os.path.join(app, "stile/__init__.py"), "")
            write(os.path.join(app, "stile/__main__.py"), "import sys\nprint('RAN', sys.argv[1:])\n")
            write(os.path.join(cwd, "stile/__init__.py"), "raise SystemExit('FAKE cwd stile imported')\n")
            paths = dataclasses.replace(wsl_paths(t), home="C:\\Users\\you", app=os.path.join(t, "app"))
            for name, text, tail in (("bridge", install.render_bridge_xml(M, paths), ["bridge-serve"]),
                                     ("heal", install.render_heal_xml(M, paths), ["heal", "--json"])):
                root = ET.fromstring(install.Out("task.xml", text, enc="utf-16").data)
                args = root.find("t:Actions/t:Exec/t:Arguments", ns).text
                self.assertIn(install.gen_shim.live_app("windows", paths), args, name)
                args = args.replace(install.gen_shim.live_app("windows", paths), app)  # a Windows path is not a directory on Linux
                self.assertTrue(args.startswith("-P "), name)
                self.assertNotIn("-m stile", args, name)
                argv = shlex.split(args) if os.name != "nt" else None
                if argv is None:  # Windows: the command line is parsed by the C runtime; subprocess does the same for a string
                    cmd = subprocess.list2cmdline([sys.executable]) + " " + args
                else:
                    cmd = [sys.executable, *argv]
                env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
                r = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, name + r.stdout + r.stderr)
                self.assertIn(f"RAN {tail}", r.stdout, name)


if __name__ == "__main__":
    unittest.main()
