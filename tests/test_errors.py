import unittest

from stile.errors import GitError, MachineError, Refused, StileError, Unreachable, Usage
from stile.gitx import GitResult


class ErrorsTest(unittest.TestCase):
    def test_exit_codes_and_kinds(self):
        for cls, code, kind in [(StileError, 6, "internal"), (Refused, 1, "refused"),
                                (MachineError, 3, "machine"), (GitError, 4, "git"),
                                (Unreachable, 5, "unreachable"), (Usage, 2, "usage")]:
            self.assertEqual((cls.exit_code, cls.kind), (code, kind))

    def test_machine_error_carries_source_and_key(self):
        e = MachineError("m.toml", "placements.wsl.bridge_port", "must differ")
        self.assertIn("bridge_port", str(e))
        self.assertEqual((e.source, e.key, e.message), ("m.toml", "placements.wsl.bridge_port", "must differ"))

    def test_git_error_carries_result(self):
        result = GitResult(argv=("git", "status"), code=128, out="", err="fatal: not a git repository", timed_out=False)
        e = GitError(result)
        self.assertIs(e.result, result)
        self.assertIn("fatal: not a git repository", str(e))
        self.assertIn("128", str(e))
        timed = GitResult(argv=("git", "fetch"), code=-1, out="", err="", timed_out=True)
        self.assertIn("timed out", str(GitError(timed)))

    def test_all_are_stile_errors(self):
        for cls in (Refused, MachineError, GitError, Unreachable, Usage):
            self.assertTrue(issubclass(cls, StileError))


if __name__ == "__main__":
    unittest.main()
