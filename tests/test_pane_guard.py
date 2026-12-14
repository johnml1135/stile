"""templates/pane-guard.sh run in a real interactive bash with a fake systemd-run on PATH and a fake cgroup file."""
import os
import shutil
import stat
import subprocess
import tempfile
import unittest

try:
    import pty  # POSIX only: needs termios
except ImportError:  # Windows
    pty = None

GUARD = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "stile", "templates", "pane-guard.sh")
BASH = shutil.which("bash")

# The fake records every call. The probe (last argument `true`) answers FAKE_PROBE_RC; the real call prints EXEC and its
# argv and exits 0 (a real exec would start `bash -l`, which would source the guard again).
FAKE = """#!/bin/sh
echo "$*" >> "$FAKE_LOG"
case "$*" in
  *" true") exit "${FAKE_PROBE_RC:-0}" ;;
esac
echo "EXEC $*"
exit 0
"""


@unittest.skipUnless(BASH and pty and os.name == "posix", "needs bash and a POSIX pty")
class GuardTest(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.addCleanup(self._t.cleanup)
        self.d = self._t.name
        os.makedirs(os.path.join(self.d, "bin"))
        fake = os.path.join(self.d, "bin", "systemd-run")
        with open(fake, "w") as f:
            f.write(FAKE)
        os.chmod(fake, os.stat(fake).st_mode | stat.S_IXUSR)
        self.log = os.path.join(self.d, "log")
        self.cg = os.path.join(self.d, "cgroup")
        self.write_cg("/non-systemd")

    def write_cg(self, path):
        with open(self.cg, "w") as f:
            f.write(f"0::{path}\n")

    def run_shell(self, env=None, body='. "$GUARD"; echo REACHED', mode="tty"):
        """mode "tty": `bash -i` reading the body from a pty (a real interactive session); "c": `bash -ic body`;
        "pipe": `bash -i` reading the body from a pipe (no tty on stdin)."""
        e = {"PATH": os.path.join(self.d, "bin") + ":/usr/bin:/bin", "GUARD": GUARD, "FAKE_LOG": self.log,
             "STILE_CGROUP_FILE": self.cg, "HERDR_PANE_ID": "w4:p3", "HOME": self.d}
        e.update(env or {})
        e = {k: v for k, v in e.items() if v is not None}
        argv = [BASH, "--norc", "--noprofile", "-i"]
        if mode == "c":
            r = subprocess.run(argv + ["-c", body], env=e, capture_output=True, text=True, timeout=30)
        elif mode == "pipe":
            r = subprocess.run(argv, env=e, input=body + "\nexit\n", capture_output=True, text=True, timeout=30)
        else:
            master, slave = pty.openpty()
            try:
                os.write(master, (body + "\nexit\n").encode())
                r = subprocess.run(argv, env=e, stdin=slave, capture_output=True, text=True, timeout=30)
            finally:
                os.close(master)
                os.close(slave)
        calls = []
        if os.path.exists(self.log):
            with open(self.log) as f:
                calls = f.read().splitlines()
        return r, calls

    def test_in_a_pane_outside_a_scope_it_probes_then_execs_into_the_agents_slice(self):
        r, calls = self.run_shell()
        self.assertEqual(len(calls), 2, calls)
        self.assertRegex(calls[0], r"--unit=pane-w4-p3-\d+-probe true$")
        self.assertIn("--user --scope", calls[1])
        self.assertIn("--slice=stile-agents.slice", calls[1])
        self.assertRegex(calls[1], r"--unit=pane-w4-p3-\d+ ")
        self.assertIn("-p KillMode=none -p OOMPolicy=continue -p Delegate=yes", calls[1])  # like an adopted scope
        self.assertRegex(calls[1], r"bash --norc --noprofile -i$")  # the shell's own arguments, not a forced -l
        self.assertIn("EXEC", r.stdout)
        self.assertNotIn("REACHED", r.stdout)  # exec replaced the shell

    def test_a_command_string_is_never_dropped(self):
        """bash -ic 'cmd' used to be re-exec'd as `bash -l`, which lost the command."""
        r, calls = self.run_shell(None, '. "$GUARD"; echo REACHED', mode="c")
        self.assertEqual(calls, [])
        self.assertIn("REACHED", r.stdout)

    def test_an_interactive_shell_without_a_tty_on_stdin_stays_plain(self):
        r, calls = self.run_shell(None, '. "$GUARD"; echo REACHED', mode="pipe")
        self.assertEqual(calls, [])
        self.assertIn("REACHED", r.stdout)

    def test_a_login_shell_stays_a_login_shell(self):
        e = {"PATH": os.path.join(self.d, "bin") + ":/usr/bin:/bin", "GUARD": GUARD, "FAKE_LOG": self.log,
             "STILE_CGROUP_FILE": self.cg, "HERDR_PANE_ID": "w4:p3", "HOME": self.d}
        master, slave = pty.openpty()
        try:
            os.write(master, b'. "$GUARD"\nexit\n')
            subprocess.run([BASH, "-c", 'exec -l "$0" --norc --noprofile -i', BASH], env=e, stdin=slave,
                           capture_output=True, text=True, timeout=30)
        finally:
            os.close(master)
            os.close(slave)
        with open(self.log) as f:
            calls = f.read().splitlines()
        self.assertRegex(calls[-1], r"bash -l --norc --noprofile -i$")

    def test_without_a_pane_id_it_does_nothing(self):
        r, calls = self.run_shell({"HERDR_PANE_ID": None})
        self.assertEqual(calls, [])
        self.assertIn("REACHED", r.stdout)

    def test_already_in_a_pane_scope_it_does_nothing(self):
        self.write_cg("/user.slice/user-1000.slice/user@1000.service/stile.slice/stile-agents.slice/pane-w4-p3-77.scope")
        r, calls = self.run_shell()
        self.assertEqual(calls, [])
        self.assertIn("REACHED", r.stdout)

    def test_sourcing_twice_runs_it_once(self):
        r, calls = self.run_shell({"STILE_PANE_SCOPED": "1"}, '. "$GUARD"; . "$GUARD"; echo REACHED')
        self.assertEqual(calls, [])
        self.assertIn("REACHED", r.stdout)
        self.write_cg("/user.slice/x/pane-w4-p3-77.scope")
        r, calls = self.run_shell(None, '. "$GUARD"; . "$GUARD"; echo "$STILE_PANE_SCOPED"; echo REACHED')
        self.assertEqual(calls, [])
        self.assertIn("REACHED", r.stdout)

    def test_a_failing_systemd_run_leaves_the_plain_shell(self):
        r, calls = self.run_shell({"FAKE_PROBE_RC": "1"}, '. "$GUARD"; echo "SCOPED=${STILE_PANE_SCOPED:-}"; echo REACHED')
        self.assertEqual(len(calls), 1)  # only the probe ran
        self.assertIn("REACHED", r.stdout)
        self.assertIn("SCOPED=\n", r.stdout)  # nothing marked, a later source may retry

    def test_no_systemd_run_on_path_is_a_no_op(self):
        os.remove(os.path.join(self.d, "bin", "systemd-run"))
        r, calls = self.run_shell({"PATH": os.path.join(self.d, "bin") + ":/usr/bin:/bin"})
        # /usr/bin may hold a real systemd-run; only assert when it does not
        if not shutil.which("systemd-run", path="/usr/bin:/bin"):
            self.assertIn("REACHED", r.stdout)
            self.assertEqual(calls, [])

    def test_a_non_interactive_shell_is_untouched(self):
        e = {"PATH": os.path.join(self.d, "bin") + ":/usr/bin:/bin", "HERDR_PANE_ID": "w4:p3", "FAKE_LOG": self.log,
             "STILE_CGROUP_FILE": self.cg}
        r = subprocess.run([BASH, "--norc", "--noprofile", "-c", f'. "{GUARD}"; echo REACHED'], env=e, capture_output=True, text=True)
        self.assertIn("REACHED", r.stdout)
        self.assertFalse(os.path.exists(self.log))

    def test_can_be_switched_off(self):
        r, calls = self.run_shell({"STILE_PANE_GUARD": "0"})
        self.assertEqual(calls, [])
        self.assertIn("REACHED", r.stdout)

    def test_a_pane_id_with_odd_characters_makes_a_legal_unit_name(self):
        r, calls = self.run_shell({"HERDR_PANE_ID": "w 1:p/2"})
        self.assertRegex(calls[1], r"--unit=pane-w-1-p-2-\d+ ")

    def test_syntax_checks_clean(self):
        self.assertEqual(subprocess.run([BASH, "-n", GUARD]).returncode, 0)
        sc = shutil.which("shellcheck")
        if sc:
            self.assertEqual(subprocess.run([sc, "-s", "bash", GUARD], capture_output=True, text=True).returncode, 0)


if __name__ == "__main__":
    unittest.main()
