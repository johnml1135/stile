import dataclasses
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from stile import clones, heal
from stile.doctor import Proc
from tests.fixtures import git, two_clones
from tests.test_doctor_hosts import _raw, machine_digested
from tests.fixtures import validate


def _commit(clone, name):
    Path(clone, name).write_text("x\n")
    git("add", name, cwd=clone)
    git("commit", "-m", name, cwd=clone)
    return git("rev-parse", "HEAD", cwd=clone)


class HealTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.win, self.wsl, m = two_clones(self.tmp.name, self)
        self.m = dataclasses.replace(m, repos=(dataclasses.replace(m.repos[0], merge="windows"),))
        # The fixture's peer remote is a plain path, which D-R4 (and so heal) rewrites. Spell it the way a configured
        # clone does, and let insteadOf send fetches to the real path, so every heal test runs with the
        # bridge-remote step on and finds nothing to do.
        bridge = self.m.repos[0].bridge_url(self.m, "windows")
        git("config", f"url.{self.win}.insteadOf", bridge, cwd=self.wsl)
        git("config", "remote.windows.url", bridge, cwd=self.wsl)
        home = mock.patch.dict(os.environ, {"HOME": os.path.join(self.tmp.name, "home")})  # heal refreshes the manifest cache under the state dir
        home.start()
        self.addCleanup(home.stop)
        log = os.path.join(self.tmp.name, "state", "heal.jsonl")
        patcher = mock.patch("stile.heal._log", lambda p: log)
        patcher.start()
        self.addCleanup(patcher.stop)
        # nor the real machine's agents
        no_agents = mock.patch("stile.heal.heal_agents", lambda *a, **k: [])
        no_agents.start()
        self.addCleanup(no_agents.stop)
        # nor the test user's declared units
        no_units = mock.patch("stile.heal.heal_units", lambda *a, **k: [])
        no_units.start()
        self.addCleanup(no_units.stop)
        # nor the test user's sccache server
        no_sccache = mock.patch("stile.heal.heal_sccache", lambda *a, **k: [])
        no_sccache.start()
        self.addCleanup(no_sccache.stop)
        # nor the real machine's temp folder, caches or worktrees, whatever its disks hold
        no_reclaim = mock.patch("stile.heal.heal_disk_reclaim", lambda *a, **k: [])
        no_reclaim.start()
        self.addCleanup(no_reclaim.stop)
        # nor the test user's bridges
        no_bridge = mock.patch("stile.heal.heal_bridge", lambda *a, **k: [])
        no_bridge.start()
        self.addCleanup(no_bridge.stop)
        # nor the test user's dotnet tool cache
        no_cache = mock.patch("stile.heal.dotnet_tool_cache_dir", lambda env=None: os.path.join(self.tmp.name, "no-cache"))
        no_cache.start()
        self.addCleanup(no_cache.stop)

        # heal compares lock-file ages with the boot time; pin it so the suite does not depend on how long this
        # machine has been up (a lock 31 minutes old counts as "from before boot" when uptime is under 31 minutes)
        booted = mock.patch("stile.heal.boot_time", lambda p: time.time() - 30 * 86400)
        booted.start()
        self.addCleanup(booted.stop)

    def run_heal(self, dry=False, busy=False):
        with mock.patch("stile.heal.git_running", lambda p: busy):
            return heal.heal(self.m, "wsl", dry=dry)

    def lock_of(self, name):
        f = Path(self.wsl, ".git", "worktrees", name, "locked")
        return f.read_text().strip() if f.exists() else None

    def kinds(self, acts, status="fixed"):
        return sorted(a["kind"] for a in acts if a["status"] == status)

    def test_a_healthy_clone_needs_nothing(self):
        git("config", "pull.ff", "only", cwd=self.wsl)
        self.assertEqual([], self.run_heal())

    def test_diverged_main_is_resynced_with_a_backup(self):
        theirs = _commit(self.win, "b.txt")
        mine = _commit(self.wsl, "mine.txt")
        acts = self.run_heal()
        self.assertIn("main", self.kinds(acts))
        self.assertEqual(git("rev-parse", "refs/heads/main", cwd=self.wsl), theirs)
        self.assertEqual(git("rev-parse", "refs/heads/" + clones.BACKUP_PREFIX + mine[:12], cwd=self.wsl), mine)

    def test_main_ahead_of_origin_is_left_alone(self):
        self.m = dataclasses.replace(self.m, repos=(dataclasses.replace(self.m.repos[0], merge="pr"),))
        git("config", "pull.ff", "only", cwd=self.wsl)
        mine = _commit(self.wsl, "upstream-only.txt")  # e.g. main follows upstream, origin is a stale fork
        self.assertEqual([], self.run_heal())
        self.assertEqual(git("rev-parse", "refs/heads/main", cwd=self.wsl), mine)
        self.assertEqual("", git("for-each-ref", "refs/heads/" + clones.BACKUP_PREFIX, cwd=self.wsl))

    def test_main_ahead_of_the_bridge_is_resynced(self):
        mine = _commit(self.wsl, "on-main-here.txt")  # a commit made on a follow-only main
        acts = self.run_heal()
        self.assertIn("main", self.kinds(acts))
        self.assertEqual(git("rev-parse", "refs/heads/" + clones.BACKUP_PREFIX + mine[:12], cwd=self.wsl), mine)

    def test_behind_main_is_fast_forwarded(self):
        theirs = _commit(self.win, "b.txt")
        git("checkout", "--detach", cwd=self.wsl)
        acts = self.run_heal()
        self.assertTrue(any(a["kind"] == "main" and "fast-forwarded" in a["detail"] for a in acts))
        self.assertEqual(git("rev-parse", "refs/heads/main", cwd=self.wsl), theirs)

    def test_placement_locks_and_prune_expiry_are_lifted(self):
        wt = os.path.join(self.tmp.name, "wsl", "r.worktrees", "lane")
        git("worktree", "add", "-q", "--lock", "--reason", "wsl", wt, "-b", "lane", cwd=self.wsl)
        keep = os.path.join(self.tmp.name, "wsl", "r.worktrees", "keep")
        git("worktree", "add", "-q", "--lock", "--reason", "owner says keep", keep, "-b", "keep", cwd=self.wsl)
        git("config", "gc.worktreePruneExpire", "never", cwd=self.wsl)
        dry = self.run_heal(dry=True)
        self.assertEqual(["config", "config", "unlock"], self.kinds(dry, "would"))
        self.assertEqual("wsl", self.lock_of("lane"))
        acts = self.run_heal()
        self.assertEqual(["config", "config", "unlock"], self.kinds(acts))
        self.assertIsNone(self.lock_of("lane"))
        self.assertEqual("owner says keep", self.lock_of("keep"))
        self.assertEqual("only", git("config", "--get", "pull.ff", cwd=self.wsl))

    def test_a_lock_on_a_missing_folder_is_kept(self):
        git("config", "pull.ff", "only", cwd=self.wsl)
        wt = os.path.join(self.tmp.name, "wsl", "r.worktrees", "gone")
        git("worktree", "add", "-q", "--lock", "--reason", "wsl", wt, "-b", "gone", cwd=self.wsl)
        shutil.rmtree(wt)
        acts = self.run_heal()
        self.assertEqual(["unlock"], self.kinds(acts, "skipped"))
        self.assertEqual("wsl", self.lock_of("gone"))

    def test_old_lock_files_go_only_when_no_git_runs(self):
        git("config", "pull.ff", "only", cwd=self.wsl)
        old = Path(self.wsl, ".git", "index.lock")
        old.write_text("")
        past = time.time() - heal.STALE_LOCK_S - 60
        os.utime(old, (past, past))
        fresh = Path(self.wsl, ".git", "HEAD.lock")
        fresh.write_text("")
        acts = self.run_heal(busy=True)
        self.assertEqual(["lock-file"], self.kinds(acts, "skipped"))
        self.assertTrue(old.exists())
        acts = self.run_heal()
        self.assertEqual(["lock-file"], self.kinds(acts))
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())

    def test_a_lock_file_from_before_boot_goes_even_while_git_runs(self):
        git("config", "pull.ff", "only", cwd=self.wsl)
        old = Path(self.wsl, ".git", "index.lock")
        old.write_text("")
        past = time.time() - 3 * 86400
        os.utime(old, (past, past))
        with mock.patch("stile.heal.boot_time", lambda p: time.time() - 86400):
            acts = self.run_heal(busy=True)
        self.assertEqual(["lock-file"], self.kinds(acts))
        self.assertFalse(old.exists())

    def test_an_inherited_worktree_config_is_given_its_own_copy(self):
        git("config", "pull.ff", "only", cwd=self.wsl)
        git("config", "extensions.worktreeConfig", "true", cwd=self.wsl)
        admins = Path(self.wsl, ".git", "worktrees")
        for name in ("parent", "child"):
            git("worktree", "add", "-q", os.path.join(self.tmp.name, "wsl", "r.worktrees", name), "-b", name,
                cwd=self.wsl)
        parent_ex = admins / "parent" / "stile-exclude"
        parent_ex.write_text("*.cache\n")
        for name in ("parent", "child"):  # git worktree add inside parent copied its config.worktree into child
            cw = str(admins / name / "config.worktree")
            git("config", "--file", cw, "core.ignorecase", "true", cwd=self.wsl)
            git("config", "--file", cw, "core.excludesFile", parent_ex.as_posix(), cwd=self.wsl)
            git("config", "--file", cw, "stile.parityFor", "parent", cwd=self.wsl)
        dry = self.run_heal(dry=True)
        self.assertEqual(["worktree-config"], self.kinds(dry, "would"))
        acts = self.run_heal()
        self.assertEqual(["worktree-config"], self.kinds(acts))
        cw = str(admins / "child" / "config.worktree")
        own = admins / "child" / "stile-exclude"
        self.assertEqual("*.cache\n", own.read_text())
        self.assertEqual(own.as_posix(), git("config", "--file", cw, "core.excludesFile", cwd=self.wsl))
        self.assertEqual("child", git("config", "--file", cw, "stile.parityFor", cwd=self.wsl))
        self.assertEqual("true", git("config", "--file", cw, "core.ignorecase", cwd=self.wsl))  # parity kept
        self.assertEqual([], self.run_heal())  # settled

    def test_find_strays_sees_only_worktrees_attached_to_a_windows_clone(self):
        root = Path(self.tmp.name, "work")
        def wt(rel, gitdir):
            d = root / rel
            d.mkdir(parents=True)
            (d / ".git").write_text("gitdir: " + gitdir)
            return d
        stray = wt("example-app.worktrees/a", "/mnt/d/repos/example-app/.git/worktrees/a")
        loose = wt("review-x", "/mnt/d/repos/example-app/.git/worktrees/review-x")
        wt("example-app.worktrees/b", "/home/j/work/example-app/.git/worktrees/b")
        wt("example-app.worktrees/a/nested", "/mnt/d/x")  # inside a checkout: never looked at
        (root / "example-app" / ".git").mkdir(parents=True)  # a clone
        self.assertEqual(sorted([str(stray), str(loose)]), heal.find_strays(str(root)))

    def test_digest_lists_repairs_and_each_problem_once(self):
        now = time.time()
        problem = heal._act("r", "main", "failed", "dirty root")
        heal.record("wsl", [problem], now - 7200)
        heal.record("wsl", [problem, heal._act("r", "config", "fixed", "pull.ff unset -> only")], now - 60)
        heal.record("wsl", [heal._act("r", "unlock", "fixed", "/old")], now - 3 * 86400)
        d = heal.digest("wsl", now)
        self.assertEqual(1, len(d["problems"]))
        self.assertEqual(["config"], [a["kind"] for a in d["fixed"]])


class ReleaseLeaseHealTest(unittest.TestCase):
    NOW = 100000.0

    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.addCleanup(self.d.cleanup)

    def put(self, name, **body):
        path = os.path.join(self.d.name, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(body["raw"] if "raw" in body else json.dumps(body))
        return path

    def heal(self, alive, dry=False):
        return heal.heal_release_leases("wsl", dry, state_dir=self.d.name, alive=lambda claim: claim['pid'] in alive, now=lambda: self.NOW)

    def test_dead_holders_go_live_ones_stay_even_when_old_each_logged(self):
        self.put("release-blocker.alpha.lease", pid=10, reason="r1", start=self.NOW - 600)
        self.put("seed-priority.beta.lease", pid=11, reason="r2", start=self.NOW - 600)
        self.put("release-blocker.gamma.lease", pid=12, reason="r3", start=self.NOW - 3 * 3600)
        self.put("release-blocker.delta.lease", pid=13, reason="r4", start=self.NOW - 600)
        self.put("lease.99.json", pid=99)  # a build lease: not this step's
        acts = self.heal(alive={12, 13})
        self.assertEqual(sorted(a["detail"].split(":")[0] for a in acts),
                         ["removed release-blocker.alpha.lease", "removed seed-priority.beta.lease"])
        self.assertTrue(all(a["status"] == "fixed" and a["kind"] == "release-lease" for a in acts))
        self.assertTrue(any("holder pid 10 is gone" in a["detail"] for a in acts))
        self.assertEqual(sorted(os.listdir(self.d.name)),  # gamma: alive though 3 h old, kept
                         ["lease.99.json", "release-blocker.delta.lease", "release-blocker.gamma.lease"])

    def test_pid_reuse_is_judged_by_the_recorded_process_start(self):
        from stile import admit
        me = admit.process_start(os.getpid())
        self.put("release-blocker.alpha.lease", pid=os.getpid(), reason="r", start=1.0, pid_start=me)
        self.put("release-blocker.beta.lease", pid=os.getpid(), reason="r", start=1.0, pid_start="1")  # another process had it
        self.put("release-blocker.gamma.lease", pid=2 ** 22 + 1, reason="r", start=1.0, pid_start="5")  # nobody runs
        self.put("release-blocker.delta.lease", pid=2 ** 22 + 2, reason="r", start=1.0)  # old claim: no identity, kept
        acts = heal.heal_release_leases("wsl", False, state_dir=self.d.name)
        self.assertEqual(sorted(a["detail"].split(":")[0] for a in acts),
                         ["removed release-blocker.beta.lease", "removed release-blocker.gamma.lease"])
        self.assertEqual(sorted(os.listdir(self.d.name)), ["release-blocker.alpha.lease", "release-blocker.delta.lease"])

    def test_a_new_claim_records_the_holders_start_identity(self):
        from stile import admit
        self.assertTrue(admit.claim_release_lease("wsl", "r", os.getpid(), "why", 1.0, state_dir=self.d.name))
        with open(os.path.join(self.d.name, "release-blocker.r.lease")) as f:
            self.assertEqual(json.load(f)["pid_start"], admit.process_start(os.getpid()))

    def test_dry_run_removes_nothing(self):
        self.put("release-blocker.alpha.lease", pid=10, reason="r", start=self.NOW - 600)
        acts = self.heal(alive=set(), dry=True)
        self.assertEqual(acts[0]["status"], "would")
        self.assertEqual(os.listdir(self.d.name), ["release-blocker.alpha.lease"])

    def test_a_fresh_torn_file_waits_an_old_one_goes(self):
        path = self.put("seed-priority.beta.lease", raw="{")
        os.utime(path, (self.NOW - 5, self.NOW - 5))
        with mock.patch("os.path.getmtime", return_value=self.NOW - 5):
            self.assertEqual(self.heal(alive=set()), [])
        with mock.patch("os.path.getmtime", return_value=self.NOW - 300):
            (act,) = self.heal(alive=set())
        self.assertIn("unreadable", act["detail"])

    def test_no_state_dir_is_nothing_to_do(self):
        self.assertEqual(heal.heal_release_leases("wsl", False, state_dir=os.path.join(self.d.name, "none")), [])


class BridgeRemoteTest(unittest.TestCase):
    def setUp(self):
        HealTest.setUp(self)
        git("remote", "remove", "windows", cwd=self.wsl)  # a newly registered repo: clone exists, remote does not

    run_heal = HealTest.run_heal
    kinds = HealTest.kinds

    def remote_state(self):
        r = subprocess.run(["git", "-C", self.wsl, "config", "--get-regexp", "^remote.windows"],
                           capture_output=True, text=True)
        return r.stdout

    def test_heal_adds_the_missing_remote(self):
        acts = self.run_heal()
        self.assertIn("bridge-remote", self.kinds(acts))
        self.assertEqual([], clones.bridge_remote_problems(self.m, "wsl", self.m.repos[0]))
        self.assertEqual("only", git("config", "--get", "pull.ff", cwd=self.wsl))

    def test_a_plain_path_remote_is_rewritten_and_the_act_says_what_changed(self):
        git("remote", "add", "windows", self.win, cwd=self.wsl)  # set by hand, as a plain path
        bridge = self.m.repos[0].bridge_url(self.m, "windows")
        acts = [a for a in self.run_heal() if a["kind"] == "bridge-remote"]
        self.assertEqual(1, len(acts))
        self.assertIn(f"url is {self.win}, want {bridge}", acts[0]["detail"])
        self.assertIn("pushurl is unset, want NO_PUSH", acts[0]["detail"])
        for extra in ("remote.windows.tagOpt=--no-tags", "pull.ff=only", "worktree.useRelativePaths=false",
                      "gc.worktreePruneExpire"):
            self.assertIn(extra, acts[0]["detail"])
        self.assertEqual(bridge, git("config", "--get", "remote.windows.url", cwd=self.wsl))
        self.assertEqual("NO_PUSH", git("config", "--get", "remote.windows.pushurl", cwd=self.wsl))
        self.assertIn("+refs/heads/*:refs/remotes/windows/*", git("config", "--get-all", "remote.windows.fetch", cwd=self.wsl))
        self.assertEqual("--no-tags", git("config", "--get", "remote.windows.tagOpt", cwd=self.wsl))

    def test_an_unreadable_config_is_an_error_not_an_unset_remote(self):
        real = clones.gitx.run_git

        def broken(m, p, repo, *args, **kw):
            if args[:1] == ("config",) and any(a.startswith("remote.windows") for a in args):
                return clones.gitx.GitResult(args, 128, "", "fatal: bad config line 1", False)
            return real(m, p, repo, *args, **kw)

        with mock.patch("stile.clones.gitx.run_git", broken):
            acts = [a for a in self.run_heal() if a["kind"] == "bridge-remote"]
        self.assertEqual(["failed"], [a["status"] for a in acts])
        self.assertIn("cannot read git config", acts[0]["detail"])
        self.assertNotIn("unset", acts[0]["detail"])
        self.assertEqual("", self.remote_state())  # configure never ran

    def test_a_second_run_changes_nothing(self):
        self.run_heal()
        before = self.remote_state()
        self.assertEqual([], [a for a in self.run_heal() if a["kind"] in ("bridge-remote", "config")])
        self.assertEqual(before, self.remote_state())

    def test_dry_run_writes_nothing(self):
        acts = self.run_heal(dry=True)
        self.assertIn("bridge-remote", self.kinds(acts, "would"))
        self.assertEqual("", self.remote_state())

    def test_a_repo_held_on_one_placement_is_left_alone(self):
        m = dataclasses.replace(self.m, repos=(dataclasses.replace(self.m.repos[0], placements=("wsl",)),))
        self.assertEqual([], clones.bridge_remote_problems(m, "wsl", m.repos[0]))


class AuditTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.script = os.path.join(self.tmp.name, "audit-deployment.sh")
        Path(self.script).write_text("#!/bin/bash\n")
        self.calls = []

    def fake(self, stdout, code=0):
        def run(argv, **kw):
            self.calls.append(argv)
            return subprocess.CompletedProcess(argv, code, stdout, "")
        return run

    def test_fixed_copies_are_reported(self):
        acts = heal.heal_audit("wsl", False, audit_script=self.script, run=self.fake(
            "FIXED /h/.example/launch.sh (was DRIFT)\nMATCH /h/work/bin/dotnet\n3 generated launchers\n"))
        self.assertEqual([("deployment", "fixed")], [(a["kind"], a["status"]) for a in acts])
        self.assertEqual(["bash", self.script, "--fix"], self.calls[0])

    def test_dry_run_reads_only(self):
        acts = heal.heal_audit("wsl", True, audit_script=self.script, run=self.fake(
            "DRIFT /h/.example/agent-state.sh\nMISSING /h/work/bin/dotnet\n", 1))
        self.assertEqual(["would", "would"], [a["status"] for a in acts])
        self.assertEqual(["bash", self.script], self.calls[0])

    def test_windows_or_no_audit_does_nothing(self):
        self.assertEqual([], heal.heal_audit("windows", False, audit_script=self.script, run=self.fake("")))
        self.assertEqual([], heal.heal_audit("wsl", False, run=self.fake("")))
        self.assertEqual([], self.calls)

    def test_a_named_script_that_does_not_exist_is_a_loud_failure(self):
        nope = os.path.join(self.tmp.name, "nope.sh")
        acts = heal.heal_audit("wsl", False, audit_script=nope, run=self.fake(""))
        self.assertEqual([("deployment", "failed")], [(a["kind"], a["status"]) for a in acts])
        self.assertIn("placements.wsl.audit_script", str(acts[0]))
        self.assertEqual([], self.calls)

    def test_a_failing_audit_is_reported(self):
        acts = heal.heal_audit("wsl", False, audit_script=self.script, run=self.fake("boom\n", 2))
        self.assertEqual(["failed"], [a["status"] for a in acts])
        self.assertEqual("audit", acts[0]["repo"])


class DotnetToolCacheTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache = os.path.join(self.tmp.name, "toolResolverCache")
        os.makedirs(os.path.join(self.cache, "1"))
        self.dll = os.path.join(self.tmp.name, "CSharpier.dll")
        Path(self.dll).write_text("")

    def entry(self, path, tfm="net10.0"):
        return {"Version": "1.2.6", "TargetFramework": tfm, "RuntimeIdentifier": "any", "Name": "csharpier",
                "Runner": "dotnet", "PathToExecutable": path}

    def write(self, name, entries):
        f = os.path.join(self.cache, "1", name)
        Path(f).write_text(json.dumps(entries), encoding="utf-8")
        return f

    def test_lookups_to_missing_files_are_dropped_and_live_ones_kept(self):
        f = self.write("csharpier", [self.entry(os.path.join(self.tmp.name, "moved", "CSharpier.dll"), "net9.0"),
                                     self.entry(self.dll)])
        acts = heal.heal_dotnet_tool_cache(False, cache_dir=self.cache)
        self.assertEqual([("tool-cache", "fixed")], [(a["kind"], a["status"]) for a in acts])
        self.assertEqual([self.entry(self.dll)], json.loads(Path(f).read_text(encoding="utf-8")))

    def test_a_file_with_no_live_lookup_is_removed(self):
        f = self.write("dotnet-coverage", [self.entry(os.path.join(self.tmp.name, "gone.dll"))])
        heal.heal_dotnet_tool_cache(False, cache_dir=self.cache)
        self.assertFalse(os.path.exists(f))

    def test_dry_run_and_healthy_cache_change_nothing(self):
        live = self.write("csharpier", [self.entry(self.dll)])
        stale = self.write("other", [self.entry(os.path.join(self.tmp.name, "gone.dll"))])
        acts = heal.heal_dotnet_tool_cache(True, cache_dir=self.cache)
        self.assertEqual([("other: 1 lookup(s) to missing files", "would")], [(a["detail"], a["status"]) for a in acts])
        self.assertTrue(os.path.exists(stale) and os.path.exists(live))

    def test_no_cache_does_nothing(self):
        self.assertEqual([], heal.heal_dotnet_tool_cache(False, cache_dir=os.path.join(self.tmp.name, "none")))


class SccacheHealTest(unittest.TestCase):
    """heal_sccache restarts the server only when --show-stats fails (example-direct sccache incident)."""
    M = machine_digested()
    BROKEN = Proc(1, "", "Failed to send data to or receive data from server\nCaused by: failed to fill whole buffer")
    OK = Proc(0, 'Compile requests 1\nCache location                  Local disk: "C:\\\\cache"\n', "")

    def script(self, stats):
        calls, queue = [], list(stats)

        def run(argv, timeout_s=60.0, env=None):
            calls.append(argv[1])
            if argv[1] == "--version":
                return Proc(0, "sccache 0.20.1\n", "")
            if argv[1] == "--show-stats":
                return queue.pop(0) if len(queue) > 1 else queue[0]
            return Proc(0, "", "")
        return run, calls

    def heal(self, stats, dry=False):
        run, calls = self.script(stats)
        return heal.heal_sccache(self.M, "windows", dry, run=run, env={}), calls

    def test_healthy_server_is_never_restarted(self):
        acts, calls = self.heal([self.OK])
        self.assertEqual([], acts)
        self.assertNotIn("--stop-server", calls)

    def test_broken_server_is_restarted_and_rechecked(self):
        acts, calls = self.heal([self.BROKEN, self.OK])
        self.assertEqual(["fixed"], [a["status"] for a in acts])
        self.assertEqual(["--stop-server", "--start-server"], [c for c in calls if c.endswith("-server")])

    def test_restart_that_does_not_help_is_reported_failed(self):
        acts, _ = self.heal([self.BROKEN])
        self.assertEqual(["failed"], [a["status"] for a in acts])

    def test_timeout_is_confirmed_then_restarted(self):
        timeout = Proc(-1, "", "timed out")
        acts, calls = self.heal([timeout, timeout, self.OK])
        self.assertEqual(["fixed"], [a["status"] for a in acts])
        self.assertEqual(1, calls.count("--stop-server"))

    def test_one_slow_answer_is_not_restarted(self):
        acts, calls = self.heal([Proc(-1, "", "timed out"), self.OK])
        self.assertEqual([], acts)
        self.assertNotIn("--stop-server", calls)

    WSL_STATS = Proc(0, 'Compile requests 1\nCache location                  Local disk: "/home/you/.cache/sccache"\n', "")
    WIN_STATS = Proc(0, 'Cache location                  Local disk: "H:\\\\cargo-build-cache\\\\sccache"\n', "")

    def heal_with(self, placement, stats, processes, dry=False):
        calls, queue = [], list(stats)

        def run(argv, timeout_s=60.0, env=None):
            calls.append((argv[1], env))
            if argv[1] == "--version":
                return Proc(0, "sccache 0.20.1\n", "")
            if argv[1] == "--show-stats":
                return queue.pop(0) if len(queue) > 1 else queue[0]
            if argv[0] in ("ps", "powershell.exe"):
                return processes
            return Proc(0, "", "")
        return heal.heal_sccache(self.M, placement, dry, run=run, env={}), calls

    def test_wrong_dir_is_restarted_with_this_placements_port_when_idle(self):
        raw = _raw()
        raw["placements"]["wsl"]["build"] = {"sccache_dir": "/home/you/.cache/sccache"}
        self.M = validate(raw, source="test", digest="a1b2c3d4" + "0" * 56)
        wrong = Proc(0, 'Cache location                  Local disk: "/tmp/other"\n', "")
        idle = Proc(0, "systemd systemd --user\nsccache /home/you/.local/bin/sccache\n", "")  # the bare server is not a build
        acts, calls = self.heal_with("wsl", [wrong, self.WSL_STATS], idle)
        self.assertEqual(["fixed"], [a["status"] for a in acts])
        stop = [e for c, e in calls if c == "--stop-server"]
        self.assertEqual([{"SCCACHE_SERVER_PORT": "4226", "SCCACHE_DIR": "/home/you/.cache/sccache"}], stop)

    def test_restart_is_deferred_while_builds_run(self):
        raw = _raw()
        raw["placements"]["wsl"]["build"] = {"sccache_dir": "/home/you/.cache/sccache"}
        self.M = validate(raw, source="test", digest="a1b2c3d4" + "0" * 56)
        wrong = Proc(0, 'Cache location                  Local disk: "/tmp/other"\n', "")
        for busy in ("cargo cargo clippy\n", "rustc rustc --crate-name x\n", "sccache sccache rustc -vV\n"):
            acts, calls = self.heal_with("wsl", [wrong], Proc(0, busy, ""))
            self.assertEqual(["skipped"], [a["status"] for a in acts], busy)
            self.assertIn("deferred: builds running", acts[0]["detail"])
            self.assertNotIn("--stop-server", [c for c, _ in calls])
        acts, calls = self.heal_with("wsl", [wrong], Proc(1, "", "ps failed"))
        self.assertIn("deferred", acts[0]["detail"])
        self.assertNotIn("--stop-server", [c for c, _ in calls])

    def test_windows_builds_are_read_from_the_process_list(self):
        raw = _raw()
        raw["placements"]["windows"]["build"] = {"sccache_dir": "H:\\cargo-build-cache\\sccache"}
        self.M = validate(raw, source="test", digest="a1b2c3d4" + "0" * 56)
        wrong = Proc(0, 'Cache location                  Local disk: "H:\\\\elsewhere"\n', "")
        server = Proc(0, 'sccache.exe|"H:\\dev\\cargo\\bin\\sccache.exe"\n', "")
        acts, _ = self.heal_with("windows", [wrong, self.WIN_STATS], server)
        self.assertEqual(["fixed"], [a["status"] for a in acts])
        client = Proc(0, 'sccache.exe|"H:\\dev\\cargo\\bin\\sccache.exe" rustc -vV\n', "")
        acts, _ = self.heal_with("windows", [wrong], client)
        self.assertIn("deferred: builds running", acts[0]["detail"])

    def test_the_other_placements_server_is_never_stopped(self):
        busy_or_not = Proc(0, "", "")
        other = Proc(0, 'Cache location                  Local disk: "/home/you/.cache/sccache"\n', "")
        acts, calls = self.heal_with("windows", [other], busy_or_not)
        self.assertEqual(["failed"], [a["status"] for a in acts])
        self.assertIn("wsl placement's server owns this port", acts[0]["detail"])
        self.assertNotIn("--stop-server", [c for c, _ in calls])

    def test_dry_run_only_reports(self):
        acts, calls = self.heal([self.BROKEN], dry=True)
        self.assertEqual(["would"], [a["status"] for a in acts])
        self.assertNotIn("--stop-server", calls)


if __name__ == "__main__":
    unittest.main()


class WorkDiskHealTest(unittest.TestCase):
    """heal_work_disk: re-attach and mount the declared work volume; fail closed; mount nothing undeclared."""

    MOUNT = "/home/you/work"
    VHDX = "D:\\WSL\\work\\work.vhdx"

    def setUp(self):
        raw = __import__("tests.fixtures", fromlist=["min_raw"]).min_raw()
        raw["placements"]["wsl"].update(work_vhdx=self.VHDX, work_gb=550)
        from tests.fixtures import validate
        self.m = validate(raw, source="t", digest="0" * 64)
        self.calls = []
        self.mounted = False
        self.device = False
        self.unit = False

    def fake_run(self, argv, **kw):
        self.calls.append(argv)
        if argv[-1] == self.MOUNT and "mount" in argv:
            ok = self.device and self.mount_works
            self.mounted = ok
            return subprocess.CompletedProcess(argv, 0 if ok else 32, "", "" if ok else "mount: special device does not exist")
        if "wsl.exe" in argv[0] or argv[:3] == ["sudo", "-n", "systemctl"] or argv[:2] == ["systemctl", "restart"]:
            self.device = self.attach_works
        return subprocess.CompletedProcess(argv, 0, "", "")

    mount_works = True
    attach_works = True

    def heal(self, dry=False, euid=1000, m=None):
        return heal.heal_work_disk(
            m or self.m, "wsl", dry, run=self.fake_run, is_mounted=lambda path: self.mounted,
            exists=lambda path: self.device if path.startswith("/dev/disk/by-label/") else self.unit,
            unit_file="/unit", euid=euid, wait_s=0, sleep=lambda s: None)

    def test_nothing_to_do_when_mounted_or_undeclared_or_windows(self):
        self.mounted = True
        self.assertEqual(self.heal(), [])
        self.mounted = False
        raw = __import__("tests.fixtures", fromlist=["min_raw"]).min_raw()
        from tests.fixtures import validate
        undeclared = validate(raw, source="t", digest="0" * 64)
        self.assertEqual(self.heal(m=undeclared), [])
        self.assertEqual(heal.heal_work_disk(self.m, "windows", False, run=self.fake_run), [])
        self.assertEqual(self.calls, [])

    def test_dry_run_changes_nothing(self):
        acts = self.heal(dry=True)
        self.assertEqual([(a["kind"], a["status"]) for a in acts], [("mount", "would")])
        self.assertEqual(self.calls, [])

    def test_without_the_service_it_runs_wsl_exe_then_mounts(self):
        acts = self.heal()
        self.assertEqual([(a["kind"], a["status"]) for a in acts], [("mount", "fixed")])
        self.assertEqual(self.calls, [[heal.WSL_EXE, "--mount", "--vhd", self.VHDX, "--bare"],
                                      ["sudo", "-n", "mount", self.MOUNT]])

    def test_with_the_service_it_restarts_the_service_as_root(self):
        self.unit = True
        acts = self.heal(euid=0)
        self.assertEqual(acts[0]["status"], "fixed")
        self.assertEqual(self.calls, [["systemctl", "restart", "work-attach.service"], ["mount", self.MOUNT]])

    def test_an_attached_disk_is_only_mounted(self):
        self.device = True
        self.heal()
        self.assertEqual(self.calls, [["sudo", "-n", "mount", self.MOUNT]])

    def test_fails_closed_when_the_disk_does_not_appear(self):
        self.attach_works = False
        acts = self.heal()
        self.assertEqual(acts[0]["status"], "failed")
        self.assertIn("did not appear", acts[0]["detail"])
        self.assertFalse(any("mount" == c[-2] for c in self.calls))  # never mounted

    def test_fails_closed_when_mount_fails(self):
        self.mount_works = False
        acts = self.heal()
        self.assertEqual(acts[0]["status"], "failed")
        self.assertIn("Nothing was written there", acts[0]["detail"])
        self.assertIn("special device", acts[0]["detail"])

    def test_a_failed_work_disk_stops_the_other_repairs(self):
        self.mount_works = False
        failed = self.heal()
        with mock.patch("stile.heal.heal_work_disk", lambda m, p, dry: failed), \
                mock.patch("stile.heal.heal_strays", side_effect=AssertionError("must not run")):
            acts = heal.heal(self.m, "wsl", dry=False)
        self.assertEqual([a["status"] for a in acts], ["failed"])


class BridgeHealTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        _, _, self.m = two_clones(self.tmp.name, self)
        self.calls = []
        sleep = mock.patch("stile.heal.time.sleep", lambda s: None)
        sleep.start()
        self.addCleanup(sleep.stop)

    def run_fake(self, argv, **kw):
        self.calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    def test_a_dead_windows_bridge_is_ended_and_run_again_from_wsl(self):
        win_port = self.m.placements["windows"].bridge_port
        state = {"up": False}

        def probe(host, port):
            return port != win_port or state["up"]

        def run(argv, **kw):
            self.calls.append(argv)
            state["up"] = argv[1] == "/Run"
            return subprocess.CompletedProcess(argv, 0, "", "")

        acts = heal.heal_bridge(self.m, "wsl", False, probe=probe, run=run)
        self.assertEqual([("bridge", "fixed")], [(a["kind"], a["status"]) for a in acts])
        self.assertEqual(["/End", "/Run"], [c[1] for c in self.calls])

    def test_answering_bridges_are_left_alone_and_dry_run_only_reports(self):
        self.assertEqual([], heal.heal_bridge(self.m, "wsl", False, probe=lambda h, p: True, run=self.run_fake))
        acts = heal.heal_bridge(self.m, "wsl", True, probe=lambda h, p: False, run=self.run_fake)
        self.assertEqual(["would", "would"], [a["status"] for a in acts])
        self.assertEqual([], self.calls)

    def test_a_bridge_that_stays_down_is_reported_failed(self):
        acts = heal.heal_bridge(self.m, "wsl", False, probe=lambda h, p: False, run=self.run_fake)
        self.assertEqual({"failed"}, {a["status"] for a in acts})

    def test_a_paused_bridge_is_left_stopped(self):
        marker = heal.bridge_pause_file(self.tmp.name)
        Path(marker).write_text("")
        acts = heal.heal_bridge(self.m, "wsl", False, probe=lambda h, p: False, run=self.run_fake, state=self.tmp.name)
        self.assertEqual([], acts)
        self.assertEqual([], self.calls)


class DoctorAndHealAgreeTest(unittest.TestCase):
    """doctor's D-R4 and heal's bridge-remote step are one test: doctor fails exactly when heal would act."""

    def setUp(self):
        BridgeRemoteTest.setUp(self)

    run_heal = HealTest.run_heal

    def states(self):
        bridge = self.m.repos[0].bridge_url(self.m, "windows")
        spec = "+refs/heads/*:refs/remotes/windows/*"

        def right():
            git("remote", "add", "windows", bridge, cwd=self.wsl)
            git("remote", "set-url", "--push", "windows", "NO_PUSH", cwd=self.wsl)

        def plain():
            git("remote", "add", "windows", self.win, cwd=self.wsl)
            git("remote", "set-url", "--push", "windows", "NO_PUSH", cwd=self.wsl)

        def wrong_push():
            right()
            git("remote", "set-url", "--push", "windows", bridge, cwd=self.wsl)

        def no_push():
            git("remote", "add", "windows", bridge, cwd=self.wsl)

        def wrong_spec():
            right()
            git("config", "--replace-all", "remote.windows.fetch", "+refs/heads/*:refs/remotes/origin/*", cwd=self.wsl)

        return {"missing": (lambda: None, True), "plain": (plain, True), "wrong-pushurl": (wrong_push, True),
                "no-pushurl": (no_push, True), "wrong-fetch": (wrong_spec, True), "right": (right, False)}

    def doctor_status(self):
        from stile import doctor
        from stile.doctor import DoctorCtx

        def run(argv, timeout_s=60.0, env=None):
            r = subprocess.run(argv, capture_output=True, text=True)
            return Proc(r.returncode, r.stdout, r.stderr)

        ctx = DoctorCtx(run=run, read_file=lambda f: None, now=time.time, other_doctor=None, env={},
                        listdir=lambda d: [], find_clones=lambda r, p: [], mtime=lambda f: None,
                        exists=os.path.exists)
        (res,) = doctor.check_dr4(self.m, "wsl", ctx)
        return res.status

    def test_doctor_fails_exactly_when_heal_would_act(self):
        for name, (setup, wrong) in self.states().items():
            with self.subTest(name):
                for key in ("url", "pushurl", "fetch"):
                    subprocess.run(["git", "-C", self.wsl, "config", "--unset-all", f"remote.windows.{key}"],
                                   capture_output=True)
                setup()
                heal_acts = [a for a in self.run_heal(dry=True) if a["kind"] == "bridge-remote"]
                self.assertEqual(wrong, bool(heal_acts))
                self.assertEqual("fail" if wrong else "ok", self.doctor_status())


class HealUnitsTest(unittest.TestCase):
    """heal repairs drift from the declared list (ADR 0008), all against a temp root and a fake systemctl."""
    TIMER = "example-cleanup.timer"

    def setUp(self):
        from tests.test_install import FakeRun, M, wsl_paths
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = os.path.realpath(self._tmp.name)
        self.M = M
        self.paths = wsl_paths(self.tmp)
        self.run_ = FakeRun()
        os.makedirs(self.paths.units_dir)
        self.write_entry()

    def write_entry(self, interval="1h"):
        with open(os.path.join(self.paths.units_dir, "e.toml"), "w") as f:
            f.write(f'[[unit]]\nname = "{self.TIMER}"\nowner = "example-tool"\nplacement = "wsl-user"\ntemplate = "t.timer"\n')
        with open(os.path.join(self.paths.units_dir, "t.timer"), "w") as f:
            f.write(f"[Timer]\nOnUnitActiveSec={interval}\n")

    def heal_units(self, dry=False):
        from stile import install
        env = {"HOME": self.paths.home}
        with mock.patch("stile.heal.user_env", lambda e: e):
            acts = heal.heal_units(self.M, "wsl", dry, run=self.run_, env=env, root=self.paths.root)
        return [a for a in acts if a["repo"] == self.TIMER or a["kind"] != "unit" or a["status"] != "failed"], acts

    def own(self, acts):
        return [a for a in acts if a["repo"] == self.TIMER]

    def test_a_missing_unit_is_installed_and_enabled(self):
        _, acts = self.heal_units()
        (a,) = self.own(acts)
        self.assertEqual(a["status"], "fixed")
        self.assertIn("example-tool", a["detail"])
        self.assertIn(self.TIMER, self.run_.enabled)
        self.assertEqual(self.own(self.heal_units()[1]), [])  # converged: nothing more to do

    def test_dry_run_changes_nothing(self):
        _, acts = self.heal_units(dry=True)
        (a,) = self.own(acts)
        self.assertEqual(a["status"], "would")
        self.assertEqual(self.run_.mutating(), [])
        self.assertFalse(os.path.exists(os.path.join(self.paths.home, ".config/systemd/user", self.TIMER)))

    def test_a_stopped_or_edited_unit_is_repaired(self):
        self.heal_units()
        self.run_.enabled.discard(self.TIMER)
        self.assertEqual([a["status"] for a in self.own(self.heal_units()[1])], ["fixed"])
        self.write_entry("2h")
        (a,) = self.own(self.heal_units()[1])
        self.assertIn("differs from its template", a["detail"])
        self.assertIn(["systemctl", "--user", "restart", self.TIMER], self.run_.calls)

    def test_a_removed_entry_is_retired(self):
        self.heal_units()
        os.remove(os.path.join(self.paths.units_dir, "e.toml"))
        (a,) = self.own(self.heal_units()[1])
        self.assertEqual(a["status"], "fixed")
        self.assertIn("no longer declared", a["detail"])
        self.assertNotIn(self.TIMER, self.run_.enabled)

    def test_a_root_owned_unit_is_reported_not_written(self):
        _, acts = self.heal_units()
        system = [a for a in acts if a["repo"] == "stile-bridge.service"]
        self.assertEqual([a["status"] for a in system], ["failed"])
        self.assertIn("stile install --system", system[0]["detail"])
        self.assertFalse(os.path.exists(os.path.join(self.paths.root, "etc/systemd/system/stile-bridge.service")))

    def test_a_broken_declaration_is_one_failed_act(self):
        with open(os.path.join(self.paths.units_dir, "e.toml"), "w") as f:
            f.write("[[unit]]\nname = 1\n")
        _, acts = self.heal_units()
        bad = [a for a in acts if a["kind"] == "units"]
        self.assertEqual([a["status"] for a in bad], ["failed"])
        self.assertIn("e.toml", bad[0]["detail"])

    def test_an_unreadable_folder_retires_nothing_but_the_rest_converges(self):
        self.heal_units()
        with open(os.path.join(self.paths.units_dir, "e.toml"), "w") as f:
            f.write("[[unit\n")
        self.run_.calls.clear()
        _, acts = self.heal_units()
        self.assertTrue(any(a["kind"] == "units" and a["status"] == "failed" for a in acts))
        self.assertNotIn(["systemctl", "--user", "disable", "--now", self.TIMER], self.run_.calls)
        self.assertTrue(os.path.exists(os.path.join(self.paths.home, ".config/systemd/user", self.TIMER)))

    def test_a_unit_that_will_not_disable_is_a_failed_act_and_is_retried(self):
        self.heal_units()
        os.remove(os.path.join(self.paths.units_dir, "e.toml"))
        self.run_.fail.append(["systemctl", "disable"])
        (a,) = self.own(self.heal_units()[1])
        self.assertEqual(a["status"], "failed")
        self.assertTrue(os.path.exists(os.path.join(self.paths.home, ".config/systemd/user", self.TIMER)))
        (a,) = self.own(self.heal_units()[1])
        self.assertEqual(a["status"], "fixed")
