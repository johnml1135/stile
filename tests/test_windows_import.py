"""Every stile module must import where POSIX-only names are absent (Windows): a crash here breaks `stile land`."""
import os
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

PRELUDE = r'''
import os, signal, sys
for n in ("SIGKILL", "SIGHUP", "SIGQUIT", "SIGALRM", "SIGUSR1", "SIGUSR2", "SIGCHLD", "SIGSTOP", "SIGCONT", "SIGPIPE"):
    if hasattr(signal, n):
        delattr(signal, n)
for n in ("getuid", "geteuid", "getgid", "getsid", "getpgid", "getpgrp", "killpg", "setsid", "fork", "uname", "sysconf"):
    if hasattr(os, n):
        delattr(os, n)
for m in ("fcntl", "pwd", "grp", "termios", "resource", "tty", "pty"):
    sys.modules[m] = None   # `import m` raises ImportError, as on Windows
import importlib, pkgutil
import stile
names = [m.name for m in pkgutil.walk_packages(stile.__path__, "stile.")]
for n in names:
    if n.endswith("__main__"):
        continue
    importlib.import_module(n)
from stile import cli
try:
    cli.main(["--help"])
except SystemExit:
    pass
print("IMPORTED", len(names))
'''


class WindowsImportTest(unittest.TestCase):
    def test_all_modules_import_without_posix_names(self):
        r = subprocess.run([sys.executable, "-c", PRELUDE], cwd=ROOT, capture_output=True, text=True,
                           env={**os.environ, "PYTHONPATH": ROOT})
        self.assertIn("IMPORTED", r.stdout, r.stderr[-2000:])

    def test_reap_kill_refused_clearly_when_no_sigkill(self):
        import signal
        from unittest import mock
        from stile import reap
        from stile.errors import Usage
        with mock.patch.dict(reap._SIGNALS, {"KILL": None}):
            with self.assertRaises(Usage):
                reap.reap([1], None, "KILL", False)


if __name__ == "__main__":
    unittest.main()
