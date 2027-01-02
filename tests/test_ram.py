"""Unit tests for `stile ram` (stile/ram.py). Fully mocked: never reads real /proc, /dev/shm or herdr."""
import contextlib
import io
import json
import subprocess
import unittest
from unittest import mock

from stile import admit, cli, ram
from stile.errors import Usage
from tests.fixtures import machine_from_raw, min_raw

MIB = 1024 ** 2


class FakeRamReader:
    """In-memory stand-in for `ram.RamReader`."""

    def __init__(self, meminfo, *, shm=None, uptime=3600.0, hz=100, procs=None, cgroups=None):
        self._meminfo = meminfo
        self._shm = shm
        self._uptime = uptime
        self._hz = hz
        self._procs = dict(procs or {})
        self._cgroups = dict(cgroups or {})

    def meminfo(self):
        return self._meminfo

    def shm_usage(self):
        return self._shm

    def uptime_s(self):
        return self._uptime

    def clk_tck(self):
        return self._hz

    def pids(self):
        return sorted(self._procs)

    def stat_info(self, pid):
        p = self._procs.get(pid)
        return (p["state"], p["ppid"], p["start_ticks"]) if p else None

    def status_kb(self, pid):
        p = self._procs.get(pid)
        return (p["rss_kb"], p["swap_kb"]) if p else (0, 0)

    def comm(self, pid):
        p = self._procs.get(pid)
        return p["comm"] if p else None

    def argv(self, pid):
        p = self._procs.get(pid)
        return list(p["argv"]) if p else None

    def cwd(self, pid):
        p = self._procs.get(pid)
        return p.get("cwd") if p else None

    def environ(self, pid):
        p = self._procs.get(pid)
        return dict(p.get("env") or {}) if p else None

    def cgroup(self, pid):
        p = self._procs.get(pid)
        return p.get("cgroup") if p else None

    def cgroup_memory(self, cg_path):
        return self._cgroups.get(cg_path, (None, None))


def make_meminfo(*, mem_total_gb=32.0, mem_avail_gb=16.0, swap_total_gb=16.0, swap_free_gb=12.0):
    def kb(gb):
        return int(round(gb * 1024 * 1024))
    return (
        f"MemTotal:       {kb(mem_total_gb)} kB\n"
        f"MemAvailable:   {kb(mem_avail_gb)} kB\n"
        f"SwapTotal:      {kb(swap_total_gb)} kB\n"
        f"SwapFree:       {kb(swap_free_gb)} kB\n"
    )


def proc(
    *,
    comm="bash",
    argv=None,
    ppid=1,
    state="S",
    start_ticks=1000,
    rss_mb=10.0,
    swap_mb=0.0,
    cgroup="/non-systemd",
    env=None,
    cwd="/home/u/work",
):
    return {
        "comm": comm,
        "argv": list(argv if argv is not None else [comm]),
        "ppid": ppid,
        "state": state,
        "start_ticks": start_ticks,
        "rss_kb": int(round(rss_mb * 1024)),
        "swap_kb": int(round(swap_mb * 1024)),
        "cgroup": cgroup,
        "env": dict(env or {}),
        "cwd": cwd,
    }


class GateMathTest(unittest.TestCase):
    def test_reuses_admit_constants(self):
        host = ram.parse_host_memory(make_meminfo(mem_total_gb=32, mem_avail_gb=8, swap_total_gb=10, swap_free_gb=6))
        gate = ram.compute_gate(host, reserve_mem_gb=6.0)
        self.assertEqual(gate["normal"]["swap_limit_pct"], int(round(admit.SWAP_USED_NORMAL * 100)))
        self.assertEqual(gate["urgent"]["swap_limit_pct"], int(round(admit.SWAP_USED_URGENT * 100)))
        self.assertAlmostEqual(gate["short_below_gb"], 6.0 + admit.MEM_SHORT_SHARE * 32.0, places=2)

    def test_both_open_when_ram_plenty(self):
        # Even with 80% swap used, RAM >= reserve + 25%*total means NOT short -> OPEN.
        host = ram.parse_host_memory(make_meminfo(mem_total_gb=32, mem_avail_gb=20, swap_total_gb=16, swap_free_gb=3))
        gate = ram.compute_gate(host, reserve_mem_gb=6.0)
        self.assertFalse(gate["mem_short"])
        self.assertEqual(gate["normal"]["status"], "OPEN")
        self.assertEqual(gate["urgent"]["status"], "OPEN")

    def test_normal_blocked_urgent_open_on_moderate_swap(self):
        # Short below 6 + 8 = 14 GB; avail = 8 GB (short). Swap = 40% (between 35% and 65%).
        host = ram.parse_host_memory(make_meminfo(mem_total_gb=32, mem_avail_gb=8, swap_total_gb=10, swap_free_gb=6))
        gate = ram.compute_gate(host, reserve_mem_gb=6.0)
        self.assertTrue(gate["mem_short"])
        self.assertEqual(gate["normal"]["status"], "BLOCKED")
        self.assertEqual(gate["normal"]["swap_to_free_mb"], 513)  # strictly below 3584 MB (4096 - 513 = 3583)
        self.assertEqual(gate["normal"]["ram_to_free_mb"], 0)
        self.assertEqual(gate["ram_to_exit_short_mb"], 6144)
        self.assertEqual(gate["urgent"]["status"], "OPEN")

    def test_both_blocked_on_heavy_swap_and_low_ram(self):
        # avail = 4 GB < 6 GB reserve, swap = 70% >= 65%
        host = ram.parse_host_memory(make_meminfo(mem_total_gb=32, mem_avail_gb=4, swap_total_gb=10, swap_free_gb=3))
        gate = ram.compute_gate(host, reserve_mem_gb=6.0)
        self.assertEqual(gate["normal"]["status"], "BLOCKED")
        self.assertEqual(gate["urgent"]["status"], "BLOCKED")
        self.assertEqual(gate["normal"]["ram_to_free_mb"], 2048)
        self.assertGreater(gate["urgent"]["swap_to_free_mb"], 0)
        self.assertGreater(gate["normal"]["swap_to_free_mb"], gate["urgent"]["swap_to_free_mb"])

    def test_exact_threshold_requires_1mb(self):
        # Swap exactly at 35% while memory is short is blocked by admit.decide (>= limit).
        host = ram.parse_host_memory(make_meminfo(mem_total_gb=32, mem_avail_gb=8, swap_total_gb=10, swap_free_gb=6.5))
        gate = ram.compute_gate(host, reserve_mem_gb=6.0)
        self.assertEqual(gate["normal"]["status"], "BLOCKED")
        self.assertEqual(gate["normal"]["swap_to_free_mb"], 1)

    def test_unrounded_kb_math_matches_admit_without_rounding_drift(self):
        # Swap used = 3670016 / 10485760 = 35.0% exactly (no drift from rounded MB).
        # Offset by -1 kB: strictly below 35% -> OPEN, even though rounded MB would round to equal.
        text = (
            "MemTotal:       33554432 kB\n"
            "MemAvailable:    8388608 kB\n"
            "SwapTotal:      10485760 kB\n"
            "SwapFree:        6815745 kB\n"
        )
        raw_kb = ram._parse_host_kb(text)
        host = ram.parse_host_memory(text)
        gate = ram.compute_gate(host, reserve_mem_gb=6.0, raw_kb=raw_kb)
        self.assertEqual(gate["normal"]["status"], "OPEN")

    def test_detect_agent_kind_native_claude_versions(self):
        self.assertEqual(
            ram.detect_agent_kind("2.1.12", ["/home/u/.local/share/claude/versions/2.1.12", "--model", "opus"]),
            "claude",
        )
        self.assertIsNone(ram.detect_agent_kind("node", ["node", "mcp-server.js"]))


class CollectAndRenderTest(unittest.TestCase):
    def setUp(self):
        raw = min_raw()
        raw["placements"]["wsl"]["admit"] = {"reserve_mem_gb": 6.0, "load_per_core": 2.5}
        self.m = machine_from_raw(raw)

    def _sample_reader(self):
        cg1 = "/user.slice/user-1000.slice/user@1000.service/stile.slice/stile-agents.slice/pane-w1-p1.scope"
        cg2 = "/user.slice/user-1000.slice/user@1000.service/stile.slice/stile-agents.slice/pane-w2-p2.scope"
        cg_run = "/user.slice/user-1000.slice/user@1000.service/stile.slice/stile-normal.slice/run-999.scope"
        procs = {
            # Pane w1:p1 (adopted, claude + helper + shell)
            10: proc(comm="bash", argv=["bash"], ppid=1, rss_mb=5, swap_mb=2, cgroup=cg1),
            11: proc(comm="claude", argv=["claude", "--model", "opus"], ppid=10, start_ticks=10000, rss_mb=400, swap_mb=900, cgroup=cg1),
            12: proc(comm="node", argv=["node", "mcp.js"], ppid=11, rss_mb=80, swap_mb=100, cgroup=cg1),
            # Pane w2:p2 (not adopted, /non-systemd, discovered by HERDR_PANE_ID)
            20: proc(comm="agy", argv=["agy", "--conversation=abc-123"], ppid=1, start_ticks=200000, rss_mb=600, swap_mb=300,
                     cgroup="/non-systemd", env={"HERDR_PANE_ID": "w2:p2"}),
            # Pane w3:p3 (node claude-code wrapper, adopted)
            30: proc(comm="node", argv=["node", "/opt/claude-code/cli.js"], ppid=1, start_ticks=300000, rss_mb=200, swap_mb=1500,
                     cgroup="/user.slice/user-1000.slice/user@1000.service/stile.slice/stile-agents.slice/pane-w3-p3.scope"),
            # Non-pane build job in stile-normal.slice inheriting HERDR_PANE_ID -> must NOT be added to w1:p1!
            50: proc(comm="rustc", argv=["rustc", "--crate-name", "bigcrate"], ppid=1, rss_mb=1200, swap_mb=80,
                     cgroup=cg_run, env={"HERDR_PANE_ID": "w1:p1"}),
            # Non-pane small process -> excluded from other_top
            60: proc(comm="tiny", argv=["tiny"], ppid=1, rss_mb=50, swap_mb=10, cgroup="/system.slice/tiny.service"),
            # Non-pane high-swap process -> included in other_top
            70: proc(comm="indexer", argv=["indexer", "--threads", "4"], ppid=1, rss_mb=120, swap_mb=250,
                     cgroup="/system.slice/indexer.service"),
            # Zombie -> ignored
            80: proc(comm="claude", argv=["claude"], ppid=1, state="Z", rss_mb=0, swap_mb=9999, cgroup=cg1),
        }
        cgroups = {
            cg1: (1500 * MIB, 12 * 1024 * MIB),
            "/user.slice/user-1000.slice/user@1000.service/stile.slice/stile-agents.slice/pane-w3-p3.scope": (1700 * MIB, None),
        }
        shm = {"total_mb": 16384.0, "used_mb": 100.0, "free_mb": 16284.0, "used_pct": 0.6}
        return FakeRamReader(
            make_meminfo(mem_total_gb=32, mem_avail_gb=9, swap_total_gb=16, swap_free_gb=9),
            shm=shm,
            uptime=3600.0,
            hz=100,
            procs=procs,
            cgroups=cgroups,
        )

    def test_collect_ram_aggregates_sorts_and_excludes_run_scopes(self):
        herdr_agents = {
            "w1:p1": {"pane_id": "w1:p1", "agent": "claude", "agent_status": "idle", "name": "lead",
                      "agent_session": {"value": "sess-1"}},
            "w2:p2": {"pane_id": "w2:p2", "agent": "agy", "agent_status": "working",
                      "terminal_title_stripped": "worker-a", "agent_session": {"value": "conv-2"}},
        }
        data = ram.collect_ram(self.m, "wsl", reader=self._sample_reader(), herdr_agents=herdr_agents, herdr_panes={})
        self.assertEqual(data["gate"]["normal"]["status"], "BLOCKED")
        self.assertEqual(data["dev_shm"]["total_mb"], 16384.0)

        # Sorted by swap_mb desc then rss_mb desc: w3:p3 (1500), w1:p1 (1002), w2:p2 (300)
        self.assertEqual([r["pane"] for r in data["panes"]], ["w3:p3", "w1:p1", "w2:p2"])
        p1 = data["panes"][1]
        self.assertEqual(p1["pid"], 11)
        self.assertEqual(p1["kind"], "claude")
        self.assertEqual(p1["procs"], 3)
        self.assertAlmostEqual(p1["swap_mb"], 1002.0, places=1)
        self.assertAlmostEqual(p1["rss_mb"], 485.0, places=1)
        self.assertEqual(p1["cgroup_current_mb"], 1500.0)
        self.assertEqual(p1["cgroup_max_mb"], 12288.0)
        self.assertEqual(p1["state"], "idle")
        self.assertEqual(p1["label"], "lead")
        self.assertEqual(p1["session_id"], "sess-1")
        self.assertAlmostEqual(p1["age_s"], 3500.0, places=1)

        p3 = data["panes"][0]
        self.assertEqual(p3["kind"], "claude")
        self.assertIsNone(p3["cgroup_max_mb"])

        self.assertEqual(data["panes_total"]["count"], 3)
        self.assertAlmostEqual(data["panes_total"]["swap_mb"], 2802.0, places=1)

        # Non-pane top: indexer (250 swap) then rustc (80 swap, 1200 rss); tiny excluded.
        self.assertEqual([r["pid"] for r in data["other_top"]], [70, 50])
        self.assertEqual(data["other_top"][1]["scope"], "run-999.scope")

    def test_collect_ram_does_not_label_non_agent_from_stale_herdr(self):
        cg = "/user.slice/user-1000.slice/user@1000.service/stile.slice/stile-agents.slice/pane-w9-p9.scope"
        rd = FakeRamReader(
            make_meminfo(),
            procs={90: proc(comm="node", argv=["node", "mcp.js"], cgroup=cg, swap_mb=200, rss_mb=100)},
        )
        herdr_agents = {"w9:p9": {"pane_id": "w9:p9", "agent": "claude", "agent_status": "idle"}}
        data = ram.collect_ram(self.m, "wsl", reader=rd, herdr_agents=herdr_agents, herdr_panes={})
        self.assertIsNone(data["panes"][0]["kind"])

    def test_collect_ram_matches_alphanumeric_workspace_and_pane_scopes(self):
        base = "/user.slice/user-1000.slice/user@1000.service/stile.slice/stile-agents.slice"
        cases = (
            ("wK:p8", f"{base}/pane-wK-p8-1001.scope", 101, "lead-k"),
            ("wK:pB", f"{base}/pane-wK-pB-1002.scope", 102, "worker-b"),
            ("wK:pS", f"{base}/pane-wK-pS-1003.scope", 103, "worker-s"),
            ("wK:pX", f"{base}/pane-wK-pX-1004.scope", 104, "worker-x"),
            ("wK:p27", f"{base}/pane-wK-p27-1005.scope", 105, "worker-27"),
            ("wK:p28", f"{base}/pane-wK-p28-1006.scope", 106, "worker-28"),
            ("w1:pKK", f"{base}/pane-w1-pKK-1007.scope", 107, "worker-kk"),
            ("w3:p82", f"{base}/pane-w3-p82-1008.scope", 108, "worker-82"),
        )
        procs = {
            pid: proc(comm="agy", argv=["agy"], cgroup=cg, swap_mb=100.0 + pid, rss_mb=200.0)
            for _, cg, pid, _ in cases
        }
        herdr_panes = {
            pane_id: {"pane_id": pane_id, "agent_status": "idle", "name": label}
            for pane_id, _, _, label in cases
        }
        cgroups = {cg: (300 * MIB, 4096 * MIB) for _, cg, _, _ in cases}
        rd = FakeRamReader(make_meminfo(), procs=procs, cgroups=cgroups)
        data = ram.collect_ram(self.m, "wsl", reader=rd, herdr_agents={}, herdr_panes=herdr_panes)
        by_pane = {r["pane"]: r for r in data["panes"]}
        self.assertEqual(set(by_pane), {pane_id for pane_id, _, _, _ in cases})
        for pane_id, cg, pid, label in cases:
            row = by_pane[pane_id]
            self.assertEqual(row["pid"], pid)
            self.assertEqual(row["label"], label)
            self.assertEqual(row["state"], "idle")
            self.assertEqual(row["cgroup"], cg.rsplit("/", 1)[1])
            self.assertEqual(row["cgroup_current_mb"], 300.0)

    def test_other_top_capped_at_8(self):
        procs = {
            100 + i: proc(comm=f"p{i}", rss_mb=100, swap_mb=60 + i, cgroup="/system.slice/x.service")
            for i in range(12)
        }
        rd = FakeRamReader(make_meminfo(), procs=procs)
        data = ram.collect_ram(self.m, "wsl", reader=rd, herdr_agents={}, herdr_panes={})
        self.assertEqual(len(data["other_top"]), 8)
        self.assertEqual(data["other_top"][0]["swap_mb"], 71.0)

    def test_render_includes_all_sections_and_totals(self):
        data = ram.collect_ram(
            self.m, "wsl", reader=self._sample_reader(),
            herdr_agents={"w1:p1": {"pane_id": "w1:p1", "agent": "claude", "agent_status": "idle", "name": "lead"}},
            herdr_panes={},
        )
        text = ram.render(data)
        self.assertIn("Host memory:", text)
        self.assertIn("/dev/shm:", text)
        self.assertIn("Admission gates:", text)
        self.assertIn("BLOCKED", text)
        self.assertIn("free ", text)
        self.assertIn("Agent panes (3):", text)
        self.assertIn("TOTAL", text)
        self.assertIn("1500/12288", text)
        self.assertIn("1700/max", text)
        self.assertIn("Top non-pane holders", text)
        self.assertIn("rustc", text)

    def test_fetch_herdr_map_degrades_gracefully(self):
        def missing(*args, **kw):
            raise FileNotFoundError("herdr not installed")

        def bad_json(*args, **kw):
            return subprocess.CompletedProcess(args[0], 0, stdout="not json", stderr="")

        def nonzero(*args, **kw):
            return subprocess.CompletedProcess(args[0], 1, stdout="", stderr="boom")

        self.assertEqual(ram.fetch_herdr_map("agent", "agents", run=missing), {})
        self.assertEqual(ram.fetch_herdr_map("agent", "agents", run=bad_json), {})
        self.assertEqual(ram.fetch_herdr_map("agent", "agents", run=nonzero), {})

    def test_cli_windows_refuses_locally(self):
        with mock.patch("stile.cli.detect", return_value="windows"), mock.patch("stile.cli.load", return_value=self.m):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(["ram"])
        self.assertEqual(code, Usage.exit_code)
        self.assertIn("WSL only", err.getvalue())

    def test_cli_json_shape(self):
        fake = ram.collect_ram(self.m, "wsl", reader=self._sample_reader(), herdr_agents={}, herdr_panes={})
        with (
            mock.patch("stile.cli.detect", return_value="wsl"),
            mock.patch("stile.cli.load", return_value=self.m),
            mock.patch("stile.ram.collect_ram", return_value=fake),
        ):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(["ram", "--json"])
        self.assertEqual(code, 0, err.getvalue())
        payload = json.loads(out.getvalue())
        self.assertTrue(payload["ok"])
        for key in ("host", "gate", "dev_shm", "panes", "panes_total", "other_top"):
            self.assertIn(key, payload)


if __name__ == "__main__":
    unittest.main()
