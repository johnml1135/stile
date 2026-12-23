"""install.ps1 and install.sh deliver stile (spec 4.13). These tests read the script text only; nothing is run."""
import os
import re
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(*parts: str) -> str:
    with open(os.path.join(REPO, *parts), "rb") as f:
        return f.read().decode("utf-8")


def function_body(text: str, header: str) -> str:
    start = text.index(header)
    depth, i = 0, text.index("{", start)
    for j in range(i, len(text)):
        depth += text[j] == "{"
        depth -= text[j] == "}"
        if depth == 0:
            return text[start:j + 1]
    raise AssertionError("unbalanced braces after " + header)


class InstallPs1Test(unittest.TestCase):
    def setUp(self):
        self.text = read("install.ps1")
        self.body = function_body(self.text, "function Install-Stile")

    def test_install_ps1_refuses_without_a_machine_file(self):
        head = self.text[:self.text.index("function Install-Stile")]
        self.assertIn("install.ps1: no machine file", head)
        self.assertIn("throw", head)
        self.assertNotIn("robocopy", head)  # the refusal comes before anything is copied

    def test_install_stile_runs_last(self):
        self.assertTrue(self.text.rstrip().endswith("Install-Stile"))

    def test_w3_to_w7_steps(self):
        body = self.body
        for needle in ("rev-parse --short HEAD", "-dirty", "robocopy", "/MIR", "__version__", "current",
                       "Select-Object -Skip 3", "stile.cmd", "'User'", "$Machine",
                       "install --placement windows --user --json"):
            self.assertIn(needle, body)
        self.assertNotIn("'Machine'", body)
        self.assertNotIn("Machine'", body)
        # a failed install stops with exit 1
        self.assertRegex(body, r"(?s)install --placement windows --user --json.*exit 1")

    def test_w5_edits_the_raw_user_path_and_keeps_its_kind(self):
        body = self.body
        self.assertIn("DoNotExpandEnvironmentNames", body)
        self.assertIn("GetValueKind", body)
        self.assertIn(r"%LOCALAPPDATA%\stile\bin", body)
        self.assertIn("ExpandString", body)
        self.assertIn("SetValue('Path'", body)
        self.assertIn("SetEnvironmentVariable('STILE_REFRESH'", body)  # broadcasts WM_SETTINGCHANGE
        self.assertNotIn("GetEnvironmentVariable('Path'", body)
        self.assertNotIn("SetEnvironmentVariable('Path'", body)

    def test_rotation_runs_after_w7_and_cannot_abort_the_install(self):
        body = self.body
        rot = body.index("Select-Object -Skip 3")
        self.assertGreater(rot, body.index("install --placement windows --user --json"))
        start = body.rindex("try {", 0, rot)
        self.assertIn("catch { Write-Warning", body[rot:rot + 400])
        self.assertLess(start, rot)

    def test_launchers_are_copied_from_the_repo_not_generated(self):
        self.assertIn(r"bin\stile.cmd", self.body)


class InstallShTest(unittest.TestCase):
    def setUp(self):
        self.text = read("install.sh")

    def test_refuses_without_a_machine_file_before_copying(self):
        t = self.text
        self.assertIn("install.sh: no machine file", t)
        self.assertLess(t.index("install.sh: no machine file"), t.index("rsync"))
        self.assertIn("exit 2", t)

    def test_the_old_hook_filter_is_gone_before_new_code_is_current(self):
        t = self.text
        self.assertLess(t.index('rm -f "$share/bin/guard-filter.awk"'), t.index("rsync -a"))

    def test_l1_to_l5_steps(self):
        t = self.text
        for needle in ("rsync -a --delete", "ln -sfn", "install -D -m 0644", "bin/stile",
                       "install --placement wsl --user --json",
                       '-u root --exec', "install --placement wsl --system --json"):
            self.assertIn(needle, t)

    def test_wsl_distro_name_is_guarded_under_set_u(self):
        self.assertIn("set -euo pipefail", self.text)
        self.assertIn('"${WSL_DISTRO_NAME:-}"', self.text)
        self.assertIn('-d "$WSL_DISTRO_NAME"', self.text)  # only inside the set-check
        self.assertNotIn('-d ""', self.text)

    def test_system_install_uses_the_root_wsl_exe_and_the_user_launcher(self):
        self.assertRegex(self.text, r'"\$wsl_exe" \$\{distro_args\[@\]\+"\$\{distro_args\[@\]\}"\} -u root --exec "\$HOME/\.local/share/stile/bin/stile" '
                                    r'install --placement wsl --system --json')


class LauncherTest(unittest.TestCase):
    def setUp(self):
        self.sh = read("bin", "stile")
        self.cmd = read("bin", "stile.cmd")

    def test_launchers_exec_python_m_stile(self):
        self.assertTrue(self.sh.startswith("#!/bin/sh\n"))
        self.assertGreaterEqual(self.sh.count('-P -m stile "$@"'), 2)  # the WSL branch and the Git Bash branch
        self.assertIn("-P -m stile %*", self.cmd)
        for text in (self.sh, self.cmd):
            self.assertNotRegex(text, r"\beval\b")
            self.assertNotIn("sh -c", text)
        self.assertIn("\r\n", self.cmd)
        self.assertNotRegex(self.cmd, r"(?<!\r)\n")  # CRLF throughout
        self.assertNotIn("\r", self.sh)

    def test_launchers_use_the_current_app_copy(self):
        self.assertIn("stile/app/current", self.sh)
        self.assertIn(r"stile\app\current", self.cmd)

    def test_install_scripts_copy_the_repo_launchers_into_place(self):
        ps1, sh = read("install.ps1"), read("install.sh")
        self.assertRegex(ps1, r"Copy-Item[^\n]*bin\\stile\.cmd")
        self.assertRegex(sh, r"install -D -m 0755 [^\n]*bin/stile")


class GitattributesTest(unittest.TestCase):
    def test_gitattributes_lines(self):
        lines = read(".gitattributes").splitlines()
        self.assertEqual(lines.count("stile/templates/*.xml text eol=crlf"), 1)
        for want in ("bin/stile text eol=lf",
                     "stile/templates/* text eol=lf",
                     "stile/templates/*.ps1 text eol=crlf",
                     "stile/templates/*.xml text eol=crlf",
                     "bin/stile.cmd text eol=crlf"):
            self.assertIn(want, lines)


if __name__ == "__main__":
    unittest.main()
