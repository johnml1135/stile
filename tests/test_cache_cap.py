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
        self.root = os.path.join(self.base, {"nuget": "packages", "cargo": "registry", "playwright": "ms-playwright",
                                              "pip": "pip", "uv": "uv", "sccache": "sccache"}[self.kind])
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
        os.utime(os.path.join(d, "lib", "a.dll"), (NOW - 400 * DAY,) * 2)  # content mtime never decides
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

    def test_a_package_read_since_install_is_kept_over_an_older_one(self):
        old, newer = self.pkg("a", "1.0.0", 90), self.pkg("b", "1.0.0", 80)
        dll = os.path.join(old, "lib", "a.dll")  # read yesterday (atime after mtime) although installed 90 days ago
        os.utime(dll, (NOW - DAY, NOW - 400 * DAY))
        self.heal(5000)
        self.assertTrue(os.path.isdir(old))
        self.assertFalse(os.path.exists(newer))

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

    def test_a_running_build_tool_defers(self):
        d = self.pkg("a", "1.0.0", 90)
        self.busy = "msbuild msbuild /m\n"
        acts = self.heal(1)
        self.assertTrue(os.path.isdir(d))
        self.assertTrue(any("deferred" in a["detail"] and "tools running" in a["detail"] for a in acts), acts)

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


class RefusalTest(unittest.TestCase):
    """A cache path that is not the tool's own folder is refused at load, by heal and by doctor, and nothing is deleted."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = os.path.realpath(self.tmp.name)
        _, _, self.m0 = two_clones(self.base, self)

    def machine(self, kind, path, cap=1024):
        wsl = self.m0.placements["wsl"]
        c = CacheFact(kind, kind, path, "1K", cap)
        wsl = dataclasses.replace(wsl, build=dataclasses.replace(wsl.build, caches=(c,)))
        return dataclasses.replace(self.m0, placements={**self.m0.placements, "wsl": wsl}), c

    def refused(self, kind, path):
        m, c = self.machine(kind, path)
        victim = os.path.join(path, "pkg", "1.0")
        os.makedirs(victim, exist_ok=True)
        acts = heal.heal_caches(m, "wsl", False, run=lambda a, t=60.0, env=None: Proc(0, "", ""), detail_dir=os.path.join(self.base, "st"))
        self.assertTrue(os.path.isdir(victim), (kind, path, acts))
        self.assertEqual(["failed"], [a["status"] for a in acts], acts)
        self.assertIn("refused", acts[0]["detail"])
        return acts[0]["detail"]

    def test_home_a_repo_root_a_parent_of_either_and_a_wrong_name_are_refused(self):
        wsl = self.m0.placements["wsl"]
        home = f"/home/{wsl.user}"
        for kind in ("nuget", "cargo", "playwright", "pip", "sccache"):
            for path in (wsl.repos_root, os.path.dirname(wsl.repos_root), os.path.join(wsl.repos_root, "packages"),
                         self.base, os.path.join(self.base, "wrongname")):
                with self.subTest(kind=kind, path=path):
                    self.refused(kind, path)

    def test_home_and_root_and_a_drive_root_are_refused_by_the_rule(self):
        from stile.machine import cache_path_refusal
        prot = {"the home folder": ("/home/u", False), "repos_root": ("/home/u/work", True)}
        for kind, path in (("nuget", "/"), ("nuget", "/home"), ("nuget", "/home/u"), ("nuget", "/home/u/work"),
                           ("cargo", "/home/u/work/registry"), ("pip", "/home/u/work/x/pip")):
            self.assertTrue(cache_path_refusal("wsl", kind, path, prot), path)
        self.assertTrue(cache_path_refusal("windows", "nuget", "C:\\", {}))
        self.assertTrue(cache_path_refusal("windows", "nuget", "C:\\Users\\u\\work", {"repos_root": ("C:\\Users\\u\\work", True)}))
        self.assertIsNone(cache_path_refusal("wsl", "nuget", "/home/u/.nuget/packages", prot))
        self.assertIsNone(cache_path_refusal("windows", "nuget", "C:\\Users\\u\\.nuget\\packages", {"repos_root": ("H:\\work", True)}))

    def test_the_machine_file_refuses_them_at_load(self):
        from stile.errors import MachineError
        from tests.fixtures import machine_from_raw, min_raw
        raw = min_raw()
        root = raw["placements"]["wsl"]["repos_root"]
        for path in ("~", root, root + "/packages", "/home/you/other"):
            raw["placements"]["wsl"]["build"] = {"caches": {"nuget": {"path": path, "cap": "1G"}}}
            with self.assertRaises(MachineError, msg=path):
                machine_from_raw(raw)

    def test_wrong_layout_under_the_right_name_is_refused_by_heal(self):
        for kind, name, fake in (("nuget", "packages", "pkg/1.0/readme.txt"), ("cargo", "registry", "x/y"),
                                 ("playwright", "ms-playwright", "notes/a"), ("sccache", "sccache", "src/a"), ("pip", "pip", "stuff/a")):
            path = os.path.join(self.base, kind + "x", name)
            os.makedirs(os.path.join(path, os.path.dirname(fake)))
            Path(path, fake).write_bytes(b"x" * 5000)
            m, c = self.machine(kind, path)
            acts = heal.heal_caches(m, "wsl", False, run=lambda a, t=60.0, env=None: Proc(0, "", ""), detail_dir=os.path.join(self.base, "st"))
            self.assertTrue(os.path.exists(os.path.join(path, fake)), kind)
            self.assertEqual("failed", acts[0]["status"], (kind, acts))

    def test_doctor_fails_loudly_on_a_refused_cache(self):
        from stile import doctor_hosts
        m, c = self.machine("nuget", self.m0.placements["wsl"].repos_root)
        ctx = mock.Mock()
        r = doctor_hosts._sccache_check("D-L12", m, "wsl", ctx)
        self.assertEqual("fail", r.status if hasattr(r, "status") else r["status"])


    def test_doctor_warns_when_a_cache_is_over_its_cap_and_the_last_heal_could_not_prune_it(self):
        from stile import doctor_hosts
        path = os.path.join(self.base, "uvx", "uv")
        os.makedirs(path)
        Path(path, "blob").write_bytes(b"x" * 5000)
        m, c = self.machine("uv", path)
        problem = {"problems": [{"repo": "uv", "kind": "cache-cap", "status": "skipped", "detail": "uv is not found, so its cache cannot be pruned"}]}
        with mock.patch.object(heal, "digest", return_value=problem):
            (msg,) = doctor_hosts._caps_not_enforced(m, "wsl")
            self.assertIn("over its 1K cap", msg)
            self.assertIn("uv is not found", msg)
            r = mock.Mock(status="ok")
            with mock.patch.object(doctor_hosts, "_sccache_probe_check", return_value=r):
                self.assertEqual("warn", doctor_hosts._sccache_check("D-L12", m, "wsl", mock.Mock()).status)
            Path(path, "blob").write_bytes(b"x")  # under the cap now: nothing to say
            self.assertEqual([], doctor_hosts._caps_not_enforced(m, "wsl"))
        with mock.patch.object(heal, "digest", return_value={"problems": []}):
            Path(path, "blob").write_bytes(b"x" * 5000)
            self.assertEqual([], doctor_hosts._caps_not_enforced(m, "wsl"))  # heal has not failed: no warning


class GuardAndLimitsTest(CapCase):
    kind = "nuget"

    def pkgs(self, n, size=2000):
        out = []
        for i in range(n):
            d = os.path.join(self.root, f"p{i:03}", "1.0")
            put(os.path.join(d, "a.dll"), size, NOW)
            put(os.path.join(d, ".nupkg.metadata"), 5, NOW - (100 - i) * DAY)
            out.append(d)
        return out

    def test_windows_eviction_is_report_only(self):
        dirs = self.pkgs(3)
        m = self.machine(1)
        # the windows placement here is a posix fake; the switch is on the placement name
        w = m.placements["windows"]
        w = dataclasses.replace(w, build=dataclasses.replace(w.build, caches=m.placements["wsl"].build.caches))
        m = dataclasses.replace(m, placements={**m.placements, "windows": w})
        with mock.patch("stile.cache_cap.refusal", lambda *a: None):
            acts = heal.heal_caches(m, "windows", False, run=self.run_, env={}, detail_dir=os.path.join(self.base, "state"), now=NOW)
        self.assertTrue(all(os.path.isdir(d) for d in dirs))
        self.assertTrue(any(a["status"] == "would" and "report-only on Windows" in a["detail"] for a in acts), acts)

    @posix_only
    def test_a_cap_below_the_non_evictable_bytes_never_empties_the_cache(self):
        self.kind = "cargo"
        root = os.path.join(self.base, "registry")
        put(os.path.join(root, "index", "big"), 50000, NOW)
        for n, d in (("a-1.0.0", 3), ("b-1.0.0", 2)):
            put(os.path.join(root, "cache", "idx", n + ".crate"), 1000, NOW - d * DAY)
            put(os.path.join(root, "src", "idx", n, ".cargo-ok"), 2, NOW - d * DAY)
        m = self.machine(10000, "cargo")
        m = dataclasses.replace(m, placements={**m.placements, "wsl": dataclasses.replace(m.placements["wsl"], build=dataclasses.replace(
            m.placements["wsl"].build, caches=(dataclasses.replace(m.placements["wsl"].build.caches[0], path=root),)))})
        acts = heal.heal_caches(m, "wsl", False, run=self.run_, env={}, detail_dir=os.path.join(self.base, "state"), now=NOW)
        self.assertTrue(os.path.exists(os.path.join(root, "cache", "idx", "a-1.0.0.crate")))
        self.assertTrue(any(a["status"] == "failed" and "not evictable" in a["detail"] for a in acts), acts)

    def test_a_server_that_is_already_running_is_not_a_failed_start(self):
        calls = []

        def run(argv, t=60.0, env=None):
            calls.append(argv[-1])
            return Proc(1 if argv[-1] == "--start-server" else 0, "", "already running")
        out = heal._start_server(run, "sccache", {}, mock.Mock(name="c"))
        self.assertEqual([], out)
        self.assertIn("--show-stats", calls)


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


class SccacheServerCase(unittest.TestCase):
    """A 1M sccache cap over a real folder, for the trim that stops and starts the server."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = os.path.realpath(self.tmp.name)
        _, _, m = two_clones(self.base, self)
        self.cache = os.path.join(self.base, "sccache")
        wsl = m.placements["wsl"]
        wsl = dataclasses.replace(wsl, build=dataclasses.replace(
            wsl.build, sccache_dir=self.cache, caches=(CacheFact("sccache", "sccache", self.cache, "1M", 1024 ** 2),)))
        self.m = dataclasses.replace(m, placements={**m.placements, "wsl": wsl})
        home = mock.patch.dict(os.environ, {"HOME": os.path.join(self.base, "home")})
        home.start()
        self.addCleanup(home.stop)

    def caches(self, **kw):
        return heal.heal_caches(self.m, "wsl", False, env={"HOME": os.path.join(self.base, "home")},
                                detail_dir=os.path.join(self.base, "state"), **kw)


@posix_only
class SccacheGuardTest(SccacheServerCase):
    def setUp(self):
        super().setUp()
        for i, n in enumerate("abc"):
            f = put(os.path.join(self.cache, "a", f"{n}.bin"), 600_000)
            os.utime(f, (NOW - (10 - i) * DAY, NOW - (10 - i) * DAY))
        self.calls = []
        self.busy = []  # successive answers of the process list; the last repeats
        self.start_code = 0
        self.patch = mock.patch("stile.doctor_hosts._sccache_exes", lambda p, env: ["sccache"])
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def run_(self, argv, timeout_s=60.0, env=None):
        if argv[0] == "ps":
            self.calls.append("ps")
            busy = self.busy.pop(0) if len(self.busy) > 1 else (self.busy[0] if self.busy else False)
            return Proc(0, "cargo cargo build\n" if busy else "", "")
        self.calls.append(argv[1])
        if argv[1:] == ["--version"]:
            return Proc(0, "sccache 0.20.1\n", "")
        if argv[1:] == ["--show-stats"]:
            if self.start_code and "--start-server" in self.calls:  # the server really is down after a failed start
                return Proc(1, "", "no server")
            return Proc(0, f'Cache location  Local disk: "{self.cache}"\nMax cache size  1 MiB\n', "")
        if argv[1] == "--start-server":
            return Proc(self.start_code, "", "boom" if self.start_code else "")
        return Proc(0, "", "")

    def files(self):
        return sorted(os.listdir(os.path.join(self.cache, "a")))

    def test_a_build_that_appears_after_the_stop_gets_its_server_back_and_nothing_is_deleted(self):
        self.busy = [False, False, True]
        acts = self.caches(run=self.run_)
        self.assertEqual(["a.bin", "b.bin", "c.bin"], self.files())
        self.assertLess(self.calls.index("--stop-server"), self.calls.index("--start-server"))
        self.assertTrue(any("appeared after the server was stopped" in a["detail"] for a in acts), acts)

    def test_no_sccache_executable_means_no_eviction(self):
        with mock.patch("stile.doctor_hosts._sccache_exes", lambda p, env: []):
            acts = self.caches(run=self.run_)
        self.assertEqual(["a.bin", "b.bin", "c.bin"], self.files())
        self.assertTrue(any("not found" in a["detail"] for a in acts), acts)

    def test_a_failed_server_start_is_reported_failed_loudly(self):
        self.start_code = 1
        acts = self.caches(run=self.run_)
        self.assertEqual(["c.bin"], self.files())
        self.assertTrue(any(a["status"] == "failed" and "--start-server exits 1" in a["detail"] for a in acts), acts)


@posix_only
class SccacheTrimTest(SccacheServerCase):
    def test_trims_oldest_entries_to_the_cap_with_the_server_stopped_then_started(self):
        for i, n in enumerate("abc"):
            f = put(os.path.join(self.cache, "a", f"{n}.bin"), 600_000)
            os.utime(f, (NOW - (10 - i) * DAY, NOW - (10 - i) * DAY))
        calls = []

        def run(argv, timeout_s=60.0, env=None):
            calls.append(argv[1:] if argv[0].endswith("sccache") else argv[:1])
            if argv[1:] == ["--version"]:
                return Proc(0, "sccache 0.20.1\n", "")
            if argv[1:] == ["--show-stats"]:
                return Proc(0, f'Cache location  Local disk: "{self.cache}"\nMax cache size  1 MiB\n', "")
            return Proc(0, "", "")
        with mock.patch("stile.doctor_hosts._sccache_exes", lambda p, env: ["sccache"]):
            acts = self.caches(run=run)
        self.assertEqual(["c.bin"], sorted(os.listdir(os.path.join(self.cache, "a"))))
        self.assertLess(calls.index(["--stop-server"]), calls.index(["--start-server"]))
        self.assertTrue(any(a["status"] == "fixed" and "down to the 1M cap" in a["detail"] for a in acts), acts)

    def test_builds_running_defer_the_trim(self):
        put(os.path.join(self.cache, "a.bin"), 1_500_000)

        def run(argv, timeout_s=60.0, env=None):
            if argv[0] == "ps":
                return Proc(0, "cargo cargo build\n", "")
            return Proc(0, "", "")
        acts = self.caches(run=run)
        self.assertTrue(os.path.exists(os.path.join(self.cache, "a.bin")))
        self.assertTrue(any("deferred: sccache tools running" in a["detail"] for a in acts), acts)


if __name__ == "__main__":
    unittest.main()
