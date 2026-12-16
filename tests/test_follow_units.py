"""follow-main as declared machine state: doctor D-F1..D-F5, heal_follow_main and the profile line, all against fakes."""
import json
import os
import subprocess
import tempfile
import unittest

from unittest import mock

from stile import doctor, follow, heal
from stile.doctor import Proc
from stile.paths import paths_for
from tests.fixtures import machine_from_raw, min_raw, posix_only
from tests.test_doctor_repo import NOW, Fake, ok, one

UNIT = "stile-follow-main@r.service"
MAIN = "a" * 40
OLD = "b" * 40


def machine(follow_main=True):
    raw = min_raw()
    if follow_main:
        raw["repos"][0]["follow_main"] = {"command": ["true"]}
    return machine_from_raw(raw)


def status_file(home="/h"):
    return follow.status_file(paths_for("wsl", {"HOME": home}), "r")


def status(**kw):
    return json.dumps(dict({"state": "idle", "last_result": f"ok: seeded {MAIN[:12]}", "last_seeded_sha": MAIN}, **kw)).encode()


def answers(enabled=True, active="active", gh=True, main=MAIN, moved=NOW - 7200, **extra):
    a = {f"--user is-enabled {UNIT}": ok("enabled\n") if enabled else Proc(1, "disabled\n", ""),
         f"--user is-active {UNIT}": Proc(0 if active == "active" else 3, active + "\n", ""),
         "auth status": ok() if gh else Proc(1, "", "You are not logged into any GitHub hosts. Run gh auth login"),
         "rev-parse --verify --quiet refs/heads/main^{commit}": ok(main + "\n"),
         "log -g -1 --format=%ct refs/heads/main": ok(f"{int(moved)}\n")}
    a.update(extra)
    return a


WT = "/home/you/work/r.worktrees/seed-main"


def run(id, fake, m=None):
    return doctor.run_checks(m or machine(), "wsl", fake.ctx(env={"HOME": "/h"}), {id})


def fake(files=None, dirs=None, **kw):
    files = {status_file(): status(), WT: b"", WT + "/.stile-keep": b"", **(files or {})}
    return Fake(answers=answers(**kw), files=files)


class DoctorTest(unittest.TestCase):
    def test_all_ok(self):
        f = fake()
        for id in ("D-F1", "D-F2", "D-F3", "D-F4", "D-F5"):
            self.assertEqual(one(run(id, f), id).status, "ok", id)

    def test_repo_without_follow_main_has_no_checks(self):
        for id in ("D-F1", "D-F2", "D-F3", "D-F4", "D-F5"):
            self.assertEqual(run(id, fake(), machine(follow_main=False)), [])

    def test_f1_disabled_inactive_failed_and_restarting(self):
        r = one(run("D-F1", fake(enabled=False)), "D-F1")
        self.assertEqual(r.status, "fail")
        self.assertIn("stile install", r.fix)
        self.assertEqual(one(run("D-F1", fake(active="inactive")), "D-F1").status, "fail")
        self.assertEqual(one(run("D-F1", fake(active="failed")), "D-F1").status, "fail")
        self.assertEqual(one(run("D-F1", fake(active="activating")), "D-F1").status, "warn")

    def test_f1_between_rounds_is_ok_but_a_failed_result_is_not(self):
        show = f"--user show {UNIT} -p SubState -p Result"
        between = one(run("D-F1", fake(active="activating", **{show: ok("SubState=auto-restart\nResult=success\n")})), "D-F1")
        self.assertEqual(between.status, "ok")
        self.assertIn("between rounds", between.summary)
        for props in ("SubState=auto-restart\nResult=exit-code\n", "SubState=start\nResult=success\n"):
            self.assertEqual(one(run("D-F1", fake(active="activating", **{show: ok(props)})), "D-F1").status, "warn")

    def test_f2_failed_missing_and_deferred(self):
        bad = status(state="failed", last_result="failed: boom", last_error="boom")
        r = one(run("D-F2", fake({status_file(): bad})), "D-F2")
        self.assertEqual(r.status, "fail")
        self.assertIn("boom", r.summary)
        self.assertEqual(one(run("D-F2", fake({status_file(): None})), "D-F2").status, "warn")
        self.assertEqual(one(run("D-F2", fake({status_file(): status(last_result="deferred: wait")})), "D-F2").status, "warn")

    def test_f3_skipped_tip_stays_ok_after_the_idle_round_overwrites_last_result(self):
        skipped = status(last_seeded_sha=OLD, skipped_sha=MAIN, skipped_base=OLD, last_result="idle: the tip did not move before the wait timed out")
        self.assertEqual(one(run("D-F3", fake({status_file(): skipped})), "D-F3").status, "ok")
        other_base = status(last_seeded_sha=OLD, skipped_sha=MAIN, skipped_base="c" * 40)
        self.assertEqual(one(run("D-F3", fake({status_file(): other_base})), "D-F3").status, "fail")

    def test_f3_seed_at_main_young_move_and_old_move(self):
        stale = status(last_seeded_sha=OLD)
        self.assertEqual(one(run("D-F3", fake({status_file(): stale})), "D-F3").status, "fail")
        self.assertEqual(one(run("D-F3", fake({status_file(): stale}, moved=NOW - 600)), "D-F3").status, "warn")
        self.assertEqual(one(run("D-F3", fake({status_file(): stale}, moved=NOW - 1801)), "D-F3").status, "fail")
        never = one(run("D-F3", fake({status_file(): None})), "D-F3")
        self.assertEqual(never.status, "fail")
        self.assertIn("never seeded", never.summary)
        self.assertEqual(one(run("D-F3", Fake(answers=answers(**{"rev-parse --verify --quiet refs/heads/main^{commit}": Proc(1, "", "")}), files={status_file(): status()})), "D-F3").status, "unknown")

    def test_f4_gh_auth(self):
        r = one(run("D-F4", fake(gh=False)), "D-F4")
        self.assertEqual(r.status, "fail")
        self.assertIn("gh auth login", r.fix)

    def test_f5_wants_every_configured_marker(self):
        import dataclasses
        from stile.machine import LaneFacts
        m = dataclasses.replace(machine(), lanes=LaneFacts(keep_markers=(".example-keep",)))
        r = one(run("D-F5", fake(), m), "D-F5")  # the fixture has .stile-keep only
        self.assertEqual(r.status, "fail")
        self.assertIn(".example-keep", r.summary)
        self.assertNotIn(".stile-keep,", r.summary)
        r = one(run("D-F5", fake(files={WT + "/.example-keep": b""}), m), "D-F5")
        self.assertEqual(r.status, "ok")

    def test_f5_worktree_and_marker(self):
        f = Fake(answers=answers(), files={status_file(): status(), WT: b""})
        r = one(run("D-F5", f), "D-F5")
        self.assertEqual(r.status, "fail")
        self.assertIn("keep", r.summary)
        r = one(run("D-F5", Fake(answers=answers(), files={status_file(): status()})), "D-F5")
        self.assertEqual(r.status, "fail")
        self.assertIn("stile heal", r.fix)


class FakeSystemd:
    """systemctl --user for one instance; records calls, never runs anything."""

    def __init__(self, enabled=True, active="active", restart_works=True):
        self.enabled, self.active, self.restart_works = enabled, active, restart_works
        self.calls = []

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        verb = argv[2] if argv[:2] == ["systemctl", "--user"] else argv[1]
        rc, out = 0, ""
        if verb == "is-enabled":
            rc = 0 if self.enabled else 1
        elif verb == "is-active":
            out, rc = self.active + "\n", 0 if self.active == "active" else 3
        elif verb == "restart":
            if self.restart_works:
                self.active = "active"
            else:
                rc = 1
        elif verb == "enable":
            self.enabled, self.active = True, "active"
        elif verb in ("list-unit-files", "list-units"):
            out = f"{UNIT} enabled\n" if self.enabled else ""
        return subprocess.CompletedProcess(argv, rc, out, "boom" if rc else "")

    def verbs(self):
        return [c[2] for c in self.calls if c[:2] == ["systemctl", "--user"]]


@posix_only
class HealTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = os.path.realpath(self._tmp.name)
        self.home = os.path.join(self.tmp, "home")
        self.env = {"HOME": self.home}
        self.m = machine()
        self.seed = os.path.join(self.tmp, "work", "r.worktrees", "seed-main")
        patcher = mock.patch("stile.worktrees._worktree_root", lambda m, p, repo: os.path.dirname(self.seed))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.paths = paths_for("wsl", self.env)

    def template(self):
        path = os.path.join(self.home, ".config", "systemd", "user", "stile-follow-main@.service")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write("x")

    def with_seed(self, **st):
        os.makedirs(self.seed)
        follow.write_status(self.paths, "r", dict({"state": "idle", "last_tip": MAIN}, **st))

    def heal(self, sd, dry=False):
        return heal.heal_follow_main(self.m, "wsl", dry, run=sd, env=self.env)

    def test_healthy_unit_is_left_alone(self):
        self.template()
        self.with_seed()
        sd = FakeSystemd()
        self.assertEqual(self.heal(sd), [])
        self.assertNotIn("restart", sd.verbs())
        self.assertNotIn("enable", sd.verbs())

    def test_no_follow_main_repo_touches_nothing(self):
        sd = FakeSystemd()
        self.assertEqual(heal.heal_follow_main(machine(follow_main=False), "wsl", False, run=sd, env=self.env), [])
        self.assertEqual(sd.calls, [])

    def test_missing_template_installs_and_enables_once(self):
        self.with_seed()
        sd = FakeSystemd(enabled=False, active="inactive")
        acts = self.heal(sd)
        self.assertEqual([a["status"] for a in acts], ["fixed"])
        enabled = [c[-1] for c in sd.calls if "enable" in c]  # the declared timers the units step brings up with it
        self.assertEqual(enabled, ["stile-agents-adopt.timer", "stile-claude-update.timer", "stile-worktree-cleanup.timer"])
        self.assertTrue(os.path.exists(os.path.join(self.home, ".config/systemd/user/stile-follow-main@.service")))

    def test_failed_unit_is_reset_and_restarted_once(self):
        self.template()
        self.with_seed()
        sd = FakeSystemd(active="failed")
        acts = self.heal(sd)
        self.assertEqual([(a["kind"], a["status"]) for a in acts], [("follow-main", "fixed")])
        self.assertEqual((sd.verbs().count("reset-failed"), sd.verbs().count("restart")), (1, 1))

    def test_restart_that_does_not_help_is_reported(self):
        self.template()
        self.with_seed()
        acts = self.heal(FakeSystemd(active="failed", restart_works=False))
        self.assertEqual([a["status"] for a in acts], ["failed"])

    def test_dry_run_changes_nothing(self):
        self.with_seed()
        sd = FakeSystemd(enabled=False, active="inactive")
        acts = self.heal(sd, dry=True)
        self.assertEqual([a["status"] for a in acts], ["would"])
        self.assertFalse({"enable", "restart", "reset-failed", "daemon-reload"} & set(sd.verbs()))

    def test_missing_seed_asks_follow_main_to_create_it_and_deletes_nothing(self):
        self.template()
        follow.write_status(self.paths, "r", {"state": "idle", "last_tip": MAIN, "last_seeded_sha": MAIN})
        sd = FakeSystemd()
        acts = self.heal(sd)
        self.assertEqual([a["status"] for a in acts], ["fixed"])
        self.assertIn("restart", sd.verbs())
        self.assertTrue(follow.read_status(self.paths, "r")["pending_tip"])
        self.assertFalse(os.path.exists(self.seed))  # heal itself never creates or removes it

    def test_missing_seed_during_a_round_is_left_to_it(self):
        self.template()
        follow.write_status(self.paths, "r", {"state": "building"})
        sd = FakeSystemd()
        self.assertEqual(self.heal(sd), [])
        self.assertNotIn("restart", sd.verbs())

    def test_heal_adds_a_missing_seed_marker_and_d_f5_turns_ok(self):
        self.with_seed()
        marker = os.path.join(self.seed, ".stile-keep")
        other = os.path.join(self.seed, "keep-me.txt")
        with open(other, "w") as f:
            f.write("x")
        with mock.patch("stile.follow.ignore_markers"):
            dry = heal.heal_seed_markers(self.m, "wsl", True)
            self.assertEqual([(a["kind"], a["status"]) for a in dry], [("seed-marker", "would")])
            self.assertFalse(os.path.exists(marker))
            acts = heal.heal_seed_markers(self.m, "wsl", False)
            self.assertEqual([(a["kind"], a["status"]) for a in acts], [("seed-marker", "fixed")])
            self.assertTrue(os.path.exists(marker))
            self.assertTrue(os.path.exists(other))
            self.assertEqual(heal.heal_seed_markers(self.m, "wsl", False), [])  # one act per file, then nothing
        files = {status_file(): status(), self.seed: b"", **{p: b"" for p in (marker,) if os.path.exists(p)}}
        self.assertEqual(one(run("D-F5", Fake(answers=answers(), files=files)), "D-F5").status, "ok")

    def test_heal_leaves_a_missing_seed_alone_and_adds_every_listed_marker(self):
        self.assertEqual(heal.heal_seed_markers(self.m, "wsl", False), [])
        self.assertFalse(os.path.exists(self.seed))
        raw = min_raw()
        raw["repos"][0]["follow_main"] = {"command": ["true"]}
        raw["lanes"] = {"keep_markers": [".example-keep"]}
        m = machine_from_raw(raw)
        self.with_seed()
        with mock.patch("stile.follow.ignore_markers"):
            acts = heal.heal_seed_markers(m, "wsl", False)
        self.assertEqual(len(acts), 2)
        self.assertEqual(sorted(a["detail"].split()[1].rstrip(":").rsplit("/", 1)[1] for a in acts), [".example-keep", ".stile-keep"])

    def test_existing_seed_is_never_removed(self):
        self.template()
        self.with_seed()
        self.heal(FakeSystemd(active="failed"))
        self.assertTrue(os.path.isdir(self.seed))


class ProfileLineTest(unittest.TestCase):
    def test_one_line_names_the_opt_outs(self):
        from stile import profile
        text = profile.f_landing_lines(machine(), "wsl", None)
        line = next(ln for ln in text.splitlines() if "restore a build seed automatically" in ln)
        self.assertIn("R_BUILD_SEED=0", line)
        self.assertEqual(line.count("\n"), 0)

    def test_no_line_without_follow_main(self):
        from stile import profile
        self.assertNotIn("build seed", profile.f_landing_lines(machine(follow_main=False), "wsl", None))


PAUSED = status_file().replace(".json", ".paused")


class PauseTest(unittest.TestCase):
    @posix_only  # the fake files are keyed by POSIX paths; paths_for("wsl") joins with the host os.path
    def test_doctor_reports_a_pause_as_one_warn_with_reason_and_resume(self):
        f = fake({PAUSED: json.dumps({"reason": "freeing CPU"}).encode()}, enabled=False, active="inactive", gh=False)
        got = {id: run(id, f) for id in ("D-F1", "D-F2", "D-F3", "D-F4", "D-F5")}
        self.assertEqual([r for id, rs in got.items() if id != "D-F1" for r in rs], [])
        r = one(got["D-F1"], "D-F1")
        self.assertEqual(r.status, "warn")
        self.assertIn("freeing CPU", r.summary)
        self.assertEqual(r.fix, "stile follow-main resume r")

    @posix_only  # the fake files are keyed by POSIX paths; paths_for("wsl") joins with the host os.path
    def test_unreadable_marker_still_pauses(self):
        self.assertEqual(one(run("D-F1", fake({PAUSED: b"?"}, enabled=False)), "D-F1").status, "warn")

    @posix_only  # heal.heal_follow_main calls os.getuid()
    def test_install_and_heal_leave_a_paused_unit_alone(self):
        from stile import install
        from tests.test_install import FakeRun
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = os.path.join(tmp.name, "home")
        paths = paths_for("wsl", {"HOME": home})
        marker = os.path.join(paths.state, "follow-main", "r.paused")
        os.makedirs(os.path.dirname(marker))
        with open(marker, "w") as f:
            json.dump({"reason": "x"}, f)
        fr = FakeRun()
        step = install.step_follow_main(machine(), "wsl", False, paths, fr)
        self.assertNotIn("enable", [c[2] for c in fr.calls if c[:2] == ["systemctl", "--user"]])
        self.assertIn("paused", step["detail"])
        sd = FakeSystemd(enabled=False, active="inactive")
        self.assertEqual(heal.heal_follow_main(machine(), "wsl", False, run=sd, env={"HOME": home}), [])
        self.assertFalse({"enable", "restart", "reset-failed"} & set(sd.verbs()))

    def cmd(self, installed=True, fail=()):
        """(env, paths, marker, calls, call): follow._pause_resume against a fake systemctl that can fail."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = {"HOME": os.path.join(tmp.name, "home")}
        paths = paths_for("wsl", env)
        if installed:
            from stile import followunits
            d = followunits.unit_dir(paths.home)
            os.makedirs(d)
            open(os.path.join(d, followunits.TEMPLATE), "w").close()
        calls = []

        def ran(argv, t):
            calls.append(argv)
            bad = any(f in argv for f in fail)
            return subprocess.CompletedProcess(argv, 1 if bad else 0, "", "boom" if bad else "")

        args = lambda *a, reason="": type("A", (), {"repo": a[0], "name": a[1] if len(a) > 1 else None, "reason": reason})()

        def call(*a, **kw):
            with mock.patch("stile.follow._run", ran):
                return follow._pause_resume(machine(), "wsl", paths, args(*a, **kw))
        return paths, os.path.join(paths.state, "follow-main", "r.paused"), calls, call

    def test_pause_disables_so_a_reboot_does_not_restart_it_and_resume_enables(self):
        paths, marker, calls, call = self.cmd()
        out = call("pause", "r", reason="why")
        self.assertEqual(json.load(open(marker))["reason"], "why")
        self.assertIn("resume r", out["text"])
        self.assertEqual(calls[-1], ["systemctl", "--user", "disable", "--now", UNIT])
        call("resume", "r")
        self.assertFalse(os.path.exists(marker))
        self.assertEqual(calls[-1], ["systemctl", "--user", "enable", "--now", UNIT])
        call("resume", "r")  # idempotent

    def test_resume_keeps_the_marker_when_enable_fails(self):
        paths, marker, calls, call = self.cmd(fail=("enable",))
        call("pause", "r")
        with self.assertRaises(follow.Refused):
            call("resume", "r")
        self.assertTrue(os.path.exists(marker))

    def test_never_installed_pause_only_writes_the_marker_and_resume_defers_to_install(self):
        paths, marker, calls, call = self.cmd(installed=False, fail=("disable", "enable", "stop"))
        call("pause", "r")
        self.assertTrue(os.path.exists(marker))
        self.assertEqual(calls, [])
        out = call("resume", "r")
        self.assertFalse(os.path.exists(marker))
        self.assertIn("install", out["text"])
        self.assertEqual(calls, [])

    def test_usage_and_refusals(self):
        paths, marker, calls, call = self.cmd()
        with self.assertRaises(follow.Usage):
            call("pause")
        with self.assertRaises(follow.Refused):
            follow._pause_resume(machine(follow_main=False), "wsl", paths, type("A", (), {"repo": "pause", "name": "r", "reason": ""})())

    def test_a_paused_round_does_no_work(self):
        paths, marker, calls, call = self.cmd()
        call("pause", "r")
        boom = mock.Mock(side_effect=AssertionError("ran something"))
        d = follow.Deps(run=boom, sleep=boom, refresh=boom)
        res = follow.run_round(machine(), "wsl", machine().repo("r"), paths, now=True, d=d)
        self.assertEqual(res, {"ok": True, "result": "paused"})
        boom.assert_not_called()
        self.assertFalse(os.path.exists(follow.status_file(paths, "r")))

    @posix_only  # same: POSIX-keyed fake files
    def test_an_unreadable_marker_is_paused_for_doctor_install_and_heal(self):
        from stile import install
        from tests.test_install import FakeRun
        # doctor: the marker exists but read_file gives None
        f = fake(enabled=False, active="inactive")
        f.dirs[PAUSED] = []
        r = one(run("D-F1", f), "D-F1")
        self.assertEqual(r.status, "warn")
        self.assertIn("cannot be read", r.summary)
        # install and heal: the marker is a directory (open() fails)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = os.path.join(tmp.name, "home")
        paths = paths_for("wsl", {"HOME": home})
        os.makedirs(os.path.join(paths.state, "follow-main", "r.paused"))
        fr = FakeRun()
        step = install.step_follow_main(machine(), "wsl", False, paths, fr)
        self.assertNotIn("enable", [c[2] for c in fr.calls if c[:2] == ["systemctl", "--user"]])
        self.assertIn("paused", step["detail"])
        sd = FakeSystemd(enabled=False, active="inactive")
        self.assertEqual(heal.heal_follow_main(machine(), "wsl", False, run=sd, env={"HOME": home}), [])
        self.assertFalse({"enable", "restart", "reset-failed"} & set(sd.verbs()))


class InFlightTest(unittest.TestCase):
    STALE = {"last_seeded_sha": OLD}

    def f3(self, **st):
        return one(run("D-F3", fake({status_file(): status(**self.STALE, **st)})), "D-F3")

    def test_round_in_flight_warns_even_past_the_grace(self):
        for state in ("syncing", "admitting", "building", "deferred"):
            r = self.f3(state=state, updated=NOW - 600)
            self.assertEqual(r.status, "warn", state)
            self.assertIn(state, r.summary)
            self.assertIn("10 min", r.summary)

    def test_round_in_flight_past_the_cap_fails(self):
        r = self.f3(state="building", updated=NOW - 2 * 3600 - 60)
        self.assertEqual(r.status, "fail")
        self.assertIn("building", r.summary)

    def test_idle_and_stale_fails_and_idle_and_current_is_ok(self):
        self.assertEqual(self.f3(state="idle").status, "fail")
        self.assertEqual(one(run("D-F3", fake()), "D-F3").status, "ok")

    def test_unknown_move_time_warns_not_fails(self):
        a = answers(**{"log -g -1 --format=%ct refs/heads/main": Proc(1, "", "")})
        f = Fake(answers=a, files={status_file(): status(**self.STALE)})
        self.assertEqual(one(run("D-F3", f), "D-F3").status, "warn")

    def test_unknown_move_time_fails_once_idle_and_stale_over_6_hours(self):
        a = answers(**{"log -g -1 --format=%ct refs/heads/main": Proc(1, "", "")})
        for age, want in ((3600, "warn"), (6 * 3600 + 60, "fail")):
            f = Fake(answers=a, files={status_file(): status(**self.STALE, updated=NOW - age)})
            self.assertEqual(one(run("D-F3", f), "D-F3").status, want, age)
