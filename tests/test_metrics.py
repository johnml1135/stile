"""The metrics stack (stile/metrics.py): the pinned manifest, unit and config goldens, the install step with a fake
download, doctor D-L14..D-L17 against scripted hosts, heal, and `stile metrics query`. No network, no live systemd."""
import dataclasses
import hashlib
import io
import json
import os
import re
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from stile import cli, doctor, heal, install, metrics, metrics_manifest, units
from stile import paths as paths_mod
from stile.doctor import Proc
from stile.errors import Refused, StileError
from stile.metrics_manifest import COMPONENTS, Component
from tests.fixtures import min_raw, validate
from tests.test_doctor_hosts import L_BUS, Host
from tests.test_doctor_repo import ok

GOLDEN = Path(__file__).parent / "golden" / "metrics"
HOME = "/home/you"
LPATHS = paths_mod.paths_for("wsl", {"HOME": HOME})
LAY = metrics.layout(LPATHS)


def machine(**metrics_keys):
    raw = min_raw()
    raw["placements"]["wsl"]["metrics"] = metrics_keys
    return validate(raw, digest="a1b2c3d4" + "0" * 56)


M = machine()
F = M.placements["wsl"].metrics


class ManifestTest(unittest.TestCase):
    def test_pins_are_the_spiked_versions_with_full_sha256(self):
        got = {c.name: c.version for c in COMPONENTS}
        self.assertEqual(got, {"victoria-metrics": "1.158.0", "vmalert": "1.158.0", "node_exporter": "1.13.1",
                               "process-exporter": "0.8.7", "cadvisor": "0.61.1"})
        for c in COMPONENTS:
            self.assertRegex(c.sha256, r"^[0-9a-f]{64}$", c.name)
            self.assertTrue(c.url.startswith("https://"), c.name)
            self.assertIn(c.version, c.url, c.name)

    def test_every_component_has_a_unit_and_a_scrape_job(self):
        self.assertEqual({c.name for c in COMPONENTS}, set(metrics.UNIT_OF))
        self.assertEqual({c.name for c in COMPONENTS}, set(metrics.JOB_OF))


class MachineFileTest(unittest.TestCase):
    def test_absent_table_means_the_stack_is_on_with_defaults(self):
        raw = min_raw()
        del raw["placements"]["wsl"]["metrics"]
        got = validate(raw).placements["wsl"].metrics
        self.assertEqual(got, F)
        self.assertTrue(got.enabled)
        self.assertEqual(len(metrics.units(validate(raw), "wsl", LPATHS)), 5)

    def test_opting_out_needs_enabled_false_and_removes_the_units(self):
        out = machine(enabled=False, reason="disk too small")
        self.assertEqual(metrics.units(out, "wsl", LPATHS), [])
        self.assertEqual(out.placements["wsl"].metrics.reason, "disk too small")
        self.assertEqual(machine(enabled=False).placements["wsl"].metrics.reason, None)  # doctor fails it, the file loads
        with self.assertRaises(StileError):
            machine(reason="x")  # a reason without an opt-out

    def test_ports_are_configurable_and_must_differ_from_each_other_and_the_bridge(self):
        self.assertEqual(machine(vm_port=19999).placements["wsl"].metrics.vm_port, 19999)
        for bad in ({"vm_port": 9100}, {"vm_port": 9419}, {"node_port": 80}, {"retention": "forever"}, {"nope": 1}):
            with self.subTest(bad=bad), self.assertRaises(StileError):
                machine(**bad)

    def test_windows_has_no_metrics_units(self):
        self.assertEqual(metrics.units(M, "windows", LPATHS), [])


class GoldenTest(unittest.TestCase):
    def test_units_and_configs_match_the_goldens(self):
        seen = set()
        for u in metrics.units(M, "wsl", LPATHS):
            seen.add(u.name)
            self.assertEqual(u.text, (GOLDEN / u.name).read_text(), u.name)
            for path, text, mode in u.extra:
                seen.add(os.path.basename(path))
                self.assertEqual(text, (GOLDEN / os.path.basename(path)).read_text(), path)
        self.assertEqual(seen, {p.name for p in GOLDEN.iterdir()})

    def test_every_unit_is_a_user_unit_niced_idle_and_local(self):
        for u in metrics.units(M, "wsl", LPATHS):
            self.assertEqual(u.placement, "wsl-user")
            self.assertIn("Nice=10\n", u.text)
            self.assertIn("IOSchedulingClass=idle\n", u.text)
            self.assertIn("ConditionFileIsExecutable=", u.text)
            self.assertNotIn("0.0.0.0", u.text)
            listen = re.findall(r"(?:listen-address|httpListenAddr)=(\S+)|-listen_ip=(\S+)", u.text)
            self.assertTrue(all(a.startswith("127.0.0.1") for a, b in listen if a), u.name)

    def test_vm_flags_follow_the_spec_and_the_ports_follow_machine_toml(self):
        m = machine(vm_port=19001, retention="2y", memory_percent=7)
        text = {u.name: u.text for u in metrics.units(m, "wsl", LPATHS)}["stile-metrics-vm.service"]
        for want in ("-retentionPeriod=2y", "-httpListenAddr=127.0.0.1:19001", "-memory.allowedPercent=7",
                     f"-storageDataPath={HOME}/.local/share/stile/metrics"):
            self.assertIn(want, text)

    def test_scrape_config_has_15s_nodes_and_30s_process(self):
        cfg = metrics.scrape_config(F)
        self.assertRegex(cfg, r"job_name: process\n    scrape_interval: 30s")
        self.assertRegex(cfg, r"job_name: node\n    scrape_interval: 15s")

    def test_process_groups_cover_the_listed_programs(self):
        for name in ("rustc", "rustfmt", "cargo", "dotnet-testhost", "dotnet-VBCSCompiler", "dotnet-msbuild", "pwsh:",
                     "python:", "sh-loop", "motif", "pangloss", "stile", "claude", "agy"):
            self.assertIn(f'name: "{name}', metrics.PROCESS_CONFIG)

    def test_agy_cmdline_regex_matches_agy_and_antigravity_only(self):
        m = re.search(r'- name: "agy"\n\s+cmdline:\s+\[\'([^\']+)\'\]', metrics.PROCESS_CONFIG)
        self.assertIsNotNone(m)
        pat = re.compile(m.group(1))
        for good in ("/home/u/.local/bin/agy", "agy --mode auto", "/opt/antigravity", "/opt/antigravity/antigravity --x"):
            self.assertIsNotNone(pat.search(good), good)
        for bad in ("grep agy", "bash -c agy", "/usr/bin/agreements"):
            self.assertIsNone(pat.search(bad), bad)

    def test_pwsh_groups_are_named_by_the_script_file_alone(self):
        pat = re.compile(re.search(r"comm: \[pwsh\]\n    cmdline: \['(.+)'\]", metrics.PROCESS_CONFIG)[1].replace("''", "'"))
        wt = "/home/johnm/work/PanGloss.worktrees/dictionary-scripts-1527"
        for args, script in (  # process-exporter matches the argv joined by spaces
                (f"-NoProfile -File {wt}/rust/tools/pg.ps1 -Class background -Mode build -Package pg-cli", "pg.ps1"),
                ("-NoProfile -File rust/tools/pg.ps1 -Mode build", "pg.ps1"),
                ("-NoProfile -File ./build.ps1 -Configuration Release", "build.ps1"),
                ("-NoProfile -File test.ps1 -SkipBuild -Project SIL.Motif.Tests.LibLcm", "test.ps1"),
                ("-f /dev/shm/motif-run-1235952/cc1fbac9/hold.ps1", "hold.ps1"),
                (r"-File C:\Users\johnm\work\stile\preland.ps1 -x", "preland.ps1"),
                ("-File /mnt/c/Program Files/My Tools/run all.ps1 -x", "run all.ps1"),
                ('-File "/tmp/a b/preland.ps1"', "preland.ps1"),
                ("-File 'preland.ps1' -Path /tmp/other.ps1", "preland.ps1"),
                ("-File preland.ps1 -Path /tmp/other.ps1", "preland.ps1")):
            got = pat.search("pwsh " + args)
            self.assertEqual(got and got["s"], script, args)
        self.assertIsNone(pat.search("pwsh ./test.ps1 -Project SIL.Motif.Tests.Commands"))
        self.assertIsNone(pat.search('pwsh -Command "{0}" -f $v; & build.ps1'))  # -f the format operator: pwsh-other

    def test_process_exporter_alone_restarts_daily_and_a_large_reply_alerts(self):
        text = {u.name: u.text for u in metrics.units(M, "wsl", LPATHS)}
        self.assertEqual([n for n, t in text.items() if "RuntimeMaxSec=1d" in t], ["stile-metrics-process.service"])
        self.assertIn("Restart=on-failure", text["stile-metrics-process.service"])
        self.assertIn("expr: scrape_response_size_bytes > 8 * 1024 * 1024", metrics.RULES)

    def test_rules_include_runaway_write_alerts(self):
        for group, alert in (("stile-disk-writes", "StileAgentWriteRateHigh"),
                             ("stile-disk-writes", "StileDiskWriteRateHigh"),
                             ("stile-disk-writes", "StileRootDiskWriteVolume24hHigh")):
            self.assertIn(f"name: {group}", metrics.RULES)
            self.assertIn(f"alert: {alert}", metrics.RULES)
        self.assertIn("stile_agent_own_write_bytes_total", metrics.RULES)
        self.assertIn("{{ $labels.agent }}", metrics.RULES)
        self.assertIn("{{ $labels.device }}", metrics.RULES)

    def test_the_units_are_on_the_declared_list_and_retire_with_the_table(self):
        got = {u.name for u in install.builtin_units(M, "wsl", LPATHS)}
        self.assertTrue(set(metrics.UNIT_OF.values()) <= got)
        self.assertFalse(set(metrics.UNIT_OF.values()) & {u.name for u in install.builtin_units(
            machine(enabled=False, reason="r"), "wsl", LPATHS)})
        units.check_unique(install.builtin_units(M, "wsl", LPATHS))


def fake_tgz(member: str, body: bytes = b"#!/bin/sh\necho ok\n") -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        info = tarfile.TarInfo(member)
        info.size = len(body)
        t.addfile(info, io.BytesIO(body))
    return buf.getvalue()


def fake_world():
    """Pins that match fake archives, so install can run without a network."""
    blobs, comps = {}, []
    for c in COMPONENTS:
        data = fake_tgz(c.member) if c.member else b"#!/bin/sh\necho ok\n"
        comps.append(dataclasses.replace(c, sha256=hashlib.sha256(data).hexdigest()))
        blobs[c.url] = data
    return tuple(comps), blobs


class InstallTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.paths = paths_mod.paths_for("wsl", {"HOME": self.tmp.name}, root=self.tmp.name)
        self.lay = metrics.layout(self.paths)
        self.comps, self.blobs = fake_world()
        p = mock.patch.object(metrics, "COMPONENTS", self.comps)
        p.start()
        self.addCleanup(p.stop)
        self.run_ = mock.Mock(return_value=SimpleNamespace(returncode=0, stdout="inactive\n", stderr=""))

    def step(self, **kw):
        kw.setdefault("fetch", self.blobs.__getitem__)
        kw.setdefault("probe", lambda port: False)
        return metrics.step_metrics(M, "wsl", kw.pop("dry", False), self.paths, self.run_, **kw)

    def test_downloads_verified_binaries_once(self):
        s = self.step()
        self.assertTrue(s["changed"])
        for c in self.comps:
            self.assertTrue(os.access(self.lay.exe(c), os.X_OK), c.name)
        self.assertFalse(self.step()["changed"])

    def test_a_sha256_mismatch_is_refused_and_writes_nothing(self):
        bad = dict(self.blobs)
        bad[self.comps[0].url] = b"tampered"
        with self.assertRaises(StileError) as cm:
            self.step(fetch=bad.__getitem__)
        self.assertIn("checksum mismatch", str(cm.exception))
        self.assertFalse(os.path.exists(self.lay.exe(self.comps[0])))
        self.assertFalse(os.path.exists(os.path.dirname(self.lay.exe(self.comps[0])) + "/x"))

    def test_a_mismatch_in_a_later_component_keeps_the_earlier_verified_ones(self):
        bad = dict(self.blobs)
        bad[self.comps[2].url] = b"tampered"
        with self.assertRaises(StileError):
            self.step(fetch=bad.__getitem__)
        self.assertTrue(os.access(self.lay.exe(self.comps[0]), os.X_OK))
        self.assertFalse(os.path.exists(self.lay.exe(self.comps[2])))

    def test_skip_online_downloads_nothing_and_says_so(self):
        fetch = mock.Mock()
        s = self.step(online=False, fetch=fetch)
        fetch.assert_not_called()
        self.assertFalse(s["changed"])
        self.assertIn("--skip-online", s["detail"])
        self.assertIn("D-L14", s["detail"])
        self.assertFalse(os.path.exists(self.lay.bin_root))

    def test_dry_run_lists_downloads_and_writes_nothing(self):
        s = self.step(dry=True)
        self.assertTrue(s["changed"])
        self.assertIn("download victoria-metrics 1.158.0", s["detail"])
        self.assertFalse(os.path.exists(self.lay.bin_root))

    def test_an_opt_out_downloads_nothing(self):
        fetch = mock.Mock()
        s = metrics.step_metrics(machine(enabled=False, reason="r"), "wsl", False, self.paths, self.run_, fetch=fetch)
        self.assertFalse(s["changed"])
        fetch.assert_not_called()

    def test_a_port_held_by_another_program_skips_that_component_and_reports_it(self):
        paths = dataclasses.replace(self.paths, root="/")
        for c in self.comps:  # every binary already placed, so only the port report is in play
            os.makedirs(os.path.dirname(self.lay.exe(c)), exist_ok=True)
            Path(self.lay.exe(c)).write_text("x")
            os.chmod(self.lay.exe(c), 0o755)
        s = metrics.step_metrics(M, "wsl", False, paths, self.run_, fetch=self.blobs.__getitem__,
                                 probe=lambda port: port == 9100)
        self.assertIn("PORT CONFLICT: node_exporter is not enabled or started", s["detail"])
        self.assertIn("node_port", s["detail"])
        self.assertNotIn("cadvisor", s["detail"])
        self.assertEqual(metrics.read_held(self.lay), {"node_exporter"})
        enabled = {u.name: u.enabled for u in metrics.units(M, "wsl", self.paths)}
        self.assertEqual({n for n, e in enabled.items() if not e}, {"stile-metrics-node.service"})  # never started, so no burst
        s2 = metrics.step_metrics(M, "wsl", False, paths, self.run_, fetch=self.blobs.__getitem__, probe=lambda port: False)
        self.assertEqual(metrics.read_held(self.lay), set())  # the next install, port free, enables it again
        self.assertTrue(all(u.enabled for u in metrics.units(M, "wsl", self.paths)))
        self.assertNotIn("PORT CONFLICT", s2["detail"])

    def test_a_port_conflict_does_not_stop_the_other_downloads(self):
        paths = dataclasses.replace(self.paths, root="/")
        with mock.patch.object(metrics, "layout", return_value=self.lay):
            s = metrics.step_metrics(M, "wsl", False, paths, self.run_, fetch=self.blobs.__getitem__,
                                     probe=lambda port: port == 9100)
        self.assertTrue(s["changed"])
        self.assertIn("PORT CONFLICT", s["detail"])
        self.assertTrue(all(os.access(self.lay.exe(c), os.X_OK) for c in self.comps))

    def test_hostile_tar_members_are_ignored(self):
        c = self.comps[0]
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as t:
            for name, body in (("../escape", b"evil"), ("/abs-escape", b"evil"), (c.member, b"#!/bin/sh\n")):
                info = tarfile.TarInfo(name)
                info.size = len(body)
                t.addfile(info, io.BytesIO(body))
        data = buf.getvalue()
        c2 = dataclasses.replace(c, sha256=hashlib.sha256(data).hexdigest())
        metrics.install_component(c2, self.lay, lambda url: data)
        self.assertTrue(os.access(self.lay.exe(c2), os.X_OK))
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "escape")))
        self.assertFalse(os.path.exists("/abs-escape"))
        self.assertEqual(sorted(os.listdir(os.path.dirname(self.lay.exe(c2)))), [c2.binary])

    def test_a_symlink_member_is_refused(self):
        c = self.comps[0]
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as t:
            info = tarfile.TarInfo(c.member)
            info.type, info.linkname = tarfile.SYMTYPE, "/etc/passwd"
            t.addfile(info)
        data = buf.getvalue()
        c2 = dataclasses.replace(c, sha256=hashlib.sha256(data).hexdigest())
        with self.assertRaises(StileError):
            metrics.install_component(c2, self.lay, lambda url: data)
        self.assertFalse(os.path.exists(self.lay.exe(c2)))

    def test_our_own_active_unit_holding_its_port_is_no_conflict(self):
        self.run_.return_value = SimpleNamespace(returncode=0, stdout="active\n", stderr="")
        self.assertEqual(metrics.port_conflicts(F, self.run_, lambda port: True), [])

    def test_a_missing_binary_is_written_but_never_enabled_or_started(self):
        by = {u.name: u.enabled for u in metrics.units(M, "wsl", self.paths)}
        self.assertEqual(len(by), 5)
        self.assertFalse(any(by.values()))
        Path(self.lay.exe(self.comps[0])).parent.mkdir(parents=True)
        Path(self.lay.exe(self.comps[0])).write_text("x")
        os.chmod(self.lay.exe(self.comps[0]), 0o755)
        by = {u.name: u.enabled for u in metrics.units(M, "wsl", self.paths)}
        self.assertEqual([n for n, e in by.items() if e], ["stile-metrics-vm.service"])

    def test_an_offline_install_never_calls_systemctl_enable_for_the_stack(self):
        """CI's smoke test failed on `enable --now stile-metrics-vm.service`: with no binary nothing may be enabled."""
        calls = []

        def run(argv, **kw):
            calls.append(list(argv))
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        os.makedirs(self.paths.home, exist_ok=True)
        res = install.install(M, "wsl", "user", dry=False, paths=self.paths, run=run, online=False)
        step = next(s for s in res["steps"] if s["id"] == "metrics")
        self.assertIn("not enabled or started", step["detail"])
        self.assertFalse([c for c in calls if "enable" in c and any("stile-metrics" in a for a in c)])
        self.assertTrue(all(os.path.exists(os.path.join(self.tmp.name, ".config/systemd/user", n))
                            for n in metrics.UNIT_OF.values()))  # the files are written, in the user manager's folder

    def test_a_failed_download_is_reported_and_the_rest_installs(self):
        import urllib.error
        blobs = dict(self.blobs)

        def fetch(url):
            if url == self.comps[1].url:
                raise urllib.error.URLError("no route")
            return blobs[url]
        s = self.step(fetch=fetch)
        self.assertIn("DOWNLOAD FAILED: vmalert", s["detail"])
        self.assertTrue(os.access(self.lay.exe(self.comps[0]), os.X_OK))
        self.assertFalse(os.path.exists(self.lay.exe(self.comps[1])))
        self.assertTrue(os.access(self.lay.exe(self.comps[2]), os.X_OK))

    def test_install_threads_skip_online_to_the_step(self):
        with mock.patch.object(metrics, "step_metrics", return_value={"id": "metrics", "changed": False, "detail": ""}) as st:
            install.install(M, "wsl", "user", dry=True, paths=self.paths, run=self.run_, online=False)
        self.assertEqual(st.call_args.kwargs.get("online"), False)


class DoctorTest(unittest.TestCase):
    def host(self, *, installed=True, version_ok=True, active=True, up=None, samples=1, vm=True, du="1073741824\t/x",
             store_gb=None, alerts=()):
        files, sysd, said = {}, {}, {}
        for c in COMPONENTS:
            if installed:
                files[LAY.exe(c)] = "bin"
            said[LAY.exe(c)] = ok(f"{c.name} {c.version if version_ok else '9.9.9'}\n")
            sysd[f"--user is-active {metrics.UNIT_OF[c.name]}"] = "active\n" if active else "failed\n"
        h = Host(L_BUS, files=files, sysd=sysd)
        up = up if up is not None else {j: "1" for j in metrics.JOB_OF.values()}
        upj = {"status": "success", "data": {"result": [{"metric": {"job": j}, "value": [0, v]} for j, v in up.items()]}}
        cnt = {"status": "success", "data": {"result": [{"metric": {}, "value": [0, str(samples)]}] if samples else []}}
        alj = {"status": "success", "data": {"alerts": list(alerts)}}
        if vm:
            h.f.answers[f"-fsS --noproxy * -m 10 {metrics.query_url(F, 'up')}"] = ok(json.dumps(upj))
            h.f.answers[f"-fsS --noproxy * -m 10 {metrics.query_url(F, 'count(count_over_time(up[120s]))')}"] = ok(json.dumps(cnt))
            h.f.answers[f"-fsS --noproxy * -m 10 {metrics.alerts_url(F)}"] = ok(json.dumps(alj))
        h.f.answers[f"-sb {LAY.store}"] = ok(du if store_gb is None else f"{int(store_gb * 2 ** 30)}\t{LAY.store}")
        orig = h.f.run

        def run_(argv, timeout_s=60.0, env=None):
            if argv[0] in said:
                return said[argv[0]]
            return orig(argv, timeout_s, env)
        h.f.run = run_
        return h

    def result(self, h, id, m=None):
        ctx = h.ctx()
        return doctor.run_checks(m or M, "wsl", ctx, {id})[0]

    def test_an_opt_out_warns_with_its_reason_and_fails_without_one(self):
        warn = self.result(self.host(), "D-L14", machine(enabled=False, reason="laptop, no disk"))
        self.assertEqual(warn.status, "warn")
        self.assertIn("laptop, no disk", warn.summary)
        fail = self.result(self.host(), "D-L14", machine(enabled=False))
        self.assertEqual(fail.status, "fail")
        self.assertIn("no reason", fail.summary)
        for id in ("D-L15", "D-L16", "D-L17", "D-L21"):
            self.assertEqual(self.result(self.host(), id, machine(enabled=False, reason="r")).status, "ok", id)

    def test_the_fix_for_a_missing_binary_names_the_command(self):
        r = self.result(self.host(installed=False), "D-L14")
        self.assertIn("stile install --user", r.fix)
        self.assertIn("without --skip-online", r.fix.replace("(no --skip-online)", "without --skip-online"))

    def test_dl14_names_the_port_key_when_a_port_is_held(self):
        h = self.host(active=False)
        h.ports = {("127.0.0.1", F.node_port)}
        r = self.result(h, "D-L14")
        self.assertEqual(r.status, "fail")
        self.assertIn(f"127.0.0.1:{F.node_port} is held by another process", r.summary)
        self.assertIn("set node_port in [placements.wsl.metrics]", r.fix)

    def test_all_good(self):
        h = self.host()
        for id in ("D-L14", "D-L15", "D-L16", "D-L17", "D-L21"):
            self.assertEqual(self.result(h, id).status, "ok", id)

    def test_dl14_fails_on_missing_wrong_version_or_not_running(self):
        for name, h in {"missing": self.host(installed=False), "version": self.host(version_ok=False),
                        "down": self.host(active=False)}.items():
            r = self.result(h, "D-L14")
            self.assertEqual(r.status, "fail", name)
        self.assertIn("is not installed", self.result(self.host(installed=False), "D-L14").summary)
        self.assertIn("does not report 1.158.0", self.result(self.host(version_ok=False), "D-L14").summary)
        self.assertIn("stile-metrics-vm.service is failed", self.result(self.host(active=False), "D-L14").summary)

    def test_dl14_passes_the_daily_restart_and_reports_a_crash_loop(self):
        unit = metrics.UNIT_OF["process-exporter"]
        for result, want in (("timeout", "ok"), ("exit-code", "fail")):
            h = self.host()
            h.sysd[f"--user is-active {unit}"] = "activating\n"
            h.sysd[f"--user show -p Result --value {unit}"] = result + "\n"
            self.assertEqual(self.result(h, "D-L14").status, want, result)

    def test_dl15_fails_when_a_target_is_down_missing_or_the_store_is_silent(self):
        every = {j: "1" for j in metrics.JOB_OF.values()}
        down = self.result(self.host(up={**every, "cadvisor": "0"}), "D-L15")
        self.assertEqual(down.status, "fail")
        self.assertIn("cadvisor is down", down.summary)
        gone = {k: v for k, v in every.items() if k != "node"}
        self.assertIn("node is missing", self.result(self.host(up=gone), "D-L15").summary)
        self.assertEqual(self.result(self.host(vm=False), "D-L15").status, "fail")

    def test_dl16_fails_without_a_recent_sample(self):
        self.assertEqual(self.result(self.host(samples=0), "D-L16").status, "fail")
        self.assertEqual(self.result(self.host(vm=False), "D-L16").status, "fail")

    def test_dl17_warns_over_the_threshold_and_is_unknown_without_du(self):
        m = machine(store_warn_gb=5)
        self.assertEqual(self.result(self.host(store_gb=6), "D-L17", m).status, "warn")
        self.assertEqual(self.result(self.host(store_gb=4), "D-L17", m).status, "ok")
        h = self.host()
        h.f.answers.pop(f"-sb {LAY.store}")
        self.assertEqual(self.result(h, "D-L17").status, "unknown")

    def test_dl21_alerts_handling_and_windows_opt_out(self):
        from stile import doctor_hosts
        self.assertIn(("D-L21", "wsl", doctor_hosts.check_dl21), doctor_hosts.CHECKS)
        self.assertEqual(metrics.check_alerts(M, "windows", self.host().ctx(), doctor._res).status, "ok")
        self.assertEqual(self.result(self.host(vm=False), "D-L21").status, "unknown")
        pending = [{"name": "StileAgentWriteRateHigh", "state": "pending", "annotations": {"summary": "warming up"}}]
        self.assertEqual(self.result(self.host(alerts=pending), "D-L21").status, "ok")
        firing = [
            *pending,
            {"name": "StileAgentWriteRateHigh", "state": "firing",
             "labels": {"agent": "agy"}, "annotations": {"summary": "agy writing fast"}},
        ]
        r = self.result(self.host(alerts=firing), "D-L21")
        self.assertEqual(r.status, "warn")
        self.assertIn("1 vmalert alert(s) firing", r.summary)
        self.assertIn("StileAgentWriteRateHigh", r.summary)
        self.assertIn("agy writing fast", r.summary)
        self.assertEqual(r.detail["alerts"][0]["name"], "StileAgentWriteRateHigh")
        for payload in ({"status": "success", "data": None}, {"status": "success", "data": {"alerts": None}}):
            h = self.host()
            h.f.answers[f"-fsS --noproxy * -m 10 {metrics.alerts_url(F)}"] = ok(json.dumps(payload))
            self.assertEqual(self.result(h, "D-L21").status, "ok", payload)


class HealTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = {"HOME": self.tmp.name, "XDG_RUNTIME_DIR": "/run/user/1000"}
        self.lay = metrics.layout(paths_mod.paths_for("wsl", self.env))
        self.calls = []

    def run_(self, state, result="success"):
        def run(argv, **kw):
            self.calls.append(argv)
            if argv[2] == "show":
                return SimpleNamespace(returncode=0, stdout=result + "\n", stderr="")
            if argv[2] == "is-active":
                return SimpleNamespace(returncode=0, stdout=state.get(argv[3], "active") + "\n", stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return run

    def place(self, *names):
        for c in COMPONENTS:
            if c.name in names:
                os.makedirs(os.path.dirname(self.lay.exe(c)), exist_ok=True)
                Path(self.lay.exe(c)).write_text("x")
                os.chmod(self.lay.exe(c), 0o755)

    def test_a_down_component_is_restarted_and_a_live_one_is_left(self):
        self.place("victoria-metrics", "node_exporter", "cadvisor", "process-exporter", "vmalert")
        acts = metrics.heal_metrics(M, "wsl", False, run=self.run_({"stile-metrics-node.service": "failed"}), env=self.env, probe=lambda port: False)
        self.assertEqual([(a["repo"], a["status"]) for a in acts], [("stile-metrics-node.service", "fixed")])
        self.assertIn(["systemctl", "--user", "restart", "stile-metrics-node.service"], self.calls)

    def test_the_daily_restart_is_left_alone_and_a_crash_loop_is_restarted(self):
        self.place("process-exporter")
        unit = metrics.UNIT_OF["process-exporter"]
        process = next(u for u in metrics.units(M, "wsl", paths_mod.paths_for("wsl", self.env)) if u.name == unit)
        for result, want in (("timeout", []), ("exit-code", [unit])):
            run = self.run_({unit: "activating"}, result)
            acts = metrics.heal_metrics(M, "wsl", False, run=run, env=self.env, probe=lambda port: False)
            self.assertEqual([a["repo"] for a in acts if a["repo"] == unit], want, result)

            def declared(argv, **kw):  # the declared-unit repair asks the same question by exit code
                got = run(argv, **kw)
                return SimpleNamespace(returncode=3 if argv[2] == "is-active" else 0, stdout=got.stdout, stderr="")
            with mock.patch.object(install, "unit_outs", return_value=[]):
                self.assertEqual(install.unit_drift(process, None, declared), None if result == "timeout" else "it is not active")

    def test_a_start_limit_hit_unit_is_reset_before_it_is_restarted(self):
        self.place("node_exporter")
        metrics.heal_metrics(M, "wsl", False, run=self.run_({"stile-metrics-node.service": "failed"}), env=self.env,
                             probe=lambda port: False)
        verbs = [c[2] for c in self.calls if c[2] != "is-active"]
        self.assertEqual(verbs[:3], ["reset-failed", "enable", "restart"])

    def test_a_port_still_held_is_reported_and_nothing_is_started(self):
        self.place("node_exporter")
        acts = metrics.heal_metrics(M, "wsl", False, run=self.run_({"stile-metrics-node.service": "failed"}),
                                    env=self.env, probe=lambda port: port == F.node_port)
        self.assertEqual(acts[0]["status"], "failed")
        self.assertIn("node_port", acts[0]["detail"])
        self.assertFalse([c for c in self.calls if c[2] in ("restart", "enable", "reset-failed")])

    def test_a_held_component_is_started_and_released_once_its_port_is_free(self):
        self.place("node_exporter")
        metrics.write_held(self.lay, {"node_exporter"})
        metrics.heal_metrics(M, "wsl", False, run=self.run_({"stile-metrics-node.service": "inactive"}), env=self.env,
                             probe=lambda port: False)
        self.assertEqual(metrics.read_held(self.lay), set())
        self.assertIn(["systemctl", "--user", "enable", "stile-metrics-node.service"], self.calls)

    def test_dry_run_restarts_nothing(self):
        self.place("vmalert")
        acts = metrics.heal_metrics(M, "wsl", True, run=self.run_({"stile-metrics-vmalert.service": "inactive"}), env=self.env, probe=lambda port: False)
        self.assertEqual(acts[-1]["status"], "would")
        self.assertFalse([c for c in self.calls if c[2] == "restart"])

    def test_a_missing_binary_is_reported_not_restarted(self):
        acts = metrics.heal_metrics(M, "wsl", False, run=self.run_({"stile-metrics-vm.service": "inactive"}), env=self.env, probe=lambda port: False)
        self.assertTrue(any(a["status"] == "failed" and "not installed" in a["detail"] for a in acts))
        self.assertFalse([c for c in self.calls if c[2] == "restart"])

    def test_nothing_for_an_opt_out(self):
        self.assertEqual(metrics.heal_metrics(machine(enabled=False, reason="r"), "wsl", False, run=self.run_({}), env=self.env, probe=lambda port: False), [])


class QueryTest(unittest.TestCase):
    def args(self, promql, time=None):
        return SimpleNamespace(promql=promql, time=time)

    def test_parser_takes_query_and_time_and_status(self):
        parsed = cli.build_parser().parse_args(["metrics", "query", "up", "--time", "1700000000", "--json"])
        self.assertEqual((parsed._cmd, parsed.promql, parsed.time, parsed.json), ("metrics query", "up", "1700000000", True))
        self.assertEqual(cli.build_parser().parse_args(["metrics", "status"])._cmd, "metrics status")
        with self.assertRaises(StileError):
            cli.build_parser().parse_args(["metrics", "query"])

    def test_query_url_is_local_and_encoded(self):
        url = metrics.query_url(F, 'sum(rate(x{a="b"}[5m]))', "10")
        self.assertTrue(url.startswith("http://127.0.0.1:18428/api/v1/query?"))
        self.assertIn("query=sum%28rate%28x%7Ba%3D%22b%22%7D%5B5m%5D%29%29", url)
        self.assertTrue(url.endswith("&time=10"))

    def test_vector_table_and_json(self):
        seen = []

        def get(url):
            seen.append(url)
            return {"status": "success", "data": {"resultType": "vector", "result": [
                {"metric": {"__name__": "up", "job": "node"}, "value": [1, "1"]},
                {"metric": {"__name__": "up", "job": "cadvisor"}, "value": [1, "0"]}]}}
        out = metrics.cmd_query(M, "wsl", self.args("up"), get)
        self.assertEqual(out["result_type"], "vector")
        self.assertEqual(len(out["result"]), 2)
        self.assertEqual(out["text"].splitlines(), ['up{job="node"}      1', 'up{job="cadvisor"}  0'])
        json.dumps(out)
        self.assertIn("query=up", seen[0])

    def test_scalar_empty_and_error(self):
        sc = lambda url: {"status": "success", "data": {"resultType": "scalar", "result": [1, "42"]}}  # noqa: E731
        self.assertEqual(metrics.cmd_query(M, "wsl", self.args("1+41"), sc)["text"], "42\n")
        empty = lambda url: {"status": "success", "data": {"resultType": "vector", "result": []}}  # noqa: E731
        self.assertEqual(metrics.cmd_query(M, "wsl", self.args("nothing"), empty)["text"], "(no data)\n")
        err = lambda url: {"status": "error", "error": "bad expr"}  # noqa: E731
        with self.assertRaises(StileError) as cm:
            metrics.cmd_query(M, "wsl", self.args("(("), err)
        self.assertIn("bad expr", str(cm.exception))

    def test_a_store_that_is_down_is_a_clear_error_for_query_and_status(self):
        import socket
        with socket.socket() as sk:
            sk.bind(("127.0.0.1", 0))
            port = sk.getsockname()[1]
        down = machine(vm_port=port)
        for fn, a in ((metrics.cmd_query, self.args("up")), (metrics.cmd_status, SimpleNamespace())):
            with self.assertRaises(StileError) as cm:
                fn(down, "wsl", a)
            self.assertIn("cannot query VictoriaMetrics", str(cm.exception))

    def test_the_local_store_is_reached_without_a_proxy(self):
        import http.server
        import threading

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = b'{"status":"success","data":{"resultType":"vector","result":[]}}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass
        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        with mock.patch.dict(os.environ, {"http_proxy": "http://127.0.0.1:9", "HTTP_PROXY": "http://127.0.0.1:9"}):
            out = metrics.cmd_query(machine(vm_port=srv.server_address[1]), "wsl", self.args("up"))
        self.assertEqual(out["result"], [])

    def test_unconfigured_and_empty_queries_are_refused(self):
        with self.assertRaises(Refused):
            metrics.cmd_query(machine(enabled=False, reason="r"), "wsl", self.args("up"), lambda u: {})
        with self.assertRaises(StileError):
            metrics.cmd_query(M, "wsl", self.args("  "), lambda u: {})

    def test_status_summarises_targets_age_and_size(self):
        def get(url):
            q = url.split("query=")[1].split("&")[0]
            res = {"up": [{"metric": {"job": "node"}, "value": [1, "1"]}, {"metric": {"job": "cadvisor"}, "value": [1, "0"]}],
                   }.get(q)
            if res is None and q.startswith("time"):
                res = [{"metric": {}, "value": [1, "7"]}]
            if res is None:
                res = [{"metric": {"type": "storage/small"}, "value": [1, str(3 * 2 ** 20)]}]
            return {"status": "success", "data": {"resultType": "vector", "result": res}}
        out = metrics.cmd_status(M, "wsl", SimpleNamespace(), get)
        self.assertEqual(out["targets"], {"node": True, "cadvisor": False})
        self.assertIn("cadvisor: DOWN", out["text"])
        self.assertIn("newest sample: 7 s ago", out["text"])
        self.assertIn("3.0 MiB", out["text"])


class AgentIoTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.proc = os.path.join(self.tmp.name, "proc")
        self.state = os.path.join(self.tmp.name, "state")
        self.textfile = os.path.join(self.state, "metrics", "textfile")
        os.makedirs(self.proc)
        os.makedirs(self.textfile)

    def add_proc(self, pid, argv, starttime, threads, comm="agy", pid_io_wb=999_999_999_999):
        pdir = Path(self.proc) / str(pid)
        (pdir / "task").mkdir(parents=True, exist_ok=True)
        (pdir / "cmdline").write_bytes(("\0".join(argv) + ("\0" if argv else "")).encode("utf-8"))
        after = ["S", "1", "1", "1", "0", "-1", "0", "0", "0", "0", "0", "0", "0", "0", "0",
                 "20", "0", str(len(threads)), "0", str(starttime), "0"]
        (pdir / "stat").write_text(f"{pid} ({comm}) " + " ".join(after) + "\n", encoding="utf-8")
        # Process-level /proc/<pid>/io includes reaped children and MUST be ignored.
        (pdir / "io").write_text(f"wchar: {pid_io_wb}\nwrite_bytes: {pid_io_wb}\n", encoding="utf-8")
        for tid, (wb, wc) in threads.items():
            tdir = pdir / "task" / str(tid)
            tdir.mkdir(parents=True, exist_ok=True)
            (tdir / "io").write_text(f"rchar: 10\nwchar: {wc}\nwrite_bytes: {wb}\n", encoding="utf-8")

    def prom(self):
        return (Path(self.textfile) / "stile_agent_io.prom").read_text(encoding="utf-8")

    def test_sums_own_threads_ignores_pid_io_and_handles_parens_in_comm(self):
        self.add_proc(10, ["/home/u/.local/bin/agy", "--mode", "auto"], 100,
                      {10: (1000, 2000), 11: (500, 700)}, comm="agy (helper)", pid_io_wb=888_888_888)
        self.add_proc(20, ["/home/u/.local/share/claude/versions/2.1.0"], 200,
                      {20: (300, 400)}, comm="claude", pid_io_wb=777_777_777)
        self.add_proc(30, ["grep", "agy"], 300, {30: (50000, 50000)}, comm="grep")
        self.add_proc(31, ["bash", "-c", "claude"], 301, {31: (50000, 50000)}, comm="bash")
        self.add_proc(32, [], 302, {32: (50000, 50000)}, comm="kworker")
        self.assertTrue(metrics.write_agent_io_metrics(self.state, proc_root=self.proc))
        txt = self.prom()
        self.assertIn('stile_agent_own_write_bytes_total{agent="agy"} 1500', txt)
        self.assertIn('stile_agent_own_write_bytes_total{agent="claude"} 300', txt)
        self.assertIn('stile_agent_own_wchar_bytes_total{agent="agy"} 2700', txt)
        self.assertIn('stile_agent_own_wchar_bytes_total{agent="claude"} 400', txt)
        self.assertIn('stile_agent_own_processes{agent="agy"} 1', txt)
        self.assertIn('stile_agent_own_processes{agent="claude"} 1', txt)

    def test_pid_reuse_and_exit_keep_totals_monotonic_and_prune_state(self):
        import shutil
        self.add_proc(10, ["agy"], 100, {10: (1000, 2000)})
        metrics.write_agent_io_metrics(self.state, proc_root=self.proc)
        # Same PID, same starttime grows; then PID 10 exits and is replaced by PID 10 with new starttime=500.
        self.add_proc(10, ["agy"], 100, {10: (1600, 2500)})
        metrics.write_agent_io_metrics(self.state, proc_root=self.proc)
        shutil.rmtree(Path(self.proc) / "10")
        self.add_proc(10, ["/opt/antigravity"], 500, {10: (400, 800)})
        metrics.write_agent_io_metrics(self.state, proc_root=self.proc)
        # Now PID 10 exits completely -> 0 live processes, both labels still emitted, totals preserved.
        shutil.rmtree(Path(self.proc) / "10")
        metrics.write_agent_io_metrics(self.state, proc_root=self.proc)
        txt = self.prom()
        self.assertIn('stile_agent_own_write_bytes_total{agent="agy"} 2000', txt)
        self.assertIn('stile_agent_own_wchar_bytes_total{agent="agy"} 3300', txt)
        self.assertIn('stile_agent_own_write_bytes_total{agent="claude"} 0', txt)
        self.assertIn('stile_agent_own_processes{agent="agy"} 0', txt)
        self.assertIn('stile_agent_own_processes{agent="claude"} 0', txt)
        state = json.loads((Path(self.state) / "metrics" / "agent-io-state.json").read_text())
        self.assertEqual(state["pids"], {})

    def test_missing_proc_or_textfile_never_raises(self):
        self.assertFalse(metrics.write_agent_io_metrics(self.state, proc_root=os.path.join(self.tmp.name, "nope")))
        no_state = os.path.join(self.tmp.name, "no-state")
        self.assertFalse(metrics.write_agent_io_metrics(no_state, proc_root=self.proc))
        self.assertFalse(os.path.exists(os.path.join(no_state, "metrics", "agent-io-state.json")))


if __name__ == "__main__":
    unittest.main()
