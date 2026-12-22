"""stile-sccache.service (issue 157): its file, the takeover of the port, and the restarts that go through it. The server,
the user manager and the process list are all faked: no test talks to a real sccache server."""
import dataclasses
import os
import subprocess
import tempfile
import unittest
from unittest import mock

from stile import doctor, heal, install, sccacheunit
from stile.doctor import Proc
from stile.machine import CacheFact
from tests.fixtures import posix_only
from tests.test_install import M, FakeRun, win_paths, wsl_paths

START = ["systemctl", "--user", "start", sccacheunit.NAME]
STOP = ["systemctl", "--user", "stop", sccacheunit.NAME]


class Host:
    """One port and one unit. `server` is who holds the port: None, "stray" (a client's) or "unit"."""

    def __init__(self, server=None, busy="", cache="/home/you/.cache/sccache", loaded=True):
        self.server, self.busy, self.cache, self.loaded = server, busy, cache, loaded
        self.enabled = False
        self.calls = []

    def proc(self, argv, timeout_s=60.0, env=None) -> Proc:
        argv = list(argv)
        self.calls.append(argv)
        if argv[0] == "ps":
            return Proc(0, self.busy, "")
        if argv[:2] == ["systemctl", "--user"]:
            verb = argv[2]
            if verb == "is-active":
                return Proc(0, "active\n", "") if self.server == "unit" else Proc(3, "inactive\n", "")
            if verb == "is-enabled":
                return Proc(0 if self.enabled else 1, "", "")
            if verb == "show":
                return Proc(0, "loaded\n" if self.loaded else "not-found\n", "")
            if verb == "enable":
                self.enabled = True
            if verb == "start" and self.server is None:  # ExecCondition: a held port skips the start and still exits 0
                self.server = "unit"
            if verb == "stop" and self.server == "unit":
                self.server = None
            return Proc(0, "", "")
        if argv[1:] == ["--version"]:
            return Proc(0, "sccache 0.20.1\n", "")
        if argv[1:] == ["--stop-server"]:
            self.server = None
        if argv[1:] == ["--start-server"]:
            self.server = "stray"
        if argv[1:] == ["--show-stats"]:
            return Proc(0, f'Cache location  Local disk: "{self.cache}"\nMax cache size  1 MiB\n', "")
        return Proc(0, "", "")

    def sub(self, argv, **kw):
        r = self.proc(argv)
        return subprocess.CompletedProcess(argv, r.code, r.out, r.err)

    def changes(self):
        return [c for c in self.calls if c[1:] == ["--stop-server"] or c[1:] == ["--start-server"]
                or c[:2] == ["systemctl", "--user"] and c[2] in ("enable", "start", "stop", "restart", "try-restart", "disable")]


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = os.path.realpath(tmp.name)
        self.paths = wsl_paths(self.tmp)
        self.home = self.paths.home

    def exe(self):
        path = sccacheunit.exe_path(self.home)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write("#!/bin/sh\n")
        os.chmod(path, 0o755)

    def written(self):
        self.exe()
        path = sccacheunit.unit_path(self.home)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(sccacheunit.unit_text(M, self.home))

    def use(self, host):
        p = mock.patch("stile.sccacheunit.listening", lambda port: host.server is not None)
        p.start()
        self.addCleanup(p.stop)
        w = mock.patch("stile.sccacheunit.WAIT_S", 0.0)
        w.start()
        self.addCleanup(w.stop)
        return host


class UnitFileTest(Case):
    def test_the_unit_runs_the_server_in_the_foreground_in_the_normal_slice(self):
        text = sccacheunit.unit_text(M, "/home/you")
        for line in ("Slice=stile-normal.slice", "ExecStart=/home/you/.local/bin/sccache",
                     'Environment="SCCACHE_START_SERVER=1"', 'Environment="SCCACHE_NO_DAEMON=1"',
                     'Environment="SCCACHE_IDLE_TIMEOUT=0"', 'Environment="SCCACHE_SERVER_PORT=4226"',
                     'Environment="HOME=/home/you"', 'Environment="CARGO_HOME=/home/you/.cargo"',
                     'Environment="RUSTUP_HOME=/home/you/.rustup"', "Restart=on-failure", "OOMPolicy=continue",
                     "LimitNOFILE=65536", "Nice=10", "IOSchedulingClass=3",
                     "ExecCondition=/bin/bash -c '! { : </dev/tcp/127.0.0.1/4226; } 2>/dev/null'", "WantedBy=default.target"):
            self.assertIn(line + "\n", text)
        self.assertIn('Environment="PATH=/home/you/.cargo/bin:', text)

    def test_the_port_dir_and_cap_are_the_ones_build_env_exports(self):
        wsl = M.placements["wsl"]
        build = dataclasses.replace(wsl.build, sccache_port=4999, sccache_dir="/home/you/sc%he",
                                    caches=(CacheFact("sccache", "sccache", "/home/you/sc%he", "7G", 7 * 1024 ** 3),))
        m = dataclasses.replace(M, placements={**M.placements, "wsl": dataclasses.replace(wsl, build=build)})
        text = sccacheunit.unit_text(m, "/home/you")
        for line in ('Environment="SCCACHE_SERVER_PORT=4999"', 'Environment="SCCACHE_DIR=/home/you/sc%%he"',
                     'Environment="SCCACHE_CACHE_SIZE=7G"'):
            self.assertIn(line + "\n", text)

    def test_no_executable_means_no_unit_but_a_written_unit_is_never_retired_for_it(self):
        self.assertEqual([], sccacheunit.units(M, "wsl", self.home))
        self.written()
        os.remove(sccacheunit.exe_path(self.home))
        self.assertEqual([sccacheunit.NAME], [u.name for u in sccacheunit.units(M, "wsl", self.home)])

    def test_windows_declares_no_unit(self):
        self.exe()
        self.assertEqual([], sccacheunit.units(M, "windows", self.home))
        names = [u.name for u in install.builtin_units(M, "windows", win_paths(self.tmp))]
        self.assertNotIn(sccacheunit.NAME, names)


@posix_only
class InstallTest(Case):
    def install(self, host):
        inner = FakeRun()

        def run(argv, **kw):
            if argv[0] == "ps" or argv[0].endswith("sccache") or sccacheunit.NAME in argv:
                return host.sub(argv)
            return inner(argv, **kw)
        r = install.install(M, "wsl", "user", dry=False, paths=self.paths, run=run)
        return next(s for s in r["steps"] if s["id"] == "sccache_unit")

    def test_writes_enables_and_starts_the_unit(self):
        self.exe()
        host = self.use(Host())
        step = self.install(host)
        self.assertTrue(os.path.isfile(sccacheunit.unit_path(self.home)))
        self.assertEqual([["systemctl", "--user", "enable", sccacheunit.NAME],
                          ["systemctl", "--user", "reset-failed", sccacheunit.NAME], START],
                         [c for c in host.calls if c[:2] == ["systemctl", "--user"]
                          and c[2] in ("enable", "reset-failed", "start")])
        self.assertEqual("unit", host.server)
        self.assertIn("started", step["detail"])
        self.assertFalse(self.install(host)["changed"])

    def test_a_server_holding_the_port_with_builds_running_is_left_alone_and_said_so(self):
        self.exe()
        host = self.use(Host("stray", busy="rustc rustc --crate-name x\n"))
        step = self.install(host)
        self.assertEqual("stray", host.server)
        self.assertEqual([["systemctl", "--user", "enable", sccacheunit.NAME]], host.changes())
        self.assertIn("holds port 4226; it was not stopped", step["detail"])
        host.busy = ""  # the next run switches over
        self.install(host)
        self.assertEqual("unit", host.server)

    def test_a_changed_unit_file_never_restarts_the_running_server(self):
        self.written()
        with open(sccacheunit.unit_path(self.home), "a") as f:
            f.write("# older\n")
        host = self.use(Host("unit"))
        host.enabled = True
        self.install(host)
        self.assertEqual([], host.changes())

    def test_no_sccache_means_nothing_is_done(self):
        host = self.use(Host())
        self.assertFalse(self.install(host)["changed"])
        self.assertEqual([], host.calls)
        self.assertFalse(os.path.exists(sccacheunit.unit_path(self.home)))


@posix_only
class TakeoverTest(Case):
    def takeover(self, host, dry=False):
        self.use(host)
        return sccacheunit.takeover(M, host.proc, {}, self.home, dry)

    def test_an_unreadable_process_list_stops_nothing(self):
        host = Host("stray")
        real = host.proc
        host.proc = lambda argv, t=60.0, env=None: Proc(1, "", "") if argv[0] == "ps" else real(argv, t, env)
        self.assertEqual("skipped", self.takeover(host)[0])
        self.assertEqual("stray", host.server)

    def test_an_unloaded_unit_stops_nothing(self):
        host = Host("stray", loaded=False)
        self.assertEqual("failed", self.takeover(host)[0])
        self.assertEqual([], host.changes())

    def test_dry_run_changes_nothing(self):
        host = Host("stray")
        self.assertEqual("would", self.takeover(host, dry=True)[0])
        self.assertEqual([], host.changes())

    def test_a_port_that_stays_held_is_not_started_against(self):
        host = Host("stray")
        real = host.proc
        host.proc = lambda argv, t=60.0, env=None: Proc(1, "", "") if argv[1:] == ["--stop-server"] else real(argv, t, env)
        self.assertEqual("failed", self.takeover(host)[0])
        self.assertNotIn(START, host.calls)


def with_dir(p, path):
    facts = M.placements[p]
    build = dataclasses.replace(facts.build, sccache_dir=path)
    return dataclasses.replace(M, placements={**M.placements, p: dataclasses.replace(facts, build=build)})


@posix_only
class HealTest(Case):
    def heal(self, host):
        self.use(host)
        return heal.heal_sccache(with_dir("wsl", "/home/you/c"), "wsl", False, run=host.proc, env={"HOME": self.home})

    def test_a_server_outside_the_unit_is_moved_into_it(self):
        self.written()
        host = Host("stray", cache="/home/you/c")
        self.assertEqual(["fixed"], [a["status"] for a in self.heal(host)])
        self.assertEqual("unit", host.server)

    def test_it_waits_for_builds(self):
        self.written()
        host = Host("stray", busy="cargo cargo build\n", cache="/home/you/c")
        self.assertEqual(["skipped"], [a["status"] for a in self.heal(host)])
        self.assertEqual([], host.changes())

    def test_a_broken_server_is_restarted_through_the_unit(self):
        self.written()
        host = Host("unit", cache="/elsewhere")
        self.heal(host)
        self.assertIn(STOP, host.calls)
        self.assertIn(START, host.calls)
        self.assertNotIn("--start-server", [c[-1] for c in host.calls])

    def test_without_the_unit_the_restart_is_as_before(self):
        host = Host("stray", cache="/elsewhere")
        self.heal(host)
        self.assertEqual(["--stop-server", "--start-server"], [c[-1] for c in host.changes()])

    def test_a_failed_or_deferred_takeover_still_probes_and_repairs(self):
        self.written()
        host = Host("stray", cache="/elsewhere", loaded=False)  # the takeover fails
        acts = self.heal(host)
        self.assertEqual(["--stop-server", "--start-server"], [c[-1] for c in host.changes()])
        self.assertIn("/elsewhere", acts[-1]["detail"])
        host = Host("stray", cache="/elsewhere", busy="cargo cargo build\n")  # deferred: reported, never repaired
        acts = self.heal(host)
        self.assertEqual(["skipped", "skipped"], [a["status"] for a in acts])
        self.assertIn("/elsewhere", acts[-1]["detail"])
        self.assertEqual([], host.changes())
        self.assertNotRegex(" ".join(a["detail"] for a in acts), r"\d+ (compile )?processes")

    def test_windows_is_unchanged_even_with_a_unit_file_around(self):
        self.written()
        host = Host("stray", cache="C:\\elsewhere")
        self.use(host)
        heal.heal_sccache(with_dir("windows", "C:\\c"), "windows", False, run=host.proc, env={"HOME": self.home})
        self.assertEqual(["--stop-server", "--start-server"], [c[-1] for c in host.changes()])
        self.assertFalse([c for c in host.calls if c[0] == "systemctl"])

    def test_doctor_fails_a_broken_server_and_warns_about_the_down_unit_only_when_it_answers(self):
        from stile import doctor_hosts
        self.written()
        host = Host("stray", cache="/home/you/c")
        ctx = mock.Mock(env={"HOME": self.home, "XDG_RUNTIME_DIR": "/run/user/1000"}, read_file=doctor._read_file,
                        systemctl=lambda args: host.proc(["systemctl", *args]).out, run=host.proc)

        def check():
            return doctor_hosts._sccache_probe_check("D-L12", with_dir("wsl", "/home/you/c"), "wsl", ctx)
        got = check()
        self.assertEqual("warn", got.status)
        self.assertIn(sccacheunit.NAME, got.summary)
        host.cache = "/elsewhere"
        self.assertEqual("fail", check().status)
        host.cache, host.server = "/home/you/c", "unit"
        self.assertEqual("ok", check().status)


@posix_only
class TrimTest(Case):
    def trim(self, host):
        self.written()
        cache = os.path.join(self.tmp, "sccache")
        os.makedirs(os.path.join(cache, "a"))
        for i, n in enumerate("abc"):
            f = os.path.join(cache, "a", n)
            with open(f, "wb") as out:
                out.write(b"x" * 600_000)
            os.utime(f, (1_000_000 + i, 1_000_000 + i))
        wsl = M.placements["wsl"]
        build = dataclasses.replace(wsl.build, sccache_dir=cache,
                                    caches=(CacheFact("sccache", "sccache", cache, "1M", 1024 ** 2),))
        m = dataclasses.replace(M, placements={**M.placements, "wsl": dataclasses.replace(wsl, build=build)})
        host.cache = cache
        self.use(host)
        acts = heal.heal_caches(m, "wsl", False, run=host.proc, env={"HOME": self.home},
                                detail_dir=os.path.join(self.tmp, "state"))
        return acts, sorted(os.listdir(os.path.join(cache, "a")))

    def test_the_trim_stops_and_starts_the_unit(self):
        host = Host("unit")
        acts, left = self.trim(host)
        self.assertEqual(["c"], left)
        self.assertLess(host.calls.index(STOP), host.calls.index(START))
        self.assertEqual("unit", host.server)
        self.assertFalse([c for c in host.changes() if c[-1] in ("--stop-server", "--start-server")])
        self.assertNotIn("failed", [a["status"] for a in acts])

    def test_a_trim_with_a_server_outside_the_unit_ends_with_the_unit_serving(self):
        host = Host("stray")
        self.trim(host)
        self.assertEqual("unit", host.server)


if __name__ == "__main__":
    unittest.main()
