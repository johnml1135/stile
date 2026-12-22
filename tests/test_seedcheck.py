"""The no-op check (stile/seedcheck.py), its log and `stile builds` (stile/builds.py), and doctor D-F6: parsers on fixture
output, a real git fake repo for pass and fail-and-hold-back, the log, the table, and the doctor line."""
import contextlib
import dataclasses
import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from stile import builds, cli, follow, manifest, seedcheck
from stile.errors import MachineError
from stile.errors import Refused
from stile.machine import FollowMain, Incremental, Manifest
from stile.paths import paths_for
from tests.fixtures import git, min_raw, two_clones, validate, posix_only
from tests.test_follow_units import WT, fake, one, run, status, status_file
from tests.test_doctor_repo import ok as ok_proc

MSBUILD_RAN_AND_SKIPPED = """\
  1>Target "CoreCompile" in file "/sdk/Microsoft.CSharp.CurrentVersion.targets" from project "/r/A/A.csproj" (target "Compile" depends on it):
  1>Building target "CoreCompile" completely.
  1>Input files: /r/A/A.cs
  2>Target "CoreCompile" in file "/sdk/Microsoft.CSharp.CurrentVersion.targets" from project "/r/B/B.csproj" (target "Compile" depends on it):
  2>Skipping target "CoreCompile" because all output files are up-to-date with respect to the input files.
  1>Done building target "CoreCompile" in project "A.csproj".
  3>Target "CoreCompile" in file "/sdk/Microsoft.CSharp.CurrentVersion.targets" from project "/r/C/C.csproj" (target "Compile" depends on it):
  3>Target "CoreCompile" skipped, due to false condition; ('$(Foo)' == 'true') was evaluated as ('' == 'true').
  2>Target "CoreCompile" in file "/sdk/Microsoft.CSharp.CurrentVersion.targets" from project "/r/D/D.csproj" (target "Compile" depends on it):
  2>Building target "CoreCompile" partially, because some output files are out of date with respect to their input files.
Target "CoreCompile" in file "/sdk/x.targets" from project "/r/E/E.csproj" (target "Build" depends on it):
Building target "CoreCompile" completely.
Target "CopyFilesToOutputDirectory" in file "/sdk/x.targets" from project "/r/E/E.csproj":
Building target "CopyFilesToOutputDirectory" completely.
"""

CARGO_JSON = "\n".join([
    "   Compiling a v0.1.0",
    '{"reason":"compiler-artifact","package_id":"a","fresh":true}',
    '{"reason":"compiler-artifact","package_id":"b","fresh":false}',
    '{"reason":"build-script-executed","package_id":"b","fresh":false}',
    '{"reason":"compiler-artifact","package_id":"c","fresh":false}',
    "not json {",
    '{"reason":"compiler-message","message":{}}',
    '{"reason":"build-finished","success":true}'])


class ParserTest(unittest.TestCase):
    def test_msbuild_counts_executed_corecompile_only(self):
        self.assertEqual(seedcheck.count_msbuild_corecompile(MSBUILD_RAN_AND_SKIPPED.splitlines()), 3)  # A, D and E ran; B and C did not

    def test_msbuild_all_skipped_is_zero(self):
        text = ('Target "CoreCompile" in file "x.targets" from project "/p.csproj" (target "Compile" depends on it):\n'
                'Skipping target "CoreCompile" because all output files are up-to-date with respect to the input files.\n')
        self.assertEqual(seedcheck.count_msbuild_corecompile(text.splitlines()), 0)
        self.assertEqual(seedcheck.count_msbuild_corecompile([]), 0)

    def test_cargo_counts_fresh_false_compiler_artifacts_only(self):
        self.assertEqual(seedcheck.count_cargo_fresh(CARGO_JSON.splitlines()), 2)
        self.assertEqual(seedcheck.count_cargo_fresh(['{"reason":"compiler-artifact","fresh":true}']), 0)

    def test_files_snapshot_counts_changed_added_and_removed_output_files_only(self):
        with tempfile.TemporaryDirectory() as t:
            for rel, text in (("obj/a.dll", "1"), ("obj/b.dll", "2"), ("src/x.cs", "s"), ("lib/bin/c.dll", "3"), ("custom/d.o", "4"),
                              ("node_modules/bin/z", "z")):
                Path(t, rel).parent.mkdir(parents=True, exist_ok=True)
                Path(t, rel).write_text(text)
            dirs = seedcheck.output_dirs(("custom",))
            before = seedcheck.snapshot(t, dirs)
            self.assertEqual(len(before), 4)  # src and node_modules are not output
            self.assertEqual(seedcheck.changed_files(before, seedcheck.snapshot(t, dirs)), 0)
            Path(t, "obj/a.dll").write_text("changed size")
            Path(t, "src/x.cs").write_text("not counted")
            os.remove(Path(t, "obj/b.dll"))
            Path(t, "custom/new.o").write_text("n")
            self.assertEqual(seedcheck.changed_files(before, seedcheck.snapshot(t, dirs)), 3)

    def test_measure_reads_the_counter_and_replays_a_binlog(self):
        with tempfile.TemporaryDirectory() as t:
            out = os.path.join(t, "out.log")
            Path(out).write_text(CARGO_JSON)
            self.assertEqual(seedcheck.measure(Incremental(("x",), "cargo-fresh"), t, out, {}, {}, {})[0], 2)
            Path(t, "b.binlog").write_text("binary")
            replayed = os.path.join(t, "replayed.log")
            Path(replayed).write_text(MSBUILD_RAN_AND_SKIPPED)
            inc = Incremental(("x",), "msbuild-corecompile", log="b.binlog")
            self.assertEqual(seedcheck.measure(inc, t, out, {}, {}, {}, replay=lambda b, cwd, env: replayed + ".copy" if Path(replayed + ".copy").write_text(MSBUILD_RAN_AND_SKIPPED) else "")[0], 3)
            with self.assertRaises(Exception):
                seedcheck.measure(Incremental(("x",), "msbuild-corecompile", log="missing.log"), t, out, {}, {}, {})


class FlagsTest(unittest.TestCase):
    def test_with_flags_adds_what_the_counter_needs_only_to_dotnet_and_cargo(self):
        f = seedcheck.with_flags
        self.assertEqual(f(Incremental(("dotnet", "build", "x.sln"), "msbuild-corecompile")), ("dotnet", "build", "x.sln", "-v:d"))
        self.assertEqual(f(Incremental(("dotnet", "build", "-bl"), "msbuild-corecompile")), ("dotnet", "build", "-bl"))
        self.assertEqual(f(Incremental(("dotnet", "build"), "msbuild-corecompile", log="a.binlog")), ("dotnet", "build"))
        self.assertEqual(f(Incremental(("pwsh", "./build.ps1"), "msbuild-corecompile")), ("pwsh", "./build.ps1"))
        self.assertEqual(f(Incremental(("cargo", "build"), "cargo-fresh")), ("cargo", "build", "--message-format=json"))
        self.assertEqual(f(Incremental(("cargo", "build", "--message-format=json-diagnostic-short"), "cargo-fresh")),
                         ("cargo", "build", "--message-format=json-diagnostic-short"))
        self.assertEqual(f(Incremental(("cargo", "build"))), ("cargo", "build"))


class ManifestTest(unittest.TestCase):
    def parse(self, text):
        m = validate(min_raw(), strict=False)
        return manifest.parse(text, m.repos[0])

    def test_incremental_table(self):
        mf = self.parse('schema = 1\n[build.incremental]\ncommand = ["./build.sh"]\ncounter = "cargo-fresh"\ntimeout_seconds = 900\nhonours_hold = true\n')
        self.assertEqual(mf.incremental, Incremental(("./build.sh",), "cargo-fresh", "", 900, True))
        self.assertEqual(self.parse('schema = 1\n[build.incremental]\ncommand = ["b"]\n').incremental, Incremental(("b",)))
        self.assertEqual(self.parse('schema = 1\n[build.incremental]\ncommand = ["b"]\n').incremental.timeout_seconds, 1800)
        self.assertIsNone(self.parse("schema = 1\n").incremental)

    def test_bad_incremental_names_the_key(self):
        bad = {'schema = 1\n[build.incremental]\ncounter = "files"\n': "build.incremental.command",
               'schema = 1\n[build.incremental]\ncommand = ["b"]\ncounter = "nope"\n': "build.incremental.counter",
               'schema = 1\n[build.incremental]\ncommand = ["b"]\nlog = "x.log"\n': "build.incremental.log",
               'schema = 1\n[build.incremental]\ncommand = ["b"]\ncounter = "msbuild-corecompile"\nlog = "../x.log"\n': "build.incremental.log",
               'schema = 1\n[build.incremental]\ncommand = ["b"]\nextra = 1\n': "build.incremental.extra"}
        for text, key in bad.items():
            with self.assertRaises(MachineError, msg=text) as cm:
                self.parse(text)
            self.assertIn(key, str(cm.exception))

    def test_default_command_is_the_build_mode(self):
        repo = validate(min_raw(), strict=False).repos[0]
        self.assertIsNone(seedcheck.build_command(repo))
        mf = Manifest(modes={"build": ("make",)})
        self.assertEqual(seedcheck.build_command(dataclasses.replace(repo, manifest=mf)), Incremental(("make",)))


HOOK = 'mkdir -p obj\necho "$STILE_SEED_HELD" > obj/held-seen.txt\necho one > obj/restored.dll\necho "restored the seed"\n'


@posix_only
class CheckTest(unittest.TestCase):
    """The check on a real two-clone repo: the restore hook is a committed script, the build is a fake that touches files."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.win, self.wsl, m = two_clones(self.tmp.name, self)
        self.home = os.path.join(self.tmp.name, "home")
        os.environ_backup = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(os.environ_backup)))
        os.environ["HOME"] = self.home
        self.paths = paths_for("wsl", {"HOME": self.home})
        git("checkout", "--detach", cwd=self.win)
        other = os.path.join(self.tmp.name, "other")
        git("clone", os.path.join(self.tmp.name, "origin.git"), other, cwd=self.tmp.name)
        os.makedirs(os.path.join(other, ".stile"))
        Path(other, ".stile", "on-worktree-new").write_text(HOOK)
        Path(other, ".gitignore").write_text("obj/\nbin/\n")
        git("add", "-A", cwd=other)
        git("commit", "-m", "hook", cwd=other)
        git("push", "origin", "main", cwd=other)
        self.sha = git("rev-parse", "HEAD", cwd=other)
        git("fetch", "origin", "main:main", cwd=self.win)
        git("pull", "origin", "main", cwd=self.wsl)
        self.cfg = FollowMain("seed-main", ("true",))
        mf = Manifest(modes={"build": ("make",)}, seed=self.cfg)
        self.repo = dataclasses.replace(m.repos[0], merge="direct", follow_main=self.cfg, manifest=mf)
        self.m = dataclasses.replace(m, repos=(self.repo,))
        self.clock = [0.0]
        self.builds = []
        self.action = lambda cwd: None
        self.admits = [(True, "ok")]
        self.logs = []

    def build(self, argv, cwd, env, timeout):
        self.builds.append((argv, cwd, env))
        self.action(cwd)
        out = os.path.join(self.tmp.name, "build.out")
        Path(out).write_text(self.output)
        return self.code, out

    output, code = "", 0

    def check(self, **kw):
        def clock():
            self.clock[0] += 2.0
            return self.clock[0]
        return seedcheck.noop_check(self.m, "wsl", kw.pop("repo", self.repo), self.cfg, self.paths, self.sha,
                                    admit=lambda: self.admits.pop(0) if len(self.admits) > 1 else self.admits[0],
                                    build=self.build, sleep=lambda s: self.clock.__setitem__(0, self.clock[0] + s),
                                    clock=clock, wall=lambda: 1000.0, env={"X": "1"}, log=self.logs.append, **kw)

    def worktrees_left(self):
        return [r.path for r in follow.worktrees.registrations(self.m, "wsl", self.repo) if "seed-check" in r.path]

    def test_pass_when_the_second_build_does_no_work(self):
        e = self.check()
        self.assertEqual((e["pass"], e["work"], e["check"], e["seed"], e["repo"]), (True, 0, "noop", self.sha, "r"))
        self.assertIn("restored the seed", e["reason"])
        self.assertEqual(builds.held(self.paths.state, "r"), [])
        self.assertEqual(self.builds[0][0][-1], "make")  # under nice and ionice
        self.assertEqual(self.builds[0][0][0], "nice")
        self.assertEqual(self.logs, [])
        self.assertEqual(self.worktrees_left(), [])  # removed through the normal remover
        self.assertFalse(os.path.exists(self.builds[0][1]))
        self.assertEqual(builds.entries(self.paths.state), [e])

    def test_fail_when_the_build_rewrites_outputs_and_the_seed_is_held_back(self):
        self.action = lambda cwd: Path(cwd, "obj", "restored.dll").write_text("rebuilt, longer")
        e = self.check()
        self.assertEqual((e["pass"], e["work"]), (False, 1))
        self.assertIn("1 output files changed", e["reason"])
        self.assertEqual(builds.held(self.paths.state, "r"), [self.sha])
        self.assertEqual(self.worktrees_left(), [])

    def test_the_held_seed_reaches_the_restore_hook_so_the_previous_seed_stays(self):
        self.action = lambda cwd: Path(cwd, "obj", "new.dll").write_text("x")
        self.check()
        res = follow.worktrees.new_worktree(self.m, "wsl", self.repo, "agent-branch", start=None, path=None, detach=None)
        self.assertEqual(Path(res.path, "obj", "held-seen.txt").read_text().strip(), self.sha)
        self.action = lambda cwd: None  # a later pass of the same sha releases it
        self.assertTrue(self.check()["pass"])
        self.assertEqual(builds.held(self.paths.state, "r"), [])

    def test_the_check_itself_restores_without_the_sha_it_judges_being_held(self):
        builds.hold(self.paths.state, "r", self.sha)
        self.check()
        self.assertEqual(builds.held(self.paths.state, "r"), [])  # released first, so the restore under test can use it

    def test_a_failing_build_command_fails_the_check(self):
        self.code = 7
        e = self.check()
        self.assertEqual((e["pass"], e["work"], e["result"]), (False, None, "fail"))
        self.assertIn("exited 7", e["reason"])
        self.assertEqual(builds.held(self.paths.state, "r"), [self.sha])

    def test_msbuild_counter_reads_the_build_output(self):
        inc = Incremental(("dotnet", "build", "-v:d"), "msbuild-corecompile")
        repo = dataclasses.replace(self.repo, manifest=Manifest(incremental=inc, seed=self.cfg))
        self.output = MSBUILD_RAN_AND_SKIPPED
        e = self.check(repo=repo)
        self.assertEqual((e["pass"], e["work"]), (False, 3))
        self.assertIn("CoreCompile targets run", e["reason"])

    def test_cargo_counter_passes_on_all_fresh(self):
        inc = Incremental(("cargo", "build", "--message-format=json"), "cargo-fresh")
        repo = dataclasses.replace(self.repo, manifest=Manifest(incremental=inc, seed=self.cfg))
        self.output = '{"reason":"compiler-artifact","fresh":true}\n'
        self.assertTrue(self.check(repo=repo)["pass"])

    def test_no_declared_build_means_no_check_and_no_log(self):
        repo = dataclasses.replace(self.repo, manifest=Manifest(seed=self.cfg))
        self.assertIsNone(self.check(repo=repo))
        self.assertEqual(builds.entries(self.paths.state), [])
        self.assertEqual(self.builds, [])

    def test_admit_wait_is_polled_and_a_timeout_judges_nothing(self):
        self.admits = [(False, "load"), (False, "load"), (True, "ok")]
        self.assertTrue(self.check()["pass"])
        self.assertTrue(2 * follow.ADMIT_POLL_S <= self.clock[0] < 30, self.clock[0])  # two short waits, each keeping the ticket
        self.admits = [(False, "load")]
        e = self.check()
        self.assertIsNone(e["pass"])
        self.assertEqual(e["result"], "not_run")
        self.assertIn("not run", e["reason"])
        self.assertEqual(builds.held(self.paths.state, "r"), [])
        self.assertEqual(len(self.builds), 1)

    def check_after_a_slow_restore(self, slow_s, admits):
        real, asked = follow.worktrees.new_worktree, []

        def slow(*a, **kw):
            self.clock[0] += slow_s
            return real(*a, **kw)

        def admit():
            asked.append(None)
            return admits.pop(0) if len(admits) > 1 else admits[0]

        with mock.patch("stile.follow.worktrees.new_worktree", slow):
            e = seedcheck.noop_check(self.m, "wsl", self.repo, self.cfg, self.paths, self.sha, admit=admit, build=self.build,
                                     sleep=lambda s: self.clock.__setitem__(0, self.clock[0] + s), clock=lambda: self.clock[0],
                                     wall=lambda: 1000.0, env={"X": "1"}, log=self.logs.append)
        return e, len(asked)

    def test_a_grant_gone_old_during_the_restore_is_asked_again_before_the_build(self):
        e, asked = self.check_after_a_slow_restore(1, [(True, "ok")])
        self.assertEqual((e["result"], asked), ("pass", 1))
        e, asked = self.check_after_a_slow_restore(100, [(True, "ok")])
        self.assertEqual((e["result"], asked), ("pass", 2))
        e, asked = self.check_after_a_slow_restore(100, [(True, "ok"), (False, "load")])
        self.assertEqual((e["result"], e["pass"], len(self.builds)), ("not_run", None, 2))
        self.assertEqual(self.worktrees_left(), [])

    def test_no_evidence_is_an_error_not_a_pass_and_never_a_hold(self):
        for counter, output in (("msbuild-corecompile", "Build succeeded.\n"), ("cargo-fresh", "Finished dev profile\n")):
            inc = Incremental(("make",), counter)
            repo = dataclasses.replace(self.repo, manifest=Manifest(incremental=inc, seed=self.cfg))
            self.output = output
            e = self.check(repo=repo)
            self.assertEqual((e["result"], e["pass"], e["work"]), ("error", None, None), counter)
            self.assertIn("no evidence", e["reason"])
            self.assertEqual(builds.held(self.paths.state, "r"), [])
        with self.assertRaises(seedcheck.NoEvidence):
            seedcheck.measure(Incremental(("x",)), "/x", "/x", {}, {}, {})

    def test_infra_failures_are_errors_and_request_no_hold(self):
        self.code = seedcheck.TIMEOUT_CODE
        e = self.check()
        self.assertEqual((e["result"], e["pass"]), ("error", None))
        self.assertIn("did not finish", e["reason"])
        self.code = 0
        with mock.patch.object(follow.worktrees, "_run_repo_hook", lambda p, path, text, env=None, prefix=(): follow.worktrees.HookRun("failed (1): boom", True)):
            e = self.check()
        self.assertEqual(e["result"], "error")
        self.assertIn("restore hook failed", e["reason"])
        self.assertEqual(self.builds and len(self.builds), 1)  # the build never ran for the failed restore
        self.action = lambda cwd: Path(cwd, "obj", "restored.dll").write_text("changed, so this would fail")
        with mock.patch.object(follow.worktrees, "remove_worktree", side_effect=Refused("busy")):
            e = self.check()
        self.assertEqual(e["result"], "error")
        self.assertIn("cannot be removed", e["reason"])
        with mock.patch.object(follow.worktrees, "new_worktree", side_effect=Refused("no")):
            self.assertEqual(self.check()["result"], "error")
        self.assertEqual(builds.held(self.paths.state, "r"), [])

    def test_the_restore_hook_is_niced_too(self):
        seen = []
        real = follow.worktrees._run_repo_hook
        with mock.patch.object(follow.worktrees, "_run_repo_hook", lambda p, path, text, env=None, prefix=(): (seen.append(prefix), real(p, path, text, env, prefix))[1]):
            self.check()
        self.assertEqual(seen[0][0], "nice")
        self.assertIn("ionice", seen[0])

    def test_hold_is_requested_until_the_manifest_says_it_is_honoured(self):
        self.action = lambda cwd: Path(cwd, "obj", "restored.dll").write_text("rebuilt, longer")
        self.assertEqual(self.check()["hold"], "requested")
        inc = Incremental(("make",), honours_hold=True)
        repo = dataclasses.replace(self.repo, manifest=Manifest(incremental=inc, seed=self.cfg))
        self.assertEqual(self.check(repo=repo)["hold"], "honoured")


@posix_only
class RoundTest(unittest.TestCase):
    """follow-main wires the check in: a pass publishes, a failure is held back with no alert, and the status says so."""

    def setUp(self):
        self.t = CheckTest("test_pass_when_the_second_build_does_no_work")
        self.t.setUp()
        self.addCleanup(self.t.tearDown)
        self.addCleanup(self.t.tmp.cleanup)
        self.alerts, self.producer, self.calls = [], [], 0

    def deps(self):
        t = self.t
        return follow.Deps(run=lambda argv, timeout: __import__("subprocess").CompletedProcess([], 0, f'HTTP/2.0 200 OK\n\n{t.sha}', ""),
                           sleep=lambda s: None, log=lambda s: None, admit_verdict=self.admit,
                           build=lambda argv, cwd, env: (self.producer.append(cwd), 0)[1],
                           alert=lambda paths, text: self.alerts.append(text), check_build=t.build,
                           refresh=lambda m, p, repo, state: repo)

    def admit(self, m, p):
        """The producer's admission is granted; the check's follows the test's script."""
        self.calls += 1
        return (True, "ok") if self.calls == 1 else self.t.admits[0]

    def round(self):
        self.calls = 0
        return follow.run_round(self.t.m, "wsl", self.t.repo, self.t.paths, now=True, d=self.deps())

    def test_pass_then_fail_keeps_the_previous_passing_seed_and_never_alerts(self):
        res = self.round()
        self.assertEqual((res["result"], res["check"]["pass"]), ("seeded", True))
        st = follow.read_status(self.t.paths, "r")
        self.assertEqual((st["state"], st["last_result"], st["last_seeded_sha"]), ("idle", f"ok: seeded {self.t.sha[:12]}", self.t.sha))
        first = self.t.sha
        # main moves; the next seed fails its check
        other = os.path.join(self.t.tmp.name, "other")
        Path(other, "n.txt").write_text("n")
        git("add", "n.txt", cwd=other)
        git("commit", "-m", "n", cwd=other)
        git("push", "origin", "main", cwd=other)
        second = git("rev-parse", "HEAD", cwd=other)
        self.t.sha = second
        self.t.action = lambda cwd: Path(cwd, "obj", "restored.dll").write_text("recompiled")
        res = self.round()
        self.assertEqual(res["check"]["pass"], False)
        st = follow.read_status(self.t.paths, "r")
        self.assertIn("hold requested", st["last_result"])
        self.assertEqual(st["seed_check"]["pass"], False)
        self.assertEqual(builds.held(self.t.paths.state, "r"), [second])
        self.assertEqual(self.alerts, [])
        data = builds.report(self.t.m, "wsl", self.t.paths, time.time())["repos"]["r"]
        self.assertEqual((data["seed"], data["seed_checked"], data["held"]), (first, True, [second]))
        self.assertEqual((data["streak"], data["passing_seed"]), ({"pass": False, "count": 1}, first))

    def test_the_check_runs_after_the_seed_is_published_and_outside_the_repo_lock(self):
        seen = {}

        def build(argv, cwd, env, timeout):
            lock = follow.Lock(os.path.join(follow.state_dir(self.t.paths), "r.lock"))
            seen["lock_free"] = lock.acquire()
            lock.release()
            seen["published"] = follow.read_status(self.t.paths, "r").get("last_seeded_sha")
            seen["state"] = follow.read_status(self.t.paths, "r").get("state")
            return self.t.build(argv, cwd, env, timeout)
        d = self.deps()
        d.check_build = build
        follow.run_round(self.t.m, "wsl", self.t.repo, self.t.paths, now=True, d=d)
        self.assertEqual(seen, {"lock_free": True, "published": self.t.sha, "state": "checking"})

    def test_a_check_that_cannot_run_does_not_fail_the_round(self):
        self.t.admits = [(False, "load")]
        res = self.round()
        self.assertEqual(res["result"], "seeded")
        self.assertIsNone(res["check"]["pass"])


NOW = 1_800_000_000.0


def entry(i, passed, seed="a" * 40, age_days=0.0, **kw):
    return {"time": NOW - age_days * 86400 - i, "repo": "r", "seed": seed, "check": "noop", "result": "pass" if passed else "fail" if passed is False else "error", "pass": passed,
            "work": 0 if passed else 4, "duration": 61.5, "reason": "no work" if passed else "4 output files changed", **kw}


class LogTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = self.tmp.name

    def test_record_appends_one_json_line_with_the_fields(self):
        e = builds.record(self.state, repo="r", seed="s" * 40, check="noop", result="fail", work=3, duration=12.34, reason="why", now=5.0)
        line = Path(builds.log_file(self.state)).read_text().splitlines()
        self.assertEqual(len(line), 1)
        self.assertEqual(json.loads(line[0]), {"time": 5.0, "repo": "r", "seed": "s" * 40, "check": "noop", "result": "fail", "pass": False,
                                              "work": 3, "duration": 12.3, "reason": "why", "hold": "requested"})
        self.assertEqual(e, json.loads(line[0]))

    def test_the_log_rotates_at_a_size_and_stays_bounded(self):
        for i in range(40):
            builds.record(self.state, repo="r", seed="s", check="noop", result="pass", work=0, duration=1, reason="x" * 100, max_bytes=2000)
        names = sorted(os.listdir(builds.dir_(self.state)))
        self.assertIn("checks.jsonl.1", names)
        self.assertNotIn("checks.jsonl.3", names)
        self.assertLess(sum(os.path.getsize(os.path.join(builds.dir_(self.state), n)) for n in names if n.startswith("checks")), 3 * 2300)

    def test_held_list_is_bounded_and_released(self):
        for i in range(builds.HELD_MAX + 5):
            builds.hold(self.state, "r", f"{i:040d}")
        got = builds.held(self.state, "r")
        self.assertEqual((len(got), got[-1]), (builds.HELD_MAX, f"{builds.HELD_MAX + 4:040d}"))
        builds.release(self.state, "r", got[-1])
        self.assertNotIn(got[-1], builds.held(self.state, "r"))

    def test_summary_streak_week_and_passing_seed(self):
        rows = [entry(9, True, "1" * 40, age_days=10), entry(8, True, "2" * 40, age_days=3), entry(7, False, "3" * 40, age_days=2),
                entry(6, None, "4" * 40, age_days=1), entry(5, False, "5" * 40)]
        s = builds.summarize(rows, NOW)
        self.assertEqual(s["streak"], {"pass": False, "count": 2})  # the not-run entry judges nothing
        self.assertEqual(s["week"], {"pass": 1, "fail": 2, "not_run": 1})
        self.assertEqual(s["passing_seed"], "2" * 40)
        self.assertEqual(builds.summarize([], NOW)["last"], None)


class BuildsCommandTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.win, self.wsl, m = two_clones(self.tmp.name, self)
        self.repo = dataclasses.replace(m.repos[0], follow_main=FollowMain("seed-main", ("true",)))
        self.m = dataclasses.replace(m, repos=(self.repo,))
        self.paths = paths_for("wsl", {"HOME": os.path.join(self.tmp.name, "home")})
        self.main = git("rev-parse", "HEAD", cwd=self.wsl)

    def test_table_and_json(self):
        for e in (entry(2, True, self.main), entry(1, False, self.main, reason="12 output files changed")):
            builds.record(self.paths.state, repo="r", seed=e["seed"], check="noop", result=e["result"], work=e["work"], duration=e["duration"],
                          reason=e["reason"], now=e["time"])
        data = builds.report(self.m, "wsl", self.paths, NOW)
        text = builds.render(data, NOW)
        lines = text.splitlines()
        self.assertEqual(lines[0].split(), ["repo", "last", "result", "streak", "7", "days", "seed", "in", "use", "main"])
        self.assertIn("FAIL", lines[1])
        self.assertIn("1 fail", lines[1])
        self.assertIn("1 pass / 1 fail", lines[1])
        self.assertIn(self.main[:9] + " (same)", lines[1])
        self.assertIn("r: " + self.main[:9] + " hold requested", text)
        self.assertNotIn("held back", text)
        payload = data["repos"]["r"]
        self.assertEqual((payload["behind"], payload["main"]), (0, self.main))
        json.dumps(data)

    def test_repo_with_no_checks_yet_and_empty_machine(self):
        self.assertIn("no check yet", builds.render(builds.report(self.m, "wsl", self.paths, NOW), NOW))
        m = dataclasses.replace(self.m, repos=(dataclasses.replace(self.repo, follow_main=None),))
        self.assertIn("no build checks", builds.render(builds.report(m, "wsl", self.paths, NOW), NOW))

    def test_command_prints_json_through_the_cli(self):
        buf = io.StringIO()
        old = dict(os.environ)
        os.environ["HOME"] = os.path.join(self.tmp.name, "home")
        try:
            args = cli.build_parser().parse_args(["builds", "--json"])
            payload = cli.COMMANDS["builds"](self.m, "wsl", args)
            with contextlib.redirect_stdout(buf):
                cli.emit(payload, p="wsl", json_mode=True)
        finally:
            os.environ.clear()
            os.environ.update(old)
        self.assertIn("r", json.loads(buf.getvalue())["repos"])


class DoctorTest(unittest.TestCase):
    def log(self, *rows):
        return {builds.log_file(paths_for("wsl", {"HOME": "/h"}).state): "".join(json.dumps(r) + "\n" for r in rows).encode()}

    @posix_only
    def test_warns_when_the_latest_check_failed_and_is_ok_when_it_passed(self):
        r = one(run("D-F6", fake(self.log(entry(2, True), entry(1, False, "c" * 40)))), "D-F6")
        self.assertEqual(r.status, "warn")
        self.assertIn("hold requested", r.summary)
        self.assertIn("4 output files changed", r.summary)
        self.assertEqual(one(run("D-F6", fake(self.log(entry(2, False), entry(1, True)))), "D-F6").status, "ok")

    @posix_only
    def test_silent_with_no_log_no_judged_check_or_no_seed(self):
        self.assertEqual(run("D-F6", fake()), [])
        self.assertEqual(run("D-F6", fake(self.log(entry(1, None, result="not_run")))), [])
        err = one(run("D-F6", fake(self.log(entry(1, None, reason="restore hook failed")))), "D-F6")
        self.assertEqual(err.status, "warn")
        self.assertIn("no hold", err.summary)
        from tests.test_follow_units import machine
        self.assertEqual(run("D-F6", fake(self.log(entry(1, False))), machine(follow_main=False)), [])
