"""Scratch cleanup (stile/scratch.py, docs/scratch.md): one test per reason a folder is kept, and the deletion itself.
Everything, /proc and the mount table included, is a fake under a temp dir."""
import dataclasses
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from stile import gitx, heal, scratch
from stile.errors import MachineError
from stile.machine import ScratchFacts, load
from tests.fixtures import git, machine_from_raw, min_raw

HOUR = 3600
SID = "11111111-2222-3333-4444-555555555555"


class RepositoryTest(unittest.TestCase):
    """Exercise the git decisions on both hosts, even where the /proc survey is unavailable."""
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        m = load(str(Path(__file__).parent / "data" / "machine.toml"))
        self.run_checks = scratch._Run(m, "wsl", time.time(), str(root), "", "")._repo_reason
        self.repo = root / "repo"
        git("init", "-b", "main", str(self.repo), cwd=root)
        (self.repo / "a").write_text("a\n")
        git("add", "a", cwd=self.repo)
        git("commit", "-m", "one", cwd=self.repo)
        git("update-ref", "refs/remotes/origin/main", "HEAD", cwd=self.repo)

    def reason(self):
        return self.run_checks(str(self.repo))

    def test_clean_staged_deletion_and_untracked_replacement(self):
        self.assertIsNone(self.reason())
        git("rm", "a", cwd=self.repo)
        self.assertIsNone(self.reason())
        (self.repo / "a").write_text("mine")
        self.assertIn("untracked", self.reason())

    def test_unchecked_entries_and_index_lock(self):
        git("update-index", "--assume-unchanged", "a", cwd=self.repo)
        (self.repo / "a").write_text("hidden")
        self.assertIn("unchecked", self.reason())
        (self.repo / ".git" / "index.lock").touch()
        self.assertIn("locks", self.reason())

    def test_changes_stash_and_detached_commit(self):
        (self.repo / "a").write_text("edited\n")
        self.assertIn("modified", self.reason())
        git("stash", "push", cwd=self.repo)
        self.assertIn("stash", self.reason())
        git("stash", "pop", cwd=self.repo)
        git("checkout", "--detach", cwd=self.repo)
        git("commit", "-am", "detached", cwd=self.repo)
        self.assertIn("local-only", self.reason())

    def test_an_unstaged_deletion_does_not_refresh_the_index(self):
        index = self.repo / ".git" / "index"
        (self.repo / "a").unlink()
        before = index.stat().st_mtime_ns
        self.assertIsNone(self.reason())
        self.assertEqual(index.stat().st_mtime_ns, before)

    def test_failure_warning_timeout_and_unmerged_deletions_are_not_clean(self):
        for result in (gitx.GitResult((), 1, "", "", False), gitx.GitResult((), 0, "", "warning", False),
                       gitx.GitResult((), 0, "", "", True), gitx.GitResult((), 0, "DD a\0", "", False)):
            with self.subTest(result=result), mock.patch.object(gitx, "run_git", return_value=result):
                self.assertIsNotNone(self.reason())


@unittest.skipUnless(sys.platform.startswith("linux"), "scratch cleanup is WSL only: it reads /proc")
class ScratchCase(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = Path(d.name).resolve()
        self.tmp, self.home, self.proc = self.root / "tmp", self.root / "home", self.root / "proc"
        self.mounts = self.root / "mounts"
        self.base = self.tmp / f"claude-{os.getuid()}" / "s"
        self.config = self.home / ".claude"
        for x in (self.base, self.config / "sessions", self.proc):
            x.mkdir(parents=True)
        self.mounts.write_text("none / ext4 rw 0 0\n")
        self.folder = self.make("123456789012")
        self.now = time.time() + 49 * HOUR
        env = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "", "HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        self.facts()

    def facts(self, **kw):
        m = machine_from_raw(min_raw())
        wsl = dataclasses.replace(m.placements["wsl"], scratch=ScratchFacts(**kw), git=shutil.which("git"))
        self.m = dataclasses.replace(m, placements={**m.placements, "wsl": wsl})

    def make(self, name):
        d = self.base / name
        (d / "scratchpad").mkdir(parents=True)
        (d / "scratchpad" / "note.txt").write_text("x\n")
        return d

    def kw(self):
        return {"now": self.now, "tmp": str(self.tmp), "home": str(self.home), "proc": str(self.proc),
                "mounts": str(self.mounts)}

    def sweep(self, dry=False):
        return scratch.sweep(self.m, "wsl", dry=dry, **self.kw())

    def kept(self, reason):
        """The sweep leaves the folder, and the listing says why."""
        self.assertEqual(self.sweep(), [])
        self.assertTrue(self.folder.is_dir())
        [f] = [f for f in scratch.survey(self.m, "wsl", **self.kw()) if f.path == str(self.folder)]
        self.assertIn(reason, f.kept)

    def during_second_look(self, act):
        """Run `act(folder)` between the first look and the second."""
        real = scratch._Run.fresh

        def fresh(run):
            act(self.folder)
            return real(run)

        return mock.patch.object(scratch._Run, "fresh", fresh)

    def deleted(self):
        [(status, text)] = self.sweep()
        self.assertEqual(status, "fixed", text)
        self.assertFalse(os.path.lexists(self.folder))
        return text

    def process(self, pid, argv=("sleep",), cwd=None, ticks=500):
        d = self.proc / str(pid)
        (d / "fd").mkdir(parents=True)
        (d / "comm").write_text(argv[0] + "\n")
        (d / "cmdline").write_bytes(b"".join(a.encode() + b"\0" for a in argv))
        (d / "stat").write_text(f"{pid} (x) S " + " ".join(["0"] * 18) + f" {ticks} 0\n")
        os.symlink(cwd or self.root, d / "cwd")
        return d

    def session(self, pid=77, sid=SID, ticks="500", config=None):
        config = config or self.config
        (config / "sessions").mkdir(parents=True, exist_ok=True)
        (config / "sessions" / f"{pid}.json").write_text(json.dumps({"pid": pid, "sessionId": sid, "procStart": ticks}))

    def transcript(self, record, sid=SID, config=None):
        d = (config or self.config) / "projects" / "-x"
        d.mkdir(parents=True, exist_ok=True)
        with open(d / f"{sid}.jsonl", "a") as f:
            f.write(json.dumps(record, separators=(",", ":")) + "\n")

    def environment(self, folder):
        return {"type": "attachment", "attachment": {"type": "environment",
                                                     "snapshot": {"scratchpadDirectory": f"{folder}/scratchpad"}}}

    def unreadable(self, d):
        d.chmod(0)
        self.addCleanup(d.chmod, 0o700)
        if os.access(d, os.R_OK):
            self.skipTest("running as root")

    def repo(self, name="repo", pushed=False):
        d = self.folder / "scratchpad" / name
        git("init", "-b", "main", str(d), cwd=self.root)
        (d / "a").write_text("a\n")
        git("add", "a", cwd=d)
        git("commit", "-m", "one", cwd=d)
        if pushed:
            origin = self.root / f"{name}-origin.git"
            git("init", "--bare", "-b", "main", str(origin), cwd=self.root)
            git("remote", "add", "origin", str(origin), cwd=d)
            git("push", "origin", "main", cwd=d)
        return d


class DeleteTest(ScratchCase):
    def test_a_quiet_folder_of_no_running_session_is_deleted_with_its_size(self):
        ro = self.folder / "scratchpad" / "ro"
        ro.mkdir()
        (ro / "f").write_text("x")
        ro.chmod(0o500)
        self.assertIn(" MB, unchanged 49 h", self.deleted())

    def test_a_symlink_inside_is_removed_and_not_followed(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "precious").write_text("p")
        os.symlink(outside, self.folder / "scratchpad" / "link")
        self.deleted()
        self.assertEqual((outside / "precious").read_text(), "p")

    def test_dry_run_and_report_only_delete_nothing(self):
        self.assertEqual(self.sweep(dry=True)[0][0], "would")
        self.facts(report_only=True)
        [(status, text)] = self.sweep()
        self.assertEqual(status, "would")
        self.assertIn("report-only", text)
        self.assertTrue(self.folder.is_dir())

    def test_without_the_opt_in_and_on_windows_nothing_happens(self):
        self.assertEqual(scratch.sweep(self.m, "windows", dry=False, **self.kw()), [])
        wsl = dataclasses.replace(self.m.placements["wsl"], scratch=None)
        self.m = dataclasses.replace(self.m, placements={**self.m.placements, "wsl": wsl})
        self.assertEqual(self.sweep(), [])
        self.assertEqual(scratch.survey(self.m, "wsl", **self.kw()), [])

    def test_heal_records_the_deletion(self):
        [act] = heal.heal_scratch(self.m, "wsl", False, **self.kw())
        self.assertEqual((act["kind"], act["status"]), ("scratch", "fixed"))

    def test_listing_says_when_it_will_go(self):
        self.now = time.time() + 30 * HOUR
        self.assertEqual(self.sweep(), [])
        folders = scratch.survey(self.m, "wsl", **self.kw())
        self.assertIn("will be deleted at ", scratch.lines(folders, self.m.placements["wsl"].scratch, self.now)[0])

    def test_the_command_lists_and_deletes_nothing(self):
        with mock.patch.multiple(scratch, TMP=str(self.tmp), PROC=str(self.proc), MOUNTS=str(self.mounts)), \
                mock.patch("stile.confine.confined", return_value=None), \
                mock.patch("time.time", return_value=self.now):
            out = scratch.cmd_scratch(self.m, "wsl", None)
        self.assertIn(f"{self.folder} ", out["text"])
        self.assertIn("will be deleted at the next heal", out["text"])
        self.assertTrue(self.folder.is_dir())

    def test_a_folder_under_list_after_is_not_listed(self):
        self.now = time.time() + 2 * HOUR
        self.assertEqual(scratch.survey(self.m, "wsl", **self.kw()), [])

    def test_a_dead_or_reused_pid_is_no_running_session(self):
        self.session()
        self.transcript(self.environment(self.folder))
        self.process(77, ticks=999)  # another process now has the pid
        self.deleted()


class KeptTest(ScratchCase):
    def test_other_names_symlinks_and_files_are_never_touched(self):
        shutil.rmtree(self.folder)
        other = self.make("12345")
        outside = self.root / "outside"
        outside.mkdir()
        os.symlink(outside, self.folder)
        (self.base / "210987654321").write_text("x")
        self.assertEqual(self.sweep(), [])
        self.assertTrue(other.is_dir() and outside.is_dir() and self.folder.is_symlink())

    def test_a_folder_of_another_user(self):
        with mock.patch("os.getuid", return_value=os.getuid() + 1), \
                mock.patch("stile.scratch.base_dir", return_value=str(self.base)):
            self.assertEqual(self.sweep(), [])
        self.assertTrue(self.folder.is_dir())

    def test_a_base_folder_that_is_a_symlink(self):
        real = self.root / "elsewhere"
        os.rename(self.base, real)
        os.symlink(real, self.base)
        self.assertEqual(self.sweep(), [])
        self.assertTrue((real / "123456789012").is_dir())

    def test_a_running_session(self):
        self.session()
        self.process(77)
        self.transcript(self.environment(self.folder))
        self.kept("its session is running (pid 77)")

    def test_a_session_resumed_under_the_same_id_from_another_config_dir(self):
        other = self.home / ".claude-other"
        self.transcript(self.environment(self.folder))
        self.session(pid=88, config=other)
        self.session(pid=77)  # the ended first process
        self.process(88)
        self.kept("its session is running (pid 88)")

    def test_a_transcript_that_only_mentions_a_folder_in_text(self):
        self.session()
        self.process(77)
        self.transcript(self.environment(self.base / "999999999999"))
        self.transcript({"type": "user", "message": f'"scratchpadDirectory":"{self.folder}/scratchpad"'})
        self.transcript({"type": "user", "toolUseResult": {"scratchpadDirectory": f"{self.folder}/scratchpad"}})
        self.deleted()

    def test_a_live_session_with_no_transcript_keeps_a_folder_no_ended_session_names(self):
        self.session()
        self.process(77)
        self.kept("a live session's folder is unknown")

    def test_a_live_session_whose_transcript_lacks_the_field_does_too(self):
        self.session()
        self.process(77)
        self.transcript({"type": "user", "message": "hello"})
        self.transcript({"type": "user", "toolUseResult": {"scratchpadDirectory": f"{self.folder}/scratchpad"}}, sid="ended")
        self.kept("a live session's folder is unknown")

    def test_a_folder_of_an_ended_session_goes_while_a_live_folder_is_unknown(self):
        self.session()
        self.process(77)
        self.transcript(self.environment(self.folder), sid="ended")
        self.deleted()

    def test_a_session_record_that_cannot_be_read(self):
        (self.config / "sessions" / "77.json").write_text("{")
        self.process(77)
        self.kept("cannot read the session record")

    def test_a_process_with_its_cwd_inside(self):
        self.process(5, cwd=self.folder / "scratchpad")
        self.kept("in use: process 5 (cwd)")

    def test_a_process_with_an_open_file_inside(self):
        d = self.process(5)
        os.symlink(self.folder / "scratchpad" / "note.txt", d / "fd" / "3")
        self.kept("(fd)")

    def test_a_process_that_names_it_on_its_command_line(self):
        self.process(5, argv=("tail", f"{self.folder}/scratchpad/note.txt"))
        self.kept("on its command line")

    def test_processes_that_cannot_be_listed(self):
        self.proc = self.root / "no-proc"
        self.kept("cannot list processes")

    def test_a_recent_change_anywhere_inside(self):
        os.utime(self.folder / "scratchpad", (self.now - HOUR, self.now - HOUR))
        self.assertEqual(self.sweep(), [])
        self.assertTrue(self.folder.is_dir())

    def test_a_keep_file_at_the_top(self):
        (self.folder / "KEEP").write_text("")
        self.kept("KEEP")

    def test_a_keep_file_in_the_scratchpad(self):
        (self.folder / "scratchpad" / "KEEP").write_text("")
        self.kept("KEEP")

    def test_a_mount_under_it(self):
        self.mounts.write_text(f"none {self.folder}/scratchpad/m tmpfs rw 0 0\n")
        self.kept("mounted")

    def test_a_mount_table_that_cannot_be_read(self):
        self.mounts.unlink()
        self.kept("mount table")

    def test_a_folder_that_cannot_be_read(self):
        d = self.folder / "scratchpad" / "closed"
        d.mkdir()
        d.chmod(0)
        self.addCleanup(d.chmod, 0o700)
        if os.access(d, os.R_OK):
            self.skipTest("running as root")
        self.kept("cannot read")

    def test_an_empty_unreadable_overlay_work_folder_is_ignored(self):
        work = self.folder / "scratchpad" / "ov" / "work" / "work"
        work.mkdir(parents=True)
        work.chmod(0)
        self.assertEqual(self.sweep(dry=True)[0][0], "would")
        self.assertEqual(work.stat().st_mode & 0o777, 0)
        self.deleted()

    def test_a_clean_pushed_repo_does_not_keep_the_folder(self):
        self.repo(pushed=True)
        self.deleted()

    def test_a_repo_with_a_local_only_commit_keeps_the_folder(self):
        self.repo()
        self.kept("has local-only commits")
        [folder] = scratch.survey(self.m, "wsl", **self.kw())
        self.assertTrue(folder.manual)

    def test_a_repo_with_untracked_files_keeps_the_folder(self):
        self.repo("clean", pushed=True)
        d = self.repo(pushed=True)
        (d / " ").write_text("keep\n")
        self.kept("has untracked files")

    def test_a_repo_with_a_stash_keeps_the_folder(self):
        d = self.repo(pushed=True)
        (d / "a").write_text("changed\n")
        git("stash", "push", "-m", "keep", cwd=d)
        self.kept("has a stash")

    def test_a_repo_with_modified_files_keeps_the_folder(self):
        d = self.repo(pushed=True)
        (d / "a").write_text("changed\n")
        self.kept("has modified files")

    def test_a_repo_with_only_deleted_files_does_not_keep_the_folder(self):
        d = self.repo(pushed=True)
        (d / "a").unlink()
        self.deleted()

    def test_a_git_file_and_a_bare_repo_anywhere_below_count(self):
        deep = self.folder / "scratchpad" / "a" / "b"
        deep.mkdir(parents=True)
        (deep / ".git").write_text("gitdir: /nowhere\n")
        git("init", "--bare", str(self.folder / "scratchpad" / "bare.git"), cwd=self.root)
        self.kept("holds 2 git repositories")
        [f] = scratch.survey(self.m, "wsl", **self.kw())
        self.assertGreater(f.size, 0)

    def test_a_reason_with_a_name_that_is_not_utf8_can_be_printed(self):
        d = self.folder / "scratchpad" / os.fsdecode(b"x\xff")
        d.mkdir()
        self.unreadable(d)
        folders = scratch.survey(self.m, "wsl", **self.kw())
        "\n".join(scratch.lines(folders, self.m.placements["wsl"].scratch, self.now)).encode("utf-8")
        self.assertIn("cannot read", folders[0].kept)

    def test_a_live_session_whose_newest_transcript_has_no_field(self):
        self.session()
        self.process(77)
        self.transcript(self.environment(self.base / "999999999999"))
        other = self.home / ".claude-other"
        self.transcript({"type": "user", "message": "resumed"}, config=other)
        os.utime(self.config / "projects" / "-x" / f"{SID}.jsonl", (1, 1))
        self.kept("a live session's folder is unknown")

    def test_a_live_session_with_a_transcript_folder_that_cannot_be_listed(self):
        self.session()
        self.process(77)
        self.transcript(self.environment(self.base / "999999999999"))
        other = self.home / ".claude-other"
        (other / "projects").mkdir(parents=True)
        self.unreadable(other / "projects")
        self.kept("a live session's folder is unknown")

    def test_a_config_dir_that_cannot_be_looked_at_keeps_everything(self):
        real = os.stat

        def stat_(path, *a, **kw):
            if str(path) == str(self.config):
                raise PermissionError(13, "Permission denied")
            return real(path, *a, **kw)

        with mock.patch("os.stat", stat_):
            self.kept("cannot look at")

    def test_a_folder_not_due_gets_no_checks_in_the_sweep(self):
        self.now = time.time() + 30 * HOUR
        with mock.patch.object(scratch._Run, "_refusal", side_effect=AssertionError("checked")):
            self.assertEqual(self.sweep(), [])


class SecondLookTest(ScratchCase):
    def stays(self):
        self.assertEqual(self.sweep(), [])
        self.assertTrue((self.folder / "scratchpad" / "note.txt").is_file())

    def test_a_keep_file_made_meanwhile(self):
        with self.during_second_look(lambda d: (d / "KEEP").write_text("")):
            self.stays()

    def test_a_file_written_meanwhile(self):
        def write(d):
            (d / "new").write_text("n")
            os.utime(d / "new", (self.now, self.now))
        with self.during_second_look(write):
            self.stays()

    def test_a_process_that_moved_in_meanwhile(self):
        with self.during_second_look(lambda d: self.process(5, cwd=d / "scratchpad")):
            self.stays()

    def test_a_session_that_starts_meanwhile(self):
        def start(d):
            self.session()
            self.process(77)
            self.transcript(self.environment(d))
        with self.during_second_look(start):
            self.stays()

    def test_a_folder_that_vanishes_is_no_failure(self):
        with self.during_second_look(shutil.rmtree):
            self.assertEqual(self.sweep(), [])

    def test_a_folder_another_pass_deletes_during_the_deletion_is_no_failure(self):
        def raced(path):
            shutil.rmtree(path)
            raise FileNotFoundError(path)

        self.assertEqual(scratch.sweep(self.m, "wsl", dry=False, delete=raced, **self.kw()), [])

    def test_a_deletion_that_fails_part_way_is_reported(self):
        def refuse(path):
            raise PermissionError(13, "no")

        [(status, text)] = scratch.sweep(self.m, "wsl", dry=False, delete=refuse, **self.kw())
        self.assertEqual(status, "failed", text)
        self.assertTrue(self.folder.is_dir())

    def test_a_folder_that_cannot_be_judged_is_listed_as_kept(self):
        with mock.patch.object(scratch._Run, "assess", side_effect=PermissionError(13, "no")):
            folders = scratch.survey(self.m, "wsl", **self.kw())
        [line] = scratch.lines(folders, self.m.placements["wsl"].scratch, self.now)
        self.assertIn(": kept: cannot be judged", line)

    def test_one_folders_error_keeps_only_it_and_each_deletion_is_logged_at_once(self):
        bad, last = self.make("223456789012"), self.make("323456789012")
        real, logged = scratch._Run.assess, []
        log = self.home / ".local" / "state" / "stile" / "heal" / "heal.jsonl"

        def assess(run, path, *a, **kw):
            if path == str(bad):
                logged.append(log.read_text())
                raise RuntimeError("boom")
            return real(run, path, *a, **kw)

        with mock.patch.object(scratch._Run, "assess", assess):
            acts = heal.heal_scratch(self.m, "wsl", False, **self.kw())
        self.assertEqual([a["status"] for a in acts], ["fixed", "failed", "fixed"])
        self.assertIn(f"deleted {self.folder}", logged[0])
        self.assertTrue(bad.is_dir())
        self.assertFalse(last.exists())
        heal.record("wsl", acts, self.now)
        self.assertEqual(log.read_text().count(f"deleted {self.folder}"), 1)


class MachineFileTest(unittest.TestCase):
    def test_the_table_is_off_by_default_wsl_only_and_checked(self):
        raw = min_raw()
        self.assertIsNone(machine_from_raw(raw).placements["wsl"].scratch)
        raw["placements"]["wsl"]["scratch"] = {}
        self.assertEqual(machine_from_raw(raw).placements["wsl"].scratch, ScratchFacts(24, 48, False))
        for place, table in (("wsl", {"list_after_hours": 50}), ("wsl", {"delete_after_hours": 0}),
                             ("wsl", {"hours": 1}), ("windows", {})):
            raw = min_raw()
            raw["placements"][place]["scratch"] = table
            with self.assertRaises(MachineError, msg=f"{place} {table}"):
                machine_from_raw(raw)


if __name__ == "__main__":
    unittest.main()
