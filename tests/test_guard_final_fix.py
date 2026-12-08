import unittest
from types import SimpleNamespace
from unittest import mock

from stile import twin
from stile.errors import Refused
from stile.machine import Match, Rule
from tests import test_guard_rules
from tests.test_guard_rules import RULES

# The shipped rules no longer read an argv prefix; this rule keeps the interpreter-option parsing under test.
ARGV_RULE = Rule(id="T-ARGV", placements=("wsl", "windows"), match=Match(reads=("tool ui", "tool approve")),
                 use="nothing", why="test rule", enforcers=("claude",))


def fired(cmd=None, **kw):
    return test_guard_rules.fired(cmd, rules=(*RULES, ARGV_RULE), **kw)


class GuardInterpreterOptions(unittest.TestCase):
    def test_combined_short_options_and_stdin_boundary(self):
        for option in ('-BW ignore', '-BX dev', '-EWignore', '-EXdev'):
            for command in ('ui --print', 'approve T-1'):
                for interpreter in ('python', '/opt/bin/python3.13', 'py -3'):
                    cmd = f'{interpreter} {option} -m tool {command}'
                    self.assertEqual(fired(cmd, mode='block'), 'T-ARGV', cmd)
        for cmd in (r'C:\tools\python.exe -BW ignore -m tool ui --print',
                    r'C:\tools\py.exe -3 -BX dev -m tool approve T-1'):
            self.assertEqual(fired(cmd, p='windows', powershell=True, mode='block'), 'T-ARGV', cmd)
        for cmd in ('python - -m tool ui --print', 'python script.py -m tool approve',
                    'python -c x -m tool ui'):
            self.assertIsNone(fired(cmd, mode='block'), cmd)

    def test_windows_launcher_selectors_and_execution_boundaries(self):
        for selector in ('-V:3.13', '-V:PythonCore/3.13', '-3.13-64', '-3-32'):
            for command in ('ui --print', 'approve T-1'):
                for option in ('', '-BW ignore ', '-BX dev '):
                    for launcher, windows in (('py', False), (r'C:\WINDOWS\py.exe', True)):
                        cmd = f'{launcher} {selector} {option}-m tool {command}'
                        with self.subTest(cmd=cmd):
                            self.assertEqual(fired(cmd, p='windows' if windows else 'wsl',
                                                   powershell=windows, mode='block'), 'T-ARGV', cmd)
            for tail in ('script.py -m tool ui', '- -m tool ui', '-c x -m tool approve',
                         '-V -m tool ui', '--version -m tool ui', '-h -m tool ui'):
                cmd = f'py {selector} {tail}'
                self.assertIsNone(fired(cmd, mode='block'), cmd)

    def test_python_options_with_values_and_execution_boundaries(self):
        for option in ('-X dev', '-Xdev', '-W ignore', '-Wignore', '--check-hash-based-pycs always'):
            for command in ('ui --print', 'approve T-1'):
                for interpreter in ('python', '/opt/bin/python3.13', 'py'):
                    cmd = f'{interpreter} {option} -m tool {command}'
                    self.assertEqual(fired(cmd, mode='block'), 'T-ARGV', cmd)
        for cmd in ('python script.py -X dev -m tool ui', 'python -c x -m tool approve',
                    'python --version -m tool ui',
                    'echo "python -X dev -m tool ui"'):
            self.assertIsNone(fired(cmd, mode='block'), cmd)
        for cmd in (r'C:\tools\python.exe -X dev -m tool ui --print',
                    r'C:\tools\py.exe -W ignore -m tool approve T-1'):
            self.assertEqual(fired(cmd, p='windows', powershell=True, mode='block'), 'T-ARGV', cmd)
