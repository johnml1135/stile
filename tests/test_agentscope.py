"""stile agents adopt (agentscope.py): the /proc scan, the plan, the move through a fake bus, stragglers, idempotence,
the D-S2 doctor row, and the busctl argument encoding. Only the last test uses a real
process and cgroup: a scope of its own."""
import argparse
import dataclasses
import fnmatch
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from stile import agentscope, cli, metrics
from stile.errors import MachineError, Refused, Usage
from stile.machine import validate
from stile.agentscope import Bus, ProcReader, apply, plan, scan
from tests.test_doctor_hosts import M, L_BUS, Host
from tests.test_doctor_repo import Fake

SOCK = "/home/u/.config/herdr/herdr.sock"


class FakeProcs:
    """A fake process table with the ProcReader methods. add(pid, ppid, argv, env) ; cgroup defaults to /non-systemd."""

    def __init__(self):
        self.p = {}

    def add(self, pid, ppid, argv=("bash",), env=None, cg=agentscope.NON_SYSTEMD):
        self.p[pid] = {"ppid": ppid, "argv": list(argv), "env": dict(env or {}), "cg": cg}
        return self

    def pids(self): return sorted(self.p)
    def ppid(self, pid): return self.p[pid]["ppid"] if pid in self.p else None
    def comm(self, pid): return self.p[pid]["argv"][0] if pid in self.p else None
    def argv(self, pid): return self.p[pid]["argv"] if pid in self.p else None
    def environ(self, pid): return self.p[pid]["env"] if pid in self.p else None
    def cgroup(self, pid): return self.p[pid]["cg"] if pid in self.p else None


def pane_env(pane, sock=SOCK):
    return {"HERDR_PANE_ID": pane, "HERDR_SOCKET_PATH": sock}


def table():
    """A server (100) with pane w1:p1 (shell 101 -> sleep 102) and pane w1:p2 (shell 103 -> claude 104 -> node 105), an
    orphan of pane 1 reparented to init (106), a herdr client (90), and a SECOND server (200) with its own pane."""
    t = FakeProcs()
    t.add(90, 1, ["herdr"])
    t.add(100, 90, ["/home/u/.local/bin/herdr", "server"])
    t.add(101, 100, ["bash"], pane_env("w1:p1")).add(102, 101, ["sleep", "100"], pane_env("w1:p1"))
    t.add(103, 100, ["bash"], pane_env("w1:p2")).add(104, 103, ["claude"], pane_env("w1:p2")).add(105, 104, ["node"], pane_env("w1:p2"))
    t.add(106, 1, ["sleep", "5"], pane_env("w1:p1"))  # orphan: pane id and socket kept
    t.add(107, 1, ["sleep", "5"], pane_env("w1:p1", "/other/herdr.sock"))  # a different server's pane that reuses the id
    t.add(200, 1, ["herdr", "--session", "t", "server"])
    t.add(201, 200, ["bash"], pane_env("w1:p1", "/other/herdr.sock"))
    return t


class FakeBus:
    """Moves pids by editing the fake table, like the user manager would. `fork_after` names a pid forked into the old cgroup
    during the first move (a straggler); `refuse` lists pids whose attach fails."""

    def __init__(self, procs, fork_after=None, refuse=()):
        self.p, self.units, self.calls, self.refuse = procs, set(), [], set(refuse)
        self.fork_after = fork_after
        self.plain = set()  # units that exist without Delegate=yes (created by an older adopt)
        self.memory = {}  # unit -> (MemoryMax, MemorySwapMax) as systemd prints them
        self.sets, self.deny = [], set()  # set_memory calls; units whose set-property is refused
        self.use = {}  # unit -> bytes held; an exception stands for unreadable figures

    def show_scopes(self, pattern):
        rows = []
        for unit in sorted(self.units):
            if fnmatch.fnmatch(unit, pattern):
                memory, swap = self.memory.get(unit, ("infinity", "infinity"))
                rows.append({"Id": unit, "ActiveState": "active", "Slice": "stile-agents.slice", "MemoryMax": memory,
                             "MemorySwapMax": swap, "ControlGroup": f"/user.slice/stile.slice/stile-agents.slice/{unit}"})
        return rows

    def memory_use(self, control_group):
        use = self.use.get(control_group.rsplit("/", 1)[1], 2 ** 20)
        if isinstance(use, Exception):
            raise use
        return use

    def set_memory(self, unit, memory, swap):
        if unit in self.deny:
            raise Refused("set-property failed: Access denied")
        self.sets.append((unit, memory, swap))
        self.memory[unit] = (memory, swap)

    def unit_exists(self, unit): return unit in self.units

    def is_delegated(self, unit): return unit in self.units and unit not in self.plain

    def _put(self, unit, pids):
        for pid in pids:
            if pid in self.refuse or pid not in self.p.p:
                raise Refused(f"no permission for {pid}")
        for pid in pids:
            self.p.p[pid]["cg"] = f"/user.slice/stile.slice/stile-agents.slice/{unit}"

    def start_transient(self, unit, slice_, pids, description):
        self.calls.append(("start", unit, slice_, list(pids)))
        if unit in self.units:
            raise Refused("already exists")
        self._put(unit, pids)
        self.units.add(unit)
        if self.fork_after and unit == "pane-w1-p2.scope":
            fork_pid, parent = self.fork_after
            self.p.add(fork_pid, parent, ["make"], pane_env("w1:p2"))  # forked from 104 into the OLD cgroup, mid-walk

    def attach(self, unit, pids):
        self.calls.append(("attach", unit, list(pids)))
        if unit in self.plain:
            raise Refused("AttachProcessesToUnit failed: Process migration not available on non-delegated units.")
        self._put(unit, pids)


class ScanTest(unittest.TestCase):
    def test_servers_are_found_and_the_client_is_not_one(self):
        self.assertEqual(agentscope.find_servers(table()), [100, 200])

    def test_scan_groups_by_pane_and_keeps_to_the_named_server(self):
        got = {t.unit: t.pids for t in scan(table(), 100)}
        self.assertEqual(got, {"herdr-server.scope": [100],
                               "pane-w1-p1.scope": [101, 102, 106],  # the orphan kept id + socket; 107 (other socket) is not ours
                               "pane-w1-p2.scope": [103, 104, 105]})

    def test_the_other_servers_pane_is_never_in_the_plan(self):
        pids = {pid for t in scan(table(), 100) for pid in t.pids}
        self.assertNotIn(201, pids)
        self.assertNotIn(107, pids)
        self.assertNotIn(200, pids)

    def test_pane_unit_names(self):
        self.assertEqual(agentscope.pane_unit("w4:p3"), "pane-w4-p3.scope")
        self.assertEqual(agentscope.pane_unit("1-2"), "pane-1-2.scope")

    def test_server_scope_holds_non_pane_children(self):
        t = table().add(108, 100, ["herdr-helper"])
        self.assertEqual(scan(t, 100)[0].pids, [100, 108])


class PlanApplyTest(unittest.TestCase):
    def test_dry_run_plans_and_moves_nothing(self):
        t = table()
        rows = plan(t, 100)
        self.assertEqual([r["unit"] for r in rows], ["herdr-server.scope", "pane-w1-p1.scope", "pane-w1-p2.scope"])
        self.assertTrue(all(r["todo"] == r["pids"] for r in rows))
        self.assertTrue(all(c == agentscope.NON_SYSTEMD for c in (t.cgroup(p) for p in (100, 101, 103))))

    def test_apply_moves_every_pid_and_reports_none_left(self):
        t = table()
        bus = FakeBus(t)
        rows = apply(t, bus, 100, sleep=lambda s: None)
        by = {r["unit"]: r for r in rows}
        self.assertEqual(by["pane-w1-p1.scope"]["moved"], [101, 102, 106])
        self.assertEqual(by["pane-w1-p1.scope"]["left_behind"], [])
        self.assertEqual(bus.calls[0], ("start", "herdr-server.scope", "stile-agents.slice", [100]))
        self.assertTrue(t.cgroup(105).endswith("/stile-agents.slice/pane-w1-p2.scope"))
        self.assertEqual(t.cgroup(201), agentscope.NON_SYSTEMD)  # the other server is untouched
        self.assertEqual(t.cgroup(107), agentscope.NON_SYSTEMD)

    def test_apply_is_idempotent(self):
        t = table()
        bus = FakeBus(t)
        apply(t, bus, 100, sleep=lambda s: None)
        n = len(bus.calls)
        rows = apply(t, bus, 100, sleep=lambda s: None)
        self.assertEqual(len(bus.calls), n)
        self.assertTrue(all(r["result"] == "already in place" and not r["moved"] for r in rows))
        self.assertTrue(all(not r["todo"] for r in plan(t, 100)))

    def test_a_straggler_forked_during_the_move_is_attached_on_the_next_pass(self):
        t = table()
        bus = FakeBus(t, fork_after=(150, 104))
        rows = apply(t, bus, 100, sleep=lambda s: None)
        row = next(r for r in rows if r["unit"] == "pane-w1-p2.scope")
        self.assertIn(150, row["moved"])
        self.assertEqual(row["left_behind"], [])
        self.assertIn(("attach", "pane-w1-p2.scope", [150]), bus.calls)
        self.assertEqual(row["passes"], 2)

    def test_a_pid_that_cannot_be_moved_is_reported_left_behind_and_the_rest_move(self):
        t = table()
        rows = apply(t, FakeBus(t, refuse=[102]), 100, sleep=lambda s: None)
        row = next(r for r in rows if r["unit"] == "pane-w1-p1.scope")
        self.assertEqual(row["left_behind"], [102])
        self.assertEqual(sorted(row["moved"]), [101, 106])

    def test_a_vanished_pid_is_not_left_behind(self):
        t = table()
        bus = FakeBus(t)
        scanned = scan(t, 100)  # 102 exits before the move
        del t.p[102]
        rows = apply(t, bus, 100, sleep=lambda s: None)
        self.assertEqual(next(r for r in rows if r["unit"] == "pane-w1-p1.scope")["left_behind"], [])
        self.assertTrue(scanned)


class OtherScopesTest(unittest.TestCase):
    SCOPE = "/user.slice/user-1000.slice/user@1000.service/stile.slice/"

    def test_a_descendant_in_another_scope_keeps_its_cgroup_and_class(self):
        t = table()
        t.p[102]["cg"] = self.SCOPE + "stile-background.slice/run-p9.scope"  # a background-class job started from pane 1
        t.p[105]["cg"] = self.SCOPE + "stile-urgent.slice/run-p10.scope"
        got = {x.unit: x.pids for x in scan(t, 100)}
        self.assertEqual(got["pane-w1-p1.scope"], [101, 106])
        self.assertEqual(got["pane-w1-p2.scope"], [103, 104])
        apply(t, FakeBus(t), 100, sleep=lambda s: None)
        self.assertTrue(t.cgroup(102).endswith("stile-background.slice/run-p9.scope"))
        self.assertTrue(t.cgroup(105).endswith("stile-urgent.slice/run-p10.scope"))
        self.assertTrue(t.cgroup(104).endswith("pane-w1-p2.scope"))

    def test_a_guarded_shell_in_its_own_pane_scope_is_not_moved_again(self):
        t = table()
        t.p[103]["cg"] = self.SCOPE + "stile-agents.slice/pane-w1-p2-103.scope"
        t.p[104]["cg"] = self.SCOPE + "stile-agents.slice/pane-w1-p2-103.scope"
        bus = FakeBus(t)
        apply(t, bus, 100, sleep=lambda s: None)
        self.assertTrue(t.cgroup(103).endswith("pane-w1-p2-103.scope"))
        self.assertTrue(t.cgroup(105).endswith("/pane-w1-p2.scope"))  # the unguarded descendant still moves

    def test_pids_in_the_servers_own_cgroup_are_still_adopted(self):
        t = table()
        for pid in (100, 101):
            t.p[pid]["cg"] = self.SCOPE + "stile-agents.slice/herdr-server.scope"
        self.assertIn(101, next(x for x in scan(t, 100) if x.unit == "pane-w1-p1.scope").pids)

    def test_a_nested_herdr_session_is_reported_apart_and_never_left_behind(self):
        t = table()
        t.add(120, 101, ["herdr", "--session", "inner", "server"], pane_env("w1:p1"))
        t.add(121, 120, ["bash"], pane_env("w1:p1", "/inner/herdr.sock"))
        self.assertEqual(agentscope.nested_servers(t, 100), [120])
        pids = {pid for x in scan(t, 100) for pid in x.pids}
        self.assertFalse(pids & {120, 121})
        out = agentscope.cmd_adopt(M, "wsl", argparse.Namespace(apply=True, herdr_pid=100), rd=t, bus=FakeBus(t))
        self.assertEqual(out["adopt"]["nested"], [120])
        self.assertTrue(out["ok"])
        self.assertIn("nested herdr server(s) [120]", out["text"])
        self.assertEqual(t.cgroup(121), agentscope.NON_SYSTEMD)


class AdoptTimerTest(unittest.TestCase):
    def test_units_are_declared_and_idle_class(self):
        from stile import install
        from tests.test_cpureport import LPATHS
        got = {u.name: u for u in install.builtin_units(M, "wsl", LPATHS)}
        svc, tmr = got["stile-agents-adopt.service"], got["stile-agents-adopt.timer"]
        for line in ("Nice=10", "IOSchedulingClass=best-effort", "Slice=app.slice", "Type=oneshot", "TimeoutStartSec=60",
                     f"ExecStart={LPATHS.bin}/stile agents adopt --apply --auto"):
            self.assertIn(line, svc.text)
        self.assertNotIn("stile-background", svc.text)
        self.assertNotIn("@@", svc.text)
        self.assertFalse(svc.enabled)
        self.assertTrue(tmr.enabled)
        self.assertIn("OnUnitActiveSec=2min", tmr.text)
        self.assertEqual((svc.placement, tmr.placement), ("wsl-user", "wsl-user"))

    def args(self, **kw):
        return argparse.Namespace(**{"apply": True, "herdr_pid": None, "auto": True, **kw})

    def test_auto_skips_quietly_with_no_server_or_two(self):
        for t in (FakeProcs().add(5, 1, ["bash"]), table()):
            out = agentscope.cmd_adopt(M, "wsl", self.args(), rd=t, bus=FakeBus(t))
            self.assertEqual(out["text"], "")
            self.assertFalse(out["adopt"]["applied"])
            self.assertEqual(t.cgroup(5 if 5 in t.p else 101), agentscope.NON_SYSTEMD)

    def test_auto_picks_the_single_root_server_and_ignores_a_nested_one(self):
        t = FakeProcs().add(100, 90, ["herdr", "server"]).add(101, 100, ["bash"], pane_env("w1:p1"))
        t.add(120, 101, ["herdr", "--session", "n", "server"]).add(121, 120, ["bash"], pane_env("w1:p1", "/inner/h.sock"))
        out = agentscope.cmd_adopt(M, "wsl", self.args(), rd=t, bus=FakeBus(t), state_dir=self.tmp())
        self.assertEqual(out["adopt"]["server"], 100)
        self.assertEqual(t.cgroup(121), agentscope.NON_SYSTEMD)  # the nested session's pane is left alone
        t.add(200, 1, ["herdr", "--session", "o", "server"])  # a second ROOT server: skip
        out = agentscope.cmd_adopt(M, "wsl", self.args(), rd=t, bus=FakeBus(t), state_dir=self.tmp())
        self.assertIsNone(out["adopt"]["server"])

    def tmp(self):
        import tempfile
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        return d.name

    def test_auto_is_silent_when_nothing_changes_and_one_line_when_pids_move(self):
        t = FakeProcs().add(100, 90, ["herdr", "server"]).add(101, 100, ["bash"], pane_env("w1:p1"))
        d, bus = self.tmp(), FakeBus(t)
        first = agentscope.cmd_adopt(M, "wsl", self.args(), rd=t, bus=bus, state_dir=d)
        self.assertEqual(first["text"].count("\n"), 2)  # the pids moved, and the new pane scope got its memory limit
        self.assertIn("adopted 2 pid(s)", first["text"])
        again = agentscope.cmd_adopt(M, "wsl", self.args(), rd=t, bus=bus, state_dir=d)
        self.assertEqual(again["text"], "")

    def test_a_chronic_left_behind_pid_warns_once_an_hour_and_never_fails(self):
        t = FakeProcs().add(100, 90, ["herdr", "server"]).add(101, 100, ["bash"], pane_env("w1:p1"))
        d, bus = self.tmp(), FakeBus(t, refuse=[101])
        run = lambda now: agentscope.cmd_adopt(M, "wsl", self.args(), rd=t, bus=bus, state_dir=d, now=now)
        a = run(1000.0)
        self.assertIn("warning: 1 pid(s) could not be moved: [101]", a["text"])
        self.assertNotIn("error", a)
        self.assertTrue(a.get("ok", True))
        self.assertEqual(run(1000.0 + 120)["text"], "")
        self.assertIn("warning", run(1000.0 + 3700)["text"])

    def test_auto_adopts_the_one_server_and_a_rerun_is_a_no_op(self):
        t = FakeProcs().add(100, 90, ["herdr", "server"]).add(101, 100, ["bash"], pane_env("w1:p1"))
        bus = FakeBus(t)
        out = agentscope.cmd_adopt(M, "wsl", self.args(), rd=t, bus=bus)
        self.assertTrue(out["adopt"]["applied"])
        n = len(bus.calls)
        agentscope.cmd_adopt(M, "wsl", self.args(), rd=t, bus=bus)
        self.assertEqual(len(bus.calls), n)
        self.assertNotIn("stop", [c[0] for c in bus.calls])

    def test_auto_records_agent_io_metrics_even_with_no_herdr_server(self):
        import os
        from pathlib import Path
        d = self.tmp()
        proc = Path(d) / "proc"
        tdir = Path(d) / "state" / "metrics" / "textfile"
        pdir = proc / "42" / "task" / "42"
        pdir.mkdir(parents=True)
        tdir.mkdir(parents=True)
        (proc / "42" / "cmdline").write_bytes(b"/home/u/.local/bin/agy\x00--mode\x00auto\x00")
        (proc / "42" / "stat").write_text("42 (agy) S 1 1 1 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 999 0\n")
        (pdir / "io").write_text("wchar: 250\nwrite_bytes: 125\n")
        out = agentscope.cmd_adopt(M, "wsl", self.args(), rd=ProcReader(str(proc)), bus=FakeBus(FakeProcs()),
                                   state_dir=os.path.join(d, "state"))
        self.assertFalse(out["adopt"]["applied"])
        prom = (tdir / "stile_agent_io.prom").read_text(encoding="utf-8")
        self.assertIn('stile_agent_own_write_bytes_total{agent="agy"} 125', prom)
        self.assertIn('stile_agent_own_processes{agent="agy"} 1', prom)


class SiblingScopeTest(unittest.TestCase):
    """A pane scope created without Delegate=yes refuses attaches; the left-behind pids go to pane-<id>-<n>.scope."""

    def setup(self):
        t = table()
        t.p[103]["cg"] = "/user.slice/stile.slice/stile-agents.slice/pane-w1-p2.scope"  # the shell already moved
        bus = FakeBus(t)
        bus.units.add("pane-w1-p2.scope")
        bus.plain.add("pane-w1-p2.scope")
        return t, bus

    def test_dry_run_plans_a_sibling(self):
        t, bus = self.setup()
        row = next(r for r in plan(t, 100, bus) if r["unit"] == "pane-w1-p2.scope")
        self.assertEqual((row["todo"], row["into"]), ([104, 105], "pane-w1-p2-1.scope"))
        self.assertIn("sibling scope pane-w1-p2-1.scope", agentscope.render_plan([row], 100))
        self.assertEqual(bus.calls, [])

    def test_apply_starts_the_sibling_and_never_touches_the_existing_scope(self):
        t, bus = self.setup()
        rows = apply(t, bus, 100, sleep=lambda s: None)
        row = next(r for r in rows if r["unit"] == "pane-w1-p2.scope")
        self.assertEqual(row["left_behind"], [])
        self.assertEqual(sorted(row["moved"]), [104, 105])
        self.assertIn("sibling pane-w1-p2-1.scope", row["result"])
        self.assertIn(("start", "pane-w1-p2-1.scope", "stile-agents.slice", [104, 105]), bus.calls)
        self.assertTrue(t.cgroup(104).endswith("/pane-w1-p2-1.scope"))
        self.assertTrue(t.cgroup(103).endswith("/pane-w1-p2.scope"))  # the shell stays where it was
        self.assertEqual([c for c in bus.calls if c[1] == "pane-w1-p2.scope"], [])
        n = len(bus.calls)
        apply(t, bus, 100, sleep=lambda s: None)  # idempotent
        self.assertEqual(len(bus.calls), n)

    def test_a_delegated_scope_is_attached_directly(self):
        t, bus = self.setup()
        bus.plain.clear()
        apply(t, bus, 100, sleep=lambda s: None)
        self.assertIn(("attach", "pane-w1-p2.scope", [104, 105]), bus.calls)

    def test_the_attach_error_alone_also_triggers_the_sibling(self):
        t, bus = self.setup()
        bus.is_delegated = lambda unit: True  # delegation could not be read
        rows = apply(t, bus, 100, sleep=lambda s: None)
        self.assertEqual(next(r for r in rows if r["unit"] == "pane-w1-p2.scope")["left_behind"], [])
        self.assertIn(("start", "pane-w1-p2-1.scope", "stile-agents.slice", [104, 105]), bus.calls)

    def test_a_second_run_reuses_a_delegated_sibling(self):
        t, bus = self.setup()
        apply(t, bus, 100, sleep=lambda s: None)
        t.add(160, 105, ["make"], pane_env("w1:p2"), cg=agentscope.NON_SYSTEMD)
        apply(t, bus, 100, sleep=lambda s: None)
        self.assertIn(("attach", "pane-w1-p2-1.scope", [160]), bus.calls)

    def test_is_delegated_reads_systemctl(self):
        def run(argv, **kw):
            return subprocess.CompletedProcess(argv, 0, "yes\n" if argv[-1] == "a.scope" else "no\n", "")
        self.assertTrue(Bus(run).is_delegated("a.scope"))
        self.assertFalse(Bus(run).is_delegated("b.scope"))


class AsyncAttachTest(unittest.TestCase):
    def test_pids_that_arrive_in_the_scope_after_the_call_returns_are_waited_for(self):
        """StartTransientUnit returns when the job is queued; the pids show up in the scope a moment later."""
        t = table()
        bus = FakeBus(t)
        pending = []
        real_put = bus._put
        bus._put = lambda unit, pids: pending.append((unit, list(pids)))  # the move happens on the next sleep

        def sleep(_):
            while pending:
                real_put(*pending.pop(0))
        rows = apply(t, bus, 100, sleep=sleep)
        by = {r["unit"]: r for r in rows}
        self.assertEqual(by["herdr-server.scope"]["moved"], [100])
        self.assertTrue(all(not r["left_behind"] for r in rows))
        self.assertEqual([c for c in bus.calls if c[0] == "attach"], [])  # nothing was attached twice


class CmdTest(unittest.TestCase):
    def args(self, **kw):
        return argparse.Namespace(**{"apply": False, "herdr_pid": None, **kw})

    def test_default_is_a_dry_run_and_one_server_is_found(self):
        t = FakeProcs().add(100, 90, ["herdr", "server"]).add(101, 100, ["bash"], pane_env("w1:p1"))
        out = agentscope.cmd_adopt(M, "wsl", self.args(), rd=t, bus=FakeBus(t))
        self.assertFalse(out["adopt"]["applied"])
        self.assertIn("pane-w1-p1.scope: move 1 pid", out["text"])
        self.assertEqual(t.cgroup(101), agentscope.NON_SYSTEMD)

    def test_two_servers_need_an_explicit_pid(self):
        with self.assertRaises(Usage):
            agentscope.cmd_adopt(M, "wsl", self.args(), rd=table(), bus=FakeBus(table()))

    def test_a_pid_that_is_not_a_herdr_server_is_refused(self):
        with self.assertRaises(Usage):
            agentscope.cmd_adopt(M, "wsl", self.args(herdr_pid=101, apply=True), rd=table(), bus=FakeBus(table()))

    def test_apply_with_a_named_server(self):
        t = table()
        out = agentscope.cmd_adopt(M, "wsl", self.args(herdr_pid=100, apply=True), rd=t, bus=FakeBus(t))
        self.assertTrue(out["adopt"]["applied"])
        self.assertTrue(out.get("ok", True))
        self.assertIn("herdr-server.scope: started", out["text"])

    def test_windows_is_refused(self):
        with self.assertRaises(Usage):
            agentscope.cmd_adopt(M, "windows", self.args())

    def test_the_cli_parses_agents_adopt(self):
        ns = cli.build_parser().parse_args(["agents", "adopt", "--apply", "--herdr-pid", "7"])
        self.assertEqual((ns.action, ns.apply, ns.herdr_pid, ns._cmd), ("adopt", True, 7, "agents"))
        ns = cli.build_parser().parse_args(["agents", "--notify"])
        self.assertIsNone(ns.action)


class BusctlTest(unittest.TestCase):
    def test_start_transient_encoding(self):
        seen = []

        def run(argv, **kw):
            seen.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")
        Bus(run).start_transient("pane-w1-p1.scope", "stile-agents.slice", [11, 12], "stile agents: w1:p1")
        a = seen[0]
        self.assertEqual(a[:8], ["busctl", "--user", "call", "org.freedesktop.systemd1", "/org/freedesktop/systemd1",
                                 "org.freedesktop.systemd1.Manager", "StartTransientUnit", "ssa(sv)a(sa(sv))"])
        self.assertEqual(a[8:], ["pane-w1-p1.scope", "fail", "6", "PIDs", "au", "2", "11", "12", "Slice", "s", "stile-agents.slice",
                                 "Description", "s", "stile agents: w1:p1", "KillMode", "s", "none", "OOMPolicy", "s", "continue",
                                 "Delegate", "b", "true", "0"])

    def test_attach_encoding_and_failure(self):
        def run(argv, **kw):
            return subprocess.CompletedProcess(argv, 1, "", "Access denied")
        with self.assertRaises(Refused):
            Bus(run).attach("pane-w1-p1.scope", [5])
        seen = []
        Bus(lambda argv, **kw: seen.append(argv) or subprocess.CompletedProcess(argv, 0, "", "")).attach("u.scope", [5, 6])
        self.assertEqual(seen[0][6:], ["AttachProcessesToUnit", "ssau", "u.scope", "", "2", "5", "6"])


class DoctorTest(unittest.TestCase):
    def row(self, rd):
        from stile import doctor
        h = Host(L_BUS)
        ctx = h.f.ctx(env=h.env, proc_reader=rd, systemctl=h.systemctl)
        return doctor.run_checks(M, "wsl", ctx, {"D-S2"})[0]

    def test_warns_and_names_the_panes_still_in_non_systemd(self):
        r = self.row(table())
        self.assertEqual(r.status, "warn")
        self.assertIn("pane w1:p1, w1:p2", r.summary)
        self.assertIn("herdr server 100, 200", r.summary)

    def test_ok_when_everything_is_in_a_scope(self):
        t = table()
        for pid in t.p:
            t.p[pid]["cg"] = "/user.slice/stile.slice/stile-agents.slice/pane-x.scope"
        self.assertEqual(self.row(t).status, "ok")

    def test_not_asked_without_a_reader(self):
        from stile import doctor
        h = Host(L_BUS)
        self.assertEqual(doctor.run_checks(M, "wsl", h.f.ctx(env=h.env), {"D-S2"}), [])


class PaneLimitTest(unittest.TestCase):
    """Issue 163: MemoryMax on every pane scope, set by the adopt pass."""

    MAX, SWAP = str(12 * 2 ** 30), str(2 * 2 ** 30)

    def args(self, **kw):
        return argparse.Namespace(**{"apply": True, "herdr_pid": None, "auto": True, **kw})

    def tmp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        return d.name

    def host(self):
        t = FakeProcs().add(100, 90, ["herdr", "server"], cg="/user.slice/stile.slice/stile-agents.slice/herdr-server.scope")
        bus = FakeBus(t)
        bus.units |= {"pane-w1-p1-55.scope", "pane-w1-p2.scope", "herdr-server.scope"}
        return t, bus

    def run_pass(self, t, bus, machine=M, **kw):
        return agentscope.cmd_adopt(machine, "wsl", self.args(**kw), rd=t, bus=bus, state_dir=self.tmp())

    def off(self):
        wsl = dataclasses.replace(M.placements["wsl"], pane_memory_max=None)
        return dataclasses.replace(M, placements={**M.placements, "wsl": wsl})

    def test_every_pane_scope_is_limited_once_and_the_server_scope_never(self):
        t, bus = self.host()
        out = self.run_pass(t, bus)
        self.assertEqual(bus.sets, [("pane-w1-p1-55.scope", self.MAX, self.SWAP), ("pane-w1-p2.scope", self.MAX, self.SWAP)])
        self.assertEqual(out["text"], "set MemoryMax=12G MemorySwapMax=2G on 2 pane scope(s): pane-w1-p1-55.scope, pane-w1-p2.scope\n")
        self.assertEqual(self.run_pass(t, bus)["text"], "")
        self.assertEqual(len(bus.sets), 2)

    def test_a_scope_started_by_this_pass_is_limited_in_it(self):
        t = FakeProcs().add(100, 90, ["herdr", "server"]).add(101, 100, ["bash"], pane_env("w1:p1"))
        bus = FakeBus(t)
        self.run_pass(t, bus)
        self.assertEqual([x[0] for x in bus.sets], ["pane-w1-p1.scope"])

    def test_a_pane_scope_that_holds_the_herdr_server_is_left_alone(self):
        t, bus = self.host()
        t.p[100]["cg"] = "/user.slice/stile.slice/stile-agents.slice/pane-w1-p2.scope"
        agentscope.limit_panes(bus, t, 2 ** 30)
        self.assertEqual([x[0] for x in bus.sets], ["pane-w1-p1-55.scope"])

    def test_panes_are_limited_with_no_server_and_with_two(self):
        for t in (FakeProcs().add(5, 1, ["bash"]), table()):
            bus = FakeBus(t)
            bus.units.add("pane-w9-p9.scope")
            out = self.run_pass(t, bus)
            self.assertEqual([x[0] for x in bus.sets], ["pane-w9-p9.scope"])
            self.assertIn("on 1 pane scope(s)", out["text"])

    def test_the_limits_are_set_before_the_io_sample_and_a_sampler_that_raises_fails_nothing(self):
        for t, bus in ((FakeProcs().add(5, 1, ["bash"]), None), self.host()):  # no server, and one
            t.root = "/nonexistent"  # what makes the pass sample at all
            bus = bus or FakeBus(t)
            bus.units.add("pane-w9-p9.scope")
            before = []

            def sampler(*a, **kw):
                before.append(len(bus.sets))
                raise RuntimeError("sampler")

            with mock.patch.object(metrics, "write_agent_io_metrics", sampler):
                out = self.run_pass(t, bus)
            self.assertEqual(before, [len(bus.sets)])
            self.assertTrue(bus.sets)
            self.assertIn("pane scope(s)", out["text"])

    def test_off_takes_away_stiles_limit_and_no_other(self):
        t, bus = self.host()
        bus.memory = {"pane-w1-p1-55.scope": (self.MAX, self.SWAP), "pane-w1-p2.scope": (self.MAX, "0")}
        self.run_pass(t, bus, machine=self.off())
        self.assertEqual(bus.sets, [("pane-w1-p1-55.scope", "infinity", "infinity")])

    def test_a_refusal_warns_once_an_hour_and_the_other_panes_are_still_limited(self):
        t, bus = self.host()
        bus.deny = {"pane-w1-p1-55.scope"}
        d = self.tmp()
        run = lambda now: agentscope.cmd_adopt(M, "wsl", self.args(), rd=t, bus=bus, state_dir=d, now=now)
        a = run(1000.0)
        self.assertIn("warning: no memory limit on pane-w1-p1-55.scope: set-property failed: Access denied", a["text"])
        self.assertTrue(a.get("ok", True))
        self.assertEqual([x[0] for x in bus.sets], ["pane-w1-p2.scope"])
        self.assertEqual(run(1120.0)["text"], "")
        self.assertIn("warning", run(4700.0)["text"])

    def test_a_pane_over_the_limit_is_skipped_and_warned_until_its_use_drops(self):
        t, bus = self.host()
        bus.use["pane-w1-p2.scope"] = 15 * 2 ** 30
        d = self.tmp()
        run = lambda now: agentscope.cmd_adopt(M, "wsl", self.args(), rd=t, bus=bus, state_dir=d, now=now)
        self.assertIn("warning: no memory limit on pane-w1-p2.scope: it already holds 15.0G", run(1000.0)["text"])
        self.assertEqual([x[0] for x in bus.sets], ["pane-w1-p1-55.scope"])
        self.assertEqual(run(1120.0)["text"], "")
        bus.use["pane-w1-p2.scope"] = 14 * 2 ** 30
        self.assertIn("on 1 pane scope(s): pane-w1-p2.scope", run(1240.0)["text"])

    def test_only_a_new_or_lower_limit_is_held_back(self):
        t, bus = self.host()
        bus.use = dict.fromkeys(bus.units, 15 * 2 ** 30)
        bus.memory = {"pane-w1-p1-55.scope": (str(20 * 2 ** 30), self.SWAP), "pane-w1-p2.scope": (str(8 * 2 ** 30), self.SWAP)}
        lim = agentscope.limit_panes(bus, t, 12 * 2 ** 30)
        self.assertEqual((lim["changed"], list(lim["refused"])), (["pane-w1-p2.scope"], ["pane-w1-p1-55.scope"]))

    def test_unreadable_figures_skip_the_pane(self):
        t, bus = self.host()
        bus.use["pane-w1-p2.scope"] = OSError("gone")
        out = self.run_pass(t, bus)
        self.assertEqual([x[0] for x in bus.sets], ["pane-w1-p1-55.scope"])
        self.assertIn("pane-w1-p2.scope: its memory use cannot be read: gone", out["text"])

    def test_memory_use_counts_anon_shmem_and_swap_and_not_page_cache(self):
        root = self.tmp()
        cg = Path(root) / "a.scope"
        cg.mkdir()
        (cg / "memory.stat").write_text(f"anon 100\nfile {50 * 2 ** 30}\nshmem 20\n")
        (cg / "memory.swap.current").write_text("3\n")
        bus = Bus(cgroup_root=root)
        self.assertEqual(bus.memory_use("/a.scope"), 123)
        for missing in ("", "/b.scope"):
            with self.assertRaises((OSError, ValueError)):
                bus.memory_use(missing)

    def test_an_unreadable_scope_list_warns_and_adopt_goes_on(self):
        t = FakeProcs().add(100, 90, ["herdr", "server"]).add(101, 100, ["bash"], pane_env("w1:p1"))
        bus = FakeBus(t)

        def fail(pattern):
            raise subprocess.TimeoutExpired("systemctl", 30)
        bus.show_scopes = fail
        out = self.run_pass(t, bus)
        self.assertIn("adopted 2 pid(s)", out["text"])
        self.assertIn("warning: no memory limit on pane-*.scope", out["text"])

    def test_dry_run_names_the_scopes_and_sets_nothing(self):
        t, bus = self.host()
        out = self.run_pass(t, bus, auto=False, apply=False, herdr_pid=100)
        self.assertIn("would set MemoryMax=12G", out["text"])
        self.assertEqual(bus.sets, [])

    def test_systemctl_calls(self):
        seen = []
        shown = ("Id=pane-a.scope\nMemoryMax=infinity\n\nId=pane-b.scope\nMemoryMax=5\n")
        bus = Bus(lambda argv, **kw: seen.append(argv) or subprocess.CompletedProcess(argv, 0, shown, ""))
        self.assertEqual([r["Id"] for r in bus.show_scopes("pane-*.scope")], ["pane-a.scope", "pane-b.scope"])
        bus.set_memory("pane-a.scope", "7", "3")
        self.assertEqual(seen[0][:4], ["systemctl", "--user", "show", "pane-*.scope"])
        self.assertEqual(seen[1], ["systemctl", "--user", "set-property", "--runtime", "pane-a.scope", "MemoryMax=7",
                                   "MemorySwapMax=3"])
        with self.assertRaises(Refused):
            Bus(lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", "no")).set_memory("x.scope", "1", "1")

    def test_the_machine_file_value(self):
        raw = tomllib.loads((Path(__file__).parent / "data" / "machine.toml").read_text(encoding="utf-8"))

        def load(value=None):
            if value is not None:
                raw["placements"]["wsl"]["pane_memory_max"] = value
            return validate(raw, source="t").placements["wsl"].pane_memory_max
        self.assertEqual(load(), 12 * 2 ** 30)
        self.assertEqual(load("4G"), 4 * 2 ** 30)
        self.assertIsNone(load("off"))
        for bad in ("12", "120M", "4095M", 12, "infinity"):
            with self.assertRaises(MachineError):
                load(bad)

    def doctor_row(self, shown, machine=M):
        from stile import doctor
        h = Host(L_BUS, sysd={"--user " + " ".join(agentscope.PANE_SHOW_ARGS): shown})
        return doctor.run_checks(machine, "wsl", h.f.ctx(env=h.env, systemctl=h.systemctl), {"D-S3"})[0]

    def test_doctor_names_the_pane_scopes_without_the_limit(self):
        def block(unit, memory, swap):
            return (f"Id={unit}\nActiveState=active\nSlice=stile-agents.slice\nControlGroup=/x/{unit}\n"
                    f"MemoryMax={memory}\nMemorySwapMax={swap}\n")
        good = block("pane-a.scope", self.MAX, self.SWAP)
        row = self.doctor_row(good + "\n" + block("pane-b.scope", "infinity", "infinity"))
        self.assertEqual(row.status, "warn")
        self.assertIn("pane-b.scope", row.summary)
        self.assertNotIn("pane-a.scope", row.summary)
        self.assertEqual(self.doctor_row(good).status, "ok")
        self.assertEqual(self.doctor_row("", machine=self.off()).status, "ok")
        young = block("pane-b.scope", "infinity", "infinity") + "ActiveEnterTimestampMonotonic=900000000\n"
        with mock.patch("stile.agentscope.time.monotonic", return_value=1000.0):
            self.assertEqual(self.doctor_row(young).status, "ok")
        with mock.patch("stile.agentscope.time.monotonic", return_value=1300.0):
            self.assertEqual(self.doctor_row(young).status, "warn")


def _user_manager() -> bool:
    if not (sys.platform == "linux" and shutil.which("systemd-run") and shutil.which("systemctl")):
        return False
    try:
        return subprocess.run(["systemd-run", "--user", "--scope", "--quiet", "--collect", "true"], capture_output=True,
                              timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


class RealScopeLimitTest(unittest.TestCase):
    """A real scope of this test's own (never a pane-*.scope), with a pane's properties and a 64M limit: the hungry child
    is killed, its parent shell and a small sibling live on. Allocates at most 100 MB."""

    def test_the_big_child_dies_and_the_shell_and_sibling_survive(self):
        if not _user_manager():
            self.skipTest("no systemd user manager")
        unit = f"stile-test-panelimit-{os.getpid()}.scope"
        hog = "h = []\nfor _ in range(100): h.append(bytearray(b'x') * 1048576)"
        script = ('sleep 60 & sib=$!; echo "ready $sib"; read go; "$0" -c "$1"; echo "child $?"; '
                  'kill -0 $sib && echo "sibling alive"; cg=$(sed -n s/^0:://p /proc/self/cgroup); '
                  'grep "^oom_kill " "/sys/fs/cgroup$cg/memory.events"; kill $sib')
        argv = ["bash", "-c", script, os.readlink("/proc/self/exe"), hog]  # the interpreter itself, not a launcher
        proc = subprocess.Popen(["systemd-run", "--user", "--scope", "--quiet", "--collect", f"--unit={unit}",
                                 "--slice=app.slice", "-p", "KillMode=none", "-p", "OOMPolicy=continue", "-p", "Delegate=yes",
                                 "--", *(a.replace("$", "$$") for a in argv)],  # systemd-run expands "$" in its arguments
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        sibling = None

        def cleanup():
            if proc.poll() is None:
                proc.kill()
                if sibling:
                    os.kill(sibling, signal.SIGKILL)
            proc.communicate()
        self.addCleanup(cleanup)
        ready = proc.stdout.readline().split()
        self.assertEqual(ready[:1], ["ready"], ready)
        sibling = int(ready[1])
        lim = agentscope.limit_panes(Bus(), FakeProcs(), 64 * 2 ** 20, pattern=unit, slice_="app.slice", swap=0)
        self.assertEqual((lim["changed"], lim["refused"]), ([unit], {}))
        cg = Path("/sys/fs/cgroup" + ProcReader().cgroup(proc.pid))
        if not (cg / "memory.max").is_file() or (cg / "memory.max").read_text().strip() != str(64 * 2 ** 20):
            self.skipTest("the user manager has no memory controller")
        self.assertEqual((cg / "memory.oom.group").read_text().strip(), "0")
        again = agentscope.limit_panes(Bus(), FakeProcs(), 64 * 2 ** 20, pattern=unit, slice_="app.slice", swap=0)
        self.assertEqual(again["changed"], [])  # idempotent against what systemd prints
        out, err = proc.communicate("go\n", timeout=60)
        self.assertEqual(out.splitlines(), ["child 137", "sibling alive", "oom_kill 1"], err)
        self.assertEqual(proc.returncode, 0, err)


if __name__ == "__main__":
    unittest.main()
