"""Disk reclaim (ADR 0010): heal frees space only below warn_gb, never what a live process or the verdict protects."""
import dataclasses
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from stile import disk_reclaim, heal, worktree_state, worktrees
from stile.doctor import Proc
from stile.machine import CacheFact, DiskFact, DiskReclaimFacts
from tests.fixtures import git, posix_only, two_clones

OLD = time.time() - 10 * 86400
NOFOLLOW = {"follow_symlinks": False} if os.utime in os.supports_follow_symlinks else {}


def age(path, when=OLD):
    for dirpath, dirs, files in os.walk(path, topdown=False):
        for n in files + dirs:
            os.utime(os.path.join(dirpath, n), (when, when), **NOFOLLOW)
    os.utime(path, (when, when))


def put(path, size=1000):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    Path(path).write_bytes(b"x" * size)
    return path


class ReclaimCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = os.path.realpath(self.tmp.name)
        self.win, self.wsl, m = two_clones(self.base, self)
        self.tmproot = os.path.join(self.base, "tmproot")
        os.makedirs(self.tmproot)
        self.cache = os.path.join(self.base, "sccache")
        wsl = m.placements["wsl"]
        wsl = dataclasses.replace(
            wsl, disks=(DiskFact("t", self.base, 100.0, 1.0),), disk_reclaim=DiskReclaimFacts(1.0, 0.0),
            build=dataclasses.replace(wsl.build, sccache_dir=self.cache,
                                      caches=(CacheFact("sccache", "sccache", self.cache, "1M", 1024 ** 2),)))
        self.m = dataclasses.replace(m, placements={**m.placements, "wsl": wsl})
        home = mock.patch.dict(os.environ, {"HOME": os.path.join(self.base, "home")})
        home.start()
        self.addCleanup(home.stop)
        self.low = lambda path: 100.0 - 500 / disk_reclaim.GIB  # a few bytes below the 100 GB warn line, so any entry reaches it
        self.high = lambda path: 500.0

    def reclaim(self, dry=False, free_of=None, **kw):
        if "holders" not in kw:  # the real /proc of a test machine always has processes it cannot read (root's)
            kw["holders"] = disk_reclaim.Holders()
            kw["holders"].blind = []
        kw.setdefault("now", time.time() + 10 * 86400)  # ctime is real, so the tests move the clock instead
        kw.setdefault("detail_dir", os.path.join(self.base, "state"))
        kw.setdefault("load1", 0.0)  # a quiet machine: the survey is not deferred
        return heal.heal_disk_reclaim(self.m, "wsl", dry, free_of=free_of or self.low, root=self.tmproot,
                                      env={"HOME": os.path.join(self.base, "home")}, **kw)

    def clean_holders(self):
        h = disk_reclaim.Holders()
        h.blind = []
        return h

    def caches(self, dry=False, **kw):
        kw.setdefault("detail_dir", os.path.join(self.base, "state"))
        return heal.heal_caches(self.m, "wsl", dry, env={"HOME": os.path.join(self.base, "home")}, **kw)

    def detail(self):
        d = os.path.join(self.base, "state", "heal")
        return "".join(Path(d, n).read_text() for n in sorted(os.listdir(d))) if os.path.isdir(d) else ""

    def stale(self, name, size=1000):
        d = os.path.join(self.tmproot, name)
        put(os.path.join(d, "f.bin"), size)
        age(d)
        return d


@posix_only
class GateTest(ReclaimCase):
    def test_nothing_happens_at_or_above_warn(self):
        d = self.stale("old")
        self.assertEqual([], self.reclaim(free_of=self.high))
        self.assertEqual([], self.reclaim(free_of=lambda path: 100.0))  # exactly warn is not below it
        self.assertEqual([], self.reclaim(free_of=lambda path: None))  # an unreadable disk is not guessed at
        self.assertTrue(os.path.isdir(d))

    def test_below_warn_deletes_a_stale_folder_logs_its_size_and_totals(self):
        d = self.stale("old", 5000)
        fresh = os.path.join(self.tmproot, "fresh")
        put(os.path.join(fresh, "f"))
        acts = self.reclaim()
        self.assertFalse(os.path.exists(d))
        self.assertTrue(os.path.isdir(fresh))  # changed within the age limit
        self.assertIn(f"deleted {d} (", self.detail())  # small entries: one detail-file line, one summary action
        self.assertTrue(any("deleted 1 temp entry" in a["detail"] and "every one is listed in" in a["detail"] for a in acts), acts)
        self.assertTrue(acts[-1]["detail"].startswith("freed "), acts[-1])

    def test_a_disk_lifted_above_warn_stops_further_deletion(self):
        c, d = self.stale("c", 3000), self.stale("d", 1000)
        near = lambda path: 100.0 - 2000 / disk_reclaim.GIB  # 2000 bytes under warn: the largest deletion lifts it
        self.reclaim(free_of=near)
        self.assertEqual((False, True), (os.path.exists(c), os.path.exists(d)))


class SurveyDeferralTest(ReclaimCase):
    def test_the_worktree_survey_waits_while_load_is_above_the_admit_limit_and_says_why(self):
        ceiling = self.m.placements["wsl"].admit.load_per_core * (os.cpu_count() or 1)
        with mock.patch.object(heal, "_reclaim_worktrees") as survey:
            acts = self.reclaim(load1=ceiling + 1)
            survey.assert_not_called()
            self.assertTrue(any(a["action"] == "skipped" and "worktree survey deferred" in a["detail"] and "admit load limit" in a["detail"]
                                for a in acts), acts)
            survey.return_value = []
            self.reclaim(load1=ceiling - 1)
            survey.assert_called_once()


@posix_only
class TempHoldersTest(ReclaimCase):

    def hold(self, **kw):
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], **kw)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return p

    def test_a_folder_that_is_a_live_process_cwd_is_kept(self):
        held, free = self.stale("held"), self.stale("free")
        self.hold(cwd=held)
        acts = self.reclaim()
        self.assertTrue(os.path.isdir(held))
        self.assertFalse(os.path.exists(free))
        self.assertTrue(any("held by a live process" in a["detail"] for a in acts))

    def test_a_folder_with_a_file_open_in_a_live_process_is_kept(self):
        held = self.stale("openfile")
        with open(os.path.join(held, "f.bin"), "rb") as fh:
            self.hold(stdin=fh)
        self.reclaim()
        self.assertTrue(os.path.isdir(held))

    def test_a_folder_named_on_a_live_command_line_is_kept(self):
        held = self.stale("named")
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", held])
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        self.reclaim()
        self.assertTrue(os.path.isdir(held))

    def test_other_users_files_sockets_and_checkouts_are_kept(self):
        mine, sock, repo = self.stale("mine"), self.stale("sock"), self.stale("repo")
        import socket
        s = socket.socket(socket.AF_UNIX)
        self.addCleanup(s.close)
        s.bind(os.path.join(sock, "ipc"))
        age(sock)
        os.makedirs(os.path.join(repo, ".git"))
        age(repo)
        stale, kept = disk_reclaim.stale_temp(self.tmproot, 1.0, time.time() + 10 * 86400, uid=os.getuid() + 1,
                                              holders=self.clean_holders())
        self.assertEqual(([], {"another user's": 3}), (stale, kept))
        self.reclaim()
        self.assertEqual((False, True, True), (os.path.exists(mine), os.path.isdir(sock), os.path.isdir(repo)))

    def test_a_live_claude_session_keeps_its_project_folder(self):
        root = os.path.join(self.tmproot, "claude-1000")
        live, dead = os.path.join(root, "-live-project"), os.path.join(root, "-dead-project")
        for d in (live, dead):
            put(os.path.join(d, "t.out"))
            age(d)
        age(root)
        holders = self.clean_holders()
        holders.claude_cwds.append("/live/project")
        self.reclaim(holders=holders)
        self.assertEqual((True, False, True), (os.path.isdir(live), os.path.exists(dead), os.path.isdir(root)))


@posix_only
class RoundTwoTempTest(ReclaimCase):
    def blind_holders(self):
        proc = os.path.join(self.base, "fakeproc")
        os.makedirs(os.path.join(proc, "4242"), exist_ok=True)
        Path(proc, "4242", "cmdline").write_bytes(b"sudo\0make\0")  # cmdline readable, cwd/exe/fd/maps are not there
        os.makedirs(os.path.join(proc, "7"), exist_ok=True)
        Path(proc, "7", "cmdline").write_bytes(b"")  # a kernel thread: no command line, never blind
        h = disk_reclaim.Holders(proc)
        self.assertEqual(["4242"], h.blind)
        return h

    def test_with_a_blind_process_a_tree_idle_over_24h_goes_and_a_newer_one_stays(self):
        old, recent = self.stale("idle-2d"), self.stale("idle-12h")
        # ctime is real and cannot be set, so the clock moves 2 days on and "12 h idle" is a tree changed at +36 h
        age(recent, time.time() + 36 * 3600)
        # temp_age_hours is 1 here: without a blind process both would be stale
        acts = self.reclaim(holders=self.blind_holders(), now=time.time() + 2 * 86400)
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.isdir(recent))
        self.assertTrue(any("could not be read" in a["detail"] for a in acts), acts)

    def test_a_missing_process_list_still_keeps_everything(self):
        d = self.stale("old")
        self.reclaim(holders=disk_reclaim.Holders(os.path.join(self.base, "no-such-proc")))
        self.assertTrue(os.path.isdir(d))

    def test_ctime_counts_as_recent_so_an_extracted_old_tree_stays(self):
        d = self.stale("extracted")  # old mtime, ctime is now
        self.reclaim(now=time.time())
        self.assertTrue(os.path.isdir(d))

    def test_small_entries_are_not_deleted_when_warn_cannot_be_reached_but_big_ones_are(self):
        small = self.stale("small", 1000)
        big = self.stale("big", disk_reclaim.SMALL + 10)
        self.reclaim(free_of=lambda path: 1.0)  # 1 GB free against 100 GB warn: deleting 10 MB cannot reach it
        self.assertEqual((True, False), (os.path.isdir(small), os.path.exists(big)))

    def test_big_deletions_get_their_own_line_small_ones_only_the_summary(self):
        huge = self.stale("huge", 10)
        with mock.patch.object(disk_reclaim, "LOUD", 5):
            acts = self.reclaim(free_of=lambda path: 100.0 - 5 / disk_reclaim.GIB)
        self.assertTrue(any(a["status"] == "fixed" and huge in a["detail"] for a in acts), acts)

    def test_a_junction_or_link_is_never_walked(self):
        target = self.stale("target-elsewhere")
        link = os.path.join(self.tmproot, "link")
        os.symlink(target, link)
        stale, kept = disk_reclaim.stale_temp(self.tmproot, 1.0, time.time() + 10 * 86400, uid=os.getuid(), holders=self.clean_holders())
        self.assertNotIn(link, [s.path for s in stale])

    def test_read_only_files_are_cleared_and_deleted(self):
        d = os.path.join(self.tmproot, "ro")
        f = put(os.path.join(d, "sub", "f"))
        os.chmod(f, 0o444)
        self.assertIsNone(disk_reclaim.delete_entry(d))
        self.assertFalse(os.path.exists(d))

    def test_a_mount_other_than_the_listed_disk_is_not_that_disk(self):
        disks = (DiskFact("t", self.base, 100.0, 1.0),)
        p = os.path.join(self.tmproot, "x")
        os.makedirs(p)
        self.assertEqual("t", disk_reclaim.disk_of("wsl", p, disks).name)
        real = os.stat
        fake = lambda path, *a, **k: type("S", (), {"st_dev": 99})() if str(path) == p else real(path, *a, **k)
        with mock.patch("os.stat", fake):
            self.assertIsNone(disk_reclaim.disk_of("wsl", p, disks))

    def test_windows_temp_is_only_the_current_users_own_profile_temp(self):
        env = {"USERPROFILE": "C:\\Users\\me", "TEMP": "C:\\Users\\me\\AppData\\Local\\Temp"}
        self.assertTrue(disk_reclaim.windows_own_temp(env).lower().endswith("local\\temp"))
        self.assertIsNone(disk_reclaim.windows_own_temp({**env, "TEMP": "C:\\Windows\\Temp"}))
        self.assertIsNone(disk_reclaim.windows_own_temp({**env, "TEMP": "C:\\Users\\other\\AppData\\Local\\Temp"}))
        self.assertIsNone(disk_reclaim.windows_own_temp({"TEMP": "C:\\Users\\me\\Temp"}))

    def test_windows_temp_is_report_only(self):
        d = self.stale("old")
        with mock.patch("os.name", "nt"), mock.patch("stile.heal.paths_for", heal.paths_for):
            acts = self.reclaim(windows_lines=[])
        self.assertTrue(os.path.isdir(d))
        self.assertTrue(any("report-only" in a["detail"] and a["status"] == "would" for a in acts), acts)


@posix_only
class DryRunTest(ReclaimCase):
    def test_dry_run_deletes_nothing_and_says_what_it_would(self):
        d = self.stale("old", disk_reclaim.SMALL + 10)
        for i, n in enumerate(("a", "b", "c")):
            put(os.path.join(self.cache, f"{n}.bin"), 600_000)
            os.utime(os.path.join(self.cache, f"{n}.bin"), (OLD + i, OLD + i))
        wt = worktrees.new_worktree(self.m, "wsl", "r", "feat", start=None, path=None, detach=None).path
        before = sorted(os.listdir(self.cache)), os.path.isdir(wt)
        run = lambda argv, t=60.0, env=None: Proc(0, "", "")
        acts = self.caches(dry=True, run=run) + self.reclaim(dry=True, free_of=lambda path: 99.9, run=run)
        self.assertTrue(os.path.isdir(d))
        self.assertEqual(before, (sorted(os.listdir(self.cache)), os.path.isdir(wt)))
        self.assertTrue(all(a["status"] in ("would", "info") for a in acts), acts)
        text = "\n".join(a["detail"] for a in acts)
        for needle in (wt, "sccache units", "would free"):
            self.assertIn(needle, text)
        self.assertIn(f"would delete {d} (", self.detail())


@posix_only
class SccacheGuardTest(ReclaimCase):
    def setUp(self):
        super().setUp()
        for i, n in enumerate("abc"):
            f = put(os.path.join(self.cache, "a", f"{n}.bin"), 600_000)
            os.utime(f, (OLD + i, OLD + i))
        self.calls = []
        self.busy = []  # successive answers of the process list; the last repeats
        self.start_code = 0
        self.patch = mock.patch("stile.doctor_hosts._sccache_exes", lambda p, env: ["sccache"])
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def run_(self, argv, timeout_s=60.0, env=None):
        if argv[0] == "ps":
            self.calls.append("ps")
            busy = self.busy.pop(0) if len(self.busy) > 1 else (self.busy[0] if self.busy else False)
            return Proc(0, "cargo cargo build\n" if busy else "", "")
        self.calls.append(argv[1])
        if argv[1:] == ["--version"]:
            return Proc(0, "sccache 0.20.1\n", "")
        if argv[1:] == ["--show-stats"]:
            if self.start_code and "--start-server" in self.calls:  # the server really is down after a failed start
                return Proc(1, "", "no server")
            return Proc(0, f'Cache location  Local disk: "{self.cache}"\nMax cache size  1 MiB\n', "")
        if argv[1] == "--start-server":
            return Proc(self.start_code, "", "boom" if self.start_code else "")
        return Proc(0, "", "")

    def files(self):
        return sorted(os.listdir(os.path.join(self.cache, "a")))

    def test_an_admit_lease_defers_the_trim(self):
        from stile import admit
        d = admit._admit_dir("wsl")
        os.makedirs(d, exist_ok=True)
        with mock.patch("stile.admit.read_leases", lambda *a, **k: ([object()], [])):
            acts = self.caches(run=self.run_)
        self.assertEqual(["a.bin", "b.bin", "c.bin"], self.files())
        self.assertNotIn("--stop-server", self.calls)
        self.assertTrue(any("admit lease" in a["detail"] for a in acts), acts)

    def test_a_build_that_appears_after_the_stop_gets_its_server_back_and_nothing_is_deleted(self):
        self.busy = [False, False, True]
        acts = self.caches(run=self.run_)
        self.assertEqual(["a.bin", "b.bin", "c.bin"], self.files())
        self.assertLess(self.calls.index("--stop-server"), self.calls.index("--start-server"))
        self.assertTrue(any("appeared after the server was stopped" in a["detail"] for a in acts), acts)

    def test_no_sccache_executable_means_no_eviction(self):
        with mock.patch("stile.doctor_hosts._sccache_exes", lambda p, env: []):
            acts = self.caches(run=self.run_)
        self.assertEqual(["a.bin", "b.bin", "c.bin"], self.files())
        self.assertTrue(any("not found" in a["detail"] for a in acts), acts)

    def test_a_failed_server_start_is_reported_failed_loudly(self):
        self.start_code = 1
        acts = self.caches(run=self.run_)
        self.assertEqual(["c.bin"], self.files())
        self.assertTrue(any(a["status"] == "failed" and "--start-server exits 1" in a["detail"] for a in acts), acts)


@posix_only
class SccacheTrimTest(ReclaimCase):
    def test_trims_oldest_entries_to_the_cap_with_the_server_stopped_then_started(self):
        for i, n in enumerate("abc"):
            f = put(os.path.join(self.cache, "a", f"{n}.bin"), 600_000)
            os.utime(f, (OLD + i, OLD + i))
        calls = []

        def run(argv, timeout_s=60.0, env=None):
            calls.append(argv[1:] if argv[0].endswith("sccache") else argv[:1])
            if argv[1:] == ["--version"]:
                return Proc(0, "sccache 0.20.1\n", "")
            if argv[1:] == ["--show-stats"]:
                return Proc(0, f'Cache location  Local disk: "{self.cache}"\nMax cache size  1 MiB\n', "")
            return Proc(0, "", "")
        with mock.patch("stile.doctor_hosts._sccache_exes", lambda p, env: ["sccache"]):
            acts = self.caches(run=run)
        self.assertEqual(["c.bin"], sorted(os.listdir(os.path.join(self.cache, "a"))))
        self.assertLess(calls.index(["--stop-server"]), calls.index(["--start-server"]))
        self.assertTrue(any(a["status"] == "fixed" and "down to the 1M cap" in a["detail"] for a in acts), acts)

    def test_builds_running_defer_the_trim(self):
        put(os.path.join(self.cache, "a.bin"), 1_500_000)

        def run(argv, timeout_s=60.0, env=None):
            if argv[0] == "ps":
                return Proc(0, "cargo cargo build\n", "")
            return Proc(0, "", "")
        acts = self.caches(run=run)
        self.assertTrue(os.path.exists(os.path.join(self.cache, "a.bin")))
        self.assertTrue(any("deferred: sccache tools running" in a["detail"] for a in acts), acts)


@posix_only
class WorktreeReclaimTest(ReclaimCase):
    def new(self, branch):
        return worktrees.new_worktree(self.m, "wsl", "r", branch, start=None, path=None, detach=None).path

    def test_removal_goes_through_the_remover_unforced_and_a_dirty_worktree_stays(self):
        clean, dirty = self.new("clean"), self.new("dirty")
        Path(dirty, "wip.txt").write_text("work\n")
        seen = []

        def spy(m, p, path, **kw):
            seen.append((path, kw))
            return worktrees.remove_worktree(m, p, path, **kw)
        acts = self.reclaim(remover=spy, now=time.time() + 100)
        self.assertEqual([(clean, {"force": False})], seen)
        self.assertFalse(os.path.exists(clean))
        self.assertTrue(os.path.isdir(dirty))
        self.assertTrue(any(a["status"] == "fixed" and clean in a["detail"] and "GB" in a["detail"] for a in acts))
        self.assertIn("clean", git("branch", "--list", "clean", cwd=self.wsl))  # the branch stays, only the folder goes

    def test_the_verdict_refusing_at_removal_time_keeps_the_worktree(self):
        wt = self.new("racy")

        def refuse(m, p, path, **kw):
            raise worktree_state.RemovalRefused(worktree_state.Verdict(False, (worktree_state.Blocker("busy", "held", False),)))
        acts = self.reclaim(remover=refuse, now=time.time() + 100)
        self.assertTrue(os.path.isdir(wt))
        self.assertTrue(any(a["status"] == "skipped" and "kept worktree" in a["detail"] for a in acts), acts)

    def test_a_recently_used_or_unlanded_worktree_is_left_alone(self):
        fresh = self.new("fresh")
        self.m = dataclasses.replace(self.m, placements={**self.m.placements, "wsl": dataclasses.replace(
            self.m.placements["wsl"], disk_reclaim=DiskReclaimFacts(1.0, 24.0))})
        self.reclaim(now=time.time())  # idle for seconds, the limit is a day
        self.assertTrue(os.path.isdir(fresh))
        ahead = self.new("ahead")
        Path(ahead, "n.txt").write_text("n\n")
        git("add", "n.txt", cwd=ahead)
        git("commit", "-m", "unlanded", cwd=ahead)
        self.m = dataclasses.replace(self.m, placements={**self.m.placements, "wsl": dataclasses.replace(
            self.m.placements["wsl"], disk_reclaim=DiskReclaimFacts(1.0, 0.0))})
        self.reclaim(now=time.time() + 100)
        self.assertTrue(os.path.isdir(ahead))  # its commit is not in the base branch


class PathHelpersTest(unittest.TestCase):
    def test_disk_of_picks_the_longest_root_on_wsl_and_the_drive_on_windows(self):
        disks = (DiskFact("root", "/", 40, 15), DiskFact("work", "/home/you/work", 75, 25))
        self.assertEqual("work", disk_reclaim.disk_of("wsl", "/home/you/work/r/x", disks).name)
        self.assertEqual("root", disk_reclaim.disk_of("wsl", "/tmp/x", disks).name)
        self.assertEqual("root", disk_reclaim.disk_of("wsl", "/home/you/worker", disks).name)
        wd = (DiskFact("d", "D:\\", 150, 25), DiskFact("c", "C:\\", 60, 15))
        self.assertEqual("c", disk_reclaim.disk_of("windows", "c:\\Users\\x\\AppData\\Local\\Temp\\y", wd).name)
        self.assertIsNone(disk_reclaim.disk_of("windows", "E:\\x", wd))

    def test_windows_delete_renames_first_and_a_failed_rename_keeps_the_folder_whole(self):
        with tempfile.TemporaryDirectory() as t:
            d = os.path.join(t, "d")
            put(os.path.join(d, "f"))
            with mock.patch("os.rename", side_effect=PermissionError("in use")):
                why = disk_reclaim.delete_entry(d, windows=True)
            self.assertIn("PermissionError", why)
            self.assertTrue(os.path.exists(os.path.join(d, "f")))
            self.assertIsNone(disk_reclaim.delete_entry(d, windows=True))
            self.assertEqual([], os.listdir(t))

    def test_windows_keeps_what_a_process_command_line_names_or_when_processes_cannot_be_listed(self):
        with tempfile.TemporaryDirectory() as t:
            t = os.path.realpath(t)
            d = os.path.join(t, "d")
            put(os.path.join(d, "f"))
            age(d)
            now = time.time() + 10 * 86400
            go, _ = disk_reclaim.stale_temp(t, 1.0, now, uid=None, windows=True, windows_lines=["C:\\x.exe /other"])
            self.assertEqual([d], [s.path for s in go])
            kept = disk_reclaim.stale_temp(t, 1.0, now, uid=None, windows=True, windows_lines=[f"tool.exe {d}"])[0]
            self.assertEqual([], kept)
            self.assertEqual([], disk_reclaim.stale_temp(t, 1.0, now, uid=None, windows=True, windows_lines=None)[0])


if __name__ == "__main__":
    unittest.main()
