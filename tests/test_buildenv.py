import contextlib
import io
import json
import unittest
from unittest import mock

from stile import buildenv, cli
from stile.machine import MachineError
from tests.fixtures import machine_from_raw, min_raw


def machine():
    raw = min_raw()
    raw["placements"]["windows"]["build"] = {"max_build_jobs": 8, "env": {"UseSharedCompilation": "false"}}
    raw["placements"]["wsl"]["build"] = {"nice": 10, "ionice_class": 3, "max_build_jobs": 12,
                                         "env": {"DOTNET_NOLOGO": "1", "ODD": "it's"}}
    return machine_from_raw(raw)


class BuildEnvTest(unittest.TestCase):
    def setUp(self):
        self.m = machine()

    def test_env_plus_max_build_jobs(self):
        r = buildenv.build_env(self.m, "wsl")
        self.assertEqual(r["env"], {"DOTNET_NOLOGO": "1", "ODD": "it's", "MAX_BUILD_JOBS": "12", "SCCACHE_SERVER_PORT": "4226"})
        self.assertEqual(r["max_build_jobs"], 12)

    def test_each_placement_gets_its_own_sccache_port_and_dir(self):
        raw = min_raw()
        raw["placements"]["windows"]["build"] = {"sccache_port": 4400, "sccache_dir": "H:\\cache\\sccache"}
        m = machine_from_raw(raw)
        w = buildenv.build_env(m, "windows")["env"]
        self.assertEqual((w["SCCACHE_SERVER_PORT"], w["SCCACHE_DIR"]), ("4400", "H:\\cache\\sccache"))
        l = buildenv.build_env(m, "wsl")["env"]
        self.assertEqual((l["SCCACHE_SERVER_PORT"], "SCCACHE_DIR" in l), ("4226", False))
        self.assertIn("export SCCACHE_SERVER_PORT='4226'\n", buildenv.shell_lines(buildenv.build_env(m, "wsl")))

    def test_cache_cap_is_exported_where_the_dir_is(self):
        raw = min_raw()
        raw["placements"]["windows"]["build"] = {"sccache_dir": "H:\\cache\\sccache", "caches": {"sccache": {"cap": "20G"}}}
        raw["placements"]["wsl"]["build"] = {"caches": {"sccache": {"path": "/home/you/.cache/sccache", "cap": "10G"}}}
        m = machine_from_raw(raw)
        self.assertEqual("20G", buildenv.build_env(m, "windows")["env"]["SCCACHE_CACHE_SIZE"])
        self.assertIn("export SCCACHE_CACHE_SIZE='10G'\n", buildenv.shell_lines(buildenv.build_env(m, "wsl")))
        self.assertNotIn("SCCACHE_CACHE_SIZE", buildenv.build_env(self.m, "wsl")["env"])  # no cap set: sccache's own default

    def test_cache_cap_is_validated_and_not_settable_through_env(self):
        for bad in ("10", "10GB", "0G", "g", "1.5G", 10):
            raw = min_raw()
            raw["placements"]["wsl"]["build"] = {"caches": {"sccache": {"path": "/home/you/s", "cap": bad}}}
            with self.assertRaises(MachineError, msg=repr(bad)):
                machine_from_raw(raw)
        raw = min_raw()
        raw["placements"]["wsl"]["build"] = {"env": {"SCCACHE_CACHE_SIZE": "5G"}}
        with self.assertRaises(MachineError):
            machine_from_raw(raw)

    def test_wrap_l_only(self):
        self.assertEqual(buildenv.build_env(self.m, "wsl")["wrap"], ["nice", "-n", "10", "ionice", "-c", "3"])
        w = buildenv.build_env(self.m, "windows")
        self.assertEqual(w["wrap"], [])
        self.assertEqual(w["env"], {"UseSharedCompilation": "false", "MAX_BUILD_JOBS": "8", "SCCACHE_SERVER_PORT": "4326"})

    def test_shell_lines(self):
        text = buildenv.shell_lines(buildenv.build_env(self.m, "wsl"))
        self.assertIn("export DOTNET_NOLOGO='1'\n", text)
        self.assertIn("export MAX_BUILD_JOBS='12'\n", text)
        self.assertIn("export ODD='it'\\''s'\n", text)
        self.assertIn("alias build-wrap='nice -n 10 ionice -c 3'\n", text)

    def test_shell_lines_on_windows_still_defines_the_alias(self):
        text = buildenv.shell_lines(buildenv.build_env(self.m, "windows"))
        self.assertIn("alias build-wrap=''" + chr(10), text)
        self.assertIn("export MAX_BUILD_JOBS='8'" + chr(10), text)

    def run_main(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch("stile.cli.detect", return_value="wsl"), \
                mock.patch("stile.cli.load", return_value=self.m):
            code = cli.main(list(argv))
        return code, out.getvalue()

    def test_cli_shell(self):
        code, out = self.run_main("build-env", "--shell")
        self.assertEqual(code, 0)
        self.assertIn("alias build-wrap=", out)


if __name__ == "__main__":
    unittest.main()
