"""The repo manifest (docs/adr/0007): schema, the cache, origin/main without a checkout, the moved machine.toml keys,
doctor D-M1/D-M2, and the refresh. Everything runs on temp repos and fakes."""
import dataclasses
import os
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from stile import doctor, gitx, heal, install, manifest
from stile.errors import MachineError
from stile.machine import Tool
from stile.paths import paths_for
from tests.fixtures import git, machine_from_raw, manifest_text, min_raw, two_clones, validate
from tests.test_doctor_repo import Fake


def repo_with(text: str | None, **raw_over):
    raw = min_raw()
    raw["repos"][0].update(raw_over)
    m = validate(raw, manifests={"r": text} if text is not None else None, strict=False)
    return m, m.repos[0]


def tool_text(name: str) -> str:
    """A manifest that declares one tool: what the refresh tests read back."""
    return manifest_text(tools=[{"name": name}])


def tool_of(r) -> str:
    return r.manifest.tools[0].name


class SchemaTest(unittest.TestCase):
    def parse(self, text, **over):
        m, _ = repo_with(None, **over)
        return manifest.parse(text, m.repos[0])

    def test_full_manifest(self):
        mf = self.parse(manifest_text(tools=[{"name": "sccache", "why": "cache", "fix": "install it", "placements": ["wsl"]}]))
        self.assertEqual(mf.tools, (Tool("sccache", "cache", "install it", ("wsl",)),))

    def test_seed_and_incremental_tables_are_accepted_and_ignored(self):
        """Repositories still carry them: they must not cost the repo its other rules, on any placement."""
        text = ("schema = 1\n[build.modes]\nseed = ['x']\n[build.incremental]\ncommand = ['x']\ncounter = 'any'\n"
                "[seed]\nproducer = 'seed'\nworktree = 'seed-main'\nquiet_seconds = 300\n[worktree]\nkeep = ['notes/**']\n"
                "[[tools]]\nname = 'sccache'\n")
        for placements in (["wsl", "windows"], ["windows"]):
            mf = self.parse(text, placements=placements)
            self.assertEqual((mf.modes["seed"], mf.worktree_keep, mf.tools[0].name), (("x",), ("notes/**",), "sccache"))

    def test_bad_manifests_name_the_key(self):
        bad = {
            "schema = 2\n": "schema",
            "schema = 1\nextra = 1\n": "extra",
            "schema = 1\n[land]\nroute = 'pr'\n": "land",  # the route is machine.toml's, not the manifest's
            "schema = 1\n[build.modes]\na = []\n": "build.modes.a",
            "schema = 1\n[[tools]]\nname = 'a/b'\n": "tools[0].name",
            "schema = 1\n[[tools]]\nname = 'a'\n[[tools]]\nname = 'a'\n": "tools[1].name",
            "not toml [": "file",
        }
        for text, key in bad.items():
            with self.assertRaises(MachineError, msg=text) as cm:
                self.parse(text)
            self.assertIn(key, str(cm.exception), text)

class MachineFileTest(unittest.TestCase):
    def test_follow_main_is_an_unknown_key(self):
        from stile import machine
        r = min_raw()
        r["repos"][0]["follow_main"] = {"command": ["x"]}
        with self.assertRaises(MachineError) as cm:
            machine.validate(r, source="t")
        self.assertIn("repos[0].follow_main", str(cm.exception))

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
        self.assertIsNone(r.manifest)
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
        self.publish(tool_text("t3"))
        self.assertFalse(os.path.exists(os.path.join(self.wsl, ".stile")))  # wsl's working tree has no manifest
        r = manifest.refresh(self.m, "wsl", self.repo, self.state)
        self.assertEqual(tool_of(r), "t3")
        self.assertTrue(os.path.exists(manifest.cache_file(self.state, "r")))

    def test_cache_is_what_load_reads_and_refresh_updates_it(self):
        self.publish(tool_text("t2"))
        self.assertEqual(tool_of(manifest.refresh(self.m, "wsl", self.repo, self.state)), "t2")
        self.publish(tool_text("t7"))
        self.assertEqual(tool_of(manifest.attach_cached(self.m, "wsl", self.state).repos[0]), "t2")  # load never reads git once cached
        self.assertEqual(tool_of(manifest.refresh(self.m, "wsl", self.repo, self.state)), "t7")
        self.assertEqual(tool_of(manifest.attach_cached(self.m, "wsl", self.state).repos[0]), "t7")

    def test_first_load_fills_the_cache_from_origin(self):
        self.publish(manifest_text())
        self.assertEqual(manifest.attach_cached(self.m, "wsl", self.state).repos[0].merge, "windows")
        self.assertEqual(manifest.read_cache(self.state, "r"), manifest_text())

    def test_no_manifest_at_origin_is_cached_as_none(self):
        r = manifest.refresh(self.m, "wsl", self.repo, self.state)
        self.assertIsNone(r.manifest)
        self.assertEqual(manifest.read_cache(self.state, "r"), "")

    def test_unreadable_origin_keeps_the_cache(self):
        manifest.write_cache(self.state, "r", tool_text("t9"))
        gone = dataclasses.replace(self.m, placements={**self.m.placements, "wsl": dataclasses.replace(self.m.placements["wsl"], repos_root="/nonexistent-root")})
        self.assertEqual(tool_of(manifest.refresh(gone, "wsl", gone.repos[0], self.state)), "t9")


class FailureIsNotAbsenceTest(unittest.TestCase):
    """A read error never becomes "origin/main has no manifest"; the cache is keyed on the origin/main sha."""

    setUp = OriginTest.setUp
    publish = OriginTest.publish

    def cached(self, name="t2"):
        self.publish(tool_text(name))
        r, status = manifest.refresh_status(self.m, "wsl", self.repo, self.state)
        self.assertEqual((status, tool_of(r)), ("ok", name))
        return r

    def failing(self, verb):
        real = gitx.run_git

        def run_git(m, p, repo, *args, **kw):
            if verb in args:
                return gitx.GitResult(("git", *args), 128, "", "fatal: boom", False)
            return real(m, p, repo, *args, **kw)
        return mock.patch("stile.manifest.gitx.run_git", run_git)

    def test_a_git_error_keeps_the_cached_manifest(self):
        self.cached()
        self.publish(tool_text("t5"))  # a new sha, so a read is attempted
        for verb in ("ls-tree", "show"):
            with self.failing(verb):
                r, status = manifest.refresh_status(self.m, "wsl", self.repo, self.state)
            self.assertEqual((status, tool_of(r)), ("unconfirmed", "t2"), verb)
        self.assertEqual(manifest.refresh_status(self.m, "wsl", self.repo, self.state)[1], "ok")

    def test_a_first_read_error_caches_nothing(self):
        self.publish(tool_text("t1"))
        with self.failing("ls-tree"):
            r, status = manifest.refresh_status(self.m, "wsl", self.repo, self.state)
        self.assertEqual((status, r.manifest), ("unconfirmed", None))
        self.assertIsNone(manifest.read_cache(self.state, "r"))
        self.assertFalse(manifest.confirmed(self.state, "r"))

    def test_a_missing_origin_main_keeps_the_cache_and_is_remembered(self):
        self.cached()
        git("update-ref", "-d", "refs/remotes/origin/main", cwd=self.wsl)
        r, status = manifest.refresh_status(self.m, "wsl", self.repo, self.state)
        self.assertEqual((status, tool_of(r)), ("unconfirmed", "t2"))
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
        self.cached()
        calls = []
        real = gitx.run_git
        with mock.patch("stile.manifest.gitx.run_git", lambda *a, **k: calls.append(a[3]) or real(*a, **k)):
            manifest.refresh(self.m, "wsl", self.repo, self.state)
        self.assertEqual(calls, ["rev-parse"])

    def test_install_user_and_heal_refresh_the_cache_on_both_placements(self):
        from tests.test_install import FakeRun
        self.publish(tool_text("t6"))
        for p in ("wsl", "windows"):
            state = os.path.join(self.tmp.name, "st-" + p)
            paths = dataclasses.replace(paths_for("wsl", {"HOME": os.path.join(self.tmp.name, "h")}), state=state)
            clone = {"wsl": self.wsl, "windows": self.win}[p]
            self.assertTrue(os.path.isdir(clone))
            with mock.patch.dict(install.STEPS, {(p, "user"): ()}):
                install.install(self.m, p, "user", dry=False, paths=paths, run=FakeRun())
            self.assertEqual(manifest.read_cache(state, "r"), tool_text("t6"), p)
        state = os.path.join(self.tmp.name, "st-heal")
        with mock.patch.dict(os.environ, {"HOME": os.path.join(self.tmp.name, "hh")}), \
                mock.patch("stile.heal.heal_work_disk", lambda *a: []), mock.patch("stile.heal.heal_strays", lambda *a: []), \
                mock.patch("stile.heal.paths_for", lambda p, env: dataclasses.replace(paths_for("wsl", {"HOME": "/h"}), state=state)):
            heal.heal(self.m, "wsl", dry=False, only={"nothing"})
        self.assertEqual(manifest.read_cache(state, "r"), tool_text("t6"))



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
