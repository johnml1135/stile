"""`stile run --key / --reuse-pass / --detach` and `stile result` (issue 140). Every state dir is a temp dir."""
import contextlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace as N
from unittest import mock

from stile import cli, detached, results, run, runclass
from stile.errors import Refused, Usage
from stile.guard import hook

LINUX = sys.platform.startswith("linux")
ARGV = ["check", "--fast"]


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = os.path.realpath(tmp.name)
        home = mock.patch.dict(os.environ, {n: self.dir for n in ("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA")})
        home.start()
        self.addCleanup(home.stop)
        self.state = os.path.join(self.dir, "run-class")
        self.clock = [1000.0]
        self.ran = []
        self.notes = []
        self.dead = set()

    def start_fn(self, pid):
        return None if pid in self.dead else runclass.process_start(pid)

    def runner(self, code=0, stopped=False):
        def go(rid):
            self.ran.append(rid)
            if rid:
                results.update(self.state, rid, state="finished", exit_code=code, stopped=stopped,
                               reusable=not results.voided(self.state, rid), ended=self.clock[0])
            return code
        return go

    def call(self, code=0, *, key="app:check:1", argv=ARGV, repo="example-app", ttl=3600.0, environ=None, stopped=False,
             **kw):
        kw.setdefault("run", self.runner(code, stopped))
        kw.setdefault("sleep", lambda s: self.fail("waited"))
        return results.keyed(self.state, key=key, argv=argv, repo=repo, top=self.dir, ttl=ttl, environ=environ or {},
                             now=lambda: self.clock[0], start_fn=self.start_fn, note=lambda h, r: self.notes.append(h),
                             warn=lambda s: None, **kw)


class ParseTests(unittest.TestCase):
    def test_keys(self):
        self.assertEqual(results.check_key("app:check:ab12/._=-"), "app:check:ab12/._=-")
        for bad in ("", "a b", "a\n", "x" * 201, "a$b"):
            with self.assertRaises(Usage, msg=bad):
                results.check_key(bad)

    def test_ttl(self):
        self.assertEqual([results.parse_ttl(t) for t in ("90s", "30m", "24h", "7d")], [90, 1800, 86400, 604800])
        for bad in ("8d", "169h", "0s", "24", "h", "-1h"):
            with self.assertRaises(Usage, msg=bad):
                results.parse_ttl(bad)


class ReuseTests(Base):
    def test_a_pass_is_reused_until_the_ttl_ends(self):
        self.assertEqual(self.call()[:2], (0, "run"))
        self.clock[0] += 3599
        self.assertEqual(self.call(5)[:2], (0, "reused"))
        self.clock[0] += 1
        self.assertEqual(self.call(5)[:2], (5, "run"))
        self.assertEqual(len(self.ran), 2)

    def test_changed_argv_repo_or_key_never_matches(self):
        self.call()
        for kw in ({"argv": ["check"]}, {"argv": ["check", "--fast "]}, {"repo": "example-lib"}, {"key": "app:check:2"}):
            self.assertEqual(self.call(**kw)[1], "run", kw)

    def test_a_failure_a_signal_death_or_a_stopped_run_is_never_reused(self):
        for code, stopped, key in ((1, False, "a"), (124, False, "b"), (143, False, "c"), (0, True, "d")):
            self.call(code, key=key, stopped=stopped)
            self.assertEqual(self.call(key=key)[1], "run", (code, stopped))

    def test_a_newer_failure_beats_an_older_pass(self):
        self.call()
        self.clock[0] += 1
        self.call(1, ttl=None)
        self.assertEqual(self.call()[1], "run")

    def test_a_run_whose_end_was_not_recorded_is_not_reused(self):
        self.call(run=lambda rid: 0)
        self.dead.add(os.getpid())
        self.assertEqual(self.call()[1], "run")

    def test_without_reuse_pass_it_always_runs_and_is_recorded(self):
        self.call()
        code, how, rid = self.call(3, ttl=None)
        self.assertEqual((code, how), (3, "run"))
        self.assertEqual(results.load(self.state, rid)["exit_code"], 3)

    def test_ci_and_stile_no_reuse_turn_reuse_off(self):
        self.call()
        for env in ({"CI": "true"}, {"STILE_NO_REUSE": "1"}):
            self.assertEqual(self.call(environ=env)[1], "run", env)
        self.assertEqual(self.call(environ={"CI": ""})[1], "reused")

    def test_a_corrupt_record_means_no_result(self):
        _, _, rid = self.call()
        for text in ("{", "[]", "null", json.dumps({"id": rid, "state": "finished"})):
            with open(results.record_path(self.state, rid), "w") as f:
                f.write(text)
            self.assertIsNone(results.load(self.state, rid), text)
        self.assertEqual(self.call()[1], "run")

    def test_unwritable_state_runs_without_a_record(self):
        with open(self.state, "w"):
            pass
        self.assertEqual(self.call(4), (4, "run", None))


class JoinTests(Base):
    def test_two_starters_at_the_same_moment_start_one_run(self):
        go, release, out = threading.Barrier(2), threading.Event(), []

        def slow(rid):
            self.ran.append(rid)
            release.wait(10)
            results.finish(self.state, rid, 7)
            return 7

        def start():
            go.wait(10)
            out.append(results.keyed(self.state, key="k", argv=ARGV, repo="r", top=self.dir, ttl=60.0, run=slow,
                                     environ={}, note=lambda h, r: release.set(), sleep=lambda s: time.sleep(0.01)))

        threads = [threading.Thread(target=start) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(20)
        self.assertEqual(len(self.ran), 1)
        self.assertEqual(sorted((code, how) for code, how, _ in out), [(7, "joined"), (7, "run")])

    def running(self, pid):
        with results.locked(self.state):
            return results.create(self.state, key="app:check:1", identity=results.identity_of("app:check:1", ARGV, "example-app"),
                                  claimed=True, top=self.dir, detached=False, now=self.clock[0], pid=pid)

    def test_a_joiner_waits_and_returns_the_runs_code(self):
        rid = self.running(os.getpid())["id"]
        code, how, got = self.call(sleep=lambda s: results.finish(self.state, rid, 2))
        self.assertEqual((code, how, got, self.ran, self.notes), (2, "joined", rid, [], ["joined"]))

    def test_when_the_first_runner_dies_the_waiter_runs_the_command(self):
        first = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(first.wait)
        self.addCleanup(first.kill)
        self.running(first.pid)
        code, how, _ = self.call(9, sleep=lambda s: self.dead.add(first.pid))
        self.assertEqual((code, how, len(self.ran)), (9, "run", 1))

    def test_without_reuse_pass_nothing_is_joined(self):
        self.running(os.getpid())
        self.assertEqual(self.call(ttl=None)[1], "run")

    def test_a_run_never_joins_the_run_it_is_inside(self):
        rid = self.running(os.getpid())["id"]
        self.assertEqual(self.call(environ={results.JOINS_ENV: rid})[1], "run")


class VoidTests(Base):
    def void(self, rid):
        open(results.void_path(self.state, rid), "w").close()

    def voiding(self, code=0):
        def go(rid):
            self.ran.append(rid)
            self.assertFalse(os.path.exists(results.void_path(self.state, rid)))
            self.void(rid)
            results.finish(self.state, rid, code)
            return code
        return go

    def test_a_voided_pass_is_recorded_and_never_reused(self):
        self.clock[0] = time.time()
        code, _, rid = self.call(run=self.voiding())
        self.assertEqual((code, results.load(self.state, rid)["reusable"]), (0, False))
        self.clock[0] = time.time() + 1
        self.assertEqual(self.call()[1], "run")

    def test_a_void_file_that_cannot_be_checked_voids(self):
        with mock.patch.object(results.os, "stat", side_effect=PermissionError):
            self.assertTrue(results.voided(self.state, "abc123"))
        self.assertFalse(results.voided(self.state, "abc123"))

    def test_a_joiner_runs_the_command_itself_when_the_joined_run_is_voided(self):
        with results.locked(self.state):
            first = results.create(self.state, key="app:check:1",
                                   identity=results.identity_of("app:check:1", ARGV, "example-app"), claimed=True,
                                   top=self.dir, detached=False, now=self.clock[0], pid=os.getpid())["id"]

        def end(s):
            self.void(first)
            results.finish(self.state, first, 0)
        code, how, rid = self.call(6, sleep=end)
        self.assertEqual((code, how, self.ran), (6, "run", [rid]))
        self.assertNotEqual(rid, first)


class StoppedTests(Base):
    def test_a_stopped_run_that_exits_0_is_not_handed_to_a_joiner(self):
        with results.locked(self.state):
            first = results.create(self.state, key="app:check:1",
                                   identity=results.identity_of("app:check:1", ARGV, "example-app"), claimed=True,
                                   top=self.dir, detached=False, now=self.clock[0], pid=os.getpid())["id"]
        code, how, rid = self.call(6, sleep=lambda s: results.finish(self.state, first, 0, stopped=True))
        self.assertEqual((code, how, self.ran), (6, "run", [rid]))
        self.assertFalse(results.load(self.state, first)["reusable"])

    def test_a_command_that_died_by_a_signal_counts_as_stopped(self):
        with results.locked(self.state):
            rid = results.create(self.state, key="k", identity=None, claimed=True, top=self.dir, detached=False,
                                 now=self.clock[0], pid=os.getpid())["id"]

        class P:
            def __init__(self, argv, **k):
                pass

            def wait(self):
                return -9
        runclass.run_in_place(("normal", False), "normal", ["x"], None, cwd=None, environ={}, popen=P,
                              state_dir=self.state, run_id=rid)
        self.assertTrue(results.load(self.state, rid)["stopped"])


class OrderTests(Base):
    def claim(self):
        with results.locked(self.state):
            return results.create(self.state, key="app:check:1",
                                  identity=results.identity_of("app:check:1", ARGV, "example-app"), claimed=True,
                                  top=self.dir, detached=False, now=self.clock[0], pid=os.getpid())["id"]

    def end(self, rid, code):
        results.update(self.state, rid, state="finished", exit_code=code, reusable=True, ended=self.clock[0])

    def test_a_newer_failure_beats_an_older_pass_after_the_clock_steps_back(self):
        self.call()
        self.clock[0] -= 30
        self.call(1, ttl=None)
        self.clock[0] += 35
        self.assertEqual(self.call()[1], "run")

    def test_a_failure_not_shown_to_be_older_than_the_pass_stops_reuse(self):
        ok, bad = self.claim(), self.claim()  # they overlap
        self.end(bad, 1)
        self.end(ok, 0)
        self.assertEqual(self.call()[1], "run")

    def test_a_pass_claimed_after_the_failure_ended_is_reused(self):
        self.call(1)
        self.clock[0] -= 30
        self.call()
        self.clock[0] += 1
        self.assertEqual(self.call()[1], "reused")

    def test_a_later_run_that_was_lost_stops_reuse(self):
        self.call()
        lost = self.claim()
        results.update(self.state, lost, pid=2 ** 22 + 1)
        self.assertEqual(self.call()[1], "run")

    def test_the_order_survives_the_loss_of_the_counter(self):
        self.call()
        os.remove(os.path.join(results.results_dir(self.state), "seq"))
        self.call(1, ttl=None)
        self.assertEqual(self.call()[1], "run")


class InheritedVoidTests(Base):
    """A keyed run inside a keyed run: what voids the inner one voids the outer one."""

    def setUp(self):
        super().setUp()
        self.outer = os.path.join(self.dir, "outer.void")

    def inner(self, **kw):
        return self.call(environ={results.VOID_ENV: self.outer}, **kw)

    def voiding(self, rid):
        open(results.void_path(self.state, rid), "w").close()
        results.finish(self.state, rid, 0)
        return 0

    def test_a_voided_inner_run_voids_the_outer_run(self):
        self.inner(run=self.voiding)
        self.assertTrue(os.path.exists(self.outer))

    def test_an_inner_pass_that_is_not_voided_or_is_reused_leaves_the_outer_run_alone(self):
        self.clock[0] = time.time()
        self.assertEqual(self.inner()[1], "run")
        self.clock[0] = time.time() + 1
        self.assertEqual(self.inner()[1], "reused")
        self.assertFalse(os.path.exists(self.outer))

    def test_an_inner_run_that_joined_leaves_the_outer_run_alone_unless_it_had_to_run_and_voided(self):
        def running():
            with results.locked(self.state):
                return results.create(self.state, key="app:check:1",
                                      identity=results.identity_of("app:check:1", ARGV, "example-app"), claimed=True,
                                      top=self.dir, detached=False, now=self.clock[0], pid=os.getpid())["id"]
        first = running()
        self.assertEqual(self.inner(sleep=lambda s: results.finish(self.state, first, 0))[1], "joined")
        self.assertFalse(os.path.exists(self.outer))
        self.clock[0] += 7200
        second = running()

        def void_it(s):
            open(results.void_path(self.state, second), "w").close()
            results.finish(self.state, second, 0)
        self.assertEqual(self.inner(sleep=void_it)[1], "run")
        self.assertFalse(os.path.exists(self.outer))  # the other run's void is not this check's
        self.clock[0] += 7200
        third = running()

        def void_both(s):
            open(results.void_path(self.state, third), "w").close()
            results.finish(self.state, third, 0)
        self.assertEqual(self.inner(sleep=void_both, run=self.voiding)[1], "run")
        self.assertTrue(os.path.exists(self.outer))


class RecordTests(Base):
    def test_a_record_that_lacks_a_field_is_corrupt_and_the_command_runs(self):
        _, _, rid = self.call()
        with open(results.record_path(self.state, rid)) as f:
            whole = json.load(f)
        for field in whole:
            with open(results.record_path(self.state, rid), "w") as f:
                json.dump({k: v for k, v in whole.items() if k != field}, f)
            self.assertIsNone(results.load(self.state, rid), field)
        self.assertEqual(self.call()[1], "run")

    @unittest.skipUnless(os.name == "posix", "file modes")
    def test_results_are_private(self):
        os.makedirs(results.results_dir(self.state), mode=0o755)
        old = os.umask(0o022)
        self.addCleanup(os.umask, old)
        _, _, rid = self.call()
        results.Log(results.log_path(self.state, rid)).close()
        mode = lambda p: os.stat(p).st_mode & 0o777
        self.assertEqual(mode(results.results_dir(self.state)), 0o700)
        for path in (results.record_path(self.state, rid), results.log_path(self.state, rid)):
            self.assertEqual(mode(path), 0o600, path)


class WholeTests(Base):
    """Whenever a pass cannot be shown to be whole, the command runs."""

    def damage(self, rid, text=""):
        with open(results.record_path(self.state, rid), "w") as f:
            f.write(text)

    def claim(self, key="app:check:1"):
        with results.locked(self.state):
            return results.create(self.state, key=key, identity=results.identity_of(key, ARGV, "example-app"),
                                  claimed=True, top=self.dir, detached=False, now=self.clock[0], pid=os.getpid())["id"]

    def test_an_unreadable_newer_record_stops_reuse_for_its_identity_only(self):
        for text in ("", "{"):
            self.call()
            self.call(key="app:other")
            _, _, bad = self.call(1, ttl=None)
            self.damage(bad, text)
            self.assertEqual(self.call(key="app:other")[1], "reused", text)
            self.assertEqual(self.call()[1], "run", text)
            self.assertEqual(self.call()[1], "reused", text)  # the pass after it is newer

    def test_a_record_damaged_before_its_run_ended_still_stops_reuse(self):
        slow = self.claim()
        self.call(ttl=None)
        self.damage(slow)
        results.finish(self.state, slow, 1)
        self.assertEqual(self.call()[1], "run")

    def test_a_record_whose_name_cannot_be_read_is_ignored_and_goes_by_age(self):
        self.call()
        junk = os.path.join(results.results_dir(self.state), "junk.json")
        with open(junk, "w"):
            pass
        self.assertEqual(self.call()[1], "reused")
        os.utime(junk, (1, 1))
        self.clock[0] = time.time()
        self.call(key="x")
        self.assertFalse(os.path.exists(junk))

    def test_a_pass_voided_after_it_ended_is_not_reused(self):
        _, _, rid = self.call()
        open(results.void_path(self.state, rid), "w").close()
        self.assertEqual(self.call()[1], "run")

    def test_a_joined_pass_voided_before_it_is_taken_is_not_given(self):
        first = self.claim()

        def end(s):
            results.finish(self.state, first, 0)
            open(results.void_path(self.state, first), "w").close()
        self.assertEqual(self.call(6, sleep=end)[:2], (6, "run"))

    def test_a_joiner_is_not_given_a_pass_that_reuse_would_refuse(self):
        for spoil in ("failed", "unreadable"):
            first = self.claim()

            def end(s):
                later = self.claim()
                results.finish(self.state, later, 1)
                if spoil == "unreadable":
                    self.damage(later)
                results.finish(self.state, first, 0)
            self.assertEqual(self.call(6, sleep=end)[:2], (6, "run"), spoil)

    def test_detach_inside_a_keyed_run_is_refused(self):
        with mock.patch.object(runclass, "systemd_available", lambda **kw: True), \
                mock.patch.object(runclass, "is_windows", return_value=False), \
                self.assertRaisesRegex(Refused, "inside a keyed run"):
            detached.launch(self.state, {**DetachTests.JOB, "cwd": self.dir}, run=lambda *a, **k: self.fail("started"),
                            environ={results.VOID_ENV: "/v", "XDG_RUNTIME_DIR": self.dir})
        self.assertEqual(results.records(self.state), [])


class StoppedInnerTests(Base):
    def setUp(self):
        super().setUp()
        self.outer = os.path.join(self.dir, "outer.void")

    def inner(self, run, **kw):
        return self.call(environ={results.VOID_ENV: self.outer}, run=run, **kw)

    def voided_outer(self, run, **kw):
        with contextlib.suppress(Refused):
            self.inner(run, **kw)
        return os.path.exists(self.outer)

    def test_a_stopped_inner_run_voids_the_outer_run_whatever_its_code(self):
        def stopped(rid):
            results.finish(self.state, rid, 0, stopped=True)
            return 0
        self.assertTrue(self.voided_outer(stopped))

    def test_an_inner_run_whose_end_was_not_recorded_voids_the_outer_run(self):
        self.assertTrue(self.voided_outer(lambda rid: 0))

    def test_an_inner_run_whose_record_is_unreadable_voids_the_outer_run(self):
        def damaged(rid):
            with open(results.record_path(self.state, rid), "w"):
                pass
            return 0
        self.assertTrue(self.voided_outer(damaged))

    def test_an_inner_run_that_did_not_get_to_run_voids_the_outer_run(self):
        def refused(rid):
            raise Refused("no pressure signal")
        self.assertTrue(self.voided_outer(refused))

    def test_an_inner_run_without_any_record_voids_the_outer_run(self):
        with open(self.state, "w"):
            pass
        self.assertTrue(self.voided_outer(lambda rid: 0))

    def test_a_stopped_inner_run_without_a_key_voids_the_outer_run(self):
        class P:
            def __init__(self, argv, **k):
                pass

            def wait(self):
                return -15
        runclass.run_in_place(("normal", False), "normal", ["x"], None, cwd=None,
                              environ={results.VOID_ENV: self.outer}, popen=P)
        self.assertTrue(os.path.exists(self.outer))


class EvictionTests(Base):
    def test_old_and_surplus_records_go_and_running_ones_stay(self):
        _, _, old = self.call(key="old")
        with results.locked(self.state):
            live = results.create(self.state, key="live", identity=None, claimed=True, top=self.dir, detached=True,
                                  now=self.clock[0], pid=os.getpid())["id"]
        open(results.log_path(self.state, old), "w").close()
        self.clock[0] += results.KEEP_S + 1
        _, _, new = self.call(key="new")
        self.assertEqual({r["id"] for r in results.records(self.state)}, {live, new})
        self.assertFalse(os.path.exists(results.log_path(self.state, old)))
        with mock.patch.object(results, "KEEP_COUNT", 2):
            for i in range(3):
                self.clock[0] += 1
                self.call(key=f"k{i}")
        self.assertEqual(sorted(r["key"] for r in results.records(self.state)), ["k1", "k2", "live"])


class LogTests(Base):
    def test_the_log_keeps_head_and_tail_under_the_cap(self):
        path = os.path.join(self.dir, "log")
        with mock.patch.object(results, "LOG_HEAD", 10), mock.patch.object(results, "LOG_TAIL", 8):
            log = results.Log(path, clock=lambda: self.clock[0])
            log.write(b"HEADHEAD")
            for i in range(100):
                log.write(b"%03d," % i)
                self.clock[0] += results.LOG_FLUSH_S
                self.assertLess(os.path.getsize(path), 10 + 8 + 40)
            log.close()
        with open(path, "rb") as f:
            text = f.read()
        self.assertTrue(text.startswith(b"HEADHEAD00\n... "), text)
        self.assertTrue(text.endswith(b"left out ...\n098,099,"), text)

    @unittest.skipUnless(LINUX, "runs the wrapper with sh")
    def test_the_wrapper_streams_logs_and_records_a_keyed_run(self):
        with results.locked(self.state):
            rec = results.create(self.state, key="k", identity=None, claimed=True, top=self.dir, detached=False,
                                 now=time.time(), pid=os.getpid())
        r = subprocess.run([sys.executable, "-m", "stile.runclass", "--class", "background", "--repo", "r", "--kind", "k",
                            "--state", self.state, "--textfile", self.dir + "/t", "--run-id", rec["id"], "--unscoped", "--",
                            "sh", "-c", "echo out; echo err >&2; exit 9"], capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout, "err\n" in r.stderr), (9, "out\n", True))
        with open(rec["log"]) as f:
            self.assertEqual(sorted(f.read().split()), ["err", "out"])
        got = results.load(self.state, rec["id"])
        self.assertEqual((got["state"], got["exit_code"], got["stopped"]), ("finished", 9, False))


class Cli(Base):
    """`stile run` and `stile result` end to end in this process, with admission and the class scope faked."""

    def setUp(self):
        super().setUp()
        self.started = []
        self.textfile = os.path.join(self.dir, "textfile")
        test = self

        self.nested = []  # calls the next command makes from inside itself
        self.voids = []

        self.fallback = []

        def classed(m, p, klass, cmd, *, run_id=None, environ=None, **kw):
            test.started.append(cmd)
            if run_id is None and environ is not None:
                path = environ.get(results.VOID_ENV)
                if path and not os.path.exists(path):
                    open(path, "w").close()  # what `touch "$STILE_RUN_VOID"` does
                    test.fallback.append(path)
                return 0, {"class": klass}
            if environ is not None:
                test.voids.append((run_id, environ.get(results.VOID_ENV)))
                if test.nested:
                    with mock.patch.dict(os.environ, environ):
                        test.stile(*test.nested.pop())
            results.finish(kw["state_dir"], run_id, 0)
            return 0, {"class": klass}
        for target, value in ((mock.patch.object(run, "_dirs", lambda p: (self.state, self.textfile)), None),
                              (mock.patch.object(runclass, "run_classed", classed), None)):
            target.start()
            self.addCleanup(target.stop)
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for name in ("CI", "STILE_NO_REUSE", results.JOINS_ENV):
            os.environ.pop(name, None)

    def stile(self, *argv):
        cli.load_commands()
        args = cli.build_parser().parse_args(list(argv))
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            out = cli.COMMANDS[args._cmd](None, "wsl", args)
        return out.pop("_exit", 0), out, err.getvalue()

    def test_a_reused_call_says_so_in_one_line_and_is_not_counted_as_a_run(self):
        argv = ["run", "--class", "normal", "--key", "app:check:1", "--reuse-pass", "1h", "--", "true"]
        self.assertEqual(self.stile(*argv)[0::2], (0, ""))
        code, _, err = self.stile(*argv)
        self.assertEqual((code, len(self.started), err.count("\n")), (0, 1, 1))
        self.assertRegex(err, r"^stile run: reused pass key=app:check:1 at=\S+ log=\S+\.log\n$")
        with open(os.path.join(self.state, "run-class.json")) as f:
            (entry,) = json.load(f).values()
        self.assertEqual((entry["reused"], entry["runs"]), (1, 0))

    def test_result_by_key_and_id_with_its_exit_codes(self):
        self.stile("run", "--class", "normal", "--key", "app:check:1", "--", "true")
        code, out, _ = self.stile("result", "app:check:1", "--json")
        self.assertEqual((code, out["state"], out["command_exit_code"]), (0, "finished", 0))
        self.assertEqual(self.stile("result", out["id"])[0], 0)
        with self.assertRaises(Refused):
            self.stile("result", "nothing")
        with results.locked(self.state):
            rec = results.create(self.state, key="p", identity=None, claimed=True, top=self.dir, detached=True,
                                 now=time.time(), pid=os.getpid())
        self.assertEqual(self.stile("result", "p")[0], run.RESULT_PENDING)
        self.assertFalse(results.load(self.state, rec["id"])["read"])  # still to be listed when it finishes
        results.update(self.state, rec["id"], pid=2 ** 22 + 1)
        self.assertEqual(self.stile("result", "p")[0], run.RESULT_LOST)

    def test_a_nested_run_with_its_own_key_gets_its_own_void_path(self):
        self.nested = [["run", "--class", "normal", "--key", "inner", "--", "true"]]
        self.stile("run", "--class", "normal", "--key", "outer", "--", "true")
        self.assertEqual([v for _, v in self.voids], [results.void_path(self.state, rid) for rid, _ in self.voids])
        self.assertEqual(len({v for _, v in self.voids}), 2)

    def test_a_nested_run_without_a_key_inherits_the_void_path(self):
        seen = []

        class P:
            def __init__(self, argv, **k):
                seen.append(k["env"])

            def wait(self):
                return 0
        runclass.run_in_place(("normal", False), "normal", ["x"], None, cwd=None, environ={results.VOID_ENV: "/v"},
                              popen=P)
        self.assertEqual(seen, [{results.VOID_ENV: "/v", runclass.MSBUILD_NO_REUSE_ENV: "1"}])

    def test_without_a_record_the_command_still_gets_a_void_path(self):
        with open(self.state, "w"):
            pass
        os.environ.pop(results.VOID_ENV, None)
        self.assertEqual(self.stile("run", "--class", "normal", "--key", "k", "--", "true")[0], 0)
        self.assertEqual(len(self.fallback), 1)
        self.assertFalse(os.path.exists(os.path.dirname(self.fallback[0])))

    def test_result_by_key_does_not_fall_back_from_a_corrupt_newest_record(self):
        argv = ["run", "--class", "normal", "--key", "app:check:1", "--", "true"]
        self.stile(*argv)
        self.stile(*argv)
        older, newer = results.records(self.state)
        with open(results.record_path(self.state, newer["id"]), "w") as f:
            f.write("{")
        with self.assertRaisesRegex(Refused, "cannot be read"):
            self.stile("result", "app:check:1")
        self.assertEqual(self.stile("result", older["id"])[0], 0)

    def test_result_by_key_refuses_past_a_newer_corrupt_record_after_the_clock_steps_back(self):
        argv = ["run", "--class", "normal", "--key", "app:check:1", "--", "true"]
        self.stile(*argv)
        self.stile(*argv)
        newer = results.records(self.state)[-1]["id"]
        path = results.record_path(self.state, newer)
        with open(path, "w") as f:
            f.write("{")
        os.utime(path, (1, 1))
        with self.assertRaisesRegex(Refused, "cannot be read"):
            self.stile("result", "app:check:1")

    def test_session_start_lists_lost_detached_runs_until_read(self):
        os.makedirs(os.path.join(self.dir, "wt", ".git"))
        top = os.path.join(self.dir, "wt")
        with results.locked(self.state):
            rid = results.create(self.state, key="k", identity=None, claimed=True, top=top, detached=True,
                                 now=time.time(), pid=os.getpid())["id"]
        results.update(self.state, rid, pid=2 ** 22 + 1)
        self.assertEqual(hook._detached_runs(N(state=self.dir), top), [f"- detached run {rid} lost key=k: `stile result {rid}`"])
        self.stile("result", rid)
        self.assertEqual(hook._detached_runs(N(state=self.dir), top), [])

    def test_key_options_need_their_partners(self):
        for argv in (["--placement", "wsl", "--key", "k"], ["--class", "normal", "--reuse-pass", "1h"],
                     ["--class", "normal", "--key", "a b"], ["--placement", "wsl", "--detach"],
                     ["--class", "normal", "--key", "k", "--reuse-pass", "8d"]):
            with self.assertRaises(Usage, msg=argv):
                self.stile("run", *argv, "--", "true")

    def test_session_start_lists_unread_detached_runs_of_this_worktree(self):
        os.makedirs(os.path.join(self.dir, "wt", ".git"))
        os.makedirs(os.path.join(self.dir, "wt", "sub"))
        paths = N(state=self.dir)
        cwd = os.path.join(self.dir, "wt", "sub")

        def add(top, detached_=True):
            with results.locked(self.state):
                return results.create(self.state, key="k", identity=None, claimed=True, top=top, detached=detached_,
                                      now=time.time(), pid=os.getpid())["id"]
        self.assertEqual(hook._detached_runs(paths, cwd), [])
        top = os.path.join(self.dir, "wt")
        add(self.dir), add(top, False)
        done = add(top)
        results.finish(self.state, done, 3)
        self.assertEqual(hook._detached_runs(paths, cwd), [f"- detached run {done} finished exit=3 key=k: `stile result {done}`"])
        self.stile("result", done)
        self.assertEqual(hook._detached_runs(paths, cwd), [])
        for _ in range(8):
            add(top)
        lines = hook._detached_runs(paths, cwd)
        self.assertEqual((len(lines), lines[-1]), (5, "- and 4 more detached runs"))


class DetachTests(Base):
    JOB = {"argv": ARGV, "klass": "normal", "label": None, "memory_max": 1024, "key": "k", "ttl": None, "repo": "r",
           "textfile_dir": "/t"}

    def environ(self):
        return {"SECRET": "a$b", runclass.SCOPE_ENV: "normal:abc123:0", "HOME": self.dir,
                "XDG_RUNTIME_DIR": os.path.join(self.dir, "runtime")}

    def jobs(self):
        return [n for _, _, names in os.walk(self.dir) for n in names if n.endswith(".job")]

    def launch(self, rc=0, available=True, environ=None):
        seen = []

        def fake(argv, **kw):
            seen.append(argv)
            return N(returncode=rc, stderr="nope")
        with mock.patch.object(runclass, "systemd_available", lambda **kw: available), \
                mock.patch.object(runclass, "is_windows", return_value=False):
            rid = detached.launch(self.state, {**self.JOB, "cwd": self.dir}, run=fake,
                                  environ=self.environ() if environ is None else environ)
        return rid, seen

    def test_the_unit_gets_a_private_job_file_and_no_environment_on_its_command_line(self):
        rid, seen = self.launch()
        (argv,) = seen
        self.assertEqual(argv[:4], ["systemd-run", "--user", "--collect", "--quiet"])
        self.assertIn(f"--unit=stile-detached-{rid}.service", argv)
        self.assertNotIn("--scope", argv)
        self.assertNotIn("a$b", " ".join(argv))
        path = argv[-1]
        self.assertTrue(path.startswith(self.environ()["XDG_RUNTIME_DIR"] + os.sep), path)
        self.assertFalse(path.startswith(self.state), path)
        if os.name == "posix":
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        with open(path) as f:
            job = json.load(f)
        self.assertEqual(job["environ"]["SECRET"], "a$b")
        self.assertNotIn(runclass.SCOPE_ENV, job["environ"])
        self.assertEqual((job["argv"], job["memory_max"]), (ARGV, 1024))
        self.assertEqual(results.state_of(results.load(self.state, rid)), "waiting")

    def test_refused_without_systemd_or_when_the_unit_does_not_start(self):
        for kw in ({"available": False}, {"rc": 1}):
            with self.assertRaises(Refused):
                self.launch(**kw)
        self.assertEqual(results.records(self.state), [])
        self.assertEqual(self.jobs(), [])

    def test_without_a_runtime_dir_it_is_refused_and_nothing_is_written(self):
        with self.assertRaisesRegex(Refused, "XDG_RUNTIME_DIR"):
            self.launch(environ={"HOME": self.dir})
        self.assertEqual((self.jobs(), results.records(self.state)), ([], []))

    def test_a_job_file_that_cannot_be_written_in_full_is_removed(self):
        real = json.dump

        def full(obj, f, **kw):
            if "environ" in obj:
                f.write("{")
                raise OSError(28, "No space left on device")
            real(obj, f, **kw)
        with mock.patch.object(detached.json, "dump", full), self.assertRaises(Refused):
            self.launch()
        self.assertEqual((self.jobs(), results.records(self.state)), ([], []))

    def test_an_interrupted_launch_leaves_no_job_file(self):
        def interrupted(argv, **kw):
            raise KeyboardInterrupt
        with mock.patch.object(runclass, "systemd_available", lambda **kw: True), \
                mock.patch.object(runclass, "is_windows", return_value=False), self.assertRaises(KeyboardInterrupt):
            detached.launch(self.state, {**self.JOB, "cwd": self.dir}, run=interrupted, environ=self.environ())
        self.assertEqual(self.jobs(), [])

    def test_a_unit_that_cannot_read_its_job_file_removes_it(self):
        rid, ((*_, path),) = self.launch()
        with open(path, "w") as f:
            f.write("{")
        with self.assertRaises(ValueError):
            detached.main([path])
        self.assertEqual(self.jobs(), [])

    def test_job_files_of_dead_records_are_swept(self):
        rid, ((*_, path),) = self.launch()
        detached.sweep(self.state, self.environ())
        self.assertTrue(os.path.exists(path))  # still within its launch grace
        results.update(self.state, rid, pid=2 ** 22 + 1)
        detached.sweep(self.state, self.environ())
        self.assertEqual(self.jobs(), [])

    def test_a_unit_that_is_slow_to_start_keeps_its_job_file(self):
        rid, ((*_, path),) = self.launch()
        real = time.time
        with mock.patch.object(time, "time", lambda: real() + results.LAUNCH_GRACE_S + 5):
            detached.sweep(self.state, self.environ())
        self.assertTrue(os.path.exists(path))

    def test_the_unit_removes_the_job_file_and_logs_why_it_could_not_run(self):
        rid, ((*_, path),) = self.launch()

        def boom(job):
            raise Refused("no pressure signal")
        cwd = os.getcwd()
        self.addCleanup(os.chdir, cwd)
        with mock.patch.dict(os.environ):
            self.assertEqual(detached.main([path], execute=boom), 1)
        self.assertFalse(os.path.exists(path))
        with open(results.log_path(self.state, rid)) as f:
            self.assertIn("no pressure signal", f.read())


@unittest.skipUnless(LINUX and runclass.systemd_available(), "needs a systemd user manager")
class RealDetachTests(Base):
    """Real units, made and stopped here: the starter's whole process group is killed; the detached run still finishes."""

    def test_a_detached_run_survives_the_end_of_the_starters_process_group(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(results.__file__)))
        driver = os.path.join(self.dir, "driver.py")
        with open(driver, "w") as f:
            f.write(f"""import sys
sys.path.insert(0, {root!r})
from stile import detached, run
def execute(job):
    return run.execute(None, None, job, job["state_dir"], rid=job["id"], admit_wait_fn=lambda *a: None)[0]
sys.exit(detached.main(sys.argv[1:], execute=execute))
""")
        job = {**DetachTests.JOB, "klass": "background", "memory_max": 0, "cwd": self.dir,
               "argv": ["sh", "-c", "sleep 2; echo survived; exit 4"], "textfile_dir": self.dir + "/t"}
        starter = (f"import os, time; from stile import detached\n"
                   f"print(detached.launch({self.state!r}, {job!r}, environ=os.environ, entry=[{sys.executable!r}, {driver!r}]),"
                   f" flush=True)\ntime.sleep(60)\n")
        p = subprocess.Popen([sys.executable, "-c", starter], stdout=subprocess.PIPE, text=True, start_new_session=True,
                             env={**os.environ, "PYTHONPATH": root})
        self.addCleanup(shutil.rmtree, detached.jobs_dir(self.state, os.environ), ignore_errors=True)
        rid = p.stdout.readline().strip()
        self.addCleanup(p.stdout.close)
        os.killpg(p.pid, signal.SIGKILL)
        p.wait()
        self.assertRegex(rid, "^[0-9a-f]{6}$")
        self.addCleanup(subprocess.run, ["systemctl", "--user", "stop", f"stile-detached-{rid}.service"], capture_output=True)
        end = time.monotonic() + 30
        while results.state_of(results.load(self.state, rid)) in ("waiting", "running") and time.monotonic() < end:
            time.sleep(0.1)
        rec = results.load(self.state, rid)
        self.assertEqual((rec["state"], rec["exit_code"]), ("finished", 4), rec)
        with open(rec["log"]) as f:
            self.assertEqual(f.read(), "survived\n")


if __name__ == "__main__":
    unittest.main()
