"""The repo manifest (docs/adr/0007): schema, the cache, origin/main without a checkout, the moved machine.toml keys,
doctor D-M1/D-M2, and the follow-main refresh. Everything runs on temp repos and fakes."""
import dataclasses
import os
import tempfile
import unittest
from pathlib import Path

from stile import doctor, follow, land, manifest
from stile.errors import MachineError, Refused
from stile.machine import FollowMain, Tool
from stile.paths import paths_for
from tests.fixtures import git, machine_from_raw, manifest_text, min_raw, two_clones, validate
from tests.test_doctor_repo import Fake


def repo_with(text: str | None, **raw_over):
    raw = min_raw()
    raw["repos"][0].pop("merge", None)
    raw["repos"][0].update(raw_over)
    m = validate(raw, manifests={"r": text} if text is not None else None, strict=False)
    return m, m.repos[0]


class SchemaTest(unittest.TestCase):
    def parse(self, text, **over):
        m, _ = repo_with(None, **over)
        return manifest.parse(text, m.repos[0])

    def test_full_manifest(self):
        mf = self.parse(manifest_text("pr", {"command": ["pwsh", "-File", "b.ps1"], "jobs": 2, "seed_priority": True, "producer_admits": True,
                                             "ignore_paths": ["docs/**"], "quiet_seconds": 300, "max_stale_seconds": 1200},
                                      tools=[{"name": "sccache", "why": "cache", "fix": "install it", "placements": ["wsl"]}]))
        self.assertEqual(mf.route, "pr")
        self.assertEqual(mf.modes["seed"], ("pwsh", "-File", "b.ps1"))
        self.assertEqual(mf.seed, FollowMain("seed-main", ("pwsh", "-File", "b.ps1"), 2, True, True, ("docs/**",), 300, 1200))
        self.assertEqual(mf.tools, (Tool("sccache", "cache", "install it", ("wsl",)),))

    def test_route_only_has_no_seed(self):
        mf = self.parse(manifest_text("direct"))
        self.assertIsNone(mf.seed)
        self.assertEqual(mf.tools, ())

    def test_bad_manifests_name_the_key(self):
        bad = {
            "schema = 2\n[land]\nroute = 'pr'\n": "schema",
            "schema = 1\n": "land",
            "schema = 1\n[land]\nroute = 'x'\n": "land.route",
            "schema = 1\n[land]\nroute = 'pr'\nextra = 1\n": "land.extra",
            "schema = 1\n[land]\nroute = 'pr'\n[seed]\nproducer = 'nope'\n": "seed.producer",
            "schema = 1\n[land]\nroute = 'pr'\n[build.modes]\na = []\n": "build.modes.a",
            "schema = 1\n[land]\nroute = 'pr'\n[build.modes]\na = ['x']\n[seed]\nproducer = 'a'\njobs = 0\n": "seed.jobs",
            "schema = 1\n[land]\nroute = 'pr'\n[build.modes]\na = ['x']\n[seed]\nproducer = 'a'\nproducer_admits = 'yes'\n": "seed.producer_admits",
            "schema = 1\n[land]\nroute = 'pr'\n[build.modes]\na = ['x']\n[seed]\nproducer = 'a'\nworktree = '../x'\n": "seed.worktree",
            "schema = 1\n[land]\nroute = 'pr'\n[build.modes]\na = ['x']\n[seed]\nproducer = 'a'\nquiet_seconds = 300\nmax_stale_seconds = 100\n": "seed.max_stale_seconds",
            "schema = 1\n[land]\nroute = 'pr'\n[[tools]]\nname = 'a/b'\n": "tools[0].name",
            "schema = 1\n[land]\nroute = 'pr'\n[[tools]]\nname = 'a'\n[[tools]]\nname = 'a'\n": "tools[1].name",
            "not toml [": "file",
        }
        for text, key in bad.items():
            with self.assertRaises(MachineError, msg=text) as cm:
                self.parse(text)
            self.assertIn(key, str(cm.exception), text)
        for g in ("**", "*/**", "*", "docs/[ab]*", "*.{md,txt}", "/docs/**"):
            with self.assertRaises(MachineError, msg=g):
                self.parse(manifest_text("pr", {"command": ["x"], "ignore_paths": [g]}))

    def test_seed_needs_wsl_and_route_needs_its_placement(self):
        with self.assertRaises(MachineError):
            self.parse(manifest_text("pr", {"command": ["x"]}), placements=["windows"])
        with self.assertRaises(MachineError) as cm:
            self.parse(manifest_text("wsl"), placements=["windows"])
        self.assertIn("V3", str(cm.exception))


class MachineFileTest(unittest.TestCase):
    def test_moved_keys_are_rejected_naming_the_manifest_key(self):
        import tomllib
        from stile import machine
        raw = min_raw()
        for key, value, named in (("merge", "pr", "land.route"), ("follow_main", {"command": ["x"]}, "[seed]")):
            r = min_raw()
            r["repos"][0][key] = value
            if key == "follow_main":
                r["repos"][0].pop("merge")
            with self.assertRaises(MachineError) as cm:
                machine.validate(r, source="t")
            self.assertIn(named, str(cm.exception))
            self.assertIn(f"repos[0].{key}", str(cm.exception))
            self.assertIn(".stile/manifest.toml", str(cm.exception))
        raw["repos"][0].pop("merge")
        self.assertIsNone(machine.validate(raw, source="t").repos[0].merge)

    def test_bad_manifest_never_stops_the_machine_loading(self):
        from stile import machine
        raw = min_raw()
        raw["repos"][0].pop("merge")
        m = machine.validate(raw, source="t", manifests={"r": "schema = 1\n[land]\nroute = 'zzz'\n"})
        r = m.repos[0]
        self.assertIsNone(r.merge)
        self.assertIsNone(r.follow_main)
        self.assertIn("land.route", r.manifest_error)

    def test_repo_without_a_route_refuses_to_land_and_uses_origin(self):
        _, r = repo_with(None)
        self.assertEqual(r.main_source("wsl"), "origin")
        m, r = repo_with("schema = 1\n[land]\nroute = 'zzz'\n")
        with self.assertRaises(Refused) as cm:
            land.land(m, "wsl", r, "b", dry_run=True)
        self.assertIn("land.route", str(cm.exception))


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
        self.publish(manifest_text("pr", {"command": ["true"], "jobs": 3}))
        self.assertFalse(os.path.exists(os.path.join(self.wsl, ".stile")))  # wsl's working tree has no manifest
        r = manifest.refresh(self.m, "wsl", self.repo, self.state)
        self.assertEqual((r.merge, r.follow_main.jobs), ("pr", 3))
        self.assertTrue(os.path.exists(manifest.cache_file(self.state, "r")))

    def test_cache_is_what_load_reads_and_refresh_updates_it(self):
        self.publish(manifest_text("pr"))
        r = manifest.refresh(self.m, "wsl", self.repo, self.state)
        self.assertEqual(r.merge, "pr")
        self.publish(manifest_text("direct"))
        cached = manifest.attach_cached(self.m, "wsl", self.state).repos[0]
        self.assertEqual(cached.merge, "pr")  # load never reads git once cached
        self.assertEqual(manifest.refresh(self.m, "wsl", self.repo, self.state).merge, "direct")
        self.assertEqual(manifest.attach_cached(self.m, "wsl", self.state).repos[0].merge, "direct")

    def test_first_load_fills_the_cache_from_origin(self):
        self.publish(manifest_text("windows"))
        self.assertEqual(manifest.attach_cached(self.m, "wsl", self.state).repos[0].merge, "windows")
        self.assertEqual(manifest.read_cache(self.state, "r"), manifest_text("windows"))

    def test_no_manifest_at_origin_is_cached_as_none(self):
        r = manifest.refresh(self.m, "wsl", self.repo, self.state)
        self.assertIsNone(r.merge)
        self.assertEqual(manifest.read_cache(self.state, "r"), "")

    def test_unreadable_origin_keeps_the_cache(self):
        manifest.write_cache(self.state, "r", manifest_text("direct"))
        gone = dataclasses.replace(self.m, placements={**self.m.placements, "wsl": dataclasses.replace(self.m.placements["wsl"], repos_root="/nonexistent-root")})
        self.assertEqual(manifest.refresh(gone, "wsl", gone.repos[0], self.state).merge, "direct")

    def test_follow_main_round_reads_the_seed_rules_from_origin(self):
        self.publish(manifest_text("pr", {"command": ["true"], "jobs": 5}))
        seen = {}

        def refresh(m, p, repo, state):
            out = manifest.refresh(m, p, repo, state)
            seen["jobs"] = out.follow_main and out.follow_main.jobs
            return out

        paths = paths_for("wsl", {"HOME": self.tmp.name})
        repo = dataclasses.replace(self.repo, follow_main=None)  # the machine had no seed facts (empty cache)
        with self.assertRaises(Refused):  # the round then needs gh and a clone setup; it must at least get past the manifest
            follow.run_round(self.m, "wsl", repo, paths, now=True, d=follow.Deps(refresh=refresh, run=lambda a, t: (_ for _ in ()).throw(Refused("stop here"))))
        self.assertEqual(seen["jobs"], 5)

    def test_follow_main_without_a_seed_declaration_refuses_naming_the_manifest(self):
        self.publish(manifest_text("pr"))
        paths = paths_for("wsl", {"HOME": self.tmp.name})
        with self.assertRaises(Refused) as cm:
            follow.run_round(self.m, "wsl", self.repo, paths, now=True)
        self.assertIn(".stile/manifest.toml", str(cm.exception))


class DoctorTest(unittest.TestCase):
    def test_declared_tools_are_checked_generically(self):
        m, _ = repo_with(manifest_text("pr", tools=[{"name": "sccache", "fix": "cargo install sccache"}, {"name": "win-only", "placements": ["windows"]}]))
        ctx = Fake().ctx(which=lambda n: "/usr/bin/" + n if n == "git" else None)
        got = doctor.check_dm2(m, "wsl", ctx)
        self.assertEqual([(r.detail["tool"], r.status) for r in got], [("sccache", "fail")])
        self.assertEqual(got[0].fix, "cargo install sccache")
        ctx = Fake().ctx(which=lambda n: "/usr/bin/" + n)
        self.assertEqual([r.status for r in doctor.check_dm2(m, "wsl", ctx)], ["ok"])

    def test_manifest_states(self):
        ctx = Fake().ctx()
        m, _ = repo_with(manifest_text("pr"))
        self.assertEqual(doctor.check_dm1(m, "wsl", ctx)[0].status, "ok")
        m, _ = repo_with(None)
        self.assertEqual(doctor.check_dm1(m, "wsl", ctx)[0].status, "warn")
        m, _ = repo_with("schema = 1\n[land]\nroute = 'zzz'\n")
        r = doctor.check_dm1(m, "wsl", ctx)[0]
        self.assertEqual(r.status, "fail")
        self.assertIn("land.route", r.summary)


if __name__ == "__main__":
    unittest.main()
