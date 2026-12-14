"""The priority slices: unit file goldens, the declared-unit wiring, and D-S1 against a scripted systemctl."""
import unittest

from stile import doctor, install, slices
from stile.paths import paths_for
from tests.test_doctor_hosts import M, L_BUS, Host

GOLDEN = {
    "stile-agents.slice": "# managed by stile (ADR 0012)\n[Unit]\nDescription=stile agents: herdr and every agent pane (interactive)\n\n"
                          "[Slice]\nCPUWeight=1000\nMemoryLow=6G\n",
    "stile-urgent.slice": "# managed by stile (ADR 0012)\n[Unit]\nDescription=stile urgent class\n\n[Slice]\nCPUWeight=1000\n",
    "stile-normal.slice": "# managed by stile (ADR 0012)\n[Unit]\nDescription=stile normal class\n\n[Slice]\nCPUWeight=100\n",
    "stile-background.slice": "# managed by stile (ADR 0012)\n[Unit]\nDescription=stile background class (idle weight, set on the slice)\n\n"
                              "[Slice]\nCPUWeight=idle\nMemoryHigh=75%\n",
}


class UnitsTest(unittest.TestCase):
    def test_goldens(self):
        self.assertEqual({u.name: u.text for u in slices.units()}, GOLDEN)

    def test_no_cpu_quota_anywhere(self):
        for u in slices.units():
            self.assertNotIn("CPUQuota", u.text)
            self.assertNotIn("CPUMax", u.text)

    def test_background_is_idle_on_the_slice(self):
        self.assertIn("CPUWeight=idle", GOLDEN["stile-background.slice"])

    def test_declared_for_wsl_user_with_the_present_probe(self):
        paths = paths_for("wsl", {"HOME": "/home/you"})
        got = {u.name: u for u in install.builtin_units(M, "wsl", paths)}
        for name in GOLDEN:
            self.assertEqual((got[name].placement, got[name].how, got[name].scope), ("wsl-user", "present", "user"))
        self.assertTrue(any(n.endswith(".slice") for n in {u.name for u in install.builtin_units(M, "wsl", paths)}))
        self.assertFalse(any(u.name.endswith(".slice") for u in install.builtin_units(M, "windows", paths_for(
            "windows", {"USERPROFILE": "C:\\u", "LOCALAPPDATA": "C:\\l", "APPDATA": "C:\\a"}))))

    def test_memory_low_bytes(self):
        self.assertEqual(slices.memory_low_bytes("6G"), 6 * 2 ** 30)
        self.assertIsNone(slices.memory_low_bytes(None))


def show(weights):
    out = {}
    for s in slices.SLICES:
        w = weights.get(s.name, s.cpu_weight)
        low = str(slices.memory_low_bytes(s.memory_low) or 0)
        out[f"--user show {s.name} -p CPUWeight -p MemoryLow -p LoadState"] = f"CPUWeight={w}\nMemoryLow={low}\nLoadState=loaded\n"
    return out


class DoctorTest(unittest.TestCase):
    def row(self, sysd):
        h = Host(L_BUS, sysd=sysd)
        return doctor.run_checks(M, "wsl", h.ctx(), {"D-S1"})[0]

    def test_ok_when_every_slice_has_its_weight(self):
        r = self.row(show({}))
        self.assertEqual(r.status, "ok", r.summary)

    def test_fails_when_background_is_not_idle(self):
        r = self.row(show({"stile-background.slice": "100"}))
        self.assertEqual(r.status, "fail")
        self.assertIn("stile-background.slice CPUWeight is 100, want idle", r.summary)

    def test_fails_when_agents_memory_low_is_missing(self):
        sysd = show({})
        sysd["--user show stile-agents.slice -p CPUWeight -p MemoryLow -p LoadState"] = "CPUWeight=1000\nMemoryLow=0\nLoadState=loaded\n"
        self.assertIn("MemoryLow is 0", self.row(sysd).summary)

    def test_fails_when_a_slice_is_not_loaded(self):
        sysd = show({})
        sysd["--user show stile-urgent.slice -p CPUWeight -p MemoryLow -p LoadState"] = "CPUWeight=[not set]\nMemoryLow=0\nLoadState=not-found\n"
        r = self.row(sysd)
        self.assertEqual(r.status, "fail")
        self.assertIn("stile-urgent.slice is not loaded", r.summary)


if __name__ == "__main__":
    unittest.main()
