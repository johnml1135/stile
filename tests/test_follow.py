"""stile wait-main and follow-main with a fake gh and real git in temp dirs."""
import dataclasses
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from stile.machine import LaneFacts
from stile import follow, notice
from stile.errors import Refused
from stile import admit
from stile.machine import DiskFact, FollowMain
from tests.fixtures import git, machine_from_raw, min_raw, two_clones, posix_only

SHA1, SHA2, SHA3 = "1" * 40, "2" * 40, "3" * 40


def cp(out="", err="", code=0):
    return subprocess.CompletedProcess([], code, out, err)


def ok(sha, etag=None):
    return cp(f'HTTP/2.0 200 OK\nEtag: "{etag or sha}"\n\n{sha}', code=0)


NOT_MODIFIED = cp("HTTP/2.0 304 Not Modified\nEtag: \"x\"\n\n", code=1)


class FakeGh:
    """Answers each `gh api` call from a script; `gh auth status` always passes unless auth is set."""

    def __init__(self, answers, auth=True):
        self.answers, self.calls, self.auth = list(answers), [], auth

    def __call__(self, argv, timeout):
        self.calls.append(argv)
        if argv[1:3] == ["auth", "status"]:
            return cp("", "You are not logged into any GitHub hosts. Run gh auth login" if not self.auth else "", 0 if self.auth else 1)
        a = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(a, Exception):
            raise a
        return a


class Clock:
    def __init__(self):
        self.t, self.sleeps = 0.0, []

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s


class WaitMainTest(unittest.TestCase):
    def wait(self, gh, **kw):
        c = Clock()
        logs = []
        kw.setdefault("since", None)
        kw.setdefault("timeout_s", 3600)
        kw.setdefault("interval_s", 30)
        r = follow.wait_for_move(gh, "gh", "o/r", "main", sleep=c.sleep, clock=c, log=logs.append, **kw)
        return r, c, logs

    def test_moves_after_baseline_and_sends_etag(self):
        gh = FakeGh([ok(SHA1, "e1"), NOT_MODIFIED, NOT_MODIFIED, ok(SHA2, "e2")])
        sha, c, _ = self.wait(gh)
        self.assertEqual(sha, SHA2)
        api = [a for a in gh.calls if a[1] == "api"]
        self.assertNotIn("If-None-Match", " ".join(api[0]))
        self.assertIn('If-None-Match: "e1"', api[1])
        self.assertEqual(c.sleeps, [30, 30, 30])

    def test_since_returns_at_once_when_tip_differs(self):
        sha, c, _ = self.wait(FakeGh([ok(SHA2)]), since=SHA1)
        self.assertEqual((sha, c.sleeps), (SHA2, []))

    def test_timeout_returns_none(self):
        sha, c, _ = self.wait(FakeGh([ok(SHA1), NOT_MODIFIED]), timeout_s=100)
        self.assertIsNone(sha)
        self.assertLessEqual(c.t, 100)

    def test_transient_failures_back_off_and_are_logged(self):
        gh = FakeGh([cp("", "dial tcp: lookup api.github.com: no such host", 1), OSError("gone"),
                     cp("HTTP/2.0 502 Bad Gateway\n\nbad", "", 1), ok(SHA1), ok(SHA2)])
        sha, c, logs = self.wait(gh)
        self.assertEqual(sha, SHA2)
        self.assertEqual(c.sleeps[:3], [60, 120, 240])
        self.assertEqual(len([l for l in logs if "transient failure" in l]), 3)

    def test_backoff_is_capped(self):
        gh = FakeGh([cp("", "network down", 1)])
        _, c, _ = self.wait(gh, timeout_s=20000)
        self.assertEqual(max(c.sleeps), follow.BACKOFF_CAP_S)

    def test_unauthenticated_gh_fails_loudly_with_hint(self):
        with self.assertRaises(follow.AuthError) as cm:
            self.wait(FakeGh([ok(SHA1)], auth=False))
        self.assertIn("gh auth login", str(cm.exception))

    def test_401_and_404_are_not_retried(self):
        with self.assertRaises(follow.AuthError):
            self.wait(FakeGh([cp("HTTP/2.0 401 Unauthorized\n\n{}", "", 1)]))
        with self.assertRaises(Refused):
            self.wait(FakeGh([cp("HTTP/2.0 404 Not Found\n\n{}", "", 1)]))


class ConfigTest(unittest.TestCase):
    def test_repo_without_table_is_unaffected_and_table_parses(self):
        raw = min_raw()
        self.assertIsNone(machine_from_raw(raw).repos[0].follow_main)
        raw["repos"][0]["follow_main"] = {"command": ["pwsh", "-File", "./build.ps1"]}
        self.assertEqual(machine_from_raw(raw).repos[0].follow_main, FollowMain("seed-main", ("pwsh", "-File", "./build.ps1"), 4))

    def test_producer_admits_parses_and_must_be_boolean(self):
        raw = min_raw()
        raw["repos"][0]["follow_main"] = {"command": ["x"], "producer_admits": True}
        self.assertTrue(machine_from_raw(raw).repos[0].follow_main.producer_admits)
        raw["repos"][0]["follow_main"] = {"command": ["x"], "producer_admits": "yes"}
        with self.assertRaises(Exception):
            machine_from_raw(raw)

    def test_scheduling_keys_parse_and_are_validated(self):
        raw = min_raw()
        raw["repos"][0]["follow_main"] = {"command": ["x"], "ignore_paths": ["docs/**"], "quiet_seconds": 300, "max_stale_seconds": 1200}
        fm = machine_from_raw(raw).repos[0].follow_main
        self.assertEqual((fm.ignore_paths, fm.quiet_seconds, fm.max_stale_seconds), (("docs/**",), 300, 1200))
        for bad in ({"ignore_paths": ["**"]}, {"ignore_paths": ["*/**"]}, {"ignore_paths": ["*"]}, {"ignore_paths": ["docs/[ab]*"]},
                    {"ignore_paths": ["*.{md,txt}"]}, {"ignore_paths": ["/docs/**"]}, {"ignore_paths": "docs"}, {"quiet_seconds": 300, "max_stale_seconds": 100}, {"quiet_seconds": -1}):
            raw["repos"][0]["follow_main"] = {"command": ["x"], **bad}
            with self.assertRaises(Exception, msg=str(bad)):
                machine_from_raw(raw)

    def test_bad_tables_are_rejected(self):
        for bad in ({}, {"command": []}, {"command": ["x"], "worktree": "../x"}, {"command": ["x"], "jobs": 0},
                    {"command": ["x"], "extra": 1}):
            raw = min_raw()
            raw["repos"][0]["follow_main"] = bad
            with self.assertRaises(Exception, msg=str(bad)):
                machine_from_raw(raw)

    def test_wsl_must_be_listed(self):
        raw = min_raw()
        raw["repos"][0].update(placements=["windows"], follow_main={"command": ["x"]})
        with self.assertRaises(Exception):
            machine_from_raw(raw)


class GlobTest(unittest.TestCase):
    def test_all_ignored_skips_only_when_every_file_matches(self):
        pats = ("docs/**", "*.md", ".github/**")
        self.assertTrue(follow.all_ignored(["docs/a/b.txt", "README.md", ".github/w/x.yml"], pats))
        self.assertFalse(follow.all_ignored(["docs/a.md", "src/x.cs"], pats))  # one build input builds
        self.assertFalse(follow.all_ignored(["src/Help/a.md"], pats))  # *.md stays at the root
        self.assertFalse(follow.all_ignored(["docs/a.md"], ()))  # empty list builds
        self.assertFalse(follow.all_ignored([], pats))
        self.assertTrue(follow.all_ignored(["a/b/c.md", "d.md"], ("**/*.md",)))

    def test_pathspec_corners(self):
        self.assertTrue(follow.all_ignored(["docs/x"], ("docs/**",)))
        self.assertFalse(follow.all_ignored(["docsx/x"], ("docs/**",)))
        self.assertFalse(follow.all_ignored(["docs.txt"], ("docs/**",)))


class DebounceTest(unittest.TestCase):
    def run_debounce(self, moves, quiet, stale, poll=10.0):
        """moves: {clock second: tip} the probe reports from that second on."""
        c = Clock()
        seen = []

        def probe():
            cur = None
            for at, tip in sorted(moves.items()):
                if c.t >= at:
                    cur = tip
            seen.append(c.t)
            return cur
        out = follow.debounce(probe, "t0", quiet_s=quiet, max_stale_s=stale, first_at=0.0, sleep=c.sleep, clock=c,
                              poll_s=poll, log=lambda m: None)
        return out, c.t

    def test_quiet_satisfied_builds_after_quiet_seconds(self):
        self.assertEqual(self.run_debounce({}, 60, 600), ("t0", 60.0))

    def test_zero_quiet_builds_at_once(self):
        self.assertEqual(self.run_debounce({}, 0, 0), ("t0", 0.0))

    def test_a_move_restarts_the_quiet_wait_and_the_latest_tip_is_built(self):
        out, t = self.run_debounce({25: "t1", 70: "t2"}, 60, 1000)
        self.assertEqual(out, "t2")
        self.assertGreaterEqual(t, 70 + 60)  # quiet counted from the last move
        self.assertLess(t, 70 + 60 + 20)

    def test_max_stale_forces_a_build_of_the_latest_tip(self):
        moves = {i * 20: f"t{i}" for i in range(1, 100)}  # never quiet
        out, t = self.run_debounce(moves, 60, 200)
        self.assertEqual(t, 200.0)
        self.assertEqual(out, "t10")

    def test_default_max_stale_is_four_quiet(self):
        moves = {i * 20: f"t{i}" for i in range(1, 100)}
        self.assertEqual(self.run_debounce(moves, 60, 0)[1], 240.0)

    def test_transient_probe_failure_does_not_end_the_wait(self):
        c = Clock()
        out = follow.debounce(lambda: None, "t0", quiet_s=30, max_stale_s=100, first_at=0.0, sleep=c.sleep, clock=c, log=lambda m: None)
        self.assertEqual((out, c.t), ("t0", 30.0))


@posix_only
class RoundTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.win, self.wsl, m = two_clones(self.tmp.name, self)
        repo = dataclasses.replace(m.repos[0], follow_main=FollowMain("seed-main", ("true",), 2))
        self.m = dataclasses.replace(m, repos=(repo,))
        self.repo = repo
        self.paths = follow.paths_for("wsl", {"HOME": os.path.join(self.tmp.name, "home")})
        self.clock = Clock()
        self.builds, self.alerts, self.admit = [], [], [True]
        self.tip = git("rev-parse", "HEAD", cwd=self.win)
        git("checkout", "--detach", cwd=self.win)  # like the real Windows example-app clone: main is not checked out there
        self.other = os.path.join(self.tmp.name, "other")
        git("clone", os.path.join(self.tmp.name, "origin.git"), self.other, cwd=self.tmp.name)
        self.herdr_calls, self.herdr_extra = [], None

    def herdr(self, argv, cwd):
        """A fake `stile run --placement windows`: runs the argv it was given for real, in the Windows clone."""
        self.herdr_calls.append((argv, cwd))
        r = subprocess.run(argv, cwd=self.win, capture_output=True, text=True,
                           env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull})
        return r

    def deps(self, gh=None):
        def build(argv, cwd, env):
            self.builds.append((argv, cwd, env))
            return self.code
        return follow.Deps(run=gh or FakeGh([ok(self.tip)]), sleep=self.clock.sleep, clock=self.clock, log=lambda m: None,
                           admit_verdict=lambda m, p, j: (self.admit.pop(0) if len(self.admit) > 1 else self.admit[0], "busy"),
                           build=build, alert=lambda paths, text: self.alerts.append(text), winrun=self.herdr)

    code = 0

    def land(self, name):
        Path(self.other, name).write_text(name)
        git("add", name, cwd=self.other)
        git("commit", "-m", name, cwd=self.other)
        git("push", "origin", "main", cwd=self.other)
        self.tip = git("rev-parse", "HEAD", cwd=self.other)

    def round(self, **kw):
        return follow.run_round(self.m, "wsl", self.repo, self.paths, now=True, d=kw.pop("d", None) or self.deps(), **kw)

    def with_follow(self, **kw):
        fm = FollowMain("seed-main", ("true",), 2, **kw)
        self.repo = dataclasses.replace(self.repo, follow_main=fm)
        self.m = dataclasses.replace(self.m, repos=(self.repo,))

    def test_producer_env_is_set_with_the_previous_seeded_sha(self):
        self.land("b.txt")
        self.round()
        self.assertEqual(self.builds[0][2]["STILE_SEED_PRODUCER"], "1")
        self.assertEqual(self.builds[0][2]["STILE_SEED_PREV_SHA"], "")
        first = self.tip
        self.land("c.txt")
        self.round()
        self.assertEqual(self.builds[1][2]["STILE_SEED_PREV_SHA"], first)

    def test_now_never_skips(self):
        self.with_follow(ignore_paths=("*.md",))
        self.land("b.txt")
        self.round()
        self.land("NOTES.md")
        self.assertEqual(self.round()["result"], "seeded")

    def test_ignored_only_bump_via_a_waiting_round(self):
        self.with_follow(ignore_paths=("docs/**", "*.md"))
        self.land("b.txt")
        self.round()
        seeded, n = self.tip, len(self.builds)
        os.makedirs(os.path.join(self.other, "docs"))
        self.land("docs/x.txt")
        self.land("NOTES.md")
        res = follow.run_round(self.m, "wsl", self.repo, self.paths, d=self.deps(), timeout_s=60)
        self.assertEqual((res["result"], res["files"], len(self.builds)), ("skipped-ignored", 2, n))
        st = follow.read_status(self.paths, "r")
        self.assertEqual(st["last_seeded_sha"], seeded)
        self.assertEqual(st["last_result"], "skipped: no build input changed (2 files)")
        self.land("src.txt")  # a non-ignored file builds, and the diff spans the skipped commits too
        res = follow.run_round(self.m, "wsl", self.repo, self.paths, d=self.deps(), timeout_s=60)
        self.assertEqual((res["result"], len(self.builds)), ("seeded", n + 1))

    def test_restart_during_the_quiet_wait_still_builds_the_tip(self):
        self.with_follow(quiet_seconds=60, max_stale_seconds=300)
        self.land("b.txt")
        self.round()
        self.land("c.txt")

        class Killed(Exception):
            pass

        def die(s):
            raise Killed()
        d = self.deps()
        d.sleep = die  # the process dies inside debounce
        with self.assertRaises(Killed):
            follow.run_round(self.m, "wsl", self.repo, self.paths, d=d, timeout_s=60)
        st = follow.read_status(self.paths, "r")
        self.assertEqual((st["pending_tip"], st["state"]), (self.tip, "quiet"))
        self.assertNotEqual(st.get("last_tip"), self.tip)
        n = len(self.builds)
        res = follow.run_round(self.m, "wsl", self.repo, self.paths, d=self.deps(), timeout_s=60)  # main did not move again
        self.assertEqual((res["result"], res["sha"], len(self.builds)), ("seeded", self.tip, n + 1))

    def test_skip_is_refused_when_the_seed_is_far_behind(self):
        self.with_follow(ignore_paths=("*.md",))
        self.land("b.txt")
        self.round()
        seeded = self.tip
        for i in range(follow.SEED_SKIP_MAX_COMMITS + 1):
            self.land(f"n{i}.md")
        sha = self.tip
        git("fetch", "origin", cwd=self.wsl)
        git("merge", "--ff-only", "origin/main", cwd=self.wsl)
        self.assertIsNone(follow.ignorable_bump(self.m, "wsl", self.repo, self.repo.follow_main, seeded, sha))
        self.assertEqual(follow.ignorable_bump(self.m, "wsl", self.repo, self.repo.follow_main, seeded, git("rev-parse", "HEAD~1", cwd=self.wsl)), follow.SEED_SKIP_MAX_COMMITS)

    def test_empty_ignore_list_builds(self):
        self.land("b.txt")
        self.round()
        n = len(self.builds)
        self.land("NOTES.md")
        res = follow.run_round(self.m, "wsl", self.repo, self.paths, d=self.deps(), timeout_s=60)
        self.assertEqual((res["result"], len(self.builds)), ("seeded", n + 1))

    def test_a_round_waits_for_quiet_and_builds_the_latest_tip(self):
        self.with_follow(quiet_seconds=60, max_stale_seconds=300)
        self.land("b.txt")
        self.round()
        first = self.tip
        self.land("c.txt")
        mid = self.tip
        self.land("d.txt")
        latest = self.tip
        gh = FakeGh([ok(mid), ok(latest)])  # the wait sees mid; the quiet wait sees latest
        res = follow.run_round(self.m, "wsl", self.repo, self.paths, d=self.deps(gh), timeout_s=60)
        self.assertEqual((res["result"], res["sha"]), ("seeded", latest))
        self.assertGreaterEqual(self.clock.t, 60)
        self.assertNotEqual(first, latest)

    def test_every_configured_keep_marker_is_written_and_ignored(self):
        self.m = dataclasses.replace(self.m, lanes=LaneFacts(keep_markers=(".example-keep",)))
        self.land("b.txt")
        res = self.round()
        wt = res["path"]
        for name in (".stile-keep", ".example-keep"):
            self.assertTrue(os.path.lexists(os.path.join(wt, name)), name)
        self.assertEqual(git("status", "--porcelain", cwd=wt), "")

    def test_creates_worktree_protects_it_and_builds_nice(self):
        self.land("b.txt")
        res = self.round()
        self.assertEqual(res["result"], "seeded")
        wt = res["path"]
        self.assertTrue(wt.endswith("seed-main"))
        self.assertEqual(git("rev-parse", "HEAD", cwd=wt), self.tip)
        self.assertTrue(os.path.lexists(os.path.join(wt, ".stile-keep")))
        self.assertEqual(git("status", "--porcelain", cwd=wt), "")  # the marker is ignored, so a seed can still be saved
        argv, cwd, env = self.builds[0]
        self.assertEqual((argv[0], argv[3], argv[4], argv[-1], cwd), ("nice", "ionice", "-c", "true", wt))
        st = follow.read_status(self.paths, "r")
        self.assertEqual((st["last_seeded_sha"], st["state"]), (self.tip, "idle"))
        self.assertIn("build", st["timings"])
        self.assertIn(self.tip[:12], follow.render_status(st, 0))

    def producer_admits_round(self, code):
        repo = dataclasses.replace(self.repo, follow_main=FollowMain("seed-main", ("true",), 2, True))
        m = dataclasses.replace(self.m, repos=(repo,))
        self.code = code
        self.land("b.txt")
        self.admit = [False]  # follow-main's own admit would say wait; it must not be asked
        return m, repo

    def test_producer_admits_skips_follow_mains_own_admit(self):
        m, repo = self.producer_admits_round(0)
        res = follow.run_round(m, "wsl", repo, self.paths, now=True, d=self.deps())
        self.assertEqual((res["result"], len(self.builds)), ("seeded", 1))

    def test_producer_admits_exit_30_is_deferred_not_failed(self):
        m, repo = self.producer_admits_round(30)
        res = follow.run_round(m, "wsl", repo, self.paths, now=True, d=self.deps())
        self.assertEqual((res["result"], self.alerts), ("deferred", []))
        st = follow.read_status(self.paths, "r")
        self.assertEqual((st["pending_tip"], st["state"] != "failed"), (self.tip, True))
        self.assertTrue(st["last_result"].startswith("deferred"))
        self.assertIsNone(st.get("last_error"))

    def test_producer_admits_other_nonzero_exit_fails(self):
        m, repo = self.producer_admits_round(3)
        with self.assertRaises(Refused):
            follow.run_round(m, "wsl", repo, self.paths, now=True, d=self.deps())
        self.assertEqual(follow.read_status(self.paths, "r")["state"], "failed")

    def test_default_still_asks_admit_and_exit_30_fails(self):
        self.code = 30
        self.land("b.txt")
        with self.assertRaises(Refused):
            self.round()
        self.assertFalse(self.repo.follow_main.producer_admits)

    def test_ci_is_removed_from_the_build_environment(self):
        os.environ["CI"] = "true"
        self.addCleanup(os.environ.pop, "CI", None)
        self.round()
        self.assertNotIn("CI", self.builds[0][2])

    def test_fast_forwards_a_clean_worktree_and_refuses_a_dirty_one(self):
        self.land("b.txt")
        wt = self.round()["path"]
        self.land("c.txt")
        self.round()
        self.assertEqual(git("rev-parse", "HEAD", cwd=wt), self.tip)
        self.land("d.txt")
        Path(wt, "scratch.txt").write_text("mine")
        with self.assertRaises(Refused) as cm:
            self.round()
        self.assertIn("uncommitted", str(cm.exception))
        self.assertNotEqual(git("rev-parse", "HEAD", cwd=wt), self.tip)
        self.assertEqual(len(self.alerts), 1)
        self.assertEqual(follow.read_status(self.paths, "r")["state"], "failed")

    def test_lag_is_rechecked_then_seeds_local_main(self):
        # the gh tip is ahead of anything the windows clone has
        d = self.deps(FakeGh([ok(SHA3)]))
        res = self.round(d=d)
        self.assertEqual(res["result"], "seeded")
        self.assertEqual(res["sha"], git("rev-parse", "main", cwd=self.wsl))
        self.assertEqual(len([s for s in self.clock.sleeps if s == 10]), 6)  # a short wait for the bridge fetch only
        self.assertIn("lags", follow.read_status(self.paths, "r")["lag"])

    def test_failed_build_alerts_once_and_records(self):
        self.code = 3
        for _ in range(2):
            with self.assertRaises(Refused):
                self.round()
        st = follow.read_status(self.paths, "r")
        self.assertIn("build exited 3", st["last_error"])
        self.assertEqual(len(self.alerts), 1)

    def test_next_round_waits_for_a_move_after_failure(self):
        self.code = 3
        with self.assertRaises(Refused):
            self.round()
        gh = FakeGh([ok(self.tip)])
        d = self.deps(gh)
        res = follow.run_round(self.m, "wsl", self.repo, self.paths, timeout_s=60, interval_s=30, d=d)
        self.assertEqual(res["result"], "idle")
        self.assertEqual(len(self.builds), 1)

    def test_first_round_after_a_start_seeds_the_current_tip_without_waiting_for_a_move(self):
        self.land("b.txt")
        res = follow.run_round(self.m, "wsl", self.repo, self.paths, d=self.deps(), timeout_s=60)
        self.assertEqual((res["result"], res["sha"], len(self.builds)), ("seeded", self.tip, 1))
        self.assertEqual(self.clock.sleeps, [])

    def test_restart_with_a_tip_newer_than_the_last_seed_seeds_it_at_once(self):
        first = self.round()["sha"]
        self.land("c.txt")  # main moved while the service was down
        res = follow.run_round(self.m, "wsl", self.repo, self.paths, d=self.deps(), timeout_s=60)
        self.assertEqual((res["result"], res["sha"]), ("seeded", self.tip))
        self.assertNotEqual(first, self.tip)

    def test_restart_at_the_seeded_tip_waits_for_the_next_move(self):
        self.round()
        res = follow.run_round(self.m, "wsl", self.repo, self.paths, d=self.deps(), timeout_s=60)
        self.assertEqual((res["result"], len(self.builds)), ("idle", 1))

    def test_already_seeded_tip_is_not_rebuilt(self):
        self.round()
        gh = FakeGh([ok(SHA3), ok(self.tip)])
        res = follow.run_round(self.m, "wsl", self.repo, self.paths, d=self.deps(gh), timeout_s=60)
        self.assertEqual(res["result"], "already-seeded")
        self.assertEqual(len(self.builds), 1)

    def test_admit_wait_defers_with_backoff_and_builds_only_the_newest_tip(self):
        self.admit = [False, False, True]
        first = self.tip
        self.land("b.txt")
        second = self.tip
        gh = FakeGh([ok(first), ok(second)])
        res = self.round(d=self.deps(gh))
        self.assertEqual(res["result"], "seeded")
        self.assertEqual(len(self.builds), 1)
        self.assertEqual(res["sha"], second)
        self.assertEqual(self.clock.sleeps, [30, 60])

    def test_admit_wait_gives_up_without_alerting_or_building(self):
        self.admit = [False]
        res = self.round()
        self.assertEqual((res["result"], self.builds, self.alerts), ("deferred", [], []))
        st = follow.read_status(self.paths, "r")
        self.assertEqual((st["last_tip"], st["pending_tip"]), (self.tip, self.tip))
        # the next round retries that tip at once instead of waiting for another move
        self.admit = [True]
        res = follow.run_round(self.m, "wsl", self.repo, self.paths, d=self.deps(), timeout_s=60)
        self.assertEqual((res["result"], len(self.builds)), ("seeded", 1))
        self.assertIsNone(follow.read_status(self.paths, "r")["pending_tip"])

    def lease_round(self, load1, code=0, seed_priority=False, mem=40.0, pre=None, disk_free=None, busy=0):
        """A round through the real admission (no injected verdict); returns (result or error, lease files seen during builds)."""
        state = os.path.join(self.tmp.name, "admit-state")
        seen = []
        gh = FakeGh([ok(self.tip)])
        d = self.deps(gh)
        d = dataclasses.replace(d, admit_verdict=None)

        def build(argv, cwd, env):
            seen.append(sorted(os.listdir(state)))
            return code
        d = dataclasses.replace(d, build=build)
        m, repo = self.m, self.repo
        if seed_priority:
            repo = dataclasses.replace(repo, follow_main=dataclasses.replace(repo.follow_main, seed_priority=True))
            m = dataclasses.replace(m, repos=(repo,))
        disks_free = {}
        if disk_free is not None:
            disks_free = {"root": disk_free}
            wsl = dataclasses.replace(m.placements["wsl"], disks=(DiskFact("root", "/", warn_gb=75, block_gb=25),))
            m = dataclasses.replace(m, placements={**m.placements, "wsl": wsl})
        if pre:
            os.makedirs(state, exist_ok=True)
            pre(state)
        reading = admit.AdmitReading(mem_available_gb=mem, mem_total_gb=64.0, load1=load1, cores=8,
                                     disks_free_gb=disks_free, build_jobs=busy, readonly_root=False)
        with mock.patch("stile.admit._admit_dir", return_value=state), mock.patch("stile.admit.gather", return_value=reading):
            try:
                res = follow.run_round(m, "wsl", repo, self.paths, now=True, d=d)
            except Refused as e:
                res = e
        leftover = sorted(n for n in os.listdir(state) if n.endswith(".lease") or n.startswith("lease.")) if os.path.isdir(state) else []
        return res, seen, leftover

    def test_default_admission_leases_for_the_build_and_releases_on_success(self):
        res, seen, leftover = self.lease_round(load1=1.0)
        self.assertEqual(res["result"], "seeded")
        self.assertEqual(seen, [[f"admit.lock", f"lease.{os.getpid()}.json"]])
        self.assertEqual(leftover, [])

    def test_default_admission_releases_the_lease_when_the_build_fails(self):
        res, seen, leftover = self.lease_round(load1=1.0, code=3)
        self.assertIsInstance(res, Refused)
        self.assertEqual(len(seen), 1)
        self.assertEqual(leftover, [])

    def test_seed_priority_parses_defaults_false_and_must_be_boolean(self):
        raw = min_raw()
        raw["repos"][0]["follow_main"] = {"command": ["x"]}
        self.assertFalse(machine_from_raw(raw).repos[0].follow_main.seed_priority)
        raw["repos"][0]["follow_main"] = {"command": ["x"], "seed_priority": True}
        self.assertTrue(machine_from_raw(raw).repos[0].follow_main.seed_priority)
        raw["repos"][0]["follow_main"] = {"command": ["x"], "seed_priority": 1}
        with self.assertRaises(Exception):
            machine_from_raw(raw)

    def test_default_still_defers_at_load_between_1x_and_2x(self):
        res, seen, _ = self.lease_round(load1=30.0)  # cores 8: limit 20, release-blocker ceiling 40
        self.assertEqual((res["result"], seen), ("deferred", []))

    def test_seed_priority_admits_through_the_elevated_path_under_high_load(self):
        res, seen, leftover = self.lease_round(load1=30.0, seed_priority=True)
        self.assertEqual(res["result"], "seeded")
        self.assertEqual(len(seen), 1)
        self.assertIn("seed-priority.r.lease", seen[0])
        self.assertEqual(leftover, [])  # both the lease and the slot are released
        st = follow.read_status(self.paths, "r")
        self.assertTrue(st["admission"].startswith("elevated:"), st)
        self.assertIn(f"follow-main seed r@{self.tip[:9]}", st["admission"])
        self.assertIn("admission", follow.render_status(st, 0))

    def test_seed_priority_skips_only_the_job_cap(self):
        res, seen, _ = self.lease_round(load1=1.0, seed_priority=True, busy=40)
        self.assertEqual(res["result"], "seeded")
        self.assertIn("job cap exempt", follow.read_status(self.paths, "r")["admission"])
        res, seen, _ = self.lease_round(load1=1.0, seed_priority=False, busy=40)
        self.assertEqual((res["result"], seen), ("deferred", []))

    def test_seed_priority_still_refuses_above_2x_load(self):
        res, seen, _ = self.lease_round(load1=41.0, seed_priority=True)
        self.assertEqual((res["result"], seen), ("deferred", []))

    def test_seed_priority_keeps_the_grant_interval(self):
        holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])  # a live holder of our own
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)

        def just_granted(state):  # another holder was granted a start a second ago
            admit.write_lease(state, admit.Lease(pid=holder.pid, start=admit.process_start(holder.pid), jobs=1,
                                                 repo="x", cwd="/", time=time.time() - 1))
        # the round retries against a fake clock but admission reads the wall clock; freeze it so the one-second-old
        # grant cannot age past the 15 s interval while the real git fixtures run
        frozen = time.time()
        with mock.patch("time.time", return_value=frozen):
            res, seen, _ = self.lease_round(load1=30.0, seed_priority=True, pre=just_granted)
        self.assertEqual((res["result"], seen), ("deferred", []))

    def test_seed_priority_respects_the_memory_floor(self):
        res, seen, _ = self.lease_round(load1=30.0, seed_priority=True, mem=6.2)
        self.assertEqual((res["result"], seen), ("deferred", []))

    def test_seed_priority_respects_the_disk_floor(self):
        res, seen, _ = self.lease_round(load1=30.0, seed_priority=True, disk_free=10.0)
        self.assertEqual((res["result"], seen), ("deferred", []))

    def test_seed_slot_is_separate_from_the_real_release_blocker_slot(self):
        import json as _json
        held = {}

        def real_blocker(state):  # a live real release blocker already holds the repo's elevated slot
            held["p"] = os.path.join(state, "release-blocker.r.lease")
            with open(held["p"], "w", encoding="utf-8") as f:
                _json.dump({"pid": os.getpid(), "reason": "example-app#1", "start": time.time()}, f)
        res, seen, _ = self.lease_round(load1=30.0, seed_priority=True, pre=real_blocker)
        self.assertEqual(res["result"], "seeded")  # the seed did not need that slot
        self.assertTrue(os.path.exists(held["p"]))  # and did not take or remove it

    def test_a_held_seed_slot_defers_a_second_seed_and_does_not_block_real_blockers(self):
        import json as _json

        def seed_slot(state):
            with open(os.path.join(state, "seed-priority.r.lease"), "w", encoding="utf-8") as f:
                _json.dump({"pid": os.getpid(), "reason": "x", "start": time.time()}, f)
        res, seen, _ = self.lease_round(load1=30.0, seed_priority=True, pre=seed_slot)
        self.assertEqual((res["result"], seen), ("deferred", []))
        with tempfile.TemporaryDirectory() as state:
            seed_slot(state)
            self.assertTrue(admit.claim_release_lease("wsl", "r", os.getpid(), "real", time.time(), state_dir=state))

    def test_default_admission_takes_no_lease_on_a_deferral(self):
        res, seen, leftover = self.lease_round(load1=99.0)
        self.assertEqual((res["result"], seen, leftover), ("deferred", [], []))

    def test_windows_main_is_fast_forwarded_through_stile_run_before_the_bridge_fetch(self):
        self.land("b.txt")
        res = self.round()
        self.assertEqual(res["sha"], self.tip)
        self.assertEqual(git("rev-parse", "main", cwd=self.win), self.tip)
        argv, cwd = self.herdr_calls[0]
        self.assertEqual((argv, cwd), (["git", "fetch", "origin", "main:main"], self.win))
        self.assertEqual(follow.read_status(self.paths, "r")["windows_ff"], "ok")
        self.assertEqual(self.clock.sleeps, [])

    def test_refused_windows_fast_forward_alerts_and_seeds_windows_main_not_the_tip(self):
        old = git("rev-parse", "main", cwd=self.win)
        git("checkout", "main", cwd=self.win)  # main is checked out there: git refuses to move it
        self.land("b.txt")
        res = self.round()
        self.assertEqual(res["sha"], old)
        self.assertNotEqual(res["sha"], self.tip)
        self.assertEqual(len(self.alerts), 1)
        self.assertIn("did not fast-forward", self.alerts[0])
        st = follow.read_status(self.paths, "r")
        self.assertTrue(st["windows_ff"].startswith("refused"))
        self.assertEqual(st["last_seeded_sha"], old)
        self.assertEqual(self.clock.sleeps, [])  # no chasing the GitHub tip

    def test_non_fast_forward_is_refused_too(self):
        git("checkout", "main", cwd=self.win)
        Path(self.win, "w.txt").write_text("w")
        git("add", "w.txt", cwd=self.win)
        git("commit", "-m", "w", cwd=self.win)
        git("checkout", "--detach", cwd=self.win)
        self.land("b.txt")  # origin has a commit Windows main lacks, Windows main has one origin lacks
        res = self.round()
        self.assertEqual(res["sha"], git("rev-parse", "main", cwd=self.win))
        self.assertEqual(len(self.alerts), 1)

    def test_pr_route_repo_never_runs_on_windows(self):
        self.repo = dataclasses.replace(self.repo, merge="pr")
        self.land("b.txt")
        res = self.round()
        self.assertEqual((self.herdr_calls, res["sha"]), ([], self.tip))

    def test_build_env_has_stile_build_env_dotnet_path_and_no_ci(self):
        env = follow.build_environment(self.m, "wsl", {"CI": "true", "PATH": "/x", "HOME": "/h"}, "/home/u")
        self.assertNotIn("CI", env)
        self.assertEqual(env["DOTNET_ROOT"], "/home/u/.dotnet")
        parts = env["PATH"].split(":")
        self.assertEqual(parts[:2], ["/home/u/.dotnet", "/home/u/.dotnet/tools"])
        self.assertIn("/home/u/.cargo/bin", parts)  # cargo and rustc for a Rust repo's producer
        self.assertIn("/usr/bin", parts)
        self.assertEqual(parts[-1], "/x")
        self.assertEqual(env["HOME"], "/home/u")
        from stile import buildenv
        for k, v in buildenv.build_env(self.m, "wsl")["env"].items():
            self.assertEqual(env[k], v)

    def test_status_reread_after_the_lock_skips_a_sha_another_instance_seeded(self):
        follow.write_status(self.paths, "r", {"repo": "r", "last_tip": SHA1})
        orig = follow.read_status
        calls = []

        def read(paths, name):
            calls.append(1)
            out = orig(paths, name)
            if len(calls) == 2:  # the read right after the lock
                out["last_seeded_sha"] = git("rev-parse", "main", cwd=self.win)
            return out
        with mock.patch.object(follow, "read_status", read):
            res = follow.run_round(self.m, "wsl", self.repo, self.paths, d=self.deps(), timeout_s=60)
        self.assertEqual((res["result"], self.builds), ("already-seeded", []))

    def test_lock_held_skips(self):
        lock = follow.Lock(os.path.join(follow.state_dir(self.paths), "r.lock"))
        self.assertTrue(lock.acquire())
        self.addCleanup(lock.release)
        self.assertEqual(self.round()["result"], "skipped")
        self.assertEqual(self.builds, [])

    def test_repo_without_config_and_windows_are_refused(self):
        plain = dataclasses.replace(self.repo, follow_main=None)
        with self.assertRaises(Refused):
            follow.run_round(self.m, "wsl", plain, self.paths, d=self.deps())
        with self.assertRaises(Refused):
            follow.run_round(self.m, "windows", self.repo, self.paths, d=self.deps())

    def test_alert_never_replaces_a_foreign_notice(self):
        notice.write(self.paths, "something else", 9e12)
        follow.alert(self.paths, "x")
        self.assertEqual(notice.read(self.paths, 0).text, "something else")
        notice.clear(self.paths)
        follow.alert(self.paths, "x")
        self.assertTrue(notice.read(self.paths, 0).text.startswith("follow-main"))

    def test_profile_names_the_seed_worktree(self):
        from stile import profile
        self.assertIn("nobody's working tree", profile.f_landing_lines(self.m, "wsl", None))


if __name__ == "__main__":
    unittest.main()
