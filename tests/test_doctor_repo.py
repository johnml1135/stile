"""stile doctor machine and repo checks (D-X*, D-R*) against injected fakes: no real git or disk."""
import dataclasses
import hashlib
import json
import subprocess
import unittest
from unittest import mock

from stile import cli, doctor
from stile.doctor import DoctorCtx, Proc
from stile.errors import Unreachable
from stile.guard import gen_agy, gen_claude
from stile.paths import paths_for
from tests.fixtures import machine_from_raw, min_raw
from tests.test_guard_rules import M

CLONE_W = "D:\\repos\\r"
CLONE_L = "/home/you/work/r"
NOW = 1_000_000.0
DAY = 86400.0


def machine(**repo):
    raw = min_raw()
    raw["repos"][0].update(repo)
    return machine_from_raw(raw)


class Fake:
    """Scripted ctx: commands are answered by their words, with the `-C <dir>` pair dropped."""

    def __init__(self, answers=None, files=None, dirs=None, mtimes=None, other=None, clones=None):
        self.answers = dict(answers or {})
        self.files = dict(files or {})
        self.dirs = dict(dirs or {})
        self.mtimes = dict(mtimes or {})
        self.other = other
        self.clones = clones or []
        self.calls = []

    def run(self, argv, timeout_s=60.0, env=None):
        self.calls.append(list(argv))
        key = " ".join(argv[3:] if len(argv) > 2 and argv[1] == "-C" else argv[1:])
        if key in self.answers:
            return self.answers[key]
        if key.startswith("config --list"):
            return self.config_list()
        if key.startswith("for-each-ref --format=%(objectname) %(refname)"):
            return self.ref_list()
        return self.answers.get(key, Proc(1, "", ""))

    def config_list(self):
        """`config --list -z`, assembled from the scripted `config --get[-all] KEY` answers."""
        out, bad = [], None
        for key, got in self.answers.items():
            words = key.split()
            if len(words) == 3 and words[0] == "config" and words[1] in ("--get", "--get-all"):
                if got.code not in (0, 1):
                    bad = bad or got
                out += [f"{words[2]}\n{ln.strip()}\0" for ln in got.out.splitlines() if got.code == 0 and ln.strip()]
        return Proc(bad.code, "", bad.err) if bad else Proc(0, "".join(out), "")

    def ref_list(self):
        """`for-each-ref` of heads and remotes, assembled from the scripted rev-parse and short-name answers."""
        out = []
        for key, got in self.answers.items():
            words = key.split()
            if got.code != 0:
                continue
            if words[:3] == ["rev-parse", "--verify", "--quiet"] and words[3].endswith("^{commit}"):
                out.append(f"{got.out.strip()} {words[3][:-len('^{commit}')]}")
            elif words[:2] == ["for-each-ref", "--format=%(refname:short)"]:
                prefix = {"refs/heads": "refs/heads/", "refs/remotes/wsl": "refs/remotes/"}[words[2]]
                out += [f"0 {prefix}{n}" for n in got.out.split()]
        return Proc(0, "\n".join(out) + "\n", "")

    def ctx(self, **kw):
        def other():
            if isinstance(self.other, Exception):
                raise self.other
            return self.other
        base = dict(run=self.run, read_file=self.files.get,
                    now=lambda: NOW, other_doctor=other, env={"COMPUTERNAME": "TEST-PC"},
                    listdir=lambda d: self.dirs.get(d, []), find_clones=lambda root, p: list(self.clones),
                    mtime=self.mtimes.get, exists=lambda path: path in self.files or path in self.dirs,
                    guard_status=lambda: None, repo_machine_path=None)
        base.update(kw)
        return DoctorCtx(**base)


def ok(out=""):
    return Proc(0, out, "")


def one(results, id, **detail):
    found = [r for r in results if r.id == id and all(r.detail.get(k) == v for k, v in detail.items())]
    assert len(found) == 1, (id, detail, [(r.id, r.status, dict(r.detail)) for r in results])
    return found[0]


class RepoChecks(unittest.TestCase):
    def run_id(self, m, p, fake, id, **kw):
        return doctor.run_checks(m, p, fake.ctx(**kw), {id})

    # D-R2
    def test_dr2_clone_and_origin(self):
        m = machine()
        good = Fake(answers={"config --get remote.origin.url": ok("https://github.com/example/r.git\n")},
                    dirs={CLONE_W: []})
        self.assertEqual(one(self.run_id(m, "windows", good, "D-R2"), "D-R2").status, "ok")
        wrong = Fake(answers={"config --get remote.origin.url": ok("https://elsewhere/r.git\n")}, dirs={CLONE_W: []})
        self.assertEqual(one(self.run_id(m, "windows", wrong, "D-R2"), "D-R2").status, "fail")
        self.assertEqual(one(self.run_id(m, "windows", Fake(), "D-R2"), "D-R2").status, "fail")

    # D-R3
    def test_dr3_flags_home_gitdir_in_windows_clone(self):
        m = machine()
        wt = CLONE_W + "\\.git\\worktrees"
        bad = Fake(dirs={wt: ["a", "b"], CLONE_W: []},
                   files={wt + "\\a\\gitdir": b"D:/repos/r.worktrees/a/.git\n",
                          wt + "\\b\\gitdir": b"/home/you/work/r.worktrees/b/.git\n"})
        r = one(self.run_id(m, "windows", bad, "D-R3"), "D-R3")
        self.assertEqual(r.status, "fail")
        self.assertIn("b", json.dumps(r.detail))
        rel = Fake(dirs={wt: ["c"], CLONE_W: []}, files={wt + "\\c\\gitdir": b"../../../../home/you/c/.git\n"})
        self.assertEqual(one(self.run_id(m, "windows", rel, "D-R3"), "D-R3").status, "fail")
        mnt = Fake(dirs={wt: ["d"], CLONE_W: []}, files={wt + "\\d\\gitdir": b"/mnt/d/repos/d/.git\n"})
        self.assertEqual(one(self.run_id(m, "windows", mnt, "D-R3"), "D-R3").status, "fail")
        good = Fake(dirs={wt: ["a"], CLONE_W: []}, files={wt + "\\a\\gitdir": b"D:/repos/r.worktrees/a/.git\n"})
        self.assertEqual(one(self.run_id(m, "windows", good, "D-R3"), "D-R3").status, "ok")

    def test_dr3_wsl_clone_with_mnt_worktree(self):
        m = machine()
        wt = CLONE_L + "/.git/worktrees"
        bad = Fake(dirs={wt: ["a"], CLONE_L: []}, files={wt + "/a/gitdir": b"/mnt/d/repos/r.worktrees/a/.git\n"})
        self.assertEqual(one(self.run_id(m, "wsl", bad, "D-R3"), "D-R3").status, "fail")
        good = Fake(dirs={wt: ["a"], CLONE_L: []},
                    files={wt + "/a/gitdir": b"/home/you/work/r.worktrees/a/.git\n"})
        self.assertEqual(one(self.run_id(m, "wsl", good, "D-R3"), "D-R3").status, "ok")

    # D-R4
    def test_dr4_bridge_remote(self):
        m = machine()
        port = m.placements["wsl"].bridge_port
        answers = {
            "config --get remote.wsl.url": ok(f"git://127.0.0.1:{port}/r\n"),
            "config --get remote.wsl.pushurl": ok("NO_PUSH\n"),
            "config --get-all remote.wsl.fetch": ok("+refs/heads/*:refs/remotes/wsl/*\n"),
        }
        self.assertEqual(one(self.run_id(m, "windows", Fake(answers=answers), "D-R4"), "D-R4").status, "ok")
        for key, bad in (("config --get remote.wsl.url", ok("git://127.0.0.1:1/r\n")),
                         ("config --get remote.wsl.pushurl", ok("git://127.0.0.1:9419/r\n")),
                         ("config --get-all remote.wsl.fetch", ok("+refs/heads/*:refs/remotes/origin/*\n"))):
            r = one(self.run_id(m, "windows", Fake(answers={**answers, key: bad}), "D-R4"), "D-R4")
            self.assertEqual(r.status, "fail", key)

    def test_dr4_unreadable_config_fails_as_an_error_not_unset(self):
        m = machine()
        r = one(self.run_id(m, "windows", Fake(answers={"config --get remote.wsl.url": Proc(128, "", "bad config")}),
                            "D-R4"), "D-R4")
        self.assertEqual(r.status, "fail")
        self.assertIn("cannot read git config", r.summary)

    def test_dr4_skipped_for_single_placement_repo(self):
        m = machine(placements=["windows"], merge="pr")
        self.assertEqual(self.run_id(m, "windows", Fake(), "D-R4"), [])

    # D-R5
    def test_dr5_main_ancestry_and_pull_ff(self):
        m = machine(merge="pr")
        base = {
            "rev-parse --verify --quiet refs/heads/main^{commit}": ok("aaa\n"),
            "rev-parse --verify --quiet refs/remotes/origin/main^{commit}": ok("bbb\n"),
            "merge-base --is-ancestor aaa bbb": ok(),
            "config --get pull.ff": ok("only\n"),
        }
        self.assertEqual(one(self.run_id(m, "windows", Fake(answers=base), "D-R5"), "D-R5").status, "ok")
        diverged = {**base, "merge-base --is-ancestor aaa bbb": Proc(1, "", "")}
        self.assertEqual(one(self.run_id(m, "windows", Fake(answers=diverged), "D-R5"), "D-R5").status, "fail")
        ahead = {**diverged, "merge-base --is-ancestor bbb aaa": ok()}  # e.g. main follows upstream, origin a stale fork
        self.assertEqual(one(self.run_id(m, "windows", Fake(answers=ahead), "D-R5"), "D-R5").status, "warn")
        noff = {**base, "config --get pull.ff": Proc(1, "", "")}
        self.assertEqual(one(self.run_id(m, "windows", Fake(answers=noff), "D-R5"), "D-R5").status, "fail")

    def test_dr5_merge_placement_may_be_ahead_of_origin(self):
        m = machine(merge="windows")
        answers = {
            "rev-parse --verify --quiet refs/heads/main^{commit}": ok("aaa\n"),
            "rev-parse --verify --quiet refs/remotes/origin/main^{commit}": ok("bbb\n"),
            "merge-base --is-ancestor aaa bbb": Proc(1, "", ""),
            "merge-base --is-ancestor bbb aaa": ok(),
            "config --get pull.ff": ok("only\n"),
        }
        self.assertEqual(one(self.run_id(m, "windows", Fake(answers=answers), "D-R5"), "D-R5").status, "ok")
        # on the other placement main comes from the bridge remote 'windows' and must be a plain ancestor
        answers = {
            "rev-parse --verify --quiet refs/heads/main^{commit}": ok("aaa\n"),
            "rev-parse --verify --quiet refs/remotes/windows/main^{commit}": ok("bbb\n"),
            "merge-base --is-ancestor aaa bbb": Proc(1, "", ""),
            "merge-base --is-ancestor bbb aaa": ok(),
            "config --get pull.ff": ok("only\n"),
        }
        self.assertEqual(one(self.run_id(m, "wsl", Fake(answers=answers), "D-R5"), "D-R5").status, "fail")

    # D-R6
    def test_dr6_locks_and_prune_expire(self):
        m = machine()
        wt = CLONE_W + "\\.git\\worktrees"
        clean = Fake(dirs={wt: ["a"]}, files={wt + "\\a\\locked": b"manual hold\n"})
        self.assertEqual(one(self.run_id(m, "windows", clean, "D-R6"), "D-R6").status, "ok")
        locked = Fake(dirs={wt: ["a"]}, files={wt + "\\a\\locked": b"windows\n"})
        self.assertEqual(one(self.run_id(m, "windows", locked, "D-R6"), "D-R6").status, "fail")
        mine = Fake(dirs={wt: ["a"]}, files={wt + "\\a\\locked": b"stile: removing this worktree\n"})
        self.assertEqual(one(self.run_id(m, "windows", mine, "D-R6"), "D-R6").status, "warn")
        left = Fake(dirs={wt: [], "D:\\repos\\r.worktrees": ["a", "a.stile-removing-123"]},
                    answers={"worktree list --porcelain": ok("worktree D:\\repos\\r.worktrees\\a\n")})
        row = one(self.run_id(m, "windows", left, "D-R6"), "D-R6")
        self.assertEqual(row.status, "warn")
        self.assertIn("a.stile-removing-123", row.summary)
        expire = Fake(dirs={wt: []}, answers={"config --get gc.worktreePruneExpire": ok("never\n")})
        self.assertEqual(one(self.run_id(m, "windows", expire, "D-R6"), "D-R6").status, "fail")

    # D-R7
    def test_dr7_old_manual_twin_worktrees(self):
        m = machine()
        listing = ("worktree D:/repos/r\nHEAD aaa\nbranch refs/heads/main\n\n"
                   "worktree D:/repos/r.worktrees/twin-0123456789ab\nHEAD bbb\ndetached\n\n")
        key = "worktree list --porcelain"
        path = "D:/repos/r.worktrees/twin-0123456789ab"
        old = Fake(answers={key: ok(listing)}, mtimes={path: NOW - 4 * DAY})
        self.assertEqual(one(self.run_id(m, "windows", old, "D-R7"), "D-R7").status, "warn")
        new = Fake(answers={key: ok(listing)}, mtimes={path: NOW - 1 * DAY})
        self.assertEqual(one(self.run_id(m, "windows", new, "D-R7"), "D-R7").status, "ok")

    # D-R8
    def test_dr8_ownership_overlap_on_windows_only(self):
        m = machine()
        both = Fake(answers={"for-each-ref --format=%(refname:short) refs/heads": ok("main\nfeat\n"),
                             "for-each-ref --format=%(refname:short) refs/remotes/wsl": ok("wsl/main\nwsl/feat\n")})
        r = one(self.run_id(m, "windows", both, "D-R8"), "D-R8")
        self.assertEqual(r.status, "warn")
        self.assertIn("feat", json.dumps(r.detail))
        none = Fake(answers={"for-each-ref --format=%(refname:short) refs/heads": ok("main\n"),
                             "for-each-ref --format=%(refname:short) refs/remotes/wsl": ok("wsl/x\n")})
        self.assertEqual(one(self.run_id(m, "windows", none, "D-R8"), "D-R8").status, "ok")
        self.assertEqual(self.run_id(m, "wsl", both, "D-R8"), [])

    # D-R9
    def dr9(self, p, grep_out, code=0):
        key = " ".join(["grep", "-n", "-B1", "-E", r"SCCACHE_(SERVER_PORT|DIR)\b", "--", *doctor._SCCACHE_PATHSPECS])
        clone = CLONE_W if p == "windows" else CLONE_L
        fake = Fake(answers={key: Proc(code, grep_out, "")}, dirs={clone: []})
        return one(self.run_id(machine(), p, fake, "D-R9"), "D-R9")

    def test_dr9_scripts_that_pin_the_sccache_port(self):
        pinned = ('rust/tools/_common.ps1-11-$ErrorActionPreference = "Stop"\n'
                  'rust/tools/_common.ps1:12:$env:SCCACHE_SERVER_PORT = "4331"\n')
        r = self.dr9("windows", pinned)
        self.assertEqual("warn", r.status)
        self.assertIn("rust/tools/_common.ps1:12", r.summary)
        self.assertIn("sets 4331, expected 4326", r.summary)
        self.assertIn("SCCACHE_SERVER_PORT=4326", r.fix)
        self.assertEqual("ok", self.dr9("wsl", "b.sh:3:export SCCACHE_SERVER_PORT=4226\n").status)  # hardcoded but equal
        r = self.dr9("wsl", "b.sh:3:export SCCACHE_SERVER_PORT=$(pick_port)\n")  # dynamic and unconditional
        self.assertEqual("warn", r.status)
        self.assertIn("unconditionally", r.summary)
        r = self.dr9("windows", 'x.ps1-4-if (-not $env:SCCACHE_SERVER_PORT) {\nx.ps1:5:  $env:SCCACHE_SERVER_PORT = "4331" }\n')
        self.assertIn("sets 4331, expected 4326", r.summary)  # wrong even under a guard

    def test_dr9_guarded_defaults_and_comments_are_fine(self):
        for out in ('b.sh:3:export SCCACHE_SERVER_PORT="${SCCACHE_SERVER_PORT:-4226}"\n',
                    "b.sh:3:: ${SCCACHE_SERVER_PORT:=4226}\n",
                    'x.ps1-4-if (-not $env:SCCACHE_SERVER_PORT) {\nx.ps1:5:  $env:SCCACHE_SERVER_PORT = "4326"\n',
                    "m.mk:2:SCCACHE_SERVER_PORT ?= 4226\n",
                    "b.sh:1:# SCCACHE_SERVER_PORT=1\n"):
            self.assertEqual("ok", self.dr9("wsl" if out.startswith(("b.sh", "m.mk")) else "windows", out).status, out)
        self.assertEqual("ok", self.dr9("wsl", "", code=1).status)  # no match
        self.assertEqual("warn", self.dr9("wsl", "", code=128).status)

    # D-R10
    def dr10_fake(self, p="windows", *, branch="old-pr", head="aaa", remote="bbb", source="origin", main="main",
                  behind=None, status="", detached=False, bare=False, exists=True, extra_wt=""):
        clone = CLONE_W if p == "windows" else CLONE_L
        if bare:
            listing = f"worktree {clone}\nbare\n"
        else:
            ref_line = "detached" if detached else f"branch refs/heads/{branch}"
            listing = f"worktree {clone}\nHEAD {head}\n{ref_line}\n"
        if extra_wt:
            listing += "\n" + extra_wt
        answers = {"worktree list --porcelain": ok(listing)}
        if remote is not None:
            answers[f"rev-parse --verify --quiet refs/remotes/{source}/{main}^{{commit}}"] = ok(f"{remote}\n")
        if behind is not None:
            answers[f"rev-list --count {head}..{remote}"] = behind if isinstance(behind, Proc) else ok(f"{behind}\n")
        if status is not None:
            answers["--no-optional-locks status --porcelain --untracked-files=normal"] = (
                status if isinstance(status, Proc) else ok(status)
            )
        return Fake(answers=answers, dirs={clone: []} if exists else {})

    def test_dr10_on_main_is_ok(self):
        fake = self.dr10_fake("windows", branch="main")
        r = one(self.run_id(machine(merge="pr"), "windows", fake, "D-R10"), "D-R10")
        self.assertEqual(r.status, "ok")
        self.assertFalse(any("rev-list" in c or "status" in c for c in fake.calls))
        # custom repo.main is honoured
        fake_trunk = self.dr10_fake("wsl", branch="trunk", main="trunk")
        r = one(self.run_id(machine(merge="pr", main="trunk"), "wsl", fake_trunk, "D-R10"), "D-R10")
        self.assertEqual(r.status, "ok")

    def test_dr10_within_threshold_is_ok(self):
        limit = doctor.ROOT_BEHIND_MAX_COMMITS
        for behind in (0, limit):
            fake = self.dr10_fake("windows", behind=behind)
            r = one(self.run_id(machine(merge="pr"), "windows", fake, "D-R10"), "D-R10")
            self.assertEqual(r.status, "ok", behind)
            self.assertEqual(r.detail["behind"], behind)
            self.assertFalse(any("status" in c for c in fake.calls))
        # same commit as remote skips rev-list too
        same = self.dr10_fake("windows", head="bbb", remote="bbb")
        r = one(self.run_id(machine(merge="pr"), "windows", same, "D-R10"), "D-R10")
        self.assertEqual((r.status, r.detail["behind"]), ("ok", 0))
        self.assertFalse(any("rev-list" in c for c in same.calls))

    def test_dr10_clean_over_threshold_warns(self):
        limit = doctor.ROOT_BEHIND_MAX_COMMITS
        # linked worktree on another branch leaves root free to switch directly to main
        extra = f"worktree {CLONE_W}.worktrees\\other\nHEAD ccc\nbranch refs/heads/feat/other\n"
        fake = self.dr10_fake("windows", branch="feat/old", behind=limit + 1, status="", extra_wt=extra)
        r = one(self.run_id(machine(merge="pr"), "windows", fake, "D-R10"), "D-R10")
        self.assertEqual(r.status, "warn")
        self.assertIn("feat/old", r.summary)
        self.assertIn(str(limit + 1), r.summary)
        self.assertIn("origin/main", r.summary)
        self.assertEqual(r.fix, f"git -C {CLONE_W} switch main")
        self.assertEqual((r.detail["branch"], r.detail["behind"]), ("feat/old", limit + 1))

    def test_dr10_warns_with_holder_hint_when_linked_worktree_holds_main(self):
        limit = doctor.ROOT_BEHIND_MAX_COMMITS
        holder = f"{CLONE_W}.worktrees\\other"
        extra = f"worktree {holder}\nHEAD bbb\nbranch refs/heads/main\n"
        fake = self.dr10_fake("windows", branch="feat/old", behind=limit + 1, status="", extra_wt=extra)
        r = one(self.run_id(machine(merge="pr"), "windows", fake, "D-R10"), "D-R10")
        self.assertEqual(r.status, "warn")
        self.assertIn(holder, r.fix)
        self.assertIn(f"git -C {CLONE_W} switch main", r.fix)

    def test_dr10_detached_head_clean_over_threshold_warns(self):
        limit = doctor.ROOT_BEHIND_MAX_COMMITS
        fake = self.dr10_fake("wsl", detached=True, behind=limit + 50, status="")
        r = one(self.run_id(machine(merge="pr"), "wsl", fake, "D-R10"), "D-R10")
        self.assertEqual(r.status, "warn")
        self.assertIn("detached HEAD", r.summary)
        self.assertIn(str(limit + 50), r.summary)
        self.assertEqual(r.fix, f"git -C {CLONE_L} switch main")
        self.assertIsNone(r.detail["branch"])

    def test_dr10_dirty_over_threshold_is_ok(self):
        limit = doctor.ROOT_BEHIND_MAX_COMMITS
        for dirty in (" M file.py\n", "?? note.txt\n"):
            fake = self.dr10_fake("windows", behind=limit + 10, status=dirty)
            r = one(self.run_id(machine(merge="pr"), "windows", fake, "D-R10"), "D-R10")
            self.assertEqual(r.status, "ok", dirty)
            self.assertTrue(r.detail["dirty"])

    def test_dr10_missing_clone_or_ref_or_errors_do_not_crash_or_warn(self):
        limit = doctor.ROOT_BEHIND_MAX_COMMITS
        m = machine(merge="pr")
        self.assertEqual(self.run_id(m, "windows", self.dr10_fake(exists=False), "D-R10"), [])
        self.assertEqual(self.run_id(m, "windows", self.dr10_fake(remote=None), "D-R10"), [])
        self.assertEqual(self.run_id(m, "windows", self.dr10_fake(bare=True), "D-R10"), [])
        self.assertEqual(self.run_id(m, "windows", self.dr10_fake(head="0" * 40), "D-R10"), [])
        self.assertEqual(self.run_id(m, "windows", self.dr10_fake(behind=Proc(128, "", "bad")), "D-R10"), [])
        self.assertEqual(self.run_id(m, "windows", self.dr10_fake(behind=limit + 1, status=Proc(128, "", "err")), "D-R10"), [])

    def test_dr10_uses_main_source_on_non_merge_placement(self):
        limit = doctor.ROOT_BEHIND_MAX_COMMITS
        # on wsl, a windows-merged repo follows windows/main (matching D-R5)
        fake = self.dr10_fake("wsl", source="windows", behind=limit + 1, status="")
        r = one(self.run_id(machine(merge="windows"), "wsl", fake, "D-R10"), "D-R10")
        self.assertEqual(r.status, "warn")
        self.assertIn("windows/main", r.summary)


class MachineChecks(unittest.TestCase):
    def test_dx1_machine_name(self):
        m = machine()
        f = Fake()
        self.assertEqual(one(doctor.run_checks(m, "windows", f.ctx(), {"D-X1"}), "D-X1").status, "ok")
        r = one(doctor.run_checks(m, "windows", f.ctx(env={"COMPUTERNAME": "OTHER"}), {"D-X1"}), "D-X1")
        self.assertEqual(r.status, "fail")

    def test_dx2_digests(self):
        text = b"x = 1\n"
        digest = hashlib.sha256(text).hexdigest()
        m = dataclasses.replace(machine(), digest=digest)
        path = "R:/machines/TEST-PC.toml"

        def status(other, files):
            f = Fake(other=other, files=files)
            return one(doctor.run_checks(m, "windows", f.ctx(repo_machine_path=path), {"D-X2"}), "D-X2").status

        self.assertEqual(status({"machine_digest": digest}, {path: text}), "ok")
        self.assertEqual(status({"machine_digest": "dead"}, {path: text}), "fail")
        self.assertEqual(status({"machine_digest": digest}, {path: b"changed"}), "fail")
        self.assertEqual(status({"machine_digest": digest}, {}), "fail")
        # a CRLF repo copy of the same text is not a difference; real changes still are
        self.assertEqual(status({"machine_digest": digest}, {path: b"x = 1\r\n"}), "ok")
        self.assertEqual(status({"machine_digest": digest}, {path: b"x = 2\r\n"}), "fail")

    def test_dx3_other_answers(self):
        m = machine()
        f = Fake(other={"ok": True, "checks": []})
        self.assertEqual(one(doctor.run_checks(m, "windows", f.ctx(), {"D-X3"}), "D-X3").status, "ok")

    def test_dx3_other_silent_fails_exit_1(self):
        m = machine()
        f = Fake(other=Unreachable("the other placement gave no JSON (exit 1): "))
        r = one(doctor.run_checks(m, "windows", f.ctx(), {"D-X3"}), "D-X3")
        self.assertEqual(r.status, "fail")
        self.assertIn("exit 1", r.summary)
        for id in ("D-X2", "D-X4"):  # the checks that need the other's answer say so instead of crashing
            self.assertEqual(one(doctor.run_checks(m, "windows", f.ctx(), {id}), id).status, "unknown")

    def test_dx3_timeout_says_how_long_it_waited_and_what_to_run(self):
        m = machine()
        with mock.patch.object(cli.subprocess, "run", side_effect=subprocess.TimeoutExpired("x", 60)):
            try:
                cli.run_other(["x"])
            except Unreachable as e:
                why = str(e)
        self.assertIn(f"{cli._OTHER_TIMEOUT_S} s", why)
        r = one(doctor.run_checks(m, "windows", Fake(other=Unreachable(why)).ctx(), {"D-X3"}), "D-X3")
        self.assertIn("stile doctor --placement wsl", r.fix)
        self.assertIn(f"{cli._OTHER_TIMEOUT_S} s", r.summary)

    def test_dx3_no_peer_when_local_only(self):
        m = machine()
        r = one(doctor.run_checks(m, "windows", Fake().ctx(other_doctor=None), {"D-X3"}), "D-X3")
        self.assertEqual(r.status, "unknown")

    def test_dx4_versions(self):
        from stile import __version__
        m = machine()
        same = Fake(other={"stile": __version__})
        self.assertEqual(one(doctor.run_checks(m, "windows", same.ctx(), {"D-X4"}), "D-X4").status, "ok")
        diff = Fake(other={"stile": "9.9"})
        self.assertEqual(one(doctor.run_checks(m, "windows", diff.ctx(), {"D-X4"}), "D-X4").status, "warn")

    def test_dx5_guard(self):
        m = machine()
        f = Fake()
        self.assertEqual(one(doctor.run_checks(m, "windows", f.ctx(), {"D-X5"}), "D-X5").status, "unknown")
        good = dict(mode="block", unhonoured_7d=0)
        self.assertEqual(one(doctor.run_checks(m, "windows", f.ctx(guard_status=lambda: good), {"D-X5"}),
                             "D-X5").status, "ok")
        bad = {**good, "unhonoured_7d": 2}
        self.assertEqual(one(doctor.run_checks(m, "windows", f.ctx(guard_status=lambda: bad), {"D-X5"}),
                             "D-X5").status, "warn")
        warning = {**good, "mode": "warn"}  # as after `guard fix`: said until `guard block`
        r = one(doctor.run_checks(m, "windows", f.ctx(guard_status=lambda: warning), {"D-X5"}), "D-X5")
        self.assertEqual((r.status, r.fix), ("warn", "stile guard block"))
        self.assertIn("warn mode", r.summary)

    def test_dx6_scans_nested_clones(self):
        m = machine()
        nested = "D:\\repos\\example-ui\\PatchableInstaller"
        wt = nested + "\\.git\\worktrees"
        f = Fake(clones=["D:\\repos\\r", nested],
                 dirs={wt: ["a"], "D:\\repos\\r\\.git\\worktrees": []},
                 files={wt + "\\a\\gitdir": b"/home/you/x/.git\n"})
        r = one(doctor.run_checks(m, "windows", f.ctx(), {"D-X6"}), "D-X6")
        self.assertEqual(r.status, "fail")
        self.assertIn("PatchableInstaller", json.dumps(r.detail))
        # Never point a person at git's repair, which would rewrite the other placement's registration.
        self.assertNotIn("worktree repair", r.fix)
        self.assertIn("stile worktree new", r.fix)
        f2 = Fake(clones=["D:\\repos\\r", nested])
        self.assertEqual(one(doctor.run_checks(m, "windows", f2.ctx(), {"D-X6"}), "D-X6").status, "ok")

    def test_dx8_config_worktree_copied_from_another_worktree(self):
        m = machine()
        wt = "/home/you/work/r/.git/worktrees"

        def cfg(parity=None, excludes=None):
            text = "[core]\n\tfilemode = false\n"
            if excludes:
                text += f"\texcludesFile = {excludes}\n"
            if parity:
                text += f'[stile]\n\tparityFor = "{parity}"\n'
            return text.encode()

        files = {
            wt + "/feat/config.worktree": cfg("feat", wt + "/feat/stile-exclude"),     # its own: fine
            wt + "/inner/config.worktree": cfg("feat", wt + "/feat/stile-exclude"),    # copied by worktree add
            wt + "/hand/config.worktree": cfg(None, "/home/you/elsewhere/ignore"),   # excludes outside its admin
            wt + "/plain/config.worktree": b"[core]\n\tsparseCheckout = true\n",
        }
        f = Fake(clones=["/home/you/work/r"], dirs={wt: ["feat", "inner", "hand", "plain", "none"]}, files=files)
        r = one(doctor.run_checks(m, "wsl", f.ctx(), {"D-X8"}), "D-X8")
        self.assertEqual(r.status, "fail")
        self.assertEqual(sorted(b["admin_id"] for b in r.detail["bad"]), ["hand", "inner"])
        self.assertIn("copied from another worktree", r.fix)
        self.assertIn("config.worktree", r.fix)
        del f.files[wt + "/inner/config.worktree"], f.files[wt + "/hand/config.worktree"]
        self.assertEqual(one(doctor.run_checks(m, "wsl", f.ctx(), {"D-X8"}), "D-X8").status, "ok")

    def test_dx7_gh_auth_and_credential_helper(self):
        m = machine(merge="pr")
        good = {"--version": ok("gh 2\n"), "auth status": ok(),
                "config --get-all credential.https://github.com.helper": ok("!gh auth git-credential\n")}
        f = Fake(answers=good, dirs={CLONE_W: []})
        self.assertEqual(one(doctor.run_checks(m, "windows", f.ctx(), {"D-X7"}), "D-X7").status, "ok")
        for key, bad in (("--version", Proc(127, "", "not found")), ("auth status", Proc(1, "", "not logged in")),
                         ("config --get-all credential.https://github.com.helper", ok("manager\n"))):
            f = Fake(answers={**good, key: bad}, dirs={CLONE_W: []})
            self.assertEqual(one(doctor.run_checks(m, "windows", f.ctx(), {"D-X7"}), "D-X7").status, "fail", key)
        m2 = machine(merge="windows")  # no pr repo, nothing to prove
        self.assertEqual(one(doctor.run_checks(m2, "windows", Fake().ctx(), {"D-X7"}), "D-X7").status, "ok")


class FixRound1(unittest.TestCase):
    def test_bare_doctor_defaults_to_both_and_merges_peer_rows(self):
        args = cli.build_parser().parse_args(["doctor"])
        self.assertEqual(args.placement, "both")
        m = machine()
        peer = [{"id": "D-R2", "placement": "wsl", "status": "ok", "summary": "s", "detail": {}, "fix": None}]
        f = Fake(other={"ok": True, "checks": peer, "stile": "dev", "machine_digest": m.digest})
        args.only = "D-X1,D-R2"
        with mock.patch.object(doctor, "default_ctx", lambda m_, p_, **kw: f.ctx()):
            payload = doctor.cmd_doctor(m, "windows", args)
        self.assertIn(("D-R2", "wsl"), [(c["id"], c["placement"]) for c in payload["checks"]])

    def test_dr3_wsl_flags_any_mnt_path(self):
        self.assertTrue(doctor.bad_gitdir("/mnt/wslg/x/.git", "wsl"))
        self.assertFalse(doctor.bad_gitdir("/home/you/work/x/.git", "wsl"))



class Command(unittest.TestCase):
    def test_registered_and_only_filter(self):
        self.assertIn("doctor", cli.COMMANDS)
        ids = [c[0] for c in doctor.CHECKS]
        for want in [f"D-X{i}" for i in range(1, 8)] + [f"D-R{i}" for i in range(2, 9)]:
            self.assertIn(want, ids)
        results = doctor.run_checks(machine(), "windows", Fake().ctx(), {"D-X1"})
        self.assertEqual([r.id for r in results], ["D-X1"])

    def test_check_that_raises_becomes_unknown(self):
        results = doctor.run_checks(machine(), "windows", Fake().ctx(env=None), {"D-X1"})
        self.assertEqual(results[0].status, "unknown")

    def test_both_merges_other_placement_json(self):
        m = machine()
        other_checks = [
            {"id": "D-X1", "placement": "machine", "status": "ok", "summary": "s", "detail": {}, "fix": None},
            {"id": "D-R2", "placement": "wsl", "status": "fail", "summary": "bad", "detail": {"repo": "r"},
             "fix": None},
        ]
        f = Fake(other={"ok": True, "checks": other_checks, "stile": "dev", "machine_digest": m.digest})
        args = mock.Mock(placement="both", only="D-X1,D-R2", local=False, repo=None)
        with mock.patch.object(doctor, "default_ctx", lambda m_, p_, **kw: f.ctx()):
            payload = doctor.cmd_doctor(m, "windows", args)
        placements = [(c["id"], c["placement"]) for c in payload["checks"]]
        self.assertEqual(placements.count(("D-X1", "machine")), 1)  # the other's machine check is dropped
        self.assertIn(("D-R2", "wsl"), placements)
        self.assertEqual(payload["_exit"], 1)
        self.assertEqual(payload["counts"]["fail"], sum(1 for c in payload["checks"] if c["status"] == "fail"))

    def test_json_payload_and_exit(self):
        m = machine()
        f = Fake()
        args = mock.Mock(placement=None, only="D-X1", local=True, repo=None)
        with mock.patch.object(doctor, "default_ctx", lambda m_, p_, **kw: f.ctx()):
            payload = doctor.cmd_doctor(m, "windows", args)
        self.assertNotIn("_exit", payload)
        self.assertEqual(payload["counts"]["ok"], 1)
        self.assertEqual(payload["machine_digest"], m.digest)
        json.dumps(payload)


if __name__ == "__main__":
    unittest.main()


class SccacheCheck(unittest.TestCase):
    def status(self, answers):
        f = Fake(answers=answers)
        return one(doctor.run_checks(machine(), "wsl", f.ctx(env={"HOME": "/h"}), {"D-X9"}), "D-X9").status

    def test_dx9(self):
        self.assertEqual(self.status({"--version": ok("sccache 0.20.1\n")}), "ok")
        self.assertEqual(self.status({"--version": ok("sccache 0.9.0\n")}), "warn")
        self.assertEqual(self.status({}), "fail")


class BwrapCheck(unittest.TestCase):
    def result(self, answers):
        f = Fake(answers=answers)
        return one(doctor.run_checks(machine(), "wsl", f.ctx(), {"D-X10"}), "D-X10")

    def test_dx10(self):
        key = "--dev-bind / / true"
        self.assertEqual(self.result({key: ok()}).status, "ok")
        missing = self.result({key: Proc(127, "", "No such file")})
        self.assertEqual((missing.status, missing.fix), ("warn", "sudo apt install bubblewrap"))
        failing = self.result({key: Proc(1, "", "bwrap: No permissions to create new namespace\nmore")})
        self.assertEqual(failing.status, "warn")
        self.assertIn("No permissions to create new namespace", failing.summary)
        self.assertIn("unprivileged_userns_clone", failing.fix)


HOME = "/home/you"
APP = f"{M.repo('example-app').clone(M, 'wsl')}"
CLAUDE_USER, AGY_USER = f"{HOME}/.claude/settings.json", f"{HOME}/.gemini/config/hooks.json"
CLAUDE_REPO, AGY_REPO = f"{APP}/.claude/settings.json", f"{APP}/.agents/hooks.json"


def claude_doc(matcher, command, event="PreToolUse"):
    return json.dumps({"hooks": {event: [{"matcher": matcher, "hooks": [{"type": "command", "command": command}]}]}}).encode()


def agy_doc(matcher, command, **bundle):
    return json.dumps({"mine": {"PreToolUse": [{"matcher": matcher, "hooks": [{"command": command}]}], **bundle}}).encode()


class AgentHooksCheck(unittest.TestCase):
    """D-X13: Claude and agy have the same hooks (ADR 0014)."""

    def check(self, unreadable=(), **files):
        named = {"claude_user": CLAUDE_USER, "agy_user": AGY_USER, "claude_repo": CLAUDE_REPO, "agy_repo": AGY_REPO}
        fake = Fake(files={named[k]: v for k, v in files.items()})
        there = {named[k] for k in unreadable} | set(fake.files)
        return doctor.run_checks(M, "wsl", fake.ctx(env={"HOME": HOME}, exists=there.__contains__), {"D-X13"})

    def warnings(self, **files):
        return [r.summary for r in self.check(**files) if r.status == "warn"]

    def installed(self, claude_events=None, agy_events=None):
        paths = paths_for("wsl", {"HOME": HOME})
        spec = gen_agy.hook_spec("wsl", paths)
        claude = {"hooks": {e.event: [{"matcher": e.matcher, "hooks": [{"command": e.command}]}]
                            for e in gen_claude.entries_for("wsl", paths) if e.event in (claude_events or [e.event])}}
        agy = {"stile": {k: v for k, v in spec.items() if k in (agy_events or spec)}}
        return {"claude_user": json.dumps(claude).encode(), "agy_user": json.dumps(agy).encode()}

    def test_what_stile_installs_differs_only_as_declared(self):
        [result] = self.check(**self.installed())
        self.assertEqual(result.status, "ok", result.summary)

    def test_a_stile_event_one_program_lacks_is_named(self):
        [text] = self.warnings(**self.installed(agy_events=["PreToolUse", "PreInvocation"]))
        self.assertIn("SessionStart", text)
        self.assertIn(AGY_USER, text)
        self.assertNotIn("PreInvocation", text)
        [text] = self.warnings(**self.installed(claude_events=["SessionStart"]))
        self.assertIn("PreToolUse", text)
        self.assertIn(CLAUDE_USER, text)

    def test_a_repo_hook_on_commands_in_one_program_asks_for_guard_rules(self):
        for files, missing in (({"claude_repo": claude_doc("Bash", "./deny.sh")}, AGY_REPO),
                               ({"agy_repo": agy_doc("run_command", "./deny.sh")}, CLAUDE_REPO)):
            [text] = self.warnings(**files)
            self.assertIn("example-app", text)
            self.assertIn("[[guard.rules]]", text)
            self.assertIn(missing, text)
            self.assertIn("?", text)

    def test_a_repo_hook_on_file_writes_asks_for_write_rules(self):
        for files in ({"claude_repo": claude_doc("Edit|Write", "./size.sh")},
                      {"agy_repo": agy_doc("write_file", "./size.sh")}):
            [text] = self.warnings(**files)
            self.assertIn("[[guard.write_rules]]", text)
            self.assertNotIn("[[guard.rules]]", text)

    def test_both_programs_wired_or_nothing_that_refuses_is_no_finding(self):
        for files in ({"claude_repo": claude_doc("Bash", "./deny.sh"), "agy_repo": agy_doc("run_command", "./deny.sh")},
                      {"claude_repo": claude_doc("*", "./a.sh"), "agy_repo": agy_doc("", "./a.sh")},
                      {"claude_repo": claude_doc("Bash", "./log.sh", event="PostToolUse")},
                      {"claude_repo": claude_doc("Bash", "stile hook pre-tool-use")},
                      {"agy_repo": agy_doc("run_command", "./deny.sh", enabled=False)}):
            self.assertEqual(self.warnings(**files), [], files)

    def test_a_hook_file_that_is_empty_or_unreadable_is_unknown_and_nothing_is_said_about_its_hooks(self):
        installed = self.installed()
        for name in installed:
            files = {k: v for k, v in installed.items() if k != name}
            for kw in ({**files, name: b""}, {**files, "unreadable": (name,)}):
                self.assertEqual([r.status for r in self.check(**kw)], ["unknown"], (name, kw.keys()))
        wired = claude_doc("Bash", "./deny.sh")
        self.assertEqual([r.status for r in self.check(claude_repo=wired, unreadable=("agy_repo",))], ["unknown"])

    def test_a_hook_file_that_does_not_parse_is_unknown_not_a_crash(self):
        statuses = [r.status for r in self.check(claude_repo=b"{nope", agy_repo=b"[1]")]
        self.assertIn("unknown", statuses)
        self.assertNotIn("warn", statuses)


class SharedGitReads(unittest.TestCase):
    """The D-R checks share one git read per repo and kind, and never touch the network."""

    def run_all(self):
        fake = Fake(answers={
            "config --list -z --includes": ok("remote.origin.url\nhttps://github.com/example/r.git\0pull.ff\nonly\0"
                                              "remote.wsl.fetch\n+refs/heads/*:refs/remotes/wsl/*\0"
                                              "remote.wsl.fetch\nother\0"),
            "for-each-ref --format=%(objectname) %(refname) refs/heads refs/remotes":
                ok("a1 refs/heads/main\na1 refs/remotes/origin/main\nb2 refs/heads/x\nb2 refs/remotes/wsl/x\n"
                   "b2 refs/remotes/wsl/HEAD\n"),
            "worktree list --porcelain": ok("worktree D:/repos/r\n"),
        }, dirs={CLONE_W: []})
        got = doctor.run_checks(machine(), "windows", fake.ctx(), {"D-R2", "D-R5", "D-R6", "D-R7", "D-R8"})
        return fake, got

    def test_one_call_per_kind(self):
        fake, got = self.run_all()
        reads = [" ".join(c[3:]) for c in fake.calls]
        self.assertEqual(sorted(reads), sorted(set(reads)), reads)
        self.assertEqual(len(reads), 3, reads)
        self.assertFalse([c for c in fake.calls if {"fetch", "ls-remote"} & set(c)])

    def test_results_come_from_the_shared_reads(self):
        _, got = self.run_all()
        self.assertEqual(one(got, "D-R2").status, "ok")
        self.assertEqual(one(got, "D-R5").status, "ok")
        self.assertEqual(one(got, "D-R6").status, "ok")
        r = one(got, "D-R8")
        self.assertEqual((r.status, r.detail["branches"]), ("warn", ["x"]))

    def test_config_keys_read_like_git_get(self):
        ctx = Fake(answers={"config --list -z --includes": ok("Core.Foo\n1\0remote.wsl.fetch\na\0remote.wsl.fetch\nb\0")}).ctx()
        m = machine()
        self.assertEqual(doctor._config(ctx, m, "windows", CLONE_W, "core.foo"), ["1"])
        self.assertEqual(doctor._config(ctx, m, "windows", CLONE_W, "remote.wsl.fetch"), ["b"])
        self.assertEqual(doctor._config(ctx, m, "windows", CLONE_W, "remote.wsl.fetch", all_=True), ["a", "b"])
        self.assertIsNone(doctor._config(ctx, m, "windows", CLONE_W, "pull.ff"))


class ConfigAgainstRealGit(unittest.TestCase):
    """`_config` answers exactly what `git config --get[-all]` answers, on a real repo."""

    def test_matches_git(self):
        import os
        import shutil
        import tempfile
        git = shutil.which("git")
        if not git:
            self.skipTest("no git")
        with tempfile.TemporaryDirectory() as d:
            repo, inc = os.path.join(d, "r"), os.path.join(d, "inc.cfg")
            env = {**os.environ, "GIT_CONFIG_GLOBAL": os.path.join(d, "none"), "GIT_CONFIG_SYSTEM": os.devnull,
                   "GIT_CONFIG_NOSYSTEM": "1"}

            def g(*a, cwd=None):
                return subprocess.run([git, *a], cwd=cwd, env=env, capture_output=True, text=True)
            g("init", "-q", repo)
            fwd = lambda path: path.replace("\\", "/")
            inc2 = os.path.join(d, "inc2.cfg")
            with open(inc, "w") as f:
                f.write("[pull]\n\tff = false\n")
            with open(inc2, "w") as f:
                f.write("[inc]\n\tcond = yes\n")
            gitdir = g("rev-parse", "--absolute-git-dir", cwd=repo).stdout.strip()  # the path git itself resolves
            with open(os.path.join(repo, ".git", "config"), "a") as f:
                f.write("[Core]\n\tFooBar = 1\n[remote \"WSL\"]\n\turl = u1\n\tfetch = a\n\tfetch = b\n"
                        "[credential \"https://github.com\"]\n\thelper = gh\n[valueless]\n\tflag\n"
                        "[include]\n\tpath = " + fwd(inc) + "\n"
                        "[includeIf \"gitdir/i:" + fwd(gitdir) + "\"]\n\tpath = " + fwd(inc2) + "\n")
            keys = ["core.foobar", "CORE.FooBar", "remote.WSL.url", "remote.wsl.url", "remote.WSL.fetch",
                    "credential.https://github.com.helper", "valueless.flag", "inc.cond", "pull.ff", "pull.rebase", "no.such"]
            run = lambda argv, t=60.0: (lambda r: doctor.Proc(r.returncode, r.stdout, r.stderr))(
                subprocess.run(argv, env=env, capture_output=True, text=True))
            ctx = Fake().ctx(run=run)
            m = machine()
            m = dataclasses.replace(m, placements={**m.placements, "wsl": dataclasses.replace(m.placements["wsl"], git=git)})
            self.assertEqual(doctor._config(ctx, m, "wsl", repo, "pull.ff"), ["false"])  # the plain include applied
            self.assertEqual(doctor._config(ctx, m, "wsl", repo, "inc.cond"), ["yes"])  # the includeIf applied
            self.assertEqual(doctor._config(ctx, m, "wsl", repo, "remote.WSL.fetch", all_=True), ["a", "b"])
            for key in keys:
                for all_ in (False, True):
                    want = g("config", "--get-all" if all_ else "--get", key, cwd=repo)
                    expect = [ln.strip() for ln in want.stdout.splitlines() if ln.strip()] if want.returncode == 0 else None
                    self.assertEqual(doctor._config(ctx, m, "wsl", repo, key, all_=all_), expect, (key, all_))


class PsiCheck(unittest.TestCase):
    """D-X11: WSL admission gates on CPU pressure, so unreadable /proc/pressure is a failure."""
    def result(self, files):
        f = Fake()
        f.files.update(files)
        return one(doctor.run_checks(machine(), "wsl", f.ctx(), {"D-X11"}), "D-X11")

    def test_dx11(self):
        both = {"/proc/pressure/cpu": b"some avg10=0.00\n", "/proc/pressure/memory": b"some avg10=0.00\n"}
        self.assertEqual(self.result(both).status, "ok")
        for gone in both:
            r = self.result({k: v for k, v in both.items() if k != gone})
            self.assertEqual(r.status, "fail")
            self.assertIn(gone, r.summary)
        self.assertEqual(self.result({}).status, "fail")
