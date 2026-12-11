"""The adopted wsl-cache-trim script (spec 4.9.3 and 4.15), run with real sh against fake meminfo and reclaim files."""
import os
import shutil
import subprocess
import tempfile
import unittest

from stile import install
from tests.test_install import M, wsl_paths


def find_sh():
    for cand in (shutil.which("sh"), "C:/Program Files/Git/usr/bin/sh.exe", "C:/Program Files/Git/bin/sh.exe"):
        if cand and os.path.exists(cand):
            return cand
    return None


SH = find_sh()


def fwd(path):
    return path.replace("\\", "/")


@unittest.skipUnless(SH, "no sh on this machine")
class ReclaimScriptTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = fwd(self.tmp.name)
        self.script = f"{d}/wsl-cache-trim"
        with open(self.script, "w", newline="\n") as f:
            f.write(install._template("wsl-cache-trim"))
        self.reclaim = f"{d}/memory.reclaim"
        self.meminfo = f"{d}/meminfo"
        self.defaults = f"{d}/defaults"

    def run_script(self, active_mb, inactive_mb, floor_mb=1000, min_excess_mb=None):
        with open(self.meminfo, "w", newline="\n") as f:
            f.write(f"MemTotal: 8000000 kB\nActive(file): {active_mb * 1024} kB\nInactive(file): {inactive_mb * 1024} kB\n"
                    "Active(anon): 99 kB\n")
        with open(self.defaults, "w", newline="\n") as f:
            f.write(f"FLOOR_MB={floor_mb}\n" + ("" if min_excess_mb is None else f"MIN_EXCESS_MB={min_excess_mb}\n"))
        open(self.reclaim, "w").close()
        if os.path.exists(f"{fwd(self.tmp.name)}/skip"):
            os.remove(f"{fwd(self.tmp.name)}/skip")
        env = dict(os.environ, MEMINFO=self.meminfo, RECLAIM=self.reclaim, DEFAULTS=self.defaults, STATE=f"{fwd(self.tmp.name)}/skip")
        r = subprocess.run([SH, self.script], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(self.reclaim, newline="") as f:
            return f.read()

    def test_below_floor_writes_nothing(self):
        self.assertEqual(self.run_script(400, 300, floor_mb=1000), "")

    def test_under_min_excess_writes_nothing(self):
        # excess 200 MB, default minimum 256 MB; and exactly the minimum is still "not above" it
        self.assertEqual(self.run_script(600, 600, floor_mb=1000), "")
        self.assertEqual(self.run_script(600, 656, floor_mb=1000), "")
        self.assertEqual(self.run_script(600, 700, floor_mb=1000, min_excess_mb=300), "")

    def test_exact_excess_written(self):
        self.assertEqual(self.run_script(700, 800, floor_mb=1000), f"{500 * 1024}K swappiness=0\n")
        self.assertEqual(self.run_script(700, 800, floor_mb=1000, min_excess_mb=100), f"{500 * 1024}K swappiness=0\n")

    def test_futile_reclaim_backs_off(self):
        # the fake reclaim file frees nothing, so meminfo is unchanged: the run writes the skip stamp, the next runs skip
        self.run_script(700, 800, floor_mb=1000)
        self.assertEqual(open(f"{fwd(self.tmp.name)}/skip").read().strip(), "10")
        env = dict(os.environ, MEMINFO=self.meminfo, RECLAIM=self.reclaim, DEFAULTS=self.defaults, STATE=f"{fwd(self.tmp.name)}/skip")
        open(self.reclaim, "w").close()
        subprocess.run([SH, self.script], env=env, check=True)
        self.assertEqual(open(self.reclaim).read(), "")
        self.assertEqual(open(f"{fwd(self.tmp.name)}/skip").read().strip(), "9")

    def test_rendered_files_carry_the_header_and_the_interval(self):
        outs = {o.path.replace("\\", "/").split("/root/", 1)[1]: o.text
                for o in install.reclaim_outputs(M, wsl_paths(self.tmp.name))}
        script = outs["usr/local/sbin/wsl-cache-trim"]
        self.assertEqual(script.splitlines()[0], "#!/bin/sh")
        self.assertTrue(script.splitlines()[1].startswith("# managed by stile"))
        self.assertNotIn("\r", script)
        self.assertIn("MIN_EXCESS_MB:-256", script)  # the spec's ${MIN_EXCESS_MB:-256}
        self.assertNotIn("262144", script)  # the old 256 MB literal is gone
        self.assertEqual(outs["etc/default/wsl-cache-trim"], "# managed by stile\nFLOOR_MB=6144\nMIN_EXCESS_MB=256\n")
        timer = outs["etc/systemd/system/wsl-cache-trim.timer"]
        self.assertEqual(timer.splitlines()[0], "# managed by stile")
        self.assertIn("OnUnitActiveSec=60s\n", timer)
        service = outs["etc/systemd/system/wsl-cache-trim.service"]
        self.assertEqual(service.splitlines()[0], "# managed by stile")
        self.assertIn("ExecStart=/usr/local/sbin/wsl-cache-trim\n", service)


if __name__ == "__main__":
    unittest.main()
