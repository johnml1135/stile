"""Claude update management (issue 130): the settings merge, the prune rule, the daily run and the unit text."""
import json
import os
import posixpath
import subprocess
import tempfile
import unittest

from stile import claudeupdate as cu
from stile import install
from stile.errors import Refused
from tests.test_install import M, win_paths, wsl_paths

WSL, WIN = cu.wanted("wsl"), cu.wanted("windows")
COMPACT = "CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS"


class MergeTest(unittest.TestCase):
    def test_keeps_every_key_and_the_order(self):
        old = json.dumps({"model": "x", "env": {"A": "1"}, "hooks": {"Stop": []}, "z": 1}, indent=2)
        new = cu.with_env(old, WSL)
        doc = json.loads(new)
        self.assertEqual(list(doc), ["model", "env", "hooks", "z"])
        self.assertEqual(doc["env"], {"A": "1", "DISABLE_AUTOUPDATER": "1", COMPACT: "100000"})

    def test_adds_env_at_the_end_when_absent(self):
        doc = json.loads(cu.with_env('{"a": 1, "b": 2}', WSL))
        self.assertEqual(list(doc), ["a", "b", "env"])

    def test_wrong_value_is_replaced_in_place(self):
        doc = json.loads(cu.with_env('{"env": {"DISABLE_AUTOUPDATER": "0", "B": "2"}}', WSL))
        self.assertEqual(doc["env"], {"DISABLE_AUTOUPDATER": "1", "B": "2", COMPACT: "100000"})

    def test_idempotent(self):
        once = cu.with_env('{"a": 1}', WSL)
        self.assertIsNone(cu.with_env(once, WSL))

    def test_bad_json_is_refused(self):
        for bad in ("{nope", "[1]", '{"env": 3}'):
            with self.assertRaises(Refused):
                cu.with_env(bad, WSL)


class FileTest(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.addCleanup(self._t.cleanup)
        self.tmp = os.path.realpath(self._t.name)
        self.paths = wsl_paths(self.tmp)

    def test_missing_config_dir_is_not_created(self):
        changed, _ = cu.converge_file(self.paths.claude_settings[0], WSL, dry=False)
        self.assertFalse(changed)
        self.assertFalse(os.path.exists(os.path.dirname(self.paths.claude_settings[0])))

    def test_write_backs_up_once_per_change_and_second_run_is_silent(self):
        path = self.paths.claude_settings[0]
        os.makedirs(os.path.dirname(path))
        with open(path, "w") as f:
            f.write('{"a": 1}')
        self.assertTrue(cu.converge_file(path, WSL, dry=True)[0])
        self.assertEqual(open(path).read(), '{"a": 1}')  # dry run changed nothing
        self.assertTrue(cu.converge_file(path, WSL, dry=False)[0])
        self.assertEqual(open(path + cu.BACKUP).read(), '{"a": 1}')
        before = os.stat(path).st_mtime_ns
        self.assertFalse(cu.converge_file(path, WSL, dry=False)[0])
        self.assertEqual(os.stat(path).st_mtime_ns, before)
        self.assertEqual(json.loads(open(path).read())["env"]["DISABLE_AUTOUPDATER"], "1")

    def test_step_touches_only_accounts_with_a_dir(self):
        os.makedirs(os.path.dirname(self.paths.claude_settings[1]))
        step = cu.step_settings(M, "wsl", False, self.paths)
        self.assertTrue(step["changed"])
        self.assertTrue(os.path.exists(self.paths.claude_settings[1]))
        self.assertFalse(os.path.exists(self.paths.claude_settings[0]))

    @unittest.skipIf(os.name == "nt", "POSIX modes")
    def test_new_file_and_backup_keep_the_mode(self):
        path = self.paths.claude_settings[0]
        os.makedirs(os.path.dirname(path))
        with open(path, "w") as f:
            f.write('{"a": 1}')
        os.chmod(path, 0o600)
        cu.converge_file(path, WSL, dry=False)
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(path + cu.BACKUP).st_mode & 0o777, 0o600)

    def test_a_write_during_the_merge_is_not_lost(self):
        path = self.paths.claude_settings[0]
        os.makedirs(os.path.dirname(path))
        with open(path, "w") as f:
            f.write('{"a": 1}')
        calls = []

        def racer(p):
            calls.append(p)
            if len(calls) == 1:  # Claude writes between our read and our replace
                with open(p, "w") as f:
                    f.write('{"a": 1, "b": 2}')
        orig, cu._guard_hook = cu._guard_hook, racer
        self.addCleanup(setattr, cu, "_guard_hook", orig)
        self.assertTrue(cu.converge_file(path, WSL, dry=False)[0])
        with open(path) as f:
            doc = json.load(f)
        self.assertEqual((doc["b"], doc["env"]["DISABLE_AUTOUPDATER"]), (2, "1"))

    def test_a_file_that_keeps_changing_is_skipped_with_a_warning(self):
        path = self.paths.claude_settings[0]
        os.makedirs(os.path.dirname(path))
        with open(path, "w") as f:
            f.write("{}")
        n = []

        def racer(p):
            n.append(1)
            with open(p, "w") as f:
                f.write('{"x": %d}' % len(n))
        orig, cu._guard_hook = cu._guard_hook, racer
        self.addCleanup(setattr, cu, "_guard_hook", orig)
        changed, line = cu.converge_file(path, WSL, dry=False)
        self.assertFalse(changed)
        self.assertIn("WARNING", line)
        with open(path) as f:
            self.assertNotIn("env", json.load(f))

    def test_windows_gets_only_the_compact_threshold(self):
        wp = win_paths(self.tmp)
        os.makedirs(os.path.dirname(wp.claude_settings[0]), exist_ok=True)
        with open(wp.claude_settings[0], "w") as f:
            f.write('{"env": {"DISABLE_AUTOUPDATER": "0"}}')
        self.assertTrue(cu.step_settings(M, "windows", False, wp)["changed"])
        with open(wp.claude_settings[0]) as f:
            self.assertEqual(json.load(f)["env"], {"DISABLE_AUTOUPDATER": "0", COMPACT: "100000"})

    def test_check_names_each_wrong_value_and_skips_absent_accounts(self):
        good = json.dumps({"env": WSL})
        updater_only = '{"env": {"DISABLE_AUTOUPDATER": "1"}}'
        wrong = json.dumps({"env": {**WSL, "DISABLE_AUTOUPDATER": "0"}})
        problems, seen = cu.check_settings({"a": None, "b": good, "c": updater_only, "d": wrong}, WSL)
        self.assertEqual(seen, ["b", "c", "d"])
        self.assertEqual(problems, [f"c: env.{COMPACT} is None, want '100000'",
                                    "d: env.DISABLE_AUTOUPDATER is '0', want '1'"])
        self.assertEqual(cu.check_settings({"w": json.dumps({"env": WIN})}, WIN)[0], [])


class PruneTest(unittest.TestCase):
    def test_keeps_current_previous_newer_and_in_use(self):
        names = ["2.1.341", "2.1.345", "2.1.346", "2.1.347", "2.1.348"]
        keep, doomed = cu.plan_prune(names, "2.1.347", {"2.1.341"})
        self.assertEqual(keep, ["2.1.341", "2.1.346", "2.1.347", "2.1.348"])
        self.assertEqual(doomed, ["2.1.345"])

    def test_numeric_order_not_text_order(self):
        keep, doomed = cu.plan_prune(["2.1.9", "2.1.10", "2.1.100"], "2.1.100", set())
        self.assertEqual((keep, doomed), (["2.1.10", "2.1.100"], ["2.1.9"]))

    def test_a_non_version_name_is_never_pruned_and_never_crashes(self):
        keep, doomed = cu.plan_prune(["2.1.x", "2.1.346", "2.1.347", "2.1.345", "x.partial"], "2.1.347", set())
        self.assertEqual(doomed, ["2.1.345"])
        self.assertIn("2.1.x", keep)
        self.assertIn("x.partial", keep)

    def test_staleness_thresholds(self):
        day = 86400
        st = lambda ago: cu.staleness(json.dumps({"last_success": 10 * day - ago * day}), 10 * day)[0]
        self.assertEqual((st(1), st(3.5), st(8)), ("ok", "warn", "fail"))
        self.assertEqual(cu.staleness(None, 5)[0], "warn")
        self.assertEqual(cu.staleness("{bad", 5)[0], "warn")

    def test_unknown_current_deletes_nothing(self):
        self.assertEqual(cu.plan_prune(["1", "2"], None, set())[1], [])
        self.assertEqual(cu.plan_prune(["1", "2"], "9", set())[1], [])


@unittest.skipIf(os.name == "nt", "WSL-only: /proc, symlinks and flock")
class FsTest(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.addCleanup(self._t.cleanup)
        self.tmp = os.path.realpath(self._t.name)
        self.paths = wsl_paths(self.tmp)
        self.versions = os.path.join(self.paths.home, ".local", "share", "claude", "versions")
        os.makedirs(self.versions)
        for v in ("2.1.341", "2.1.345", "2.1.346", "2.1.347"):
            with open(os.path.join(self.versions, v), "wb") as f:
                f.write(b"x" * 10)
        os.makedirs(os.path.join(self.paths.home, ".local", "bin"))
        self.launcher = os.path.join(self.paths.home, ".local", "bin", "claude")
        os.symlink(os.path.join(self.versions, "2.1.347"), self.launcher)
        self.proc = os.path.join(self.tmp, "proc")

    def fake_proc(self, pid, exe=None, maps=()):
        d = os.path.join(self.proc, str(pid))
        os.makedirs(d)
        if exe:
            os.symlink(exe, os.path.join(d, "exe"))
        with open(os.path.join(d, "maps"), "w") as f:
            f.writelines(f"7f00-7f01 r-xp 0 08:01 5 {m}\n" for m in maps)

    def test_in_use_by_exe_and_maps(self):
        self.fake_proc(10, exe=os.path.join(self.versions, "2.1.341"))
        self.fake_proc(11, exe="/usr/bin/bash", maps=[os.path.join(self.versions, "2.1.345") + " (deleted)", "/lib/x.so"])
        self.assertEqual(cu.in_use_versions(self.versions, self.proc), {"2.1.341", "2.1.345"})

    def test_prune_never_deletes_a_version_in_use(self):
        self.fake_proc(10, exe=os.path.join(self.versions, "2.1.341"))
        r = cu.prune(self.versions, self.launcher, self.proc)
        self.assertEqual(r.removed, ["2.1.345"])
        self.assertEqual(r.bytes, 10)
        self.assertEqual(sorted(os.listdir(self.versions)), ["2.1.341", "2.1.346", "2.1.347"])

    def test_a_process_that_appears_after_the_plan_saves_its_version(self):
        real = cu.in_use_versions
        calls = []

        def late(vdir, proc_root="/proc"):
            calls.append(1)
            if len(calls) == 2:  # the recheck before deleting 2.1.341: a process just started on it
                self.fake_proc(99, exe=os.path.join(self.versions, "2.1.341"))
            return real(vdir, proc_root)
        cu.in_use_versions = late
        self.addCleanup(setattr, cu, "in_use_versions", real)
        r = cu.prune(self.versions, self.launcher, self.proc)
        self.assertIn("2.1.341", r.skipped)
        self.assertTrue(os.path.exists(os.path.join(self.versions, "2.1.341")))

    def test_launcher_outside_versions_deletes_nothing(self):
        os.remove(self.launcher)
        with open(self.launcher, "w") as f:
            f.write("x")
        self.assertEqual(cu.prune(self.versions, self.launcher, self.proc).removed, [])

    def test_run_update_prunes_and_writes_metrics_and_counter(self):
        os.makedirs(cu.textfile.dir_for(self.paths.state))
        calls = []

        def fake(argv, **kw):
            calls.append((argv, kw["env"]))
            return subprocess.CompletedProcess(argv, 0, "up to date\n", "")
        os.environ["DISABLE_AUTOUPDATER"] = "1"
        self.addCleanup(os.environ.pop, "DISABLE_AUTOUPDATER", None)
        out = cu.run_update(self.paths, run=fake, now=lambda: 1000.0, proc_root=self.proc)
        argv, env = calls[0]
        self.assertEqual(argv, [self.launcher, "update"])
        self.assertNotIn("DISABLE_AUTOUPDATER", env)
        self.assertEqual(env["CLAUDE_CONFIG_DIR"], os.path.join(self.paths.state, "claude-update-config"))
        self.assertEqual((out["version"], out["removed"], out["freed_bytes"]), ("2.1.347", ["2.1.341", "2.1.345"], 20))
        prom = open(os.path.join(cu.textfile.dir_for(self.paths.state), "stile_claude_update.prom")).read()
        self.assertIn("stile_claude_update_last_success_timestamp_seconds 1000", prom)
        self.assertIn('stile_claude_version_info{version="2.1.347"} 1', prom)
        self.assertIn("stile_claude_versions_pruned_bytes_total 20", prom)
        self.assertEqual(cu.run_update(self.paths, run=fake, now=lambda: 2000.0, proc_root=self.proc)["removed"], [])
        self.assertIn("stile_claude_versions_pruned_bytes_total 20", open(os.path.join(
            cu.textfile.dir_for(self.paths.state), "stile_claude_update.prom")).read())

    def test_failed_update_prunes_nothing(self):
        def fake(argv, **kw):
            return subprocess.CompletedProcess(argv, 1, "", "boom")
        with self.assertRaises(Refused):
            cu.run_update(self.paths, run=fake, proc_root=self.proc)
        self.assertEqual(len(os.listdir(self.versions)), 4)


class DoctorTest(unittest.TestCase):
    def test_d_l19_fails_after_seven_days(self):
        from types import SimpleNamespace
        from stile import doctor_hosts
        state = posixpath.join("/h", ".local", "state", "stile", "claude-update.json")
        for ago, want in ((1, "ok"), (4, "warn"), (9, "fail")):
            files = {state: json.dumps({"last_success": 100 * 86400 - ago * 86400}).encode()}
            ctx = SimpleNamespace(env={"HOME": "/h"}, read_file=files.get, now=lambda: 100 * 86400)
            self.assertEqual(doctor_hosts.check_dl19(M, "wsl", ctx).status, want)


    def test_d_w14_checks_the_threshold_and_not_the_updater(self):
        from types import SimpleNamespace
        from stile import doctor_hosts
        for env, want in ((WIN, "ok"), ({}, "fail")):
            text = json.dumps({"env": env}).encode()
            ctx = SimpleNamespace(env={"USERPROFILE": "/h", "LOCALAPPDATA": "/h/l", "APPDATA": "/h/a"}, read_file=lambda _: text)
            got = doctor_hosts.check_dw14(M, "windows", ctx)
            self.assertEqual(got.status, want)
            self.assertIn("#131" if want == "ok" else COMPACT, got.summary)


class UnitTest(unittest.TestCase):
    def test_declared_on_wsl_only_and_rendered(self):
        paths = wsl_paths("/t")
        got = {u.name: u for u in install.builtin_units(M, "wsl", paths) if u.name.startswith("stile-claude-update")}
        svc, timer = got["stile-claude-update.service"], got["stile-claude-update.timer"]
        self.assertIn("Slice=stile-background.slice", svc.text)
        self.assertIn("Nice=19", svc.text)
        self.assertIn("IOSchedulingClass=idle", svc.text)
        self.assertIn(f"ExecStart={paths.bin}/stile claude update --json", svc.text)
        self.assertNotIn("@@", svc.text)
        self.assertFalse(svc.enabled)
        self.assertTrue(timer.enabled)
        for line in ("OnCalendar=daily", "Persistent=true", "RandomizedDelaySec=1h"):
            self.assertIn(line, timer.text)
        win = install.builtin_units(M, "windows", paths)
        self.assertFalse([u for u in win if "claude-update" in u.name])


if __name__ == "__main__":
    unittest.main()
