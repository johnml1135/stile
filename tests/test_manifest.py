"""The repo manifest (docs/adr/0007): schema, the cache, origin/main without a checkout, the moved machine.toml keys,
doctor D-M1/D-M2, and the follow-main refresh. Everything runs on temp repos and fakes."""
import dataclasses
import os
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from stile import doctor, follow, gitx, heal, install, manifest
from stile.errors import MachineError, Refused
from stile.machine import FollowMain, Tool
from stile.paths import paths_for
from tests.fixtures import git, machine_from_raw, manifest_text, min_raw, two_clones, validate
from tests.test_doctor_repo import Fake


def repo_with(text: str | None, **raw_over):
    raw = min_raw()
    raw["repos"][0].update(raw_over)
    m = validate(raw, manifests={"r": text} if text is not None else None, strict=False)
    return m, m.repos[0]


class SchemaTest(unittest.TestCase):
    def parse(self, text, **over):
        m, _ = repo_with(None, **over)
        return manifest.parse(text, m.repos[0])

    def test_full_manifest(self):
        mf = self.parse(manifest_text({"command": ["pwsh", "-File", "b.ps1"], "producer_admits": True,
                                             "ignore_paths": ["docs/**"], "quiet_seconds": 300, "max_stale_seconds": 1200},
                                      tools=[{"name": "sccache", "why": "cache", "fix": "install it", "placements": ["wsl"]}]))
        self.assertEqual(mf.modes["seed"], ("pwsh", "-File", "b.ps1"))
        self.assertEqual(mf.seed, FollowMain("seed-main", ("pwsh", "-File", "b.ps1"), True, ("docs/**",), 300, 1200))
        self.assertEqual(mf.tools, (Tool("sccache", "cache", "install it", ("wsl",)),))

    def test_schema_only_has_no_seed(self):
        mf = self.parse(manifest_text())
        self.assertIsNone(mf.seed)
        self.assertEqual(mf.tools, ())

    def test_bad_manifests_name_the_key(self):
        bad = {
            "schema = 2\n": "schema",
            "schema = 1\nextra = 1\n": "extra",
            "schema = 1\n[land]\nroute = 'pr'\n": "land",  # the route is machine.toml's, not the manifest's
            "schema = 1\n[seed]\nproducer = 'nope'\n": "seed.producer",
            "schema = 1\n[build.modes]\na = []\n": "build.modes.a",
            "schema = 1\n[build.modes]\na = ['x']\n[seed]\nproducer = 'a'\njobs = 4\n": "seed.jobs",
            "schema = 1\n[build.modes]\na = ['x']\n[seed]\nproducer = 'a'\nproducer_admits = 'yes'\n": "seed.producer_admits",
            "schema = 1\n[build.modes]\na = ['x']\n[seed]\nproducer = 'a'\nworktree = '../x'\n": "seed.worktree",
            "schema = 1\n[build.modes]\na = ['x']\n[seed]\nproducer = 'a'\nquiet_seconds = 300\nmax_stale_seconds = 100\n": "seed.max_stale_seconds",
            "schema = 1\n[[tools]]\nname = 'a/b'\n": "tools[0].name",
            "schema = 1\n[[tools]]\nname = 'a'\n[[tools]]\nname = 'a'\n": "tools[1].name",
            "not toml [": "file",
        }
        for text, key in bad.items():
            with self.assertRaises(MachineError, msg=text) as cm:
                self.parse(text)
            self.assertIn(key, str(cm.exception), text)
        for g in ("**", "*/**", "*", "docs/[ab]*", "*.{md,txt}", "/docs/**"):
            with self.assertRaises(MachineError, msg=g):
                self.parse(manifest_text({"command": ["x"], "ignore_paths": [g]}))

    def test_seed_needs_wsl(self):
        with self.assertRaises(MachineError):
            self.parse(manifest_text({"command": ["x"]}), placements=["windows"])


class MachineFileTest(unittest.TestCase):
    def test_follow_main_is_rejected_naming_the_manifest_key(self):
        from stile import machine
        r = min_raw()
        r["repos"][0]["follow_main"] = {"command": ["x"]}
        with self.assertRaises(MachineError) as cm:
            machine.validate(r, source="t")
        for needle in ("repos[0].follow_main", "[seed]", ".stile/manifest.toml"):
            self.assertIn(needle, str(cm.exception))

    def test_merge_stays_in_machine_toml(self):
        from stile import machine
        self.assertEqual(machine.validate(min_raw(), source="t").repos[0].merge, "windows")
        r = min_raw()
        del r["repos"][0]["merge"]
        with self.assertRaises(MachineError):
            machine.validate(r, source="t")

    def test_bad_manifest_never_stops_the_machine_loading(self):
        from stile import machine
        m = machine.validate(min_raw(), source="t", manifests={"r": "schema = 1\nbogus = 1\n"})
        r = m.repos[0]
        self.assertEqual(r.merge, "windows")
        self.assertIsNone(r.follow_main)
        self.assertIn("bogus", r.manifest_error)

    def test_a_repo_without_a_manifest_is_quiet(self):
        m, r = repo_with(None)
        self.assertIsNone(r.manifest)
        self.assertEqual(r.manifest_error, "")
        ctx = Fake().ctx()
        self.assertEqual(doctor.check_dm1(m, "wsl", ctx), [])
        self.assertEqual(doctor.check_dm2(m, "wsl", ctx), [])


class OriginTest(unittest.TestCase):
    """The manifest is read from origin/main with no checkout of it, and cached."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.win, self.wsl, self.m = two_clones(self.tmp.name, self)
        self.state = os.path.join(self.tmp.name, "state")
        self.repo = self.m.repos[0]

    def publish(self, text: str):
        git("checkout", "-q", "-B", "main", cwd=self.win)
        os.makedirs(os.path.join(self.win, ".stile"), exist_ok=True)
        Path(self.win, ".stile", "manifest.toml").write_text(text)
        git("add", ".stile/manifest.toml", cwd=self.win)
        git("commit", "-m", "manifest", cwd=self.win)
        git("push", "origin", "main", cwd=self.win)
        git("fetch", "origin", cwd=self.wsl)

    def test_read_from_origin_main_without_a_checkout(self):
        self.publish(manifest_text({"command": ["true"], "quiet_seconds": 3}))
        self.assertFalse(os.path.exists(os.path.join(self.wsl, ".stile")))  # wsl's working tree has no manifest
        r = manifest.refresh(self.m, "wsl", self.repo, self.state)
        self.assertEqual(r.follow_main.quiet_seconds, 3)
        self.assertTrue(os.path.exists(manifest.cache_file(self.state, "r")))

    def test_cache_is_what_load_reads_and_refresh_updates_it(self):
        self.publish(manifest_text({"command": ["true"], "quiet_seconds": 2}))
        jobs = lambda r: r.follow_main.quiet_seconds
        self.assertEqual(jobs(manifest.refresh(self.m, "wsl", self.repo, self.state)), 2)
        self.publish(manifest_text({"command": ["true"], "quiet_seconds": 7}))
        self.assertEqual(jobs(manifest.attach_cached(self.m, "wsl", self.state).repos[0]), 2)  # load never reads git once cached
        self.assertEqual(jobs(manifest.refresh(self.m, "wsl", self.repo, self.state)), 7)
        self.assertEqual(jobs(manifest.attach_cached(self.m, "wsl", self.state).repos[0]), 7)

    def test_first_load_fills_the_cache_from_origin(self):
        self.publish(manifest_text())
        self.assertEqual(manifest.attach_cached(self.m, "wsl", self.state).repos[0].merge, "windows")
        self.assertEqual(manifest.read_cache(self.state, "r"), manifest_text())

    def test_no_manifest_at_origin_is_cached_as_none(self):
        r = manifest.refresh(self.m, "wsl", self.repo, self.state)
        self.assertIsNone(r.manifest)
        self.assertEqual(manifest.read_cache(self.state, "r"), "")

    def test_unreadable_origin_keeps_the_cache(self):
        manifest.write_cache(self.state, "r", manifest_text({"command": ["true"], "quiet_seconds": 9}))
        gone = dataclasses.replace(self.m, placements={**self.m.placements, "wsl": dataclasses.replace(self.m.placements["wsl"], repos_root="/nonexistent-root")})
        self.assertEqual(manifest.refresh(gone, "wsl", gone.repos[0], self.state).follow_main.quiet_seconds, 9)

    def test_follow_main_round_reads_the_seed_rules_from_origin(self):
        self.publish(manifest_text({"command": ["true"], "quiet_seconds": 5}))
        seen = {}

        def refresh(m, p, repo, state):
            out = manifest.refresh(m, p, repo, state)
            seen["quiet"] = out.follow_main and out.follow_main.quiet_seconds
            return out

        paths = paths_for("wsl", {"HOME": self.tmp.name})
        repo = dataclasses.replace(self.repo, follow_main=None)  # the machine had no seed facts (empty cache)
        with self.assertRaises(Refused):  # the round then needs gh and a clone setup; it must at least get past the manifest
            follow.run_round(self.m, "wsl", repo, paths, now=True, d=follow.Deps(refresh=refresh, run=lambda a, t: (_ for _ in ()).throw(Refused("stop here"))))
        self.assertEqual(seen["quiet"], 5)

    def test_follow_main_without_a_seed_declaration_refuses_naming_the_manifest(self):
        self.publish(manifest_text())
        paths = paths_for("wsl", {"HOME": self.tmp.name})
        with self.assertRaises(Refused) as cm:
            follow.run_round(self.m, "wsl", self.repo, paths, now=True)
        self.assertIn(".stile/manifest.toml", str(cm.exception))


class FailureIsNotAbsenceTest(unittest.TestCase):
    """A read error never becomes "origin/main has no manifest"; the cache is keyed on the origin/main sha."""

    setUp = OriginTest.setUp
    publish = OriginTest.publish

    def seeded(self, jobs=2):
        self.publish(manifest_text({"command": ["true"], "quiet_seconds": jobs}))
        r, status = manifest.refresh_status(self.m, "wsl", self.repo, self.state)
        self.assertEqual((status, r.follow_main.quiet_seconds), ("ok", jobs))
        return r

    def failing(self, verb):
        real = gitx.run_git

        def run_git(m, p, repo, *args, **kw):
            if verb in args:
                return gitx.GitResult(("git", *args), 128, "", "fatal: boom", False)
            return real(m, p, repo, *args, **kw)
        return mock.patch("stile.manifest.gitx.run_git", run_git)

    def test_a_git_error_keeps_the_cached_manifest(self):
        self.seeded()
        self.publish(manifest_text({"command": ["true"], "quiet_seconds": 5}))  # a new sha, so a read is attempted
        for verb in ("ls-tree", "show"):
            with self.failing(verb):
                r, status = manifest.refresh_status(self.m, "wsl", self.repo, self.state)
            self.assertEqual((status, r.follow_main.quiet_seconds), ("unconfirmed", 2), verb)
        self.assertEqual(manifest.refresh_status(self.m, "wsl", self.repo, self.state)[1], "ok")

    def test_a_first_read_error_caches_nothing(self):
        self.publish(manifest_text({"command": ["true"]}))
        with self.failing("ls-tree"):
            r, status = manifest.refresh_status(self.m, "wsl", self.repo, self.state)
        self.assertEqual((status, r.follow_main), ("unconfirmed", None))
        self.assertIsNone(manifest.read_cache(self.state, "r"))
        self.assertFalse(manifest.confirmed(self.state, "r"))

    def test_a_missing_origin_main_keeps_the_cache_and_is_remembered(self):
        self.seeded()
        git("update-ref", "-d", "refs/remotes/origin/main", cwd=self.wsl)
        r, status = manifest.refresh_status(self.m, "wsl", self.repo, self.state)
        self.assertEqual((status, r.follow_main.quiet_seconds), ("unconfirmed", 2))
        self.assertFalse(manifest.confirmed(self.state, "r"))
        self.assertEqual(manifest.read_key(self.state, "r"), manifest.NO_ORIGIN)

    def test_a_repo_without_origin_main_is_probed_once(self):
        git("update-ref", "-d", "refs/remotes/origin/main", cwd=self.wsl)
        calls = []
        real = gitx.run_git
        with mock.patch("stile.manifest.gitx.run_git", lambda *a, **k: calls.append(a[3:]) or real(*a, **k)):
            manifest.attach_cached(self.m, "wsl", self.state)
            first = len(calls)
            manifest.attach_cached(self.m, "wsl", self.state)
            manifest.attach_cached(self.m, "wsl", self.state)
        self.assertGreater(first, 0)
        self.assertEqual(len(calls), first)

    def test_an_unchanged_sha_reads_nothing(self):
        self.seeded()
        calls = []
        real = gitx.run_git
        with mock.patch("stile.manifest.gitx.run_git", lambda *a, **k: calls.append(a[3]) or real(*a, **k)):
            manifest.refresh(self.m, "wsl", self.repo, self.state)
        self.assertEqual(calls, ["rev-parse"])

    def test_install_leaves_a_unit_alone_when_the_manifest_was_not_read(self):
        from tests.test_install import FakeRun
        paths = paths_for("wsl", {"HOME": os.path.join(self.tmp.name, "home")})
        noseed = dataclasses.replace(self.m, repos=(dataclasses.replace(self.repo, follow_main=None),))
        for state_key, disables in ((None, False), (manifest.NO_ORIGIN, False), ("a" * 40, True)):
            if state_key:
                manifest.write_cache(paths.state, "r", "", state_key)
            fr = FakeRun()
            fr.enabled.add("stile-follow-main@r.service")
            step = install.step_follow_main(noseed, "wsl", False, paths, fr)
            disabled = ["disable", "--now", "stile-follow-main@r.service"] in [c[2:] for c in fr.calls if c[:2] == ["systemctl", "--user"]]
            self.assertEqual(disabled, disables, state_key)
            if not disables:
                self.assertIn("left as it is", step["detail"])

    def test_a_sha_key_without_a_readable_cache_keeps_the_unit(self):
        from tests.test_install import FakeRun
        paths = paths_for("wsl", {"HOME": os.path.join(self.tmp.name, "home")})
        noseed = dataclasses.replace(self.m, repos=(dataclasses.replace(self.repo, follow_main=None),))
        for damage in ("deleted", "garbled"):
            manifest.write_cache(paths.state, "r", "", "a" * 40)
            if damage == "deleted":
                os.remove(manifest.cache_file(paths.state, "r"))
            else:
                with open(manifest.cache_file(paths.state, "r"), "w") as f:
                    f.write("[[tools\n")
            self.assertFalse(manifest.confirmed(paths.state, "r"), damage)
            fr = FakeRun()
            fr.enabled.add("stile-follow-main@r.service")
            with mock.patch("stile.manifest.gitx.run_git", side_effect=OSError("git unreadable")):
                step = install.step_follow_main(noseed, "wsl", False, paths, fr)
            self.assertNotIn(["disable", "--now", "stile-follow-main@r.service"],
                             [c[2:] for c in fr.calls if c[:2] == ["systemctl", "--user"]], damage)
            self.assertIn("left as it is", step["detail"], damage)

    def test_install_user_and_heal_refresh_the_cache_on_both_placements(self):
        from tests.test_install import FakeRun
        self.publish(manifest_text({"command": ["true"], "quiet_seconds": 6}))
        for p in ("wsl", "windows"):
            state = os.path.join(self.tmp.name, "st-" + p)
            paths = dataclasses.replace(paths_for("wsl", {"HOME": os.path.join(self.tmp.name, "h")}), state=state)
            clone = {"wsl": self.wsl, "windows": self.win}[p]
            self.assertTrue(os.path.isdir(clone))
            with mock.patch.dict(install.STEPS, {(p, "user"): ()}):
                install.install(self.m, p, "user", dry=False, paths=paths, run=FakeRun())
            self.assertIn("quiet_seconds = 6", manifest.read_cache(state, "r") or "", p)
        state = os.path.join(self.tmp.name, "st-heal")
        with mock.patch.dict(os.environ, {"HOME": os.path.join(self.tmp.name, "hh")}), \
                mock.patch("stile.heal.heal_work_disk", lambda *a: []), mock.patch("stile.heal.heal_strays", lambda *a: []), \
                mock.patch("stile.heal.paths_for", lambda p, env: dataclasses.replace(paths_for("wsl", {"HOME": "/h"}), state=state)):
            heal.heal(self.m, "wsl", dry=False, only={"nothing"})
        self.assertIn("quiet_seconds = 6", manifest.read_cache(state, "r") or "")



class DoctorTest(unittest.TestCase):
    def test_declared_tools_are_checked_generically(self):
        m, _ = repo_with(manifest_text(tools=[{"name": "sccache", "fix": "cargo install sccache"}, {"name": "win-only", "placements": ["windows"]}]))
        ctx = Fake().ctx(which=lambda n: "/usr/bin/" + n if n == "git" else None)
        got = doctor.check_dm2(m, "wsl", ctx)
        self.assertEqual([(r.detail["tool"], r.status) for r in got], [("sccache", "fail")])
        self.assertEqual(got[0].fix, "cargo install sccache")
        ctx = Fake().ctx(which=lambda n: "/usr/bin/" + n)
        self.assertEqual([r.status for r in doctor.check_dm2(m, "wsl", ctx)], ["ok"])

    def test_manifest_states(self):
        ctx = Fake().ctx()
        m, _ = repo_with(manifest_text())
        self.assertEqual(doctor.check_dm1(m, "wsl", ctx)[0].status, "ok")
        m, _ = repo_with("schema = 1\nbogus = 1\n")
        r = doctor.check_dm1(m, "wsl", ctx)[0]
        self.assertEqual(r.status, "fail")
        self.assertIn("bogus", r.summary)


if __name__ == "__main__":
    unittest.main()
