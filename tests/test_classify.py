"""Classification of a registration, row by row (spec 4.10.3; `missing` needs a definite absence seen from the
owner's own view, and machine.toml's adopt_keep paths are always kept)."""
import errno
import os
import shutil
import tempfile
import unittest

from stile import adopt
from tests.fixtures import fake_spellings, git, two_clones
from tests.test_adopt import write


class ClassifyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.S, self.T, self.m = two_clones(self.tmp.name, self)
        fake_spellings(self, self.tmp.name, "wsl")

    def on_windows(self):
        """From here on, the running view is W (its file names are the real temp paths)."""
        fake_spellings(self, self.tmp.name, "windows")

    def wt(self, name, *, where="L", gitdir="home", lock=None, clone=None, gitfile=None):
        """A worktree of S (or `clone`) under the ext4 root (L) or the D: root (D), with the pointers spelled as
        the git that owns each place writes them: L git for ext4 folders, Windows git for D: folders."""
        clone = clone or self.S
        base = os.path.join(self.tmp.name, "wsl" if where == "L" else "windows", "r.worktrees", name)
        git("worktree", "add", "-q", "-b", name, base, cwd=clone)
        if lock is not None:
            git("worktree", "lock", "--reason", lock, base, cwd=clone)
        admin = os.path.join(clone, ".git", "worktrees", name)
        root = "/home/you/work" if where == "L" else "/mnt/d/repos"
        spelled = {
            "home": f"{root}/r.worktrees/{name}/.git",
            "mnt": f"{root}/r.worktrees/{name}/.git",
            "H": f"D:/repos/r.worktrees/{name}/.git",
            "rel": os.path.relpath(os.path.join(base, ".git"), admin).replace("\\", "/"),
        }[gitdir]
        write(os.path.join(admin, "gitdir"), spelled + "\n")
        if gitfile is None:
            gitfile = ("/home/you/work" if clone == self.T else "/mnt/d/repos" if where == "L" else "D:/repos")
        write(os.path.join(base, ".git"), f"gitdir: {gitfile}/r/.git/worktrees/{name}\n")
        return base, admin

    def classify(self, name, view="wsl", clone=None, **kw):
        return adopt.classify(clone or self.S, name, view=view, **kw)

    def test_row1_duplicate_pg_release(self):
        _, admin = self.wt("pg-release1")
        shutil.copytree(admin, os.path.join(self.S, ".git", "worktrees", "pg-release"))
        self.assertEqual(self.classify("pg-release"), ("duplicate", "wsl"))
        self.assertEqual(self.classify("pg-release1"), ("wsl-from-windows", "wsl"))

    def test_row1_folder_git_naming_elsewhere_is_duplicate(self):
        base, _ = self.wt("x1")
        write(os.path.join(base, ".git"), "gitdir: /mnt/d/repos/r/.git/worktrees/other\n")
        self.assertEqual(self.classify("x1"), ("duplicate", "wsl"))

    def test_row2_lock_wsl(self):
        self.wt("a", where="H", gitdir="H", lock="wsl")  # a /mnt/d worktree L git made: adopted at the switch
        self.wt("a2", where="H", gitdir="mnt", lock="wsl", gitfile="/mnt/d/repos")
        self.assertEqual(self.classify("a"), ("wsl-from-windows", "wsl"))
        self.assertEqual(self.classify("a2"), ("wsl-from-windows", "wsl"))
        self.wt("b", gitdir="home", lock="wsl", clone=self.T)
        self.assertEqual(self.classify("b", clone=self.T), ("wsl-from-wsl-clone", "wsl"))

    def test_adopt_keep_list(self):
        r"""A worktree locked `wsl` that machine.toml's adopt_keep keeps it out of adopt."""
        self.wt("deploy", where="H", gitdir="rel", lock="wsl")
        self.wt("deploy2", where="H", gitdir="H", lock="wsl")
        self.wt("other", where="H", gitdir="H", lock="wsl")
        for keep in ((r"D:\repos\r.worktrees\deploy", "d:/repos/r.worktrees/deploy2"),
                     ("/mnt/d/repos/r.worktrees/deploy/", "/mnt/D/repos/r.worktrees/deploy2")):
            with self.subTest(keep=keep):
                self.assertEqual(self.classify("deploy", keep=keep), ("keep", "wsl"))
                self.assertEqual(self.classify("deploy2", keep=keep), ("keep", "wsl"))
                self.assertEqual(self.classify("other", keep=keep), ("wsl-from-windows", "wsl"))  # row 2
        self.assertEqual(self.classify("deploy"), ("wsl-from-windows", "wsl"))  # unlisted: row 2
        self.on_windows()
        self.assertEqual(self.classify("deploy", view="windows", keep=(r"D:\repos\r.worktrees\deploy",)),
                         ("keep", "wsl"))

    def test_row3_lock_windows(self):
        self.wt("rel", where="H", gitdir="rel", lock="windows")
        self.wt("mnt", where="H", gitdir="mnt", lock="windows")
        self.wt("abs", where="H", gitdir="H", lock="windows")
        self.wt("half", where="H", gitdir="H", lock="windows", gitfile="/mnt/d/repos")  # example-app's gui-* case
        self.assertEqual(self.classify("rel"), ("keep", "windows"))  # not judged from L: not W's view
        self.on_windows()
        self.assertEqual(self.classify("rel", view="windows"), ("windows-repair", "windows"))
        self.assertEqual(self.classify("mnt", view="windows"), ("windows-repair", "windows"))
        self.assertEqual(self.classify("abs", view="windows"), ("keep", "windows"))
        self.assertEqual(self.classify("half", view="windows"), ("windows-repair", "windows"))

    def test_row4_wsl_pointers(self):
        self.wt("home", gitdir="home")
        self.wt("mnt", where="H", gitdir="mnt", gitfile="/mnt/d/repos")
        self.wt("relL", gitdir="rel")
        self.wt("relH", where="H", gitdir="rel", gitfile="/mnt/d/repos")
        for name in ("home", "mnt", "relL", "relH"):
            with self.subTest(name):
                self.assertEqual(self.classify(name), ("wsl-from-windows", "wsl"))

    def test_row5_windows_pointers(self):
        self.wt("abs", where="H", gitdir="H")
        self.assertEqual(self.classify("abs"), ("keep", "windows"))
        self.on_windows()
        self.assertEqual(self.classify("abs", view="windows"), ("keep", "windows"))

    def test_row6_missing_from_owner_view(self):
        for name, where, gitdir, lock in (("m1", "H", "mnt", "wsl"), ("m2", "L", "home", None),
                                          ("m3", "H", "H", None)):
            with self.subTest(name):
                base, _ = self.wt(name, where=where, gitdir=gitdir, lock=lock)
                shutil.rmtree(base)
        self.assertEqual(self.classify("m1"), ("missing", "wsl"))
        self.assertEqual(self.classify("m2"), ("missing", "wsl"))
        self.assertEqual(self.classify("m3"), ("keep", "windows"))  # L is not W's view
        self.on_windows()
        self.assertEqual(self.classify("m3", view="windows"), ("missing", "windows"))
        self.assertEqual(self.classify("m1", view="windows"), ("keep", "wsl"))

    def test_row6_unknown_is_never_missing(self):
        base, _ = self.wt("h1", gitdir="home")
        shutil.rmtree(base)

        def failing(path):  # a \\wsl.localhost that does not answer, or an unmounted drvfs
            raise OSError(errno.EIO, "I/O error", path)

        def gone(path):  # not even the parent answers: no definite absence
            raise FileNotFoundError(errno.ENOENT, "not found", path)

        self.assertEqual(self.classify("h1", stat=failing), ("keep", "wsl"))
        self.assertEqual(self.classify("h1", stat=gone), ("keep", "wsl"))
        self.on_windows()
        # A W caller cannot see the owner's filesystem, distro or not.
        self.assertEqual(self.classify("h1", view="windows"), ("keep", "wsl"))
        self.assertEqual(self.classify("h1", view="windows", distro="Ubuntu", stat=failing), ("keep", "wsl"))

    def test_keep_lock_only_for_owner_notes(self):
        cases = {"keep: PR #1162 open": "keep: PR #1162 open\n", "windows": None, "wsl": None, "": None}
        for i, (reason, want) in enumerate(cases.items()):
            with self.subTest(reason=reason):
                _, admin = self.wt(f"k{i}", lock=reason)
                self.assertEqual(adopt.keep_lock(admin), want)
        _, admin = self.wt("nolock")
        self.assertIsNone(adopt.keep_lock(admin))


if __name__ == "__main__":
    unittest.main()
