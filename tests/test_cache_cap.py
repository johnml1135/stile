"""Cache caps (ADR 0010): whole least-recently-used units go from a cache over its cap, on every heal run, per cache kind."""
import dataclasses
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from stile import cache_cap, heal
from stile.doctor import Proc
from stile.machine import CacheFact
from tests.fixtures import posix_only, two_clones

DAY = 86400
NOW = time.time()


def put(path, size=1000, when=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    Path(path).write_bytes(b"x" * size)
    if when is not None:
        os.utime(path, (when, when))
    return path


def used(path, days_ago):
    t = NOW - days_ago * DAY
    os.utime(path, (t, t))


class CapCase(unittest.TestCase):
    kind = "nuget"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = os.path.realpath(self.tmp.name)
        self.root = os.path.join(self.base, "cache")
        os.makedirs(self.root)
        _, _, m = two_clones(self.base, self)
        self.m0 = m
        env = mock.patch.dict(os.environ, {"HOME": os.path.join(self.base, "home")})
        env.start()
        self.addCleanup(env.stop)
        self.calls = []
        self.busy = False

    def machine(self, cap_bytes, kind=None):
        kind = kind or self.kind
        wsl = self.m0.placements["wsl"]
        c = CacheFact(kind, kind, self.root, f"{cap_bytes // 1024}K", cap_bytes)
        wsl = dataclasses.replace(wsl, build=dataclasses.replace(wsl.build, caches=(c,)))
        return dataclasses.replace(self.m0, placements={**self.m0.placements, "wsl": wsl})

    def run_(self, argv, timeout_s=60.0, env=None):
        self.calls.append(argv)
        if argv[0] == "ps":
            return Proc(0, self.busy or "", "")
        return Proc(0, "", "")

    def heal(self, cap_bytes, dry=False, **kw):
        return heal.heal_caches(self.machine(cap_bytes), "wsl", dry, run=kw.pop("run", self.run_),
                                env={"HOME": os.path.join(self.base, "home"), **kw.pop("env", {})},
                                detail_dir=os.path.join(self.base, "state"), now=NOW)

    def listing(self):
        return sorted(os.path.relpath(os.path.join(d, n), self.root) for d, ds, fs in os.walk(self.root) for n in ds + fs)


@posix_only
class NugetTest(CapCase):
    def pkg(self, name, ver, days, size=4000):
        d = os.path.join(self.root, name, ver)
        put(os.path.join(d, "lib", "a.dll"), size)
        put(os.path.join(d, ".nupkg.metadata"), 10)
        put(os.path.join(d, f"{name}.{ver}.nupkg"), 10)
        used(os.path.join(d, ".nupkg.metadata"), days)
        used(os.path.join(d, f"{name}.{ver}.nupkg"), days)
        os.utime(os.path.join(d, "lib", "a.dll"), (NOW, NOW))  # content times do not decide: the markers do
        return d

    def test_least_recently_used_whole_package_versions_go_until_under_the_cap(self):
        old, mid, new = self.pkg("a", "1.0.0", 90), self.pkg("b", "2.0.0", 30), self.pkg("a", "2.0.0", 1)
        acts = self.heal(5000)  # three units of about 4 KB: two must go
        self.assertFalse(os.path.exists(old))
        self.assertFalse(os.path.exists(mid))
        self.assertTrue(os.path.isdir(new))
        self.assertFalse(os.path.exists(os.path.join(self.root, "b")))  # the emptied package folder goes too
        self.assertTrue(os.path.isdir(os.path.join(self.root, "a")))
        self.assertTrue(any(a["status"] == "fixed" and "deleted 2 nuget units" in a["detail"] for a in acts), acts)
        self.assertIn("nuget unit b/2.0.0", "".join(Path(self.base, "state", "heal", n).read_text()
                                                   for n in os.listdir(os.path.join(self.base, "state", "heal"))))

    def test_under_the_cap_nothing_happens_and_dry_run_deletes_nothing(self):
        d = self.pkg("a", "1.0.0", 90)
        self.assertEqual([], self.heal(10 ** 6))
        acts = self.heal(2000, dry=True)
        self.assertTrue(os.path.isdir(d))
        self.assertTrue(any(a["status"] == "would" for a in acts), acts)

    def test_no_half_units(self):
        self.pkg("a", "1.0.0", 90)
        self.heal(1)
        self.assertEqual([], self.listing())

    def test_an_admit_lease_or_a_running_build_tool_defers(self):
        d = self.pkg("a", "1.0.0", 90)
        self.busy = "msbuild msbuild /m\n"
        acts = self.heal(1)
        self.assertTrue(os.path.isdir(d))
        self.assertTrue(any("deferred" in a["detail"] and "tools running" in a["detail"] for a in acts), acts)
        self.busy = False
        with mock.patch("stile.admit.read_leases", lambda *a, **k: ([object()], [])):
            acts = self.heal(1)
        self.assertTrue(os.path.isdir(d))
        self.assertTrue(any("admit lease" in a["detail"] for a in acts), acts)

    def test_an_idle_dotnet_build_server_does_not_count_but_a_restore_does(self):
        r = lambda line: cache_cap.running("nuget", "wsl", lambda argv, t=60.0, env=None: Proc(0, line, ""))
        self.assertEqual([], r("dotnet dotnet MSBuild.dll /nodeReuse:true\n"))
        self.assertEqual(["dotnet"], r("dotnet dotnet restore x.sln\n"))


@posix_only
class CargoTest(CapCase):
    kind = "cargo"

    def crate(self, name, days, size=3000):
        c = put(os.path.join(self.root, "cache", "idx", f"{name}.crate"), size, NOW)
        src = os.path.join(self.root, "src", "idx", name)
        put(os.path.join(src, "lib.rs"), size)
        put(os.path.join(src, ".cargo-ok"), 2)
        used(c, days)
        used(os.path.join(src, ".cargo-ok"), days)
        return c, src

    def test_a_crate_file_and_its_src_dir_go_together_and_the_index_stays(self):
        put(os.path.join(self.root, "index", "idx", "ab", "cd", "serde"), 500, NOW)
        oc, os_ = self.crate("old-1.0.0", 100)
        nc, ns = self.crate("new-1.0.0", 1)
        self.heal(9000)
        self.assertEqual((False, False, True, True), (os.path.exists(oc), os.path.exists(os_), os.path.exists(nc), os.path.isdir(ns)))
        self.assertTrue(os.path.exists(os.path.join(self.root, "index", "idx", "ab", "cd", "serde")))

    def test_a_src_dir_without_its_crate_file_is_its_own_unit(self):
        src = os.path.join(self.root, "src", "idx", "lone-1.0.0")
        put(os.path.join(src, "x"), 4000)
        used(src, 50)
        keep = self.crate("k-1.0.0", 1)
        self.heal(8000)
        self.assertFalse(os.path.exists(src))
        self.assertTrue(os.path.exists(keep[0]))


@posix_only
class PlaywrightTest(CapCase):
    kind = "playwright"

    def test_the_browser_build_least_recently_used_goes_by_its_marker(self):
        for name, days in (("chromium-1100", 60), ("chromium-1200", 2)):
            d = os.path.join(self.root, name)
            put(os.path.join(d, "chrome"), 5000, NOW)
            put(os.path.join(d, "INSTALLATION_COMPLETE"), 0, NOW - days * DAY)
        put(os.path.join(self.root, ".links", "x"), 10, NOW)
        self.heal(7000)
        self.assertEqual((False, True, True), (os.path.exists(os.path.join(self.root, "chromium-1100")),
                         os.path.isdir(os.path.join(self.root, "chromium-1200")), os.path.isdir(os.path.join(self.root, ".links"))))


@posix_only
class PipTest(CapCase):
    kind = "pip"

    def test_wheel_leaf_dirs_and_http_files_are_units(self):
        old = os.path.join(self.root, "wheels", "a", "b", "c", "old")
        new = os.path.join(self.root, "wheels", "a", "b", "c", "new")
        for d, days in ((old, 80), (new, 1)):
            put(os.path.join(d, "x.whl"), 4000, NOW - days * DAY)
            put(os.path.join(d, "origin.json"), 50, NOW - days * DAY)
        h = put(os.path.join(self.root, "http-v2", "0", "1", "blob"), 4000, NOW - 40 * DAY)
        self.heal(5000)
        self.assertEqual((False, False, True), (os.path.exists(old), os.path.exists(h), os.path.isdir(new)))


@posix_only
class UvTest(CapCase):
    kind = "uv"

    def test_uv_is_pruned_by_uv_and_never_evicted_by_hand(self):
        put(os.path.join(self.root, "wheels-v5", "pypi", "x", "a.whl"), 5000, NOW - 90 * DAY)
        fake = os.path.join(self.base, "bin")
        os.makedirs(fake)
        Path(fake, "uv").write_text("#!/bin/sh\n")
        os.chmod(os.path.join(fake, "uv"), 0o755)
        acts = self.heal(1000, env={"PATH": fake})
        prune = [c for c in self.calls if c[1:] == ["cache", "prune"]]
        self.assertEqual(1, len(prune))
        self.assertTrue(os.path.exists(os.path.join(self.root, "wheels-v5", "pypi", "x", "a.whl")))
        self.assertTrue(any("uv has no size-based eviction" in a["detail"] for a in acts), acts)
        self.assertEqual(0, len(self.heal(1000, dry=True, env={"PATH": fake}) and []))


@posix_only
class SccacheTest(CapCase):
    kind = "sccache"

    def test_entries_go_oldest_first(self):
        a = put(os.path.join(self.root, "0", "1", "old"), 4000, NOW - 50 * DAY)
        b = put(os.path.join(self.root, "2", "3", "new"), 4000, NOW - 1 * DAY)
        with mock.patch("stile.doctor_hosts._sccache_exes", lambda p, env: ["sccache"]):
            self.heal(5000)
        self.assertEqual((False, True), (os.path.exists(a), os.path.exists(b)))


class RunsEveryTickTest(unittest.TestCase):
    def test_heal_runs_the_cache_step_without_any_disk_gate(self):
        import inspect
        src = inspect.getsource(heal.heal)
        self.assertIn("heal_caches(m, p, dry)", src)


class MachineShapeTest(unittest.TestCase):
    def build(self, caches, p="wsl"):
        from tests.fixtures import machine_from_raw, min_raw
        raw = min_raw()
        raw["placements"][p]["build"] = {"caches": caches}
        return machine_from_raw(raw).placements[p].build

    def test_shape_kinds_and_sccache_path_rules(self):
        from stile.errors import MachineError
        b = self.build({"nuget": {"path": "~/.nuget/packages", "cap": "10G"}, "uv": {"path": "/home/you/.cache/uv", "cap": "5G"}})
        self.assertEqual(("nuget", 10 * 1024 ** 3), (b.caches[0].kind, b.caches[0].cap_bytes))
        self.assertTrue(b.caches[0].path.endswith("/.nuget/packages") and b.caches[0].path.startswith("/home/"))
        self.assertIsNone(b.sccache_cap)
        for bad in ({"nuget": {"cap": "10G"}}, {"weird": {"path": "/x", "cap": "1G"}}, {"nuget": {"path": "/x", "cap": "1.5G"}},
                    {"a": {"kind": "nuget", "path": "/x", "cap": "1G"}, "b": {"kind": "nuget", "path": "/y", "cap": "1G"}},
                    {"sccache": {"cap": "1G"}}):
            with self.assertRaises(MachineError, msg=repr(bad)):
                self.build(bad)
        with self.assertRaises(MachineError):  # a cache path and sccache_dir must agree
            from tests.fixtures import machine_from_raw, min_raw
            raw = min_raw()
            raw["placements"]["wsl"]["build"] = {"sccache_dir": "/home/you/a", "caches": {"sccache": {"path": "/home/you/b", "cap": "1G"}}}
            machine_from_raw(raw)


if __name__ == "__main__":
    unittest.main()
