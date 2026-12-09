"""stile worktree adopt: A0-A9, rollback, resume, windows-repair and orphan (spec 4.10.4, 4.4.8 and 7.5).

S is the D: clone (two_clones' windows clone) and T the ext4 clone (its wsl clone). Every worktree is set up with the
real git, then its pointers are rewritten in the spellings L git would have written (/home, /mnt/d, D:/), which the
patched adopt.to_view maps back onto the temp tree.
"""
import contextlib
import dataclasses
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from stile import adopt, cli
from stile.adopt import AdoptStep
from stile.errors import Refused
from tests.fixtures import _GIT_ENV, GIT, fake_spellings, git, two_clones


class _Crash(BaseException):
    """A process death: adopt must not catch it, so no rollback runs in the same process."""


def git_rc(*args, cwd):
    return subprocess.run([GIT, *args], cwd=cwd, env={**os.environ, **_GIT_ENV}, capture_output=True, text=True)


def _same(a, b):
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def read_bytes(path):
    with open(path, "rb") as f:
        return f.read()


def write(path, text):
    """Write through a temp file: Git for Windows hides .git files, and Windows refuses to truncate a hidden file."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w", newline="\n") as f:
        f.write(text)
    os.replace(path + ".tmp", path)


class AdoptTest(unittest.TestCase):
    def setUp(self):
        self.world()

    def world(self, running="wsl"):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.S, self.T, self.m = two_clones(self.root, self)
        fake_spellings(self, self.root, running)
        journal = os.path.join(self.root, "state", "adopt")
        patcher = mock.patch("stile.adopt.journal_path", lambda repo: os.path.join(journal, f"{repo}.jsonl"))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.gitfile = {}

    # ---- set-up helpers ----

    def admin(self, name, clone=None):
        return os.path.join(clone or self.S, ".git", "worktrees", name)

    def dirty(self, P, tag="x"):
        """A staged change, a staged-only blob, an unstaged change on top of the staged one, and an untracked file."""
        write(os.path.join(P, "a.txt"), f"staged {tag}\n")
        write(os.path.join(P, "new.txt"), f"staged-only blob {tag} {P}\n")
        git("add", "a.txt", "new.txt", cwd=P)
        write(os.path.join(P, "a.txt"), f"unstaged {tag}\n")
        write(os.path.join(P, "untracked.txt"), f"untracked {tag}\n")

    def commit(self, P, text="later\n"):
        write(os.path.join(P, "b.txt"), text)
        git("add", "b.txt", cwd=P)
        git("commit", "-q", "-m", "after the clone", cwd=P)

    def make(self, name, *, where="L", detach=False, lock=None, dirty=True, setup=None, spell=True):
        P = os.path.join(self.root, "wsl" if where == "L" else "windows", "r.worktrees", name)
        if detach:
            git("worktree", "add", "-q", "--detach", P, "main", cwd=self.S)
        else:
            git("worktree", "add", "-q", "-b", name, P, "main", cwd=self.S)
        if setup:
            setup(P)
        if dirty:
            self.dirty(P, name)
        if lock is not None:
            git("worktree", "lock", "--reason", lock, P, cwd=self.S)
        before = self.state(P)
        if spell:
            self.spell_as_l(name, P, where)
        return P, before

    def spell_as_l(self, name, P, where):
        """Rewrite both pointers as L git (or, for a /mnt/d folder, Windows git) wrote them on this PC."""
        root = "/home/you/work" if where == "L" else "/mnt/d/repos"
        write(os.path.join(self.admin(name), "gitdir"), f"{root}/r.worktrees/{name}/.git\n")
        pointer = "/mnt/d/repos/r" if where == "L" else "D:/repos/r"
        write(os.path.join(P, ".git"), f"gitdir: {pointer}/.git/worktrees/{name}\n")
        self.gitfile[P] = read_bytes(os.path.join(P, ".git"))

    def state(self, P, git_dir=None):
        """Everything a user would miss: HEAD, branch, index entries, status, cached diff and file bytes."""
        pre = (f"--git-dir={git_dir}", f"--work-tree={P}") if git_dir else ()

        def g(*a):
            r = git_rc(*pre, *a, cwd=P)
            return r.returncode, r.stdout

        files = {}
        for dirpath, dirs, names in os.walk(P):
            dirs[:] = [d for d in dirs if d != ".git"]
            for n in names:
                if n != ".git":
                    full = os.path.join(dirpath, n)
                    files[os.path.relpath(full, P)] = read_bytes(full)
        return {"head": g("rev-parse", "HEAD"), "branch": g("symbolic-ref", "-q", "HEAD"),
                "ls": g("ls-files", "-s"), "status": g("status", "--porcelain=v2", "--untracked-files=all"),
                "cached": g("diff", "--cached", "--raw"), "files": files}

    def listed(self, clone, P):
        out = git("worktree", "list", "--porcelain", cwd=clone)
        return any(_same(line[len("worktree "):], P) for line in out.splitlines() if line.startswith("worktree "))

    def has(self, clone, obj):
        return git_rc("cat-file", "-e", obj, cwd=clone).returncode == 0

    def run_adopt(self, *paths, retry=0, sleep=None, windows_busy=None, l_busy=None, p="wsl"):
        plans = [adopt.plan(self.m, p, P, source=self.S) for P in paths]
        return adopt.adopt(self.m, p, plans, dry_run=False, busy_retry=retry, sleep=sleep or (lambda s: None),
                           windows_busy=windows_busy or (lambda: []), l_busy=l_busy or (lambda path: False))

    def assert_adopted(self, P, before, name):
        self.assertEqual(self.state(P), before)
        self.assertFalse(self.listed(self.S, P))
        self.assertFalse(os.path.exists(self.admin(name)))
        self.assertTrue(self.listed(self.T, P))
        gitfile = read_bytes(os.path.join(P, ".git")).decode().strip()
        self.assertTrue(_same(gitfile[len("gitdir: "):], self.admin(name, self.T)), gitfile)

    def cli(self, *argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), mock.patch("stile.cli.detect", return_value="wsl"), \
                mock.patch("stile.cli.load", return_value=self.m):
            code = cli.main(list(argv))
        return code, buf.getvalue()

    # ---- the cases of spec 4.15 ----

    def test_full_run_staged_only_blob(self):
        P, before = self.make("feat")
        blob = git("--git-dir", self.admin("feat"), "ls-files", "-s", "new.txt", cwd=self.S).split()[1]
        self.assertFalse(self.has(self.T, blob))
        code, out = self.cli("worktree", "adopt", P, "--dry-run", "--json")
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(out)["adopted"], [])
        self.assertEqual(read_bytes(os.path.join(P, ".git")), self.gitfile[P])  # a dry run writes nothing
        self.assertFalse(os.path.exists(os.path.join(self.root, "state")))
        code, out = self.cli("worktree", "adopt", P, "--json")
        self.assertEqual(code, 0, out)
        res = json.loads(out)
        self.assertEqual(res["skipped"], [])
        self.assertEqual(res["failed"], [])
        [row] = res["adopted"]
        self.assertEqual((row["admin_id"], row["branch"]), ("feat", "feat"))
        self.assertEqual(row["head"], before["head"][1].strip())
        self.assertTrue(os.path.isdir(row["backup"]))
        self.assertTrue(os.path.isfile(os.path.join(row["backup"], "manifest.json")))
        self.assertTrue(self.has(self.T, blob))
        self.assert_adopted(P, before, "feat")
        self.assertEqual(adopt.resume_state("r")[P], AdoptStep.DONE)
        code, out = self.cli("worktree", "adopt", P, "--json")
        self.assertEqual(json.loads(out)["skipped"], [{"worktree": P, "reason": "already adopted"}])

    def test_commit_after_clone_needs_pack_transfer(self):
        P, before = self.make("feat", setup=self.commit)
        head = before["head"][1].strip()
        self.assertFalse(self.has(self.T, head))
        res = self.run_adopt(P)
        self.assertEqual(len(res["adopted"]), 1, res)
        self.assertTrue(self.has(self.T, head))
        self.assert_adopted(P, before, "feat")

    def test_branch_in_s_not_t_created_with_reflog(self):
        git("config", "branch.feat.remote", "origin", cwd=self.S)
        git("config", "branch.feat.merge", "refs/heads/feat", cwd=self.S)
        P, before = self.make("feat", setup=self.commit)
        s = git("rev-parse", "refs/heads/feat", cwd=self.S)
        log = read_bytes(os.path.join(self.S, ".git", "logs", "refs", "heads", "feat"))
        self.assertFalse(self.has(self.T, "refs/heads/feat"))
        res = self.run_adopt(P)
        self.assertEqual(len(res["adopted"]), 1, res)
        self.assertEqual(git("rev-parse", "refs/heads/feat", cwd=self.T), s)
        self.assertEqual(read_bytes(os.path.join(self.T, ".git", "logs", "refs", "heads", "feat")), log)
        self.assertEqual(git("config", "branch.feat.remote", cwd=self.T), "origin")
        self.assertEqual(git("config", "branch.feat.merge", cwd=self.T), "refs/heads/feat")
        # A8: S's branch moves aside, with its config section.
        self.assertNotEqual(git_rc("rev-parse", "--verify", "-q", "refs/heads/feat", cwd=self.S).returncode, 0)
        self.assertEqual(git("rev-parse", "refs/stile-adopted/heads/feat", cwd=self.S), s)
        self.assertNotEqual(git_rc("config", "branch.feat.remote", cwd=self.S).returncode, 0)
        self.assert_adopted(P, before, "feat")

    def test_detached_head(self):
        P, before = self.make("det", detach=True, setup=self.commit)
        res = self.run_adopt(P)
        [row] = res["adopted"]
        self.assertIsNone(row["branch"])
        self.assertNotEqual(git_rc("symbolic-ref", "-q", "HEAD", cwd=P).returncode, 0)
        self.assert_adopted(P, before, "det")

    def test_rebase_in_progress_copied(self):
        def conflict(P):
            write(os.path.join(self.S, "a.txt"), "main moved\n")
            git("commit", "-q", "-am", "main moved", cwd=self.S)
            write(os.path.join(P, "a.txt"), "rb side\n")
            git("commit", "-q", "-am", "rb side", cwd=P)
            self.tip = git("rev-parse", "HEAD", cwd=P)
            self.assertNotEqual(git_rc("rebase", "-m", "main", cwd=P).returncode, 0)  # stops on the conflict
            write(os.path.join(P, "untracked.txt"), "untracked\n")

        P, before = self.make("rb", setup=conflict, dirty=False)
        self.assertTrue(os.path.isdir(os.path.join(self.admin("rb"), "rebase-merge")))
        res = self.run_adopt(P)
        self.assertEqual(len(res["adopted"]), 1, res)
        self.assertTrue(os.path.isdir(os.path.join(self.admin("rb", self.T), "rebase-merge")))
        self.assert_adopted(P, before, "rb")
        self.assertEqual(git("rev-parse", "refs/heads/rb", cwd=self.T), self.tip)
        git("rebase", "--abort", cwd=P)
        self.assertEqual(git("symbolic-ref", "HEAD", cwd=P), "refs/heads/rb")
        self.assertEqual(git("rev-parse", "HEAD", cwd=P), self.tip)

    def test_branch_diverged_fails(self):
        P, before = self.make("feat", setup=self.commit)
        git("branch", "feat", "main", cwd=self.T)
        t_feat = git("rev-parse", "refs/heads/feat", cwd=self.T)
        res = self.run_adopt(P)
        [row] = res["failed"]
        self.assertEqual(row["step"], "BRANCH")
        self.assertIn("branch diverged between clones", row["error"])
        self.assertEqual(read_bytes(os.path.join(P, ".git")), self.gitfile[P])
        self.assertTrue(os.path.isdir(self.admin("feat")))
        self.assertFalse(os.path.exists(self.admin("feat", self.T)))
        self.assertEqual(git("rev-parse", "refs/heads/feat", cwd=self.T), t_feat)
        self.assertEqual(self.state(P, git_dir=self.admin("feat")), before)

    def test_busy_index_lock_skipped_then_retried(self):
        P, before = self.make("feat")
        lock = os.path.join(self.admin("feat"), "index.lock")
        write(lock, "")
        res = self.run_adopt(P)
        self.assertEqual(res["skipped"], [{"worktree": P, "reason": "busy"}])
        self.assertEqual(read_bytes(os.path.join(P, ".git")), self.gitfile[P])
        # The L /proc test and the Windows command-line test (only for a /mnt/d folder) also count as busy.
        os.remove(lock)
        self.assertEqual(self.run_adopt(P, l_busy=lambda path: _same(path, P))["skipped"][0]["reason"], "busy")
        res = self.run_adopt(P)
        self.assert_adopted(P, before, "feat")
        # --busy-retry: the next pass, 60 s later, adopts it.
        Q, qbefore = self.make("q")
        write(os.path.join(self.admin("q"), "index.lock"), "")
        slept = []

        def sleep(s):
            slept.append(s)
            os.remove(os.path.join(self.admin("q"), "index.lock"))

        res = self.run_adopt(Q, retry=2, sleep=sleep)
        self.assertEqual([r["worktree"] for r in res["adopted"]], [Q])
        self.assertEqual(res["skipped"], [])
        self.assertEqual(slept, [60])
        self.assert_adopted(Q, qbefore, "q")

    def test_windows_busy_query(self):
        H, before = self.make("hfeat", where="H", lock="wsl")  # a /mnt/d worktree L git made: row 2, adopted
        calls = []

        def win_busy():
            calls.append(1)
            return [r"C:\Program Files\Git\cmd\git.exe -C D:\repos\r.worktrees\hfeat status"]

        res = self.run_adopt(H, windows_busy=win_busy)
        self.assertEqual(res["skipped"], [{"worktree": H, "reason": "busy"}])
        self.assertEqual(len(calls), 1)  # one Windows query per pass
        # The query could not run: a distinct reason, and no busy retries spent on it.
        slept = []
        res = self.run_adopt(H, retry=3, sleep=slept.append, windows_busy=lambda: None)
        self.assertEqual(res["skipped"], [{"worktree": H, "reason": "windows-busy-unknown"}])
        self.assertEqual(slept, [])
        self.assertEqual(read_bytes(os.path.join(H, ".git")), self.gitfile[H])
        res = self.run_adopt(H)
        self.assertEqual([r["worktree"] for r in res["adopted"]], [H], res)
        self.assert_adopted(H, before, "hfeat")
        # The default query calls powershell.exe by absolute path: L's PATH has no Windows directories.
        seen = []

        def run(argv, **kw):
            seen.append(argv)
            raise FileNotFoundError(argv[0])

        with mock.patch("stile.adopt.subprocess.run", run):
            self.assertIsNone(adopt.windows_git_cmdlines())
        self.assertEqual(seen[0][0], "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe")

    def test_default_busy_test_reads_the_worktree_state_snapshot(self):
        """No injected l_busy: adopt asks worktree_state.ProcSnapshot for git processes working in the folder."""
        P, before = self.make("feat")
        proc = os.path.join(self.root, "proc")
        os.makedirs(os.path.join(proc, "77"))
        write(os.path.join(proc, "77", "comm"), "git\n")
        with open(os.path.join(proc, "77", "cmdline"), "wb") as f:
            f.write(b"git\0-C\0" + P.encode() + b"\0status\0")
        plans = [adopt.plan(self.m, "wsl", P, source=self.S)]
        res = adopt.adopt(self.m, "wsl", plans, dry_run=False, busy_retry=0, sleep=lambda s: None,
                          windows_busy=lambda: [], proc_root=proc)
        self.assertEqual(res["skipped"], [{"worktree": P, "reason": "busy"}])
        self.assertEqual(read_bytes(os.path.join(P, ".git")), self.gitfile[P])
        write(os.path.join(proc, "77", "comm"), "vim\n")  # not a git process any more
        plans = [adopt.plan(self.m, "wsl", P, source=self.S)]
        adopt.adopt(self.m, "wsl", plans, dry_run=False, busy_retry=0, sleep=lambda s: None,
                    windows_busy=lambda: [], proc_root=proc)
        self.assert_adopted(P, before, "feat")

    def test_adopt_keep_is_never_adopted(self):
        H, _ = self.make("deploy", where="H", lock="wsl")
        m = dataclasses.replace(self.m, adopt_keep=(r"D:\repos\r.worktrees\deploy",))
        self.assertEqual(adopt.plan(m, "wsl", H, source=self.S).skip, "on adopt_keep")
        self.assertIsNone(adopt.plan(self.m, "wsl", H, source=self.S).skip)
        res = adopt.adopt(m, "wsl", [adopt.plan(m, "wsl", H, source=self.S)], dry_run=False, busy_retry=0,
                          sleep=lambda s: None, windows_busy=lambda: [], l_busy=lambda path: False)
        self.assertEqual(res["skipped"], [{"worktree": H, "reason": "on adopt_keep"}])
        self.assertEqual(read_bytes(os.path.join(H, ".git")), self.gitfile[H])

    def test_mismatch_skipped(self):
        P, _ = self.make("x")
        Q, _ = self.make("y")
        write(os.path.join(P, ".git"), "gitdir: /mnt/d/repos/r/.git/worktrees/y\n")  # y's admin names Q, not P
        R = os.path.join(self.root, "wsl", "r.worktrees", "z")
        os.makedirs(R)
        write(os.path.join(R, ".git"), "gitdir: /home/you/work/r/.git/worktrees/z\n")  # not under S/.git/worktrees
        res = self.run_adopt(P, R)
        self.assertEqual(res["skipped"], [{"worktree": P, "reason": "mismatch"}, {"worktree": R, "reason": "mismatch"}])
        self.assertTrue(os.path.isdir(self.admin("x")))
        self.assertFalse(os.path.exists(os.path.join(self.T, ".git", "worktrees")))

    def test_crash_after_each_step_then_resume(self):
        for step in AdoptStep:
            with self.subTest(step=step.value):
                self.world()
                P, before = self.make("feat", setup=self.commit)

                def crash(at, rec=None, _step=step):
                    if at == _step:
                        raise _Crash(at)

                with mock.patch("stile.adopt._after_step", crash):
                    with self.assertRaises(_Crash):
                        self.run_adopt(P)
                self.assertEqual(adopt.resume_state("r")[P], step)
                res = self.run_adopt(P)
                if step == AdoptStep.DONE:
                    self.assertEqual(res["skipped"], [{"worktree": P, "reason": "already adopted"}])
                else:
                    self.assertEqual([r["worktree"] for r in res["adopted"]], [P], res)
                self.assert_adopted(P, before, "feat")
                self.assertEqual(adopt.resume_state("r")[P], AdoptStep.DONE)
                ids = os.listdir(os.path.join(self.T, ".git", "worktrees"))
                self.assertEqual(ids, ["feat"])
                self.assertEqual(git("rev-parse", "refs/stile-adopted/heads/feat", cwd=self.S),
                                 git("rev-parse", "refs/heads/feat", cwd=self.T))

    def test_rollback_restores_gitfile_byte_for_byte(self):
        P, before = self.make("feat", setup=self.commit)
        with mock.patch("stile.adopt._after_step", lambda at, rec=None: (_ for _ in ()).throw(_Crash())
                        if at == AdoptStep.REPAIR else None):
            with self.assertRaises(_Crash):
                self.run_adopt(P)
        self.assertNotEqual(read_bytes(os.path.join(P, ".git")), self.gitfile[P])
        rec = adopt.read_journal("r")[P]
        self.assertTrue(rec.created_branch)
        adopt.rollback(rec, m=self.m, p="wsl")
        self.assertEqual(read_bytes(os.path.join(P, ".git")), self.gitfile[P])
        self.assertFalse(os.path.exists(self.admin("feat", self.T)))
        self.assertNotEqual(git_rc("rev-parse", "--verify", "-q", "refs/heads/feat", cwd=self.T).returncode, 0)
        self.assertEqual(self.state(P, git_dir=self.admin("feat")), before)
        # A failed verify rolls back by itself, to the same bytes.
        real = adopt._snapshot
        with mock.patch("stile.adopt._snapshot", lambda *a, **k: real(*a, **k) if "git_dir" in k else
                        adopt.Snapshot("0" * 40, None, "", "", "")):
            res = self.run_adopt(P)
        [row] = res["failed"]
        self.assertEqual(row["step"], "VERIFY")
        self.assertEqual(read_bytes(os.path.join(P, ".git")), self.gitfile[P])
        self.assertFalse(os.path.exists(self.admin("feat", self.T)))
        self.assertTrue(os.path.isdir(self.admin("feat")))
        # A change staged through A after the A4 copy fails VERIFY, and going back keeps it.
        A = self.admin("feat")

        def stage_through_a(at, rec=None):
            if at == AdoptStep.ADMIN:
                write(os.path.join(P, "raced.txt"), "staged through A\n")
                git(f"--git-dir={A}", f"--work-tree={P}", "add", "raced.txt", cwd=P)

        with mock.patch("stile.adopt._after_step", stage_through_a):
            res = self.run_adopt(P)
        [row] = res["failed"]
        self.assertEqual(row["step"], "VERIFY")
        self.assertIn("source index changed", row["error"])
        self.assertEqual(read_bytes(os.path.join(P, ".git")), self.gitfile[P])
        self.assertFalse(os.path.exists(self.admin("feat", self.T)))
        self.assertIn("raced.txt", git(f"--git-dir={A}", f"--work-tree={P}", "ls-files", "--stage", cwd=P))
        before = self.state(P, git_dir=A)
        res = self.run_adopt(P)
        self.assertEqual(len(res["adopted"]), 1, res)
        self.assert_adopted(P, before, "feat")
        # Work staged through T after A5 exists only there: rollback refuses rather than lose it.
        self.world()
        P, _ = self.make("feat")
        with mock.patch("stile.adopt._after_step", lambda at, rec=None: (_ for _ in ()).throw(_Crash())
                        if at == AdoptStep.GITFILE else None):
            with self.assertRaises(_Crash):
                self.run_adopt(P)
        write(os.path.join(P, "after.txt"), "staged through T\n")
        git("add", "after.txt", cwd=P)
        with self.assertRaises(Refused):
            adopt.rollback(adopt.read_journal("r")[P], m=self.m, p="wsl")
        self.assertIn("after.txt", git("ls-files", cwd=P))
        self.assertTrue(os.path.isdir(self.admin("feat", self.T)))

    def test_keep_lock_copied_side_locks_dropped(self):
        paths = {}
        for name, lock in (("note", "keep: PR #9 open"), ("side", "wsl"), ("empty", "")):
            paths[name], _ = self.make(name, lock=lock)
        res = self.run_adopt(*paths.values())
        self.assertEqual(len(res["adopted"]), 3, res)
        self.assertEqual(read_bytes(os.path.join(self.admin("note", self.T), "locked")), b"keep: PR #9 open\n")
        self.assertFalse(os.path.exists(os.path.join(self.admin("side", self.T), "locked")))
        self.assertFalse(os.path.exists(os.path.join(self.admin("empty", self.T), "locked")))

    def test_windows_repair(self):
        self.world(running="windows")
        P, before = self.make("wr", where="H", lock="windows", spell=False)
        A = self.admin("wr")
        write(os.path.join(A, "gitdir"), os.path.relpath(os.path.join(P, ".git"), A).replace("\\", "/") + "\n")
        write(os.path.join(P, ".git"), "gitdir: /mnt/d/repos/r/.git/worktrees/wr\n")
        old = read_bytes(os.path.join(P, ".git"))
        plan = adopt.plan(self.m, "windows", P, source=self.S)
        self.assertEqual((plan.kind, plan.skip), ("windows-repair", None))
        res = adopt.adopt(self.m, "windows", [plan], dry_run=False, busy_retry=0, sleep=lambda s: None,
                          windows_busy=lambda: [])
        [row] = res["adopted"]
        gitfile = read_bytes(os.path.join(P, ".git")).decode().strip()
        drive = os.name == "nt"  # the temp folders stand in for H:; only on Windows do they have a drive
        if drive:
            self.assertRegex(gitfile, r"^gitdir: [A-Za-z]:/")
        self.assertTrue(_same(gitfile[len("gitdir: "):], A))
        with open(os.path.join(A, "gitdir")) as f:
            back = f.read().strip()
        if drive:
            self.assertRegex(back, r"^[A-Za-z]:/")
        self.assertTrue(_same(back, os.path.join(P, ".git")))
        self.assertFalse(os.path.exists(os.path.join(A, "locked")))
        self.assertEqual(read_bytes(os.path.join(row["backup"], "gitfile")), old)
        self.assertEqual(self.state(P), before)
        self.assertTrue(self.listed(self.S, P))

    def test_orphan(self):
        git("branch", "ob", "main", cwd=self.T)
        P = os.path.join(self.root, "wsl", "r.worktrees", "ob")
        git("worktree", "add", "-q", P, "ob", cwd=self.T)
        write(os.path.join(P, "a.txt"), "edited in the orphan\n")
        write(os.path.join(P, "untracked.txt"), "untracked\n")
        shutil.rmtree(self.admin("ob", self.T))  # the admin directory is gone; nothing registers P
        write(os.path.join(P, ".git"), "gitdir: /home/you/work/r/.git/worktrees/gone\n")
        old = read_bytes(os.path.join(P, ".git"))
        files = {n: read_bytes(os.path.join(P, n)) for n in ("a.txt", "untracked.txt")}
        plan = adopt.plan_orphan(self.m, "wsl", P, branch="ob")
        res = adopt.adopt(self.m, "wsl", [plan], dry_run=False, busy_retry=0, sleep=lambda s: None,
                          windows_busy=lambda: [])
        [row] = res["adopted"]
        self.assertEqual({n: read_bytes(os.path.join(P, n)) for n in files}, files)
        self.assertEqual(git("symbolic-ref", "HEAD", cwd=P), "refs/heads/ob")
        self.assertEqual(git("rev-parse", "HEAD", cwd=P), git("rev-parse", "main", cwd=self.T))
        self.assertEqual(git_rc("status", "--porcelain", cwd=P).stdout.splitlines(), [" M a.txt", "?? untracked.txt"])
        self.assertTrue(self.listed(self.T, P))
        self.assertEqual(read_bytes(os.path.join(row["backup"], "gitfile")), old)
        self.assertFalse(os.listdir(os.path.join(self.T, ".git", "stile-tmp")))

    def test_submodule_gitfile_rewritten_and_verified(self):
        sub = os.path.join(self.root, "sub")
        git("init", "-q", "-b", "main", sub, cwd=self.root)
        write(os.path.join(sub, "s.txt"), "sub\n")
        git("add", "s.txt", cwd=sub)
        git("commit", "-q", "-m", "sub", cwd=sub)
        git("-c", "protocol.file.allow=always", "submodule", "add", "-q", sub, "sub", cwd=self.S)
        git("commit", "-q", "-m", "add sub", cwd=self.S)

        def init_sub(P):
            git("-c", "protocol.file.allow=always", "submodule", "update", "-q", "--init", cwd=P)
            write(os.path.join(P, "sub", "s.txt"), "dirty in sub\n")
            self.sub_status = git("submodule", "status", cwd=P)

        P, before = self.make("feat", setup=init_sub)
        sub_status = self.sub_status
        old_sub = read_bytes(os.path.join(P, "sub", ".git"))
        self.assertTrue(os.path.isdir(os.path.join(self.admin("feat"), "modules", "sub")))
        res = self.run_adopt(P)
        self.assertEqual(len(res["adopted"]), 1, res)
        self.assert_adopted(P, before, "feat")
        pointer = read_bytes(os.path.join(P, "sub", ".git")).decode().strip()[len("gitdir: "):]
        self.assertTrue(_same(os.path.join(os.path.join(P, "sub"), pointer),
                              os.path.join(self.admin("feat", self.T), "modules", "sub")), pointer)
        self.assertEqual(git("submodule", "status", cwd=P), sub_status)
        self.assertEqual(git("status", "--porcelain", cwd=os.path.join(P, "sub")), "M s.txt")
        backups = os.path.join(res["adopted"][0]["backup"], "submodules")
        self.assertIn(old_sub, [read_bytes(os.path.join(backups, n)) for n in os.listdir(backups)
                                if not n.endswith(".json")])

    def test_refuses_admin_dir_that_another_worktrees_submodule_points_into(self):
        """Seen in example-app: three worktrees' submodule gitfiles named another worktree's admin dir; retiring it broke them."""
        P, before = self.make("feat")

        def borrow(D):
            write(os.path.join(D, ".gitmodules"), '[submodule "ext/lib"]\n\tpath = ext/lib\n\turl = x\n')
            write(os.path.join(D, "ext", "lib", ".git"),
                  "gitdir: /mnt/d/repos/r/.git/worktrees/feat/modules/ext/lib\n")

        D, _ = self.make("dep", where="W", dirty=False, setup=borrow)
        res = self.run_adopt(P)
        self.assertEqual(res["adopted"], [], res)
        [row] = res["skipped"]
        self.assertEqual(row["worktree"], P)
        self.assertIn(D, row["reason"])
        self.assertIn("submodule", row["reason"])
        self.assertEqual(read_bytes(os.path.join(P, ".git")), self.gitfile[P])
        self.assertTrue(os.path.isdir(self.admin("feat")))
        self.assertFalse(os.path.exists(self.admin("feat", self.T)))

    def test_check_failure_is_not_an_incomplete_adoption(self):
        P, before = self.make("feat")
        with mock.patch("stile.adopt._snapshot", side_effect=adopt.StileError("git status failed")):
            res = self.run_adopt(P)
        [row] = res["failed"]
        self.assertEqual(row["step"], "CHECK")
        last = adopt.read_journal("r")[P]
        self.assertEqual((last.step, last.phase), (AdoptStep.CHECK, "failed"))
        self.assertFalse(adopt._incomplete(last))
        self.assertTrue(os.path.isdir(self.admin("feat")))
        self.assertEqual(read_bytes(os.path.join(P, ".git")), self.gitfile[P])

    def test_a8_cas_failure_leaves_s_branch_and_warns(self):
        P, before = self.make("feat", setup=self.commit)
        main = git("rev-parse", "main", cwd=self.S)

        def move_s_branch(at, rec=None):
            if at == AdoptStep.VERIFY:
                git("update-ref", "refs/heads/feat", main, cwd=self.S)

        with mock.patch("stile.adopt._after_step", move_s_branch):
            res = self.run_adopt(P)
        self.assertEqual(len(res["adopted"]), 1, res)
        self.assertEqual(res["warnings"], [{"worktree": P, "warning": "branch moved in Windows clone; left as is"}])
        self.assertEqual(git("rev-parse", "refs/heads/feat", cwd=self.S), main)
        self.assertEqual(git("rev-parse", "refs/heads/feat", cwd=self.T), before["head"][1].strip())
        self.assert_adopted(P, before, "feat")

    # ---- fix round 1 ----

    def pointers(self, P, admin):
        return read_bytes(os.path.join(P, ".git")), read_bytes(os.path.join(admin, "gitdir"))

    def test_windows_repair_leaves_a_sibling_mid_adoption_alone(self):
        self.world(running="windows")
        Q, _ = self.make("q")
        AQ = self.admin("q")
        write(os.path.join(Q, ".git"), "gitdir: /home/you/work/r/.git/worktrees/q\n")  # names T: mid-adoption
        write(os.path.join(AQ, "gitdir"), os.path.relpath(os.path.join(Q, ".git"), AQ).replace("\\", "/") + "\n")
        sibling = self.pointers(Q, AQ)
        P, before = self.make("wr", where="H", lock="windows", spell=False)
        A = self.admin("wr")
        write(os.path.join(A, "gitdir"), os.path.relpath(os.path.join(P, ".git"), A).replace("\\", "/") + "\n")
        write(os.path.join(P, ".git"), "gitdir: /mnt/d/repos/r/.git/worktrees/wr\n")
        old = self.pointers(P, A)
        plan = adopt.plan(self.m, "windows", P, source=self.S)
        res = adopt.adopt(self.m, "windows", [plan], dry_run=False, busy_retry=0, sleep=lambda s: None,
                          windows_busy=lambda: [])
        self.assertEqual(len(res["adopted"]), 1, res)
        self.assertEqual(self.pointers(Q, AQ), sibling)
        self.assertEqual(self.state(P), before)
        rec = adopt.read_journal("r")[P]
        self.assertEqual((rec.old_gitfile, rec.old_gitdir), tuple(b.decode() for b in old))

    def test_windows_repair_failure_restores_both_pointers_and_the_lock(self):
        self.world(running="windows")
        P, before = self.make("wr", where="H", lock="windows", spell=False)
        A = self.admin("wr")
        write(os.path.join(A, "gitdir"), os.path.relpath(os.path.join(P, ".git"), A).replace("\\", "/") + "\n")
        write(os.path.join(P, ".git"), "gitdir: /mnt/d/repos/r/.git/worktrees/wr\n")
        old = self.pointers(P, A) + (read_bytes(os.path.join(A, "locked")),)
        real = adopt._snapshot
        with mock.patch("stile.adopt._snapshot", lambda *a, **k: real(*a, **k) if "git_dir" in k else
                        adopt.Snapshot("0" * 40, None, "", "", "")):
            res = adopt.adopt(self.m, "windows", [adopt.plan(self.m, "windows", P, source=self.S)], dry_run=False,
                              busy_retry=0, sleep=lambda s: None, windows_busy=lambda: [])
        [row] = res["failed"]
        self.assertEqual(row["step"], "VERIFY")
        self.assertEqual(self.pointers(P, A) + (read_bytes(os.path.join(A, "locked")),), old)
        self.assertEqual(self.state(P, git_dir=A), before)

    def test_orphan_leaves_sibling_registrations_alone(self):
        git("branch", "sib", "main", cwd=self.T)
        Q = os.path.join(self.root, "wsl", "r.worktrees", "sib")
        git("worktree", "add", "-q", Q, "sib", cwd=self.T)
        AQ = self.admin("sib", self.T)
        write(os.path.join(AQ, "gitdir"), os.path.relpath(os.path.join(Q, ".git"), AQ).replace("\\", "/") + "\n")
        write(os.path.join(Q, ".git"), "gitdir: /home/you/work/r/.git/worktrees/sib\n")  # as L git spelled it
        sibling = self.pointers(Q, AQ)
        git("branch", "ob", "main", cwd=self.T)
        P = os.path.join(self.root, "wsl", "r.worktrees", "ob")
        git("worktree", "add", "-q", P, "ob", cwd=self.T)
        shutil.rmtree(self.admin("ob", self.T))
        write(os.path.join(P, ".git"), "gitdir: /home/you/work/r/.git/worktrees/gone\n")
        plan = adopt.plan_orphan(self.m, "wsl", P, branch="ob")
        res = adopt.adopt(self.m, "wsl", [plan], dry_run=False, busy_retry=0, sleep=lambda s: None,
                          windows_busy=lambda: [])
        self.assertEqual(len(res["adopted"]), 1, res)
        self.assertEqual(self.pointers(Q, AQ), sibling)

    def test_repo_lock_refuses_a_second_run(self):
        P, _ = self.make("feat")
        with adopt.RepoLock("r"):
            with self.assertRaises(Refused):
                self.run_adopt(P)
            code, out = self.cli("worktree", "adopt", P, "--json")
            self.assertEqual(code, 1, out)
        self.assertEqual(read_bytes(os.path.join(P, ".git")), self.gitfile[P])
        self.assertNotIn(P, adopt.read_journal("r"))
        res = self.run_adopt(P)  # the lock went with its holder
        self.assertEqual(len(res["adopted"]), 1, res)

    def test_unfinished_adoptions_recovered_before_any_new_one(self):
        Q, qbefore = self.make("q")
        with mock.patch("stile.adopt._after_step", lambda at, rec=None: (_ for _ in ()).throw(_Crash())
                        if at == AdoptStep.ADMIN else None):
            with self.assertRaises(_Crash):
                self.run_adopt(Q)
        self.assertTrue(os.path.isdir(self.admin("q", self.T)))
        P, before = self.make("feat")
        res = self.run_adopt(P)
        self.assertEqual([r["worktree"] for r in res["adopted"]], [P], res)
        self.assertEqual(res["failed"], [])
        self.assert_adopted(P, before, "feat")
        self.assertEqual(adopt.read_journal("r")[Q].phase, "rolled_back")
        self.assertFalse(os.path.exists(self.admin("q", self.T)))
        self.assertEqual(read_bytes(os.path.join(Q, ".git")), self.gitfile[Q])
        self.assertEqual(self.state(Q, git_dir=self.admin("q")), qbefore)

    def commit_in_s(self, name, data, *, mode=None):
        with open(os.path.join(self.S, name), "wb") as f:
            f.write(data)
        git("add", name, cwd=self.S)
        if mode:
            git("update-index", f"--chmod={mode}", name, cwd=self.S)
        git("commit", "-q", "-m", name, cwd=self.S)

    def test_config_parity_filemode(self):
        git("config", "core.filemode", "false", cwd=self.S)
        git("config", "core.filemode", "true", cwd=self.T)
        self.commit_in_s("run.sh", b"#!/bin/sh\n", mode="+x")
        P, before = self.make("fm", dirty=False)
        res = self.run_adopt(P)
        self.assertEqual(len(res["adopted"]), 1, res)
        self.assert_adopted(P, before, "fm")
        self.assertEqual(git("status", "--porcelain", cwd=P), "")
        self.assertEqual(git("config", "core.filemode", cwd=P), "false")
        self.assertEqual(git("config", "core.filemode", cwd=self.T), "true")  # T's own worktrees keep theirs
        cw = os.path.join(self.admin("fm", self.T), "config.worktree")
        self.assertEqual(git("config", "--file", cw, "stile.parityFor", cwd=self.T), "fm")
        self.assertEqual(res["inherited_config"], [])

    def test_worktree_added_from_inside_an_adopted_worktree_is_reported(self):
        """git worktree add copies the current worktree's config.worktree (N1); adopt and doctor name the copy."""
        git("config", "core.filemode", "false", cwd=self.S)
        git("config", "core.filemode", "true", cwd=self.T)
        write(os.path.join(self.S, ".git", "info", "exclude"), "*.log\n")
        P, _ = self.make("feat", dirty=False)
        self.assertEqual(len(self.run_adopt(P)["adopted"]), 1)
        Q = os.path.join(self.root, "wsl", "r.worktrees", "inner")
        git("worktree", "add", "-q", "-b", "inner", Q, "main", cwd=P)
        cq = os.path.join(self.admin("inner", self.T), "config.worktree")
        if not os.path.exists(cq):
            self.skipTest("this git does not copy config.worktree on worktree add")
        self.assertEqual(git("config", "--file", cq, "stile.parityFor", cwd=self.T), "feat")
        R, _ = self.make("other", dirty=False)
        res = self.run_adopt(R)
        self.assertEqual(len(res["adopted"]), 1, res)
        [row] = res["inherited_config"]
        self.assertEqual((row["admin_id"], row["parity_for"]), ("inner", "feat"))
        self.assertIn("excludes_file", row)
        self.assertTrue(os.path.exists(cq))  # reported, never stripped
        found = adopt.inherited_configs(self.T)
        self.assertEqual([r["admin_id"] for r in found], ["inner"])
        code, out = self.cli("worktree", "adopt", R)
        self.assertIn("inherited-config\t", out)

    def test_config_parity_autocrlf_and_exclude(self):
        git("config", "core.autocrlf", "true", cwd=self.S)
        git("config", "core.autocrlf", "false", cwd=self.T)
        self.commit_in_s("crlf.txt", b"one\ntwo\n")
        write(os.path.join(self.S, ".git", "info", "exclude"), "# S's own\n*.log\n")
        P, _ = self.make("crlf", dirty=False, spell=False)
        self.assertEqual(read_bytes(os.path.join(P, "crlf.txt")), b"one\r\ntwo\r\n")
        write(os.path.join(P, "debug.log"), "noise\n")
        before = self.state(P)
        self.spell_as_l("crlf", P, "L")
        res = self.run_adopt(P)
        self.assertEqual(len(res["adopted"]), 1, res)
        self.assert_adopted(P, before, "crlf")
        os.utime(os.path.join(P, "crlf.txt"))
        self.assertEqual(git("status", "--porcelain", cwd=P), "")

    def test_s_only_excludes_stay_with_the_adopted_worktree(self):
        write(os.path.join(self.S, ".git", "info", "exclude"), "# S's own\n*.log\n")
        t_exclude = os.path.join(self.T, ".git", "info", "exclude")
        t_before = read_bytes(t_exclude)
        P, _ = self.make("ex", dirty=False, spell=False)
        write(os.path.join(P, "debug.log"), "noise\n")
        before = self.state(P)
        self.spell_as_l("ex", P, "L")
        res = self.run_adopt(P)
        self.assertEqual(len(res["adopted"]), 1, res)
        self.assert_adopted(P, before, "ex")
        self.assertEqual(git("status", "--porcelain", cwd=P), "")
        self.assertEqual(read_bytes(t_exclude), t_before)  # T's shared info/exclude is untouched
        # A sibling worktree of T does not hide a file that matches only S's patterns.
        sib = os.path.join(self.root, "wsl", "r.worktrees", "sib")
        git("worktree", "add", "-q", "-b", "sib", sib, "main", cwd=self.T)
        write(os.path.join(sib, "debug.log"), "noise\n")
        self.assertEqual(git("status", "--porcelain", cwd=sib), "?? debug.log")
        self.assertEqual(git("status", "--porcelain", cwd=self.T), "")
        write(os.path.join(self.T, "root.log"), "noise\n")
        self.assertEqual(git("status", "--porcelain", cwd=self.T), "?? root.log")

    def crash_after_gitfile(self, P):
        with mock.patch("stile.adopt._after_step", lambda at, rec=None: (_ for _ in ()).throw(_Crash())
                        if at == AdoptStep.GITFILE else None):
            with self.assertRaises(_Crash):
                self.run_adopt(P)

    def test_rollback_refuses_after_a_commit_through_t(self):
        for how in (("commit", "-q", "--allow-empty", "-m", "through T"),
                    ("commit", "-q", "--amend", "--no-edit")):
            with self.subTest(how=how[2]):
                self.world()
                P, _ = self.make("feat", setup=self.commit)
                self.crash_after_gitfile(P)
                git(*how, cwd=P)
                head = git("rev-parse", "HEAD", cwd=P)
                with self.assertRaisesRegex(Refused, "work exists only in T"):
                    adopt.rollback(adopt.read_journal("r")[P], m=self.m, p="wsl")
                self.assertTrue(os.path.isdir(self.admin("feat", self.T)))
                self.assertEqual(git("rev-parse", "HEAD", cwd=P), head)
                # The batch's recovery refuses the same way and marks it stuck; P stays on T.
                res = self.run_adopt(P)
                self.assertEqual(res["failed"], [])
                [stuck] = res["stuck"]
                self.assertEqual((stuck["worktree"], stuck["admin_id"]), (P, "feat"))
                self.assertIn("work exists only in T", stuck["error"])
                self.assertEqual(git("rev-parse", "HEAD", cwd=P), head)

    def test_stuck_is_skipped_reported_and_cleared_by_hand(self):
        P, _ = self.make("feat", setup=self.commit)
        self.crash_after_gitfile(P)
        git("commit", "-q", "--allow-empty", "-m", "through T", cwd=P)
        head = git("rev-parse", "HEAD", cwd=P)
        self.assertEqual(len(self.run_adopt(P)["stuck"]), 1)
        # Later runs skip it without another rollback attempt, report it, and adopt the others.
        Q, qbefore = self.make("q")
        with mock.patch("stile.adopt.rollback", side_effect=AssertionError("retried")):
            res = self.run_adopt(P, Q)
        self.assertEqual([r["worktree"] for r in res["adopted"]], [Q], res)
        self.assertEqual([s["worktree"] for s in res["stuck"]], [P])
        self.assertEqual(res["failed"], [])
        self.assert_adopted(Q, qbefore, "q")
        code, out = self.cli("worktree", "adopt", P)
        self.assertEqual(code, 1, out)  # reported first, then exit 1
        self.assertIn("stuck\t", out)
        code, out = self.cli("worktree", "adopt", P, "--json")
        self.assertEqual(code, 1, out)
        self.assertEqual([s["worktree"] for s in json.loads(out)["stuck"]], [P])
        # --clear-stuck refuses while A still claims P as well as T's copy...
        code, out = self.cli("worktree", "adopt", "--clear-stuck", "feat", "--json")
        self.assertEqual(code, 1, out)
        self.assertIn(P, adopt.read_journal("r"))
        code, _ = self.cli("worktree", "adopt", "--clear-stuck", "nope")
        self.assertEqual(code, 1)
        # ...and, once the person has moved A aside (keeping the work in T), forgets the entry and nothing else.
        aside = os.path.join(self.root, "A-aside")
        os.rename(self.admin("feat"), aside)
        tadmin = os.listdir(self.admin("feat", self.T))
        code, out = self.cli("worktree", "adopt", "--clear-stuck", "feat", "--json")
        self.assertEqual(code, 0, out)
        self.assertNotIn(P, adopt.read_journal("r"))
        self.assertIn(Q, adopt.read_journal("r"))
        self.assertEqual(os.listdir(self.admin("feat", self.T)), tadmin)
        self.assertEqual(git("rev-parse", "HEAD", cwd=P), head)
        self.assertEqual(self.run_adopt(P)["stuck"], [])

    def test_a8_rechecks_the_source_admin(self):
        P, before = self.make("feat")
        A = self.admin("feat")

        def stage_through_a(rec=None):
            write(os.path.join(P, "late.txt"), "staged through A after verify\n")
            git(f"--git-dir={A}", f"--work-tree={P}", "add", "late.txt", cwd=P)

        with mock.patch("stile.adopt._before_retire", stage_through_a):
            res = self.run_adopt(P)
        [row] = res["failed"]
        self.assertEqual(row["step"], "RETIRE")
        self.assertIn("source index changed", row["error"])
        self.assertEqual(read_bytes(os.path.join(P, ".git")), self.gitfile[P])
        self.assertFalse(os.path.exists(self.admin("feat", self.T)))
        self.assertTrue(os.path.isdir(A))
        self.assertIn("late.txt", git(f"--git-dir={A}", f"--work-tree={P}", "ls-files", cwd=P))
        # A git holding A's lock at that moment stops A8 the same way.
        with mock.patch("stile.adopt._before_retire",
                        lambda rec=None: write(os.path.join(A, "index.lock"), "")):
            res = self.run_adopt(P)
        self.assertIn("locked", res["failed"][0]["error"])
        self.assertTrue(os.path.isdir(A))
        os.remove(os.path.join(A, "index.lock"))
        before = self.state(P, git_dir=A)
        self.assertEqual(len(self.run_adopt(P)["adopted"]), 1)
        self.assert_adopted(P, before, "feat")

    def test_a8_never_moves_main_or_a_branch_checked_out_elsewhere(self):
        git("checkout", "-q", "--detach", cwd=self.S)
        P = os.path.join(self.root, "wsl", "r.worktrees", "onmain")
        git("worktree", "add", "-q", P, "main", cwd=self.S)
        self.dirty(P, "onmain")
        before = self.state(P)
        self.spell_as_l("onmain", P, "L")
        main = git("rev-parse", "refs/heads/main", cwd=self.S)
        res = self.run_adopt(P)
        self.assertEqual(len(res["adopted"]), 1, res)
        self.assertEqual(res["warnings"], [{"worktree": P, "warning": "branch main is the repo's main; left in S"}])
        self.assertEqual(git("rev-parse", "refs/heads/main", cwd=self.S), main)
        self.assertEqual(self.state(P), before)
        # A branch another worktree of T has checked out stays in S too.
        git("branch", "shared", "main", cwd=self.T)
        git("worktree", "add", "-q", os.path.join(self.root, "wsl", "r.worktrees", "elsewhere"), "shared",
            cwd=self.T)
        git("branch", "shared", "main", cwd=self.S)
        Q = os.path.join(self.root, "wsl", "r.worktrees", "shared")
        git("worktree", "add", "-q", Q, "shared", cwd=self.S)
        self.spell_as_l("shared", Q, "L")
        res = self.run_adopt(Q)
        self.assertEqual(len(res["adopted"]), 1, res)
        self.assertEqual(res["warnings"],
                         [{"worktree": Q, "warning": "branch shared is checked out in another worktree; left in S"}])
        self.assertEqual(git("rev-parse", "refs/heads/shared", cwd=self.S), main)


if __name__ == "__main__":
    unittest.main()
