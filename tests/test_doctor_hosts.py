"""stile doctor host checks (D-W1..D-W12, D-L1..D-L12) against injected fakes: no real registry, .wslconfig,
systemd, VHDX or port is ever read."""
import dataclasses
import json
import os
import tempfile
import unittest
from unittest import mock

from stile import doctor, doctor_hosts, scratch
from stile import paths as paths_mod
from stile.doctor import Proc
from tests.fixtures import validate
from tests.fixtures import min_raw
from tests.test_doctor_repo import NOW, Fake, ok

GIB = 2 ** 30
W_ENV = {"USERPROFILE": "C:\\Users\\you", "LOCALAPPDATA": "C:\\Users\\you\\AppData\\Local",
         "APPDATA": "C:\\Users\\you\\AppData\\Roaming", "COMPUTERNAME": "TEST-PC"}
L_ENV = {"HOME": "/home/you", "COMPUTERNAME": "TEST-PC"}
L_BUS = {**L_ENV, "XDG_RUNTIME_DIR": "/run/user/1000"}
BIN = "C:\\Users\\you\\AppData\\Local\\stile\\bin"
APP = "C:\\Users\\you\\AppData\\Local\\stile\\app"
PY = "C:\\Users\\tester\\Python313\\python.exe"
VHDX = "D:\\WSL\\Ubuntu\\ext4.vhdx"
WORK_VHDX = "D:\\WSL\\work\\work.vhdx"
GIT_W = "C:\\Program Files\\Git\\cmd\\git.exe"
GIT_L = "/usr/bin/git"


def machine_digested():
    """machine_from_raw gives digest ''; the checks need real hex digits, so build with one."""
    return validate(_raw(), source="test", digest="a1b2c3d4" + "0" * 56)


def _raw():
    raw = min_raw()
    w, l = raw["placements"]["windows"], raw["placements"]["wsl"]
    w["python"] = PY
    w["defender_exclusions"] = ["D:\\WSL", "D:\\repos"]
    w["disks"] = {"h": {"path": "D:\\", "warn_gb": 100, "block_gb": 50}}
    l["reclaim"] = {"floor_mb": 6144, "interval_s": 60}
    l.update(work_vhdx=WORK_VHDX, work_gb=550)
    return raw


M = machine_digested()
D8 = "a1b2c3d4"


class Host:
    """A scripted host: each map answers one fake; anything unscripted is empty/False."""

    def __init__(self, env, files=None, ps=None, sysd=None, ports=(), run=None, registry=None, exists=(), guard=None, codex="codex"):
        self.f = Fake(answers=run or {}, files={k: v if isinstance(v, bytes) else v.encode() for k, v in (files or {}).items()})
        self.env, self.ps, self.sysd, self.ports = env, ps or {}, sysd or {}, set(ports)
        self.queries = []
        self.reg, self.exist, self.guard, self.codex = registry, set(exists), guard, codex

    def powershell(self, cmd):
        self.queries.append(cmd)
        for key, val in self.ps.items():
            if key in cmd:
                if isinstance(val, Exception):
                    raise val
                return val
        return ""

    def systemctl(self, args):
        return self.sysd.get(" ".join(args), "")

    def ctx(self):
        return self.f.ctx(env=self.env, powershell=self.powershell, systemctl=self.systemctl,
                          probe=lambda host, port: (host, port) in self.ports,
                          registry=lambda key: self.reg,
                          exists=lambda path: path in self.exist or path in self.f.files,
                          guard_status=lambda: self.guard)


def result(host, p, id):
    m = host_machine
    with mock.patch("stile.doctor_hosts.shutil.which", return_value=host.codex):
        out = doctor.run_checks(m, p, host.ctx(), {id})
    assert len(out) == 1, out
    return out[0]


host_machine = M


# ---- Windows -------------------------------------------------------------------------------------------------

def w_bridge(**kw):
    ps = {"Get-ScheduledTask -TaskPath": "Running",
          "Win32_Process": "git.exe daemon --listen=127.0.0.1 --port=9418 --disable=receive-pack --base-path=D:\\repos"}
    ps.update(kw.pop("ps", {}))
    run = {"ls-remote git://127.0.0.1:9418/r": ok("abc\tHEAD\n")}
    run.update(kw.pop("run", {}))
    return Host(W_ENV, ps=ps, ports=kw.pop("ports", {("127.0.0.1", 9418)}), run=run, **kw)


class WindowsChecks(unittest.TestCase):
    def test_dw1_ok(self):
        self.assertEqual(result(w_bridge(), "windows", "D-W1").status, "ok")

    def test_dw1_filters_on_the_git_daemon_process(self):
        h = w_bridge()
        result(h, "windows", "D-W1")
        self.assertIn("Name='git.exe'", " ".join(h.queries))

    def test_dw1_fail(self):
        bad = {"not running": w_bridge(ps={"Get-ScheduledTask -TaskPath": "Ready"}),
               "port closed": w_bridge(ports=set()),
               "ls-remote fails": w_bridge(run={"ls-remote git://127.0.0.1:9418/r": Proc(128, "", "x")}),
               "receive-pack on": w_bridge(ps={"Win32_Process": "git daemon --listen=127.0.0.1"}),
               "listens everywhere": w_bridge(ps={"Win32_Process": "git daemon --disable=receive-pack"})}
        for name, h in bad.items():
            self.assertEqual(result(h, "windows", "D-W1").status, "fail", name)

    def w2(self, py_out="Python 3.13.1", app=True):
        files = {APP + "\\current\\stile\\__init__.py": "x"} if app else {}
        return Host(W_ENV, files=files, exists={PY}, run={"--version": ok(py_out + "\n")})

    def test_dw2_ok(self):
        self.assertEqual(result(self.w2(), "windows", "D-W2").status, "ok")

    def test_dw2_fail(self):
        # the relay execs python directly and imports stile from the app copy; stile.cmd is not consulted
        for h in (self.w2(py_out="Python 3.12.4"), self.w2(app=False), Host(W_ENV)):
            self.assertEqual(result(h, "windows", "D-W2").status, "fail")

    def w3(self, **over):
        pp = "C:\\Users\\you\\"
        files = {pp + "bin\\git.exe": "MZ", pp + "bin\\git.exe.stile": f"# generated by stile 1 from machine.toml {D8}; do not edit\n",
                 pp + "Documents\\PowerShell\\profile.ps1": f"# BEGIN stile machine.toml {D8}\nfunction git {{}}\n# END stile\n"}
        files.update(over.pop("files", {}))
        return Host(W_ENV, files=files, ps={"GetEnvironmentVariable": f"C:\\x;{BIN};C:\\y"},
                    run={"guard check -- git worktree prune": ok("verdict: block\nG-PRUNE: a hand prune drops registrations\n"), **over.pop("run", {})}, **over)

    def test_dw3_ok_block_and_warn_mode(self):
        self.assertEqual(result(self.w3(), "windows", "D-W3").status, "ok")
        h = self.w3(run={"guard check -- git worktree prune": ok("verdict: warn\nG-PRUNE: a hand prune drops registrations\n")}, guard={"mode": "warn"})
        self.assertEqual(result(h, "windows", "D-W3").status, "ok")

    def test_dw3_ignores_blank_user_path_entries_and_trailing_newline(self):
        # PowerShell ends its output with a newline, so the last entry arrives as "<bin>\n"
        for tail in ("\n", ";", ";\n", ";;\r\n"):
            h = self.w3()
            h.ps["GetEnvironmentVariable"] = f"C:\\x;;{BIN}{tail}"
            self.assertEqual(result(h, "windows", "D-W3").status, "ok", repr(tail))

    def test_dw3_fail(self):
        self.assertEqual(result(self.w3(files={"C:\\Users\\you\\bin\\git.exe.stile": "from machine.toml deadbeef"}), "windows", "D-W3").status, "fail")
        # the native launcher is missing, or the old extensionless sh shim (which Windows cannot run) is still there
        h = self.w3()
        del h.f.files["C:\\Users\\you\\bin\\git.exe"]
        self.assertEqual(result(h, "windows", "D-W3").status, "fail")
        h = self.w3(files={"C:\\Users\\you\\bin\\git": f"#!/bin/sh\n# generated by stile 1 from machine.toml {D8}\n"})
        r = result(h, "windows", "D-W3")
        self.assertEqual(r.status, "fail")
        self.assertIn("extensionless", r.summary)
        self.assertEqual(result(self.w3(run={"guard check -- git worktree prune": ok("verdict: allow\n")}), "windows", "D-W3").status, "fail")
        # only the standalone verdict line counts: prose that says block or warn does not
        for text in ("this would block\n", "pass\nwarn: G-PRUNE\n", "verdict: blocked\n", "note verdict: block\n"):
            h = self.w3(run={"guard check -- git worktree prune": ok(text)})
            self.assertEqual(result(h, "windows", "D-W3").status, "fail", text)
        h = self.w3()
        h.ps["GetEnvironmentVariable"] = "C:\\x"
        self.assertEqual(result(h, "windows", "D-W3").status, "fail")

    def lxss(self, **vals):
        v = {"DistributionName": "Ubuntu", "BasePath": "\\\\?\\D:\\WSL\\Ubuntu", "Version": 2}
        v.update(vals)
        return {"{guid}": v}

    def test_dw4_ok(self):
        self.assertEqual(result(Host(W_ENV, registry=self.lxss(), exists={VHDX}), "windows", "D-W4").status, "ok")

    def test_dw4_fail(self):
        for h in (Host(W_ENV, registry=self.lxss(BasePath="C:\\Users\\you\\AppData\\Local\\Ubuntu"), exists={VHDX}),
                  Host(W_ENV, registry=self.lxss(Version=1), exists={VHDX}),
                  Host(W_ENV, registry=self.lxss()),
                  Host(W_ENV, registry={})):
            self.assertEqual(result(h, "windows", "D-W4").status, "fail")

    def w5(self, size_gib, free=300 * GIB):
        return Host(W_ENV, ps={"Get-Item": str(int(size_gib * GIB)), "Get-PSDrive": str(free)})

    def test_dw5_fixed_ok(self):
        self.assertEqual(result(self.w5(700), "windows", "D-W5").status, "ok")

    def test_dw5_dynamic_vhdx_fails(self):
        self.assertEqual(result(self.w5(0.99 * 700 - 1), "windows", "D-W5").status, "fail")
        self.assertEqual(result(self.w5(120), "windows", "D-W5").status, "fail")

    def test_dw5_sizes_the_work_vhdx_too(self):
        def host(work_gib):
            return Host(W_ENV, ps={WORK_VHDX: str(int(work_gib * GIB)), "Get-Item": str(700 * GIB), "Get-PSDrive": str(300 * GIB)})
        ok_ = result(host(550), "windows", "D-W5")
        self.assertEqual(ok_.status, "ok")
        self.assertIn("work.vhdx", ok_.summary)
        self.assertIn("ext4.vhdx", ok_.summary)
        bad_ = result(host(200), "windows", "D-W5")
        self.assertEqual(bad_.status, "fail")
        self.assertIn("work.vhdx", bad_.summary)
        self.assertNotIn("ext4.vhdx is", bad_.summary)

    def test_dw6_ok_and_missing(self):
        h = Host(W_ENV, ps={"Get-MpPreference": "d:\\wsl\nD:\\repos\\\nC:\\other"})
        self.assertEqual(result(h, "windows", "D-W6").status, "ok")
        h = Host(W_ENV, ps={"Get-MpPreference": "D:\\WSL"})
        self.assertEqual(result(h, "windows", "D-W6").status, "fail")

    def test_dw6_a_path_that_says_administrator_is_not_an_elevation_error(self):
        wide = Host(W_ENV, ps={"Get-MpPreference": "D:\\WSL\nD:\\repos\nC:\\Users\\Administrator\\x"})
        self.assertEqual(result(wide, "windows", "D-W6").status, "ok")

    def test_dw6_unknown_when_not_elevated(self):
        h = Host(W_ENV, ps={"Get-MpPreference": PermissionError("Get-MpPreference needs admin")})
        r = result(h, "windows", "D-W6")
        self.assertEqual(r.status, "unknown")
        h = Host(W_ENV, ps={"Get-MpPreference": "N/A: Must be an administrator to view exclusions"})
        self.assertEqual(result(h, "windows", "D-W6").status, "unknown")

    def test_dw7_wslconfig_keys(self):
        path = "C:\\Users\\you\\.wslconfig"
        good = "[wsl2]\nmemory=24GB\nnetworkingMode=mirrored\nsparseVhd=false\n[experimental]\nautoMemoryReclaim=disabled\n"
        self.assertEqual(result(Host(W_ENV, files={path: good}), "windows", "D-W7").status, "ok")
        absent = "[wsl2]\nnetworkingMode=Mirrored\n"
        self.assertEqual(result(Host(W_ENV, files={path: absent}), "windows", "D-W7").status, "ok")
        for bad in ("[wsl2]\nnetworkingMode=nat\n", "[wsl2]\nnetworkingMode=mirrored\n[experimental]\nautoMemoryReclaim=gradual\n",
                    "[wsl2]\nnetworkingMode=mirrored\nsparseVhd=true\n"):
            self.assertEqual(result(Host(W_ENV, files={path: bad}), "windows", "D-W7").status, "fail", bad)
        self.assertEqual(result(Host(W_ENV), "windows", "D-W7").status, "fail")

    def test_dw9(self):
        self.assertEqual(result(Host(W_ENV, ps={"Get-PSDrive": str(300 * GIB)}), "windows", "D-W9").status, "ok")
        self.assertEqual(result(Host(W_ENV, ps={"Get-PSDrive": str(80 * GIB)}), "windows", "D-W9").status, "warn")
        self.assertEqual(result(Host(W_ENV, ps={"Get-PSDrive": str(10 * GIB)}), "windows", "D-W9").status, "fail")

    def agent_files(self, p, **over):
        if p == "windows":
            base, codex = "C:\\Users\\you\\", "C:\\Users\\you\\.codex\\"
            pre, match = f'"{BIN}\\stile.cmd" hook pre-tool-use', "Bash|PowerShell"
            sess = f'"{BIN}\\stile.cmd" hook session-start'
            sep = "\\"
        else:
            base, codex = "/home/you/", "/home/you/.codex/"
            pre, match, sess, sep = "/usr/local/bin/stile hook pre-tool-use", "Bash", "/usr/local/bin/stile hook session-start", "/"
        settings = json.dumps({"hooks": {
            "PreToolUse": [{"matcher": match, "hooks": [{"type": "command", "command": pre}]},
                           {"matcher": "x", "hooks": [{"type": "command", "command": "herdr thing"}]}],
            "SessionStart": [{"matcher": "startup|resume|clear|compact", "hooks": [{"type": "command", "command": sess}]}]}})
        agy_hooks = json.dumps({
            "herdr": {"PreInvocation": [{"type": "command", "command": "herdr-state", "timeout": 10}]},
            "stile": {
                "SessionStart": [{"type": "command", "command": sess + " --format agy", "timeout": 10}],
                "PreToolUse": [{"matcher": "run_command", "hooks": [{"type": "command", "command": pre + " --format agy", "timeout": 10}]}],
            },
        })
        files = {base + ".claude" + sep + "settings.json": settings, base + ".claude-personal" + sep + "settings.json": settings,
                 base + ".gemini" + sep + "config" + sep + "hooks.json": agy_hooks,
                 codex + "AGENTS.md": f"<!-- generated from machine.toml {D8} -->\n",
                 codex + "rules" + sep + "default.rules": f"# BEGIN stile (generated from machine.toml {D8}; do not edit)\nprefix_rule()\n# END stile\n"}
        files.update(over)
        return files, codex + "rules" + sep + "default.rules"

    def test_dw10_ok(self):
        files, rules = self.agent_files("windows")
        h = Host(W_ENV, files=files, run={f"execpolicy check --rules {rules} git worktree prune": ok('{"decision":"forbidden"}')})
        self.assertEqual(result(h, "windows", "D-W10").status, "ok")

    def test_dw10_fail(self):
        files, rules = self.agent_files("windows")
        allowed = {f"execpolicy check --rules {rules} git worktree prune": ok('{"decision":"allow"}')}
        self.assertEqual(result(Host(W_ENV, files=files, run=allowed), "windows", "D-W10").status, "fail")
        ok_run = {f"execpolicy check --rules {rules} git worktree prune": ok("forbidden")}
        stale, _ = self.agent_files("windows", **{"C:\\Users\\you\\.codex\\AGENTS.md": "machine.toml 11111111"})
        self.assertEqual(result(Host(W_ENV, files=stale, run=ok_run), "windows", "D-W10").status, "fail")
        old, _ = self.agent_files("windows", **{"C:\\Users\\you\\.claude\\settings.json": json.dumps({"hooks": {}})})
        self.assertEqual(result(Host(W_ENV, files=old, run=ok_run), "windows", "D-W10").status, "fail")
        bad_agy, _ = self.agent_files("windows", **{"C:\\Users\\you\\.gemini\\config\\hooks.json": json.dumps({"herdr": {}})})
        self.assertEqual(result(Host(W_ENV, files=bad_agy, run=ok_run), "windows", "D-W10").status, "fail")

    def test_dw10_codex_not_found_is_unknown_not_fail(self):
        files, rules = self.agent_files("windows")
        h = Host(W_ENV, files=files, codex=None)
        r = result(h, "windows", "D-W10")
        self.assertEqual(r.status, "unknown")
        self.assertIn("codex not found", r.summary)
        # a real fault still wins over the missing codex
        stale, _ = self.agent_files("windows", **{"C:\\Users\\you\\.codex\\AGENTS.md": "machine.toml 11111111"})
        self.assertEqual(result(Host(W_ENV, files=stale, codex=None), "windows", "D-W10").status, "fail")

    def test_dw10_runs_the_codex_that_which_finds(self):
        files, rules = self.agent_files("windows")
        h = Host(W_ENV, files=files, codex="C:\\npm\\codex.cmd",
                 run={f"execpolicy check --rules {rules} git worktree prune": ok("forbidden")})
        self.assertEqual(result(h, "windows", "D-W10").status, "ok")
        self.assertEqual(h.f.calls[-1][0], "C:\\npm\\codex.cmd")

    def test_dw10_warn_mode_needs_no_codex(self):
        files, rules = self.agent_files("windows")
        h = Host(W_ENV, files=files, codex=None, guard={"mode": "warn"})
        self.assertEqual(result(h, "windows", "D-W10").status, "ok")

    def test_dw11(self):
        self.assertEqual(result(Host(W_ENV), "windows", "D-W11").status, "ok")
        self.assertEqual(result(Host(W_ENV, ps={"HerdrDiskGuard": "Ready"}), "windows", "D-W11").status, "warn")


# ---- WSL -----------------------------------------------------------------------------------------------------

def timers(unit, last_s_ago):
    return json.dumps([{"unit": unit, "last": int((NOW - last_s_ago) * 1e6), "next": 1}])


class WslChecks(unittest.TestCase):
    def test_dl1(self):
        run = {"ls-remote git://127.0.0.1:9419/r": ok("abc\tHEAD\n")}
        good = Host(L_ENV, sysd={"is-active stile-bridge.service": "active\n"}, ports={("127.0.0.1", 9419)}, run=run)
        self.assertEqual(result(good, "wsl", "D-L1").status, "ok")
        for h in (Host(L_ENV, sysd={"is-active stile-bridge.service": "inactive\n"}, ports={("127.0.0.1", 9419)}, run=run),
                  Host(L_ENV, sysd={"is-active stile-bridge.service": "active\n"}, run=run),
                  Host(L_ENV, sysd={"is-active stile-bridge.service": "active\n"}, ports={("127.0.0.1", 9419)})):
            self.assertEqual(result(h, "wsl", "D-L1").status, "fail")

    def test_dl2(self):
        self.assertEqual(result(Host(L_ENV, run={"ls-remote git://127.0.0.1:9418/r": ok("x")}), "wsl", "D-L2").status, "ok")
        self.assertEqual(result(Host(L_ENV), "wsl", "D-L2").status, "fail")

    def l3(self, ago=60, floor="FLOOR_MB=6144\n", cache_kb=6_000_000, active="active\n"):
        mem = f"Active(file):   {cache_kb // 2} kB\nInactive(file): {cache_kb // 2} kB\n"
        return Host(L_ENV, files={"/etc/default/wsl-cache-trim": floor, "/proc/meminfo": mem},
                    sysd={"is-active wsl-cache-trim.timer": active,
                          "list-timers --all --output=json": timers("wsl-cache-trim.timer", ago)})

    def test_dl3_last_trigger_and_cache_band(self):
        self.assertEqual(result(self.l3(), "wsl", "D-L3").status, "ok")
        self.assertEqual(result(self.l3(ago=119), "wsl", "D-L3").status, "ok")
        self.assertEqual(result(self.l3(ago=121), "wsl", "D-L3").status, "fail")
        self.assertEqual(result(self.l3(active="inactive\n"), "wsl", "D-L3").status, "fail")
        self.assertEqual(result(self.l3(floor="FLOOR_MB=4096\n"), "wsl", "D-L3").status, "fail")
        edge = (6144 + 2048) * 1024
        self.assertEqual(result(self.l3(cache_kb=edge), "wsl", "D-L3").status, "ok")
        self.assertEqual(result(self.l3(cache_kb=edge + 2048), "wsl", "D-L3").status, "warn")

    def l4(self, **over):
        files = {"/usr/local/bin/git": '#!/bin/sh\ng=/home/you/.local/share/stile/bin/git-guard\n[ -x "$g" ] && exec "$g" "$@"\nexec /usr/bin/git "$@"\n',
                 "/usr/local/bin/stile": "#!/bin/sh\nexec /home/you/.local/share/stile/bin/stile \"$@\"\n",
                 "/home/you/.local/share/stile/bin/git-guard": f"# generated by stile 1 from machine.toml {D8}; do not edit\n"}
        files.update(over.pop("files", {}))
        run = {"-c command -v git": ok("/usr/local/bin/git\n")}
        run.update(over.pop("run", {}))
        return Host(L_ENV, files=files, run=run)

    def test_dl4(self):
        self.assertEqual(result(self.l4(), "wsl", "D-L4").status, "ok")
        for h in (self.l4(files={"/usr/local/bin/git": "#!/bin/sh\nexec /usr/bin/git\n"}),
                  self.l4(files={"/home/you/.local/share/stile/bin/git-guard": "machine.toml 11111111"}),
                  self.l4(run={"-c command -v git": ok("/usr/bin/git\n")}),
                  self.l4(files={"/usr/local/bin/stile": "python3 -m stile"})):
            self.assertEqual(result(h, "wsl", "D-L4").status, "fail")

    def test_dl5(self):
        good = "[boot]\nsystemd=true\n[interop]\nappendWindowsPath=false\n"
        for state in ("running\n", "degraded\n"):
            h = Host(L_ENV, files={"/etc/wsl.conf": good}, sysd={"is-system-running": state})
            self.assertEqual(result(h, "wsl", "D-L5").status, "ok")
        for conf, state in ((good, "starting\n"), ("[boot]\nsystemd=true\n", "running\n"), ("[interop]\nappendWindowsPath=false\n", "running\n")):
            h = Host(L_ENV, files={"/etc/wsl.conf": conf}, sysd={"is-system-running": state})
            self.assertEqual(result(h, "wsl", "D-L5").status, "fail")

    def test_dl6(self):
        self.assertEqual(result(Host(L_ENV, sysd={"is-active earlyoom.service": "active\n"}), "wsl", "D-L6").status, "ok")
        self.assertEqual(result(Host(L_ENV), "wsl", "D-L6").status, "warn")

    def test_dl7(self):
        sd = {"is-enabled tmp.mount": "masked\n"}
        self.assertEqual(result(Host(L_ENV, sysd=sd, run={"-n -o FSTYPE -T /tmp": ok("ext4\n")}), "wsl", "D-L7").status, "ok")
        self.assertEqual(result(Host(L_ENV, sysd=sd, run={"-n -o FSTYPE -T /tmp": ok("tmpfs\n")}), "wsl", "D-L7").status, "warn")
        self.assertEqual(result(Host(L_ENV, run={"-n -o FSTYPE -T /tmp": ok("ext4\n")}), "wsl", "D-L7").status, "warn")

    def test_dl8(self):
        self.assertEqual(result(Host(L_ENV, sysd={"is-active fstrim.timer": "active\n"}), "wsl", "D-L8").status, "ok")
        self.assertEqual(result(Host(L_ENV), "wsl", "D-L8").status, "warn")

    def df(self, size_gib, free_gib):
        return {"-B1 --output=size,avail /": ok(f"     1B-blocks       Avail\n{int(size_gib * GIB)} {int(free_gib * GIB)}\n")}

    def test_dl9(self):
        self.assertEqual(result(Host(L_ENV, run=self.df(690, 400)), "wsl", "D-L9").status, "ok")
        self.assertEqual(result(Host(L_ENV, run=self.df(690, 60)), "wsl", "D-L9").status, "warn")
        self.assertEqual(result(Host(L_ENV, run=self.df(690, 10)), "wsl", "D-L9").status, "fail")
        self.assertEqual(result(Host(L_ENV, run=self.df(300, 200)), "wsl", "D-L9").status, "fail")
        self.assertEqual(result(Host(L_ENV), "wsl", "D-L9").status, "unknown")

    def test_dl9_reports_kept_scratch_size_and_listing_command(self):
        raw = _raw()
        raw["placements"]["wsl"]["scratch"] = {}
        m = validate(raw)
        folders = [scratch.Folder("a", NOW, 3 * GIB, "has a stash", manual=True),
                   scratch.Folder("b", NOW, 5 * GIB, None),
                   scratch.Folder("c", NOW, GIB, "its session is running"),
                   scratch.Folder("d", NOW, 2 * GIB, "has local-only commits", manual=True)]
        ctx = dataclasses.replace(Host(L_ENV, run=self.df(690, 60)).ctx(),
                                  scratch_manual=lambda: doctor._scratch_manual(m, "wsl"))
        with mock.patch.object(scratch, "survey", return_value=folders):
            r = doctor_hosts.check_dl9(m, "wsl", ctx)
        self.assertEqual(r.status, "warn")
        self.assertEqual(r.detail["scratch_manual_bytes"], 5 * GIB)
        self.assertEqual(r.detail["scratch_manual_folders"], 2)
        self.assertIn("5.0 GiB of scratch awaits manual review", r.summary)
        self.assertIn("stile scratch", r.summary)
        with mock.patch.object(scratch, "survey", side_effect=scratch.Unknown("unreadable")):
            unknown = doctor_hosts.check_dl9(m, "wsl", ctx)
        self.assertEqual(unknown.status, "warn")
        self.assertIn("scratch size unknown", unknown.summary)

    WORK = "/home/you/work"

    @staticmethod
    def usage(unalloc_gib=79.0, meta=(5 * GIB, 3.6 * GIB), reserve_used=0):
        """`btrfs filesystem usage -b` output (as seen without root, with its warning line)."""
        return ("WARNING: cannot read detailed chunk info, per-device usage will not be shown, run as root\n"
                "Overall:\n    Device size:\t\t      590558003200\n"
                f"    Device unallocated:\t\t       {int(unalloc_gib * GIB)}\n    Metadata ratio:\t\t              2.00\n"
                f"    Global reserve:\t\t         536870912\t(used: {reserve_used})\n\n"
                "Data,single: Size:495003369472, Used:461516705792 (93.24%)\n\n"
                f"Metadata,DUP: Size:{int(meta[0])}, Used:{int(meta[1])} ({100 * meta[1] / meta[0]:.2f}%)\n\n"
                "System,DUP: Size:8388608, Used:81920 (0.98%)\n")

    def l13(self, findmnt="btrfs /home/you/work work\n", size_gib=550, **kw):
        run = {f"-n -o FSTYPE,TARGET,LABEL -T {self.WORK}": ok(findmnt),
               f"-B1 --output=size,avail {self.WORK}": ok(f"1B-blocks Avail\n{int(size_gib * GIB)} {150 * GIB}\n"),
               f"filesystem usage -b {self.WORK}": ok(self.usage(**kw))}
        return result(Host(L_ENV, run=run), "wsl", "D-L13")

    def test_dl13_work_volume(self):
        self.assertEqual(self.l13().status, "ok")
        self.assertEqual(self.l13("ext4 / \n").status, "fail")  # not mounted: the folder is just a directory on /
        r = self.l13("btrfs /home/you/work work\n", size_gib=300)
        self.assertEqual(r.status, "fail")
        self.assertIn("work_gb", r.summary)
        self.assertEqual(self.l13("ext4 /home/you/work work\n").status, "fail")
        self.assertEqual(self.l13("btrfs /home/you/work other\n").status, "fail")
        self.assertEqual(self.l13("").status, "unknown")

    def test_dl13_metadata_that_can_still_grow_is_not_a_problem(self):
        # 95% of the allocated chunks used, but 158 GiB unallocated to grow into: the false alarm this replaces
        r = self.l13(unalloc_gib=158, meta=(3 * GIB, 2.86 * GIB))
        self.assertEqual(r.status, "ok")
        self.assertIn("unallocated", r.summary)

    def test_dl13_metadata_that_cannot_grow(self):
        low = self.l13(unalloc_gib=1.5, meta=(5 * GIB, 3 * GIB))  # nothing to grow into, but room in the chunks
        self.assertEqual(low.status, "warn")
        self.assertIn("cannot grow", low.summary)
        full = self.l13(unalloc_gib=1.5, meta=(3 * GIB, 2.8 * GIB))
        self.assertEqual(full.status, "fail")
        self.assertEqual(self.l13(unalloc_gib=2.5, meta=(3 * GIB, 2.9 * GIB)).status, "ok")

    def test_dl13_unreadable_usage_output_is_unknown(self):
        run = {f"-n -o FSTYPE,TARGET,LABEL -T {self.WORK}": ok("btrfs /home/you/work work\n"),
               f"-B1 --output=size,avail {self.WORK}": ok(f"1B-blocks Avail\n{550 * GIB} {150 * GIB}\n"),
               f"filesystem usage -b {self.WORK}": ok("ERROR: cannot access\n")}
        self.assertEqual(result(Host(L_ENV, run=run), "wsl", "D-L13").status, "unknown")

    def test_dl13_fails_when_the_global_reserve_is_in_use(self):
        r = self.l13(unalloc_gib=100, reserve_used=4096)
        self.assertEqual(r.status, "fail")
        self.assertIn("global reserve", r.summary)

    def test_dl13_absent_without_a_declared_work_volume(self):
        raw = _raw()
        for k in ("work_vhdx", "work_gb"):
            raw["placements"]["wsl"].pop(k)
        m = validate(raw, source="t", digest="a1b2c3d4" + "0" * 56)
        with mock.patch("stile.doctor_hosts.shutil.which", return_value="codex"):
            self.assertEqual(doctor.run_checks(m, "wsl", Host(L_ENV).ctx(), {"D-L13"}), [])

    def l10(self, config=None, **over):
        files, rules = WindowsChecks().agent_files("wsl", **over)
        files["/home/you/.codex/config.toml"] = config if config is not None else \
            "# BEGIN stile workspace roots\nworkspace_roots = [\"/home/you/work\"]\n# END stile workspace roots\n"
        return Host(L_ENV, files=files, run={f"execpolicy check --rules {rules} git worktree prune": ok("forbidden")})

    def test_dl10_ok(self):
        self.assertEqual(result(self.l10(), "wsl", "D-L10").status, "ok")

    def test_dl10_fails_on_missing_or_stale_agy_hooks(self):
        bad = self.l10(**{"/home/you/.gemini/config/hooks.json": json.dumps({"herdr": {}})})
        self.assertEqual(result(bad, "wsl", "D-L10").status, "fail")

    def test_dl10_reads_the_permission_profile_table_stile_writes(self):
        from stile import install
        cfg = install.codex_roots_block('default_permissions = "herdr-development"\n', "/home/you/work", "/home/you")
        self.assertEqual(result(self.l10(config=cfg), "wsl", "D-L10").status, "ok")
        bad = cfg.replace('"/home/you/work" = true', '"/home/you/work" = true\n"/mnt/d/repos" = true')
        self.assertEqual(result(self.l10(config=bad), "wsl", "D-L10").status, "fail")

    def test_dl10_codex_workspace_roots_exact(self):
        for cfg in ('workspace_roots = ["/home/you/work", "/mnt/d/repos"]\n', 'workspace_roots = ["/home/you/work2"]\n',
                    "", 'workspace_roots = ["/home/you/work"]\n# BEGIN Herdr development folder defaults\n'):
            self.assertEqual(result(self.l10(config=cfg), "wsl", "D-L10").status, "fail", cfg)
        mnt = '[projects."/mnt/d/repos"]\ntrust_level = "trusted"\nworkspace_roots = ["/home/you/work"]\n'
        self.assertEqual(result(self.l10(config=mnt), "wsl", "D-L10").status, "fail")
        nested = '[sandbox_workspace_write]\nworkspace_roots = ["/home/you/work"]\n'
        self.assertEqual(result(self.l10(config=nested), "wsl", "D-L10").status, "ok")
        self.assertEqual(result(Host(L_ENV, files={k: v for k, v in self.l10().f.files.items()
                                                   if not k.endswith("config.toml")}), "wsl", "D-L10").status, "fail")

    def units_home(self, entries=()):
        """A HOME whose units.d holds one contributed wsl-user entry per (name, enabled) pair."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = os.path.join(tmp.name, ".config", "stile", "units.d")
        os.makedirs(d)
        text = "".join(f'[[unit]]\nname = "{n}"\nowner = "example-tool"\nplacement = "wsl-user"\n'
                       f'enabled = {str(en).lower()}\ntemplate = "{n}"\n' for n, en in entries)
        with open(os.path.join(d, "example.toml"), "w") as f:
            f.write(text)
        for n, _ in entries:
            with open(os.path.join(d, n), "w") as f:
                f.write(f"# {n}\n")
        return {**L_BUS, "HOME": tmp.name}

    def l11(self, linger="Linger=yes\n", entries=(("example-cleanup.timer", True),)):
        return Host(self.units_home(entries), run={"show-user you --property=Linger": ok(linger)})

    def test_dl11_asks_for_linger_only_when_an_enabled_user_unit_is_declared(self):
        self.assertEqual(result(self.l11(), "wsl", "D-L11").status, "ok")
        r = result(self.l11(linger="Linger=no\n"), "wsl", "D-L11")
        self.assertEqual((r.status, r.fix), ("warn", "loginctl enable-linger you"))
        self.assertIn("example-cleanup.timer", r.summary)
        for entries in ((), (("example-cleanup.timer", False),)):
            r = result(self.l11(linger="Linger=no\n", entries=entries), "wsl", "D-L11")
            self.assertEqual(r.status, "ok", entries)

    def test_dl11_names_no_other_tools_unit(self):
        r = result(self.l11(linger="Linger=no\n", entries=()), "wsl", "D-L11")
        self.assertNotIn("herdr", r.summary + (r.fix or ""))

    def du1_host(self, env=None, entries=(("example-cleanup.timer", True),), sysd=None, drop=(), stale=()):
        """Every declared unit present and current, enabled and active, unless the arguments break one."""
        from stile import install
        env = env or self.units_home(entries)
        declared = install.declared_units(M, "wsl", paths_mod.paths_for("wsl", env))
        files = {o.path: o.data for u in declared for o in install.unit_outs(u, paths_mod.paths_for("wsl", env))}
        for path in drop:
            files.pop(next(k for k in files if k.endswith(path)))
        for path in stale:
            files[next(k for k in files if k.endswith(path))] = b"# edited by hand\n"
        answers = {}
        for u in declared:
            if u.how != "present":
                pre = "--user " if u.placement == "wsl-user" else ""
                answers[f"{pre}is-enabled {u.name}"] = "enabled\n"
                answers[f"{pre}is-active {u.name}"] = "active\n"
        answers.update(sysd or {})
        return Host(env, files=files, sysd=answers)

    def test_du1_reports_every_declared_unit_with_its_owner(self):
        out = doctor.run_checks(M, "wsl", self.du1_host().ctx(), {"D-U1"})
        self.assertEqual({r.status for r in out}, {"ok"})
        names = {r.detail["unit"]: r.detail["owner"] for r in out}
        self.assertEqual(names["example-cleanup.timer"], "example-tool")
        self.assertEqual(names["stile-heal.timer"], "stile")
        self.assertEqual(names["wsl-cache-trim.timer"], "stile")
        mine = next(r for r in out if r.detail["unit"] == "example-cleanup.timer")
        self.assertIn("example-cleanup.timer (example-tool): present, current, enabled, active", mine.summary)

    def test_du1_a_missing_stale_disabled_or_stopped_unit_fails_and_names_its_owner_and_fix(self):
        cases = {
            "missing": (dict(drop=("example-cleanup.timer",)), "is missing", "stile install --user"),
            "stale": (dict(stale=("stile-heal.timer",)), "differs from its template", "stile install --system"),
            "disabled": (dict(sysd={"--user is-enabled example-cleanup.timer": "disabled\n"}), "is not enabled",
                         "stile install --user"),
            "stopped": (dict(sysd={"is-active stile-bridge.service": "failed\n"}), "is not active", "stile install --system"),
        }
        for what, (kw, needle, fix) in cases.items():
            with self.subTest(what):
                out = doctor.run_checks(M, "wsl", self.du1_host(**kw).ctx(), {"D-U1"})
                bad = [r for r in out if r.status != "ok"]
                self.assertEqual(len(bad), 1, [r.summary for r in bad])
                self.assertEqual((bad[0].status, bad[0].fix), ("fail", fix))
                self.assertIn(needle, bad[0].summary)
                self.assertRegex(bad[0].summary, r"\((stile|example-tool)\)")

    def test_du1_a_running_service_older_than_its_file_warns(self):
        entries = (("example-cleanup.timer", True),)
        env = self.units_home(entries)
        from stile import install
        paths = paths_mod.paths_for("wsl", env)
        svc = next(u for u in install.declared_units(M, "wsl", paths) if u.how == "active" and u.name == "stile-bridge.service")
        path = install.unit_outs(svc, paths)[0].path
        show = f"show {svc.name} -p ActiveEnterTimestamp --timestamp=unix"
        for started, want in (("@100", "warn"), ("@300", "ok")):
            h = self.du1_host(env=env, entries=entries, sysd={show: f"ActiveEnterTimestamp={started}\n"})
            h.f.answers[f"-c %Y {path}"] = ok("200\n")
            out = {r.detail["unit"]: r for r in doctor.run_checks(M, "wsl", h.ctx(), {"D-U1"})}
            self.assertEqual(out[svc.name].status, want, started)
            if want == "warn":
                self.assertIn("unit changed since start", out[svc.name].summary)

    def test_du1_a_unit_that_is_not_enabled_by_default_needs_only_its_file(self):
        h = self.du1_host(entries=(("example-cleanup.timer", False),))
        out = doctor.run_checks(M, "wsl", h.ctx(), {"D-U1"})
        self.assertEqual({r.status for r in out}, {"ok"})

    def test_du1_a_broken_declaration_fails_loudly(self):
        env = self.units_home()
        with open(os.path.join(env["HOME"], ".config", "stile", "units.d", "example.toml"), "w") as f:
            f.write("[[unit]]\nname = 1\n")
        out = doctor.run_checks(M, "wsl", Host(env).ctx(), {"D-U1"})
        bad = [r for r in out if r.status == "fail" and "example.toml" in r.summary]
        self.assertEqual(len(bad), 1)  # the bad file is named; the readable units are still reported
        self.assertGreater(len(out), 1)

    def test_du1_without_a_user_bus_is_unknown_for_user_units(self):
        env = {k: v for k, v in self.units_home((("example-cleanup.timer", True),)).items() if k != "XDG_RUNTIME_DIR"}
        h = self.du1_host(env=env)
        out = doctor.run_checks(M, "wsl", h.ctx(), {"D-U1"})
        user = next(r for r in out if r.detail["unit"] == "example-cleanup.timer")
        self.assertEqual(user.status, "unknown")

    # -- Windows scheduled tasks (#28)

    def tasks(self, heal="Ready|0|2026-12-01T10:00:00.0000000+00:00", bridge="Running|267009|2026-12-01T10:00:00.0000000+00:00",
              drop=()):
        from stile import install
        paths = paths_mod.paths_for("windows", W_ENV)
        files = {o.path: o.data for u in install.declared_units(M, "windows", paths) for o in install.unit_outs(u, paths)
                 if not any(o.path.endswith(d) for d in drop)}
        ps = {"-TaskName 'heal'": heal, "-TaskName 'bridge'": bridge}
        return Host(W_ENV, files=files, ps={k: v for k, v in ps.items() if v is not None})

    def test_du1_healthy_tasks_are_ok_and_report_the_last_result(self):
        out = doctor.run_checks(M, "windows", self.tasks().ctx(), {"D-U1"})
        self.assertEqual([(r.detail["unit"], r.status) for r in out], [("\\stile\\bridge", "ok"), ("\\stile\\heal", "ok")])
        self.assertIn("last result running now (267009)", out[0].summary)  # still running is healthy

    def test_du1_a_task_whose_last_run_failed_is_named_with_code_and_fix(self):
        out = doctor.run_checks(M, "windows", self.tasks(heal="Ready|1|2026-12-01T10:00:00.0000000+00:00").ctx(), {"D-U1"})
        bad = next(r for r in out if r.status != "ok")
        self.assertEqual(bad.status, "fail")
        self.assertEqual(bad.detail["unit"], "\\stile\\heal")
        self.assertIn("\\stile\\heal", bad.summary)
        self.assertIn("failed with 1 (0x1)", bad.summary)
        self.assertIn("2026-12-01T10:00:00", bad.summary)
        self.assertEqual(bad.fix, "stile install --placement windows")
        self.assertEqual([r.status for r in out if r is not bad], ["ok"])

    def test_du1_a_never_run_task_is_printed_as_words(self):
        out = doctor.run_checks(M, "windows", self.tasks(heal="Ready|267011|x").ctx(), {"D-U1"})
        self.assertIn("last result ready, never run (267011)", next(r for r in out if r.detail["unit"] == "\\stile\\heal").summary)

    def test_du1_task_results_never_run_and_ready_are_not_failures(self):
        for heal in ("Ready|267011|1999-11-30T00:00:00", "Ready|267008|x", "Ready|0|x"):
            out = doctor.run_checks(M, "windows", self.tasks(heal=heal).ctx(), {"D-U1"})
            self.assertEqual({r.status for r in out}, {"ok"}, heal)

    def test_du1_a_missing_disabled_or_unreadable_task(self):
        for heal, status, needle in (("", "fail", "is not registered"), ("Disabled|0|x", "fail", "is disabled"),
                                     (PermissionError("access denied"), "unknown", "elevation"),
                                     ("Ready|2147942402|x", "fail", "2147942402 (0x80070002)")):
            out = doctor.run_checks(M, "windows", self.tasks(heal=heal).ctx(), {"D-U1"})
            bad = next(r for r in out if r.detail["unit"] == "\\stile\\heal")
            self.assertEqual(bad.status, status, heal)
            self.assertIn(needle, bad.summary)

    def test_du1_a_task_definition_that_drifted_fails_even_when_its_last_run_was_fine(self):
        out = doctor.run_checks(M, "windows", self.tasks(drop=("stile-heal.xml",)).ctx(), {"D-U1"})
        bad = next(r for r in out if r.status != "ok")
        self.assertIn("is missing", bad.summary)

    def test_scopes_run_only_on_their_placement(self):
        ids = lambda p: {r.id for r in doctor.run_checks(M, p, Host(W_ENV if p == "windows" else L_ENV).ctx(),
                                                         {f"D-{c}{i}" for c in "WL" for i in range(1, 12)})}
        self.assertTrue(all(i.startswith("D-W") for i in ids("windows")))
        self.assertTrue(all(i.startswith("D-L") for i in ids("wsl")))
        self.assertEqual(len(ids("windows")), 10)
        self.assertEqual(len(ids("wsl")), 11)


class SccacheServerChecks(unittest.TestCase):
    """D-W12 / D-L12: the sccache server answers --show-stats (it failed every compile with "failed to fill whole buffer")."""
    BROKEN = Proc(1, "", "Failed to send data to or receive data from server\nCaused by: failed to fill whole buffer")

    def status(self, stats, placement="windows", env=None, version=True):
        answers = {"--version": ok("sccache 0.20.1\n")} if version else {}
        if stats is not None:
            answers["--show-stats"] = stats
        h = Host(W_ENV if placement == "windows" else L_ENV, run=answers)
        ctx = h.ctx()
        if env:
            ctx = dataclasses.replace(ctx, env={**ctx.env, **env})
        id = "D-W12" if placement == "windows" else "D-L12"
        return doctor.run_checks(M, placement, ctx, {id})[0]

    def test_healthy(self):
        for p in ("windows", "wsl"):
            loc = 'Local disk: "C:\\\\c"' if p == "windows" else 'Local disk: "/home/you/c"'
            self.assertEqual("ok", self.status(ok(f"Compile requests 3\nCache location                  {loc}\n"), p).status)

    def test_an_unreadable_cache_location_fails_loudly_with_the_raw_line(self):
        for text, raw in (("Compile requests 3\n", "no `Cache location` line"),
                          ("Cache location                  Redis: \"redis://x\"\n", 'Redis: "redis://x"'),
                          ("Emplacement du cache  Disque local: /x\n", "no `Cache location` line")):
            r = self.status(ok(text))
            self.assertEqual("fail", r.status, text)
            self.assertIn(raw, r.summary)
            self.assertIn("Cache location", r.fix)

    def test_a_plain_shell_is_probed_with_the_persistent_user_environment(self):
        for have, status in (({"SCCACHE_SERVER_PORT','User')": "4326"}, "ok"), ({}, "fail"), ({"SCCACHE_SERVER_PORT','Machine')": "4326"}, "ok")):
            seen = []
            def run(argv, timeout_s=60.0, env=None):
                seen.append(env)
                if argv[1] == "--version":
                    return ok("sccache 0.20.1\n")
                loc = "H:\\\\c" if (env or {}).get("SCCACHE_SERVER_PORT") == "4326" else "/home/johnm/.cache/sccache"
                return ok(f'Cache location                  Local disk: "{loc}"\n')
            ps = {f"GetEnvironmentVariable('{k}": v for k, v in have.items()}
            h = Host(W_ENV, ps=ps)
            ctx = dataclasses.replace(h.ctx(), run=run)
            r = doctor.run_checks(M, "windows", ctx, {"D-W12"})[0]
            self.assertEqual(status, r.status, (have, r.summary))
            if status == "fail":
                self.assertIn("plain shell", r.summary)
                self.assertIn("SCCACHE_SERVER_PORT=4226", r.summary)
            self.assertEqual("4326" if status == "ok" else "4226", seen[-1]["SCCACHE_SERVER_PORT"])

    def test_dw13_user_environment(self):
        for have, status in (({"SCCACHE_SERVER_PORT": "4326"}, "ok"), ({}, "fail"), ({"SCCACHE_SERVER_PORT": "4226"}, "fail")):
            ps = {f"GetEnvironmentVariable('{k}','User')": v for k, v in have.items()}
            r = result(Host(W_ENV, ps=ps), "windows", "D-W13")
            self.assertEqual(status, r.status, have)
            if status == "fail":
                self.assertIn("expected 4326", r.summary)
                self.assertIn("stile install", r.fix)

    def test_broken_server_fails_with_a_fix(self):
        for p in ("windows", "wsl"):
            r = self.status(self.BROKEN, p)
            self.assertEqual("fail", r.status)
            self.assertIn("stile heal", r.fix)

    def test_timeout_fails(self):
        self.assertEqual("fail", self.status(Proc(-1, "", "timed out")).status)

    def test_expected_dir_and_the_other_placements_server(self):
        stats = lambda loc: ok(f"Compile requests 3\nCache location                  {loc}\nCache size  0 bytes\n")
        raw = _raw()
        raw["placements"]["windows"]["build"] = {"sccache_dir": "H:\\cargo-build-cache\\sccache"}
        mm = validate(raw, source="test", digest="a1b2c3d4" + "0" * 56)
        def status(loc, p):
            h = Host(W_ENV if p == "windows" else L_ENV, run={"--version": ok("sccache 0.20.1\n"), "--show-stats": stats(loc)})
            return doctor.run_checks(mm, p, h.ctx(), {"D-W12" if p == "windows" else "D-L12"})[0]
        good = status('Local disk: "H:\\\\cargo-build-cache\\\\sccache"', "windows")  # Debug-escaped, as sccache prints it
        self.assertEqual("ok", good.status, good.detail)
        self.assertEqual("ok", status("Local disk: h:/cargo-build-cache/sccache/", "windows").status)
        r = status('Local disk: "H:\\\\elsewhere"', "windows")
        self.assertEqual(("fail", True), (r.status, "expected H:\\cargo-build-cache\\sccache" in r.summary))
        self.assertIn("stile heal", r.fix)
        # the real incident: a Windows client answered by the WSL server
        r = status("Local disk: /home/johnm/.cache/sccache", "windows")
        self.assertEqual("fail", r.status)
        self.assertIn("wsl path", r.summary)
        self.assertIn("build.sccache_port", r.fix)
        self.assertEqual("fail", status('Local disk: "H:\\\\x"', "wsl").status)
        self.assertEqual("ok", status("Local disk: /home/johnm/.cache/sccache", "wsl").status)  # no expected dir set: path style only

    def test_cache_cap_is_checked_against_the_servers_max_cache_size(self):
        raw = _raw()
        raw["placements"]["wsl"]["build"] = {"caches": {"sccache": {"path": "/home/you/c", "cap": "10G"}}}
        mm = validate(raw, source="test", digest="a1b2c3d4" + "0" * 56)

        def status(extra):
            stats = ok(f'Cache location                  Local disk: "/home/you/c"\n{extra}')
            h = Host(L_ENV, run={"--version": ok("sccache 0.20.1\n"), "--show-stats": stats})
            return doctor.run_checks(mm, "wsl", h.ctx(), {"D-L12"})[0]
        self.assertEqual("ok", status("Max cache size                 10 GiB\n").status)
        r = status("Max cache size                 21 GiB\n")
        self.assertEqual(("fail", True), (r.status, "expected 10G" in r.summary))
        self.assertIn("stile heal", r.fix)
        self.assertEqual("fail", status("").status)  # a cap is set but the server does not say its own

    def test_clients_are_pointed_at_this_placements_port(self):
        seen = []
        def run(argv, timeout_s=60.0, env=None):
            seen.append(env)
            loc = 'Local disk: "C:\\\\c"' if p == "windows" else 'Local disk: "/home/you/c"'
            return ok("sccache 0.20.1\n") if argv[1] == "--version" else ok(f"Cache location  {loc}\n")
        for p, port in (("windows", "4326"), ("wsl", "4226")):
            seen.clear()
            doctor_hosts.sccache_probe(M, p, run, {"HOME": "/home/you"})
            self.assertEqual({"SCCACHE_SERVER_PORT": port}, seen[-1])

    def test_not_installed_is_ok_unless_configured_as_the_wrapper(self):
        self.assertEqual("ok", self.status(None, version=False).status)
        self.assertEqual("fail", self.status(None, version=False, env={"RUSTC_WRAPPER": "C:\\bin\\sccache.exe"}).status)


class PsBatchTests(unittest.TestCase):
    """The Windows doctor asks PowerShell once per run, not once per query (#38)."""

    def batched(self, host, only=None):
        fetches, hits = [], []

        def fetch(cmds):
            fetches.append(list(cmds))
            out = {}
            for c in cmds:
                try:
                    out[c] = (host.powershell(c), "", False)
                except PermissionError as e:
                    out[c] = ("", str(e), True)
            return out

        batch = doctor_hosts.PsBatch(lambda: doctor_hosts.windows_queries(M, "windows", W_ENV, only), fetch,
                                     lambda c: hits.append(c) or host.powershell(c))
        return batch, fetches, hits

    def test_every_windows_query_comes_from_one_fetch(self):
        h = w_bridge(ps={"Get-Item": str(600 * GIB), "Get-PSDrive": str(500 * GIB)})
        batch, fetches, singles = self.batched(h)
        ctx = h.f.ctx(env=W_ENV, powershell=batch, probe=lambda host, port: (host, port) in h.ports)
        ids = {"D-W1", "D-W3", "D-W5", "D-W6", "D-W9", "D-W11"}
        with mock.patch("stile.doctor_hosts.shutil.which", return_value="codex"):
            got = {r.id for r in doctor.run_checks(M, "windows", ctx, ids)}
        self.assertEqual(got, ids)
        self.assertEqual(len(fetches), 1)
        self.assertEqual(singles, [], "a query the checks make is missing from windows_queries")

    def test_scheduled_task_queries_join_the_batch(self):
        qs = doctor_hosts.windows_queries(M, "windows", W_ENV, {"D-U1"})
        self.assertEqual(len(qs), 2)
        self.assertTrue(all("Get-ScheduledTask" in q for q in qs))

    def test_a_failed_batch_falls_back_to_one_process_per_query(self):
        calls = []
        batch = doctor_hosts.PsBatch(lambda: ["a", "b"], lambda cmds: None, lambda c: calls.append(c) or c.upper())
        self.assertEqual((batch("a"), batch("b")), ("A", "B"))
        self.assertEqual(calls, ["a", "b"])

    def test_elevation_text_on_stderr_is_a_permission_error(self):
        batch = doctor_hosts.PsBatch(lambda: ["a"], lambda cmds: {"a": ("", "Access is denied", True)}, lambda c: "")
        with self.assertRaises(PermissionError):
            batch("a")

    def test_access_denied_text_on_a_query_that_did_not_fail_is_ignored(self):
        batch = doctor_hosts.PsBatch(lambda: ["a"], lambda cmds: {"a": ("data", "Access is denied", False)}, lambda c: "")
        self.assertEqual(batch("a"), "data")

    def test_a_timed_out_row_reruns_alone_and_the_rest_keep_their_batch_results(self):
        import base64
        cmds = ["a", "b", "c"]
        reply = base64.b64encode(json.dumps([{"out": "A", "err": "", "failed": False, "timeout": False},
                                             {"out": "", "err": "", "failed": False, "timeout": True},
                                             {"out": "C", "err": "", "failed": False, "timeout": False}]).encode()).decode()
        got = doctor_hosts.parse_ps_batch(cmds, reply)
        self.assertEqual(sorted(got), ["a", "c"])
        calls = []
        batch = doctor_hosts.PsBatch(lambda: cmds, lambda c: got, lambda c: calls.append(c) or "B")
        self.assertEqual([batch(c) for c in cmds], ["A", "B", "C"])
        self.assertEqual(calls, ["b"])
        self.assertEqual(batch.misses, ["b"])

    def test_script_gives_each_query_a_deadline_and_a_fresh_runspace(self):
        script = doctor_hosts.ps_batch_script(["x"])
        self.assertIn(f"WaitOne([int]$left)", script)
        self.assertIn(str(doctor_hosts.PS_QUERY_MS), script)
        self.assertIn("CreateRunspace()", script)
        self.assertNotIn("RunspacePool", script)

    def test_script_round_trip(self):
        import base64
        cmds = ["(Get-Item 'x').Length", "a \"quoted\" \u00e9"]
        script = doctor_hosts.ps_batch_script(cmds)
        self.assertNotIn("\n", script)
        b64 = script.split("FromBase64String('")[1].split("'")[0]
        self.assertEqual(json.loads(base64.b64decode(b64)), cmds)
        reply = base64.b64encode(json.dumps([{"out": "1\r\n", "err": ""}, {"out": "", "err": "e", "failed": True}]).encode()).decode()
        self.assertEqual(doctor_hosts.parse_ps_batch(cmds, reply), {cmds[0]: ("1\r\n", "", False), cmds[1]: ("", "e", True)})
        self.assertIsNone(doctor_hosts.parse_ps_batch(cmds, "not base64!"))
        self.assertIsNone(doctor_hosts.parse_ps_batch(cmds[:1], reply))

    def test_late_checks_run_last_but_report_in_place(self):
        order = []
        real = list(doctor.CHECKS)
        ctx = Fake().ctx()
        ctx = dataclasses.replace(ctx, late=frozenset({"D-W1"}))
        fns = [(i, s, (lambda m, p, c, i=i: order.append(i) or doctor._res(i, p, "ok", i))) for i, s, _ in real
               if i in ("D-W1", "D-W2", "D-W3")]
        with mock.patch.object(doctor, "CHECKS", fns):
            out = doctor.run_checks(M, "windows", ctx)
        self.assertEqual(order, ["D-W2", "D-W3", "D-W1"])
        self.assertEqual([r.id for r in out], ["D-W1", "D-W2", "D-W3"])

    def test_doctor_json_carries_a_timing_line(self):
        from stile import cli
        args = mock.Mock(only="D-W11", repo=None, local=True, placement="windows")
        with mock.patch.object(doctor, "default_ctx", return_value=Host(W_ENV).ctx()):
            out = doctor.cmd_doctor(M, "windows", args)
        self.assertIn("total_s", out["timing"])
        self.assertEqual(out["timing"]["misses"], 0)
        self.assertEqual([t["id"] for t in out["timing"]["slowest"]], ["D-W11"])


if __name__ == "__main__":
    unittest.main()
