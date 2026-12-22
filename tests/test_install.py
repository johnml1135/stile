"""stile install (spec 4.9 and 4.15): the file set per placement, idempotence, the state file, .wslconfig, the Codex
roots, the bridge unit and loop, and the cross-placement argv. Every external effect is faked."""
import dataclasses
import json
import ntpath
import os
import posixpath
import shutil
import subprocess
import tempfile
import tomllib
import unittest
import xml.etree.ElementTree as ET

from stile import followunits, install, skills, units
from stile.cli import build_parser
from stile.guard import state as guard_state
from stile import manifest
from tests.fixtures import data_manifests, validate
from stile.paths import Paths, paths_for
from tests.fixtures import posix_only

HERE = os.path.dirname(__file__)
with open(os.path.join(HERE, "data", "machine.toml"), "rb") as _f:
    M_TEXT = _f.read().decode("utf-8")
M = validate(tomllib.loads(M_TEXT), source="machine.toml", digest="8d41e0b2" + "0" * 56)
ON_NT = os.name == "nt"


def skill_files():
    """Every file `stile install` writes for the shipped skills, under Claude and Antigravity config dirs."""
    return {f"home/{d}/skills/{n}/{rel}" for d in (".claude", ".claude-personal", ".gemini/config")
            for n, fs in skills.shipped().items() for rel in [*fs, skills.MARKER]}


def wsl_paths(tmp: str) -> Paths:
    env = {"HOME": os.path.join(tmp, "home")}
    return paths_for("wsl", env, root=os.path.join(tmp, "root"))


def win_paths(tmp: str) -> Paths:
    env = {"USERPROFILE": os.path.join(tmp, "home"), "LOCALAPPDATA": os.path.join(tmp, "lad"),
           "APPDATA": os.path.join(tmp, "appdata")}
    return paths_for("windows", env, root=os.path.join(tmp, "root"))


class FakeRun:
    """Stands in for subprocess.run: records every argv, keeps a scheduled-task registry, never runs anything."""

    def __init__(self, stdout=""):
        self.calls = []
        self.task = False
        self.stdout = stdout
        self.enabled = set()
        self.fail = []  # argv prefixes that fail once
        self.userenv = {}
        self.not_found = set()  # units the manager reports LoadState=not-found for (it reads another home)
        self.at_enable = []  # (unit, file existed when enable ran) for each `enable`

    def __call__(self, argv, **kw):
        argv = list(argv)
        self.calls.append(argv)
        if argv[:2] == ["systemctl", "--user"]:
            argv = ["systemctl", *argv[2:]]  # the user manager answers like the system one
        rc = 0
        for f in list(self.fail):
            if argv[:len(f)] == f:
                self.fail.remove(f)
                return subprocess.CompletedProcess(argv, 1, "", "boom")
        if argv[:1] == ["systemctl"] and argv[1] in ("is-enabled", "is-active"):
            rc = 0 if argv[2] in self.enabled else 1
        if argv[:2] == ["systemctl", "show"] and argv[-1] in self.not_found:
            return subprocess.CompletedProcess(argv, 0, "not-found\n", "")
        if argv[:2] == ["systemctl", "enable"]:
            self.enabled.add(argv[-1])
        if argv[:2] == ["systemctl", "disable"]:
            self.enabled.discard(argv[-1])
        if argv[:1] == ["systemctl"] and argv[1] in ("list-unit-files", "list-units"):
            return subprocess.CompletedProcess(argv, 0, "".join(f"{u} enabled\n" for u in sorted(self.enabled) if "@" in u), "")
        if argv[:1] == ["powershell.exe"]:  # the user environment
            cmd = argv[-1]
            if cmd.startswith("[Environment]::GetEnvironmentVariable('"):
                return subprocess.CompletedProcess(argv, 0, self.userenv.get(cmd.split("'")[1], "") + "\n", "")
            if cmd.startswith("[Environment]::SetEnvironmentVariable('"):
                _, name, _, value, *_ = cmd.split("'")
                self.userenv[name] = value
                return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[:2] == ["schtasks", "/Query"]:
            rc = 0 if self.task else 1
        if argv[:2] == ["schtasks", "/Create"]:
            self.task = True
        return subprocess.CompletedProcess(argv, rc, self.stdout, "")

    def mutating(self):
        return [c for c in self.calls if (c[0] == "systemctl" and c[1] not in ("is-enabled", "is-active", "list-units", "list-unit-files", "show")
                                          and c[2:3] not in (["is-enabled"], ["is-active"], ["list-units"], ["list-unit-files"], ["show"]))
                or c[:2] == ["schtasks", "/Create"]
                or (c[:1] == ["powershell.exe"] and "SetEnvironmentVariable" in c[-1])]


def would_write(result, tmp):
    """The relative paths named by `write <path>` lines in the steps' details, normalised to /."""
    out = set()
    for step in result["steps"]:
        for line in step["detail"].splitlines():
            if line.startswith("write "):
                out.add(line[6:].split(" (mode")[0].replace("\\", "/").replace(tmp.replace("\\", "/") + "/", ""))
    return out


def files_under(root):
    return sorted(os.path.relpath(os.path.join(d, f), root).replace("\\", "/")
                  for d, _, fs in os.walk(root) for f in fs)


def ready(paths, m=None):
    """What a user install leaves behind: the home directory and the recorded machine digest (temp roots only)."""
    m = m or M
    os.makedirs(paths.state, exist_ok=True)
    with open(os.path.join(paths.state, install.RECORD), "w") as f:
        f.write(m.digest + "\n")


class TmpCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = os.path.realpath(self._tmp.name)
        self.run_ = FakeRun()


class EnableOnlyWhatWasWrittenTest(TmpCase):
    """The class of bug behind #112, #115 and #123: `enable` on a unit the manager cannot find."""

    def run_user(self, **kw):
        paths = wsl_paths(self.tmp)
        ready(paths)
        install.step_units_user(M, "wsl", False, paths, self.run_)
        return paths

    def test_every_enable_targets_a_file_that_exists_on_disk(self):
        paths = self.run_user()
        enables = [c[-1] for c in self.run_.calls if "enable" in c[:3]]
        self.assertIn("stile-agents-adopt.timer", enables)
        for name in enables:
            self.assertTrue(os.path.exists(os.path.join(paths.home, ".config", "systemd", "user", name)), name)

    def test_a_declared_unit_the_manager_does_not_load_is_never_enabled(self):
        declared = {u.name for u in install.builtin_units(M, "wsl", wsl_paths(self.tmp)) if u.placement == "wsl-user"}
        self.run_.not_found = set(declared)
        step = install.step_units_user(M, "wsl", False, (lambda p: (ready(p), p)[1])(wsl_paths(self.tmp)), self.run_)
        self.assertEqual([c for c in self.run_.calls if "enable" in c[:3]], [])
        self.assertIn("not enabling stile-agents-adopt.timer", step["detail"])

    def test_an_unwritten_file_is_never_enabled(self):
        paths = wsl_paths(self.tmp)
        ready(paths)
        real_put = install.put

        def drop_timer(outs, dry):
            outs = [o for o in outs if not o.path.endswith("stile-agents-adopt.timer")]
            return real_put(outs, dry)
        install.put = drop_timer
        try:
            step = install.step_units_user(M, "wsl", False, paths, self.run_)
        finally:
            install.put = real_put
        self.assertNotIn(["systemctl", "--user", "enable", "--now", "stile-agents-adopt.timer"], self.run_.calls)
        self.assertIn("not enabling stile-agents-adopt.timer", step["detail"])


class DryRunTest(TmpCase):
    @unittest.skipUnless(ON_NT, "the Windows placement's paths are Windows paths")
    def test_dry_run_file_set_windows_user(self):
        paths = win_paths(self.tmp)
        r = install.install(M, "windows", "user", dry=True, paths=paths, run=self.run_)
        self.assertEqual(files_under(self.tmp), [])
        self.assertEqual(would_write(r, self.tmp), {
            "lad/stile/state/guard/state.json", "lad/stile/bin/stile.cmd", "home/bin/stile.exe", "home/bin/stile.exe.stile", "home/bin/git.exe",
            "home/bin/git.exe.stile",
            "home/Documents/PowerShell/profile.ps1", "home/.claude/settings.json",
            "home/.claude-personal/settings.json", "home/.gemini/config/hooks.json",
            "home/.codex/AGENTS.md", "home/.codex/rules/default.rules",
            "home/.wslconfig", "lad/stile/state/stile-bridge.xml",
            "lad/stile/state/stile-heal.xml", "lad/stile/state/units.json"} | skill_files())
        self.assertEqual(self.run_.mutating(), [])  # the task query is read-only; no /Create in a dry run
        self.assertTrue(r["changed"])

    def test_dry_run_file_set_wsl_user(self):
        paths = wsl_paths(self.tmp)
        r = install.install(M, "wsl", "user", dry=True, paths=paths, run=self.run_)
        self.assertEqual(files_under(self.tmp), [])
        self.assertEqual(would_write(r, self.tmp), {
            "home/.local/state/stile/guard/state.json", "home/.local/state/stile/" + install.RECORD,
            "home/.local/share/stile/bin/stile",
            "home/.local/share/stile/bin/git-guard", "home/.local/share/stile/bin/pane-guard.sh", "home/.claude/settings.json",
            "home/.claude-personal/settings.json", "home/.gemini/config/hooks.json",
            "home/.codex/AGENTS.md", "home/.codex/rules/default.rules",
            "home/.codex/config.toml", "home/.config/systemd/user/stile-follow-main@.service",
            "home/.config/systemd/user/stile-agents.slice", "home/.config/systemd/user/stile-urgent.slice",
            "home/.config/systemd/user/stile-agents-adopt.service", "home/.config/systemd/user/stile-agents-adopt.timer",
        "home/.config/systemd/user/stile-normal.slice", "home/.config/systemd/user/stile-background.slice",
    "home/.config/systemd/user/stile-claude-update.service", "home/.config/systemd/user/stile-claude-update.timer",
    "home/.config/systemd/user/stile-worktree-cleanup.service", "home/.config/systemd/user/stile-worktree-cleanup.timer",
            "home/.local/state/stile/units.json"} | skill_files())
        self.assertEqual(self.run_.mutating(), [])

    def test_dry_run_file_set_wsl_system(self):
        paths = wsl_paths(self.tmp)
        ready(paths)
        r = install.install(M, "wsl", "system", dry=True, paths=paths, run=self.run_)
        self.assertEqual(files_under(self.tmp), ["home/.local/state/stile/" + install.RECORD])
        self.assertEqual(would_write(r, self.tmp), {
            "root/usr/local/bin/git", "root/usr/local/bin/stile", "root/etc/systemd/system/stile-bridge.service",
            "root/usr/local/sbin/wsl-cache-trim", "root/etc/default/wsl-cache-trim",
            "root/etc/systemd/system/wsl-cache-trim.service", "root/etc/systemd/system/wsl-cache-trim.timer",
            "root/etc/systemd/system/stile-heal.service", "root/etc/systemd/system/stile-heal.timer",
            "root/etc/systemd/system/stile-load.service", "root/etc/systemd/system/stile-load.timer",
            "root/etc/systemd/system/work-attach.service", "root/etc/stile/units.json"})
        self.assertEqual(self.run_.mutating(), [])  # no systemctl change in a dry run

    def test_work_attach_unit_is_generated_from_machine_toml(self):
        text = install.render_work_attach_unit(M)
        self.assertIn('--vhd "D:\\\\WSL\\\\work\\\\work.vhdx" --bare', text)  # systemd unescapes \\ to \
        self.assertIn("/dev/disk/by-label/work ", text)
        self.assertNotIn("@@", text)
        paths = wsl_paths(self.tmp)
        ready(paths)
        install.install(M, "wsl", "system", dry=False, paths=paths, run=self.run_)
        with open(os.path.join(paths.root, "etc/systemd/system/work-attach.service")) as f:
            self.assertEqual(f.read(), text)
        self.assertIn(["systemctl", "enable", "--now", "work-attach.service"], self.run_.mutating())

    def test_dry_run_shows_a_diff(self):
        paths = wsl_paths(self.tmp)
        ready(paths)
        r = install.install(M, "wsl", "system", dry=True, paths=paths, run=self.run_)
        detail = "\n".join(s["detail"] for s in r["steps"])
        self.assertIn("+OnUnitActiveSec=60s", detail)
        self.assertIn("+FLOOR_MB=6144", detail)


class SccacheEnvStepTest(TmpCase):
    """The Windows user environment gets this placement's sccache port, once."""

    def test_sets_then_is_idempotent_and_dry_run_writes_nothing(self):
        paths = win_paths(self.tmp)
        dry = install.step_sccache_env(M, "windows", True, paths, self.run_)
        self.assertTrue(dry["changed"])
        self.assertIn("SCCACHE_SERVER_PORT=4326", dry["detail"])
        self.assertEqual({}, self.run_.userenv)
        first = install.step_sccache_env(M, "windows", False, paths, self.run_)
        self.assertTrue(first["changed"])
        self.assertEqual({"SCCACHE_SERVER_PORT": "4326"}, self.run_.userenv)
        second = install.step_sccache_env(M, "windows", False, paths, self.run_)
        self.assertFalse(second["changed"])
        self.run_.userenv["SCCACHE_SERVER_PORT"] = "4226"  # drifted
        self.assertTrue(install.step_sccache_env(M, "windows", False, paths, self.run_)["changed"])
        self.assertEqual("4326", self.run_.userenv["SCCACHE_SERVER_PORT"])


    def test_cache_cap_is_set_beside_the_port(self):
        raw = tomllib.loads(M_TEXT)
        raw["placements"]["windows"]["build"] = {"caches": {"sccache": {"path": "H:\\sccache", "cap": "20G"}}}
        m = validate(raw, source="test", digest="a1b2c3d4" + "0" * 56)
        paths = win_paths(self.tmp)
        self.assertIn("SCCACHE_CACHE_SIZE=20G", install.step_sccache_env(m, "windows", True, paths, self.run_)["detail"])
        install.step_sccache_env(m, "windows", False, paths, self.run_)
        self.assertEqual({"SCCACHE_SERVER_PORT": "4326", "SCCACHE_DIR": "H:\\sccache", "SCCACHE_CACHE_SIZE": "20G"}, self.run_.userenv)
        self.assertFalse(install.step_sccache_env(m, "windows", False, paths, self.run_)["changed"])


class IdempotenceTest(TmpCase):
    def test_second_run_all_unchanged(self):
        paths = wsl_paths(self.tmp)
        os.makedirs(paths.home)
        first = install.install(M, "wsl", "all", dry=False, paths=paths, run=self.run_)
        self.assertTrue(first["changed"])
        self.assertTrue(all(s["changed"] for s in first["steps"] if s["id"] not in ("codex_roots", "sccache", "sccache_unit", "metrics", "follow_main_stop")))
        before = {f: os.path.getmtime(os.path.join(self.tmp, f)) for f in files_under(self.tmp)}
        calls = len(self.run_.mutating())
        second = install.install(M, "wsl", "all", dry=False, paths=paths, run=self.run_)
        self.assertEqual([(s["id"], s["changed"]) for s in second["steps"]],
                         [(s["id"], False) for s in second["steps"]])
        self.assertFalse(second["changed"])
        self.assertEqual(len(self.run_.mutating()), calls)  # nothing changed and the units are up: no systemctl change
        self.assertEqual({f: os.path.getmtime(os.path.join(self.tmp, f)) for f in files_under(self.tmp)}, before)
        self.assertIn(["systemctl", "enable", "--now", "stile-bridge.service"], self.run_.calls)
        self.assertIn(["systemctl", "enable", "--now", "wsl-cache-trim.timer"], self.run_.calls)
        self.assertIn(["systemctl", "enable", "--now", "stile-heal.timer"], self.run_.calls)
        self.assertIn(["systemctl", "enable", "--now", "stile-load.timer"], self.run_.calls)
        self.assertIn(["systemctl", "daemon-reload"], self.run_.calls)

    @unittest.skipUnless(ON_NT, "the Windows placement's paths are Windows paths")
    def test_second_run_all_unchanged_windows(self):
        paths = win_paths(self.tmp)
        install.install(M, "windows", "all", dry=False, paths=paths, run=self.run_)
        creates = [c for c in self.run_.calls if c[:2] == ["schtasks", "/Create"]]
        self.assertEqual(len(creates), 2)
        self.assertEqual([c[2:4] for c in creates], [["/TN", "\\stile\\bridge"], ["/TN", "\\stile\\heal"]])
        self.assertEqual(creates[0][4], "/XML")
        self.assertEqual(creates[0][6], "/F")
        second = install.install(M, "windows", "all", dry=False, paths=paths, run=self.run_)
        self.assertEqual([s["changed"] for s in second["steps"]], [False] * len(second["steps"]))
        self.assertEqual(len([c for c in self.run_.calls if c[:2] == ["schtasks", "/Create"]]), 2)

    def test_a_failed_enable_is_retried_by_the_next_run(self):
        paths = wsl_paths(self.tmp)
        ready(paths)
        self.run_.fail.append(["systemctl", "enable", "--now", "stile-bridge.service"])
        with self.assertRaises(Exception):
            install.install(M, "wsl", "system", dry=False, paths=paths, run=self.run_)
        self.assertTrue(os.path.exists(os.path.join(paths.root, "etc/systemd/system/stile-bridge.service")))
        before = len(self.run_.mutating())
        r = install.install(M, "wsl", "system", dry=False, paths=paths, run=self.run_)
        self.assertIn(["systemctl", "enable", "--now", "stile-bridge.service"], self.run_.mutating()[before:])
        self.assertTrue(next(s for s in r["steps"] if s["id"] == "units")["changed"])
        again = len(self.run_.mutating())
        r = install.install(M, "wsl", "system", dry=False, paths=paths, run=self.run_)
        self.assertEqual(len(self.run_.mutating()), again)
        self.assertFalse(r["changed"])

    def test_a_stopped_timer_is_enabled_although_its_files_are_current(self):
        paths = wsl_paths(self.tmp)
        ready(paths)
        install.install(M, "wsl", "system", dry=False, paths=paths, run=self.run_)
        self.run_.enabled.discard("wsl-cache-trim.timer")
        before = len(self.run_.mutating())
        r = install.install(M, "wsl", "system", dry=False, paths=paths, run=self.run_)
        self.assertIn(["systemctl", "enable", "--now", "wsl-cache-trim.timer"], self.run_.mutating()[before:])
        self.assertTrue(next(s for s in r["steps"] if s["id"] == "units")["changed"])

    def test_a_deleted_task_is_recreated_although_its_file_is_unchanged(self):
        paths = dataclasses.replace(wsl_paths(self.tmp), state=os.path.join(self.tmp, "st"))
        # the task units only need Windows-style paths for the XML; give them a native state dir
        paths = dataclasses.replace(paths, home="C:\\Users\\you", app="C:\\x\\app")
        install.step_units_user(M, "windows", False, paths, self.run_)
        self.run_.task = False
        r = install.step_units_user(M, "windows", False, paths, self.run_)
        self.assertTrue(r["changed"])
        self.assertEqual(len([c for c in self.run_.calls if c[:2] == ["schtasks", "/Create"]]), 3)  # both on the first run, then the deleted bridge (the FakeRun keeps one flag for both tasks)

    def test_state_json_created_warn_never_reset(self):
        paths = wsl_paths(self.tmp)
        install.install(M, "wsl", "user", dry=False, paths=paths, run=self.run_)
        s = guard_state.load(paths)
        self.assertEqual(s.mode, "warn")
        guard_state.update(paths, lambda st: (setattr(st, "mode", "block"), setattr(st, "agent_seconds", 1234.0)))
        r = install.install(M, "wsl", "user", dry=False, paths=paths, run=self.run_)
        s = guard_state.load(paths)
        self.assertEqual((s.mode, s.agent_seconds), ("block", 1234.0))
        step = next(x for x in r["steps"] if x["id"] == "state")
        self.assertFalse(step["changed"])

    def test_the_rules_block_follows_the_guard_mode(self):
        paths = wsl_paths(self.tmp)
        install.install(M, "wsl", "user", dry=False, paths=paths, run=self.run_)
        rules = os.path.join(paths.codex_home, "rules", "default.rules")
        with open(rules, encoding="utf-8") as f:
            self.assertNotIn("prefix_rule", f.read())  # warn mode: an empty block
        guard_state.update(paths, lambda st: setattr(st, "mode", "block"))
        install.install(M, "wsl", "user", dry=False, paths=paths, run=self.run_)
        with open(rules, encoding="utf-8") as f:
            self.assertIn("prefix_rule", f.read())

    def test_claude_settings_keep_foreign_groups(self):
        paths = wsl_paths(self.tmp)
        os.makedirs(os.path.dirname(paths.claude_settings[0]))
        with open(paths.claude_settings[0], "w", encoding="utf-8") as f:
            json.dump({"model": "x", "hooks": {"PreToolUse": [{"matcher": "Edit", "hooks": [
                {"type": "command", "command": "other-tool"}]}]}}, f)
        install.install(M, "wsl", "user", dry=False, paths=paths, run=self.run_)
        with open(paths.claude_settings[0], encoding="utf-8") as f:
            doc = json.load(f)
        self.assertEqual(doc["model"], "x")
        cmds = [h["command"] for g in doc["hooks"]["PreToolUse"] for h in g["hooks"]]
        self.assertEqual(cmds, ["other-tool", "/usr/local/bin/stile hook pre-tool-use"])
        self.assertTrue(os.path.exists(paths.claude_settings[0] + ".stile-bak"))

    def test_agy_hooks_keep_foreign_bundles(self):
        paths = wsl_paths(self.tmp)
        os.makedirs(os.path.dirname(paths.agy_hooks))
        with open(paths.agy_hooks, "w", encoding="utf-8") as f:
            json.dump({"herdr": {"PreInvocation": [{"type": "command", "command": "herdr-state", "timeout": 10}]},
                       "herdr-inbox": {"Stop": [{"type": "command", "command": "inbox", "timeout": 10}]}}, f)
        install.install(M, "wsl", "user", dry=False, paths=paths, run=self.run_)
        with open(paths.agy_hooks, encoding="utf-8") as f:
            doc = json.load(f)
        self.assertIn("herdr", doc)
        self.assertIn("herdr-inbox", doc)
        self.assertEqual(doc["stile"]["PreToolUse"][0]["matcher"], "run_command")
        self.assertEqual(doc["stile"]["PreToolUse"][0]["hooks"][0]["command"],
                         "/usr/local/bin/stile hook pre-tool-use --format agy")
        self.assertTrue(os.path.exists(paths.agy_hooks + ".stile-bak"))


@unittest.skipIf(ON_NT, "POSIX modes and symlinks")
class PutTest(TmpCase):
    def test_a_0600_file_stays_0600_and_is_backed_up_once(self):
        path = os.path.join(self.tmp, "config.toml")
        with open(path, "w") as f:
            f.write("old\n")
        os.chmod(path, 0o600)
        install.put([install.Out(path, "new\n", backup=True)], False)
        self.assertEqual(oct(os.stat(path).st_mode & 0o777), "0o600")
        with open(path) as f:
            self.assertEqual(f.read(), "new\n")
        with open(path + ".stile-bak") as f:
            self.assertEqual(f.read(), "old\n")
        self.assertEqual(oct(os.stat(path + ".stile-bak").st_mode & 0o777), "0o600")
        install.put([install.Out(path, "newer\n", backup=True)], False)
        with open(path + ".stile-bak") as f:
            self.assertEqual(f.read(), "old\n")  # one backup, taken before the first change

    def test_a_symlinked_target_is_written_through_and_the_link_stays(self):
        real = os.path.join(self.tmp, "dotfiles", "wslconfig")
        os.makedirs(os.path.dirname(real))
        with open(real, "w") as f:
            f.write("old\n")
        link = os.path.join(self.tmp, ".wslconfig")
        os.symlink(real, link)
        install.put([install.Out(link, "new\n", backup=True)], False)
        self.assertTrue(os.path.islink(link))
        self.assertEqual(os.path.realpath(link), os.path.realpath(real))
        with open(real) as f:
            self.assertEqual(f.read(), "new\n")
        self.assertTrue(os.path.exists(real + ".stile-bak"))
        self.assertFalse(os.path.exists(link + ".stile-bak") and not os.path.islink(link))
        self.assertEqual([f for f in os.listdir(self.tmp) if "stile-tmp" in f], [])

    def test_a_requested_mode_still_applies_to_a_new_file(self):
        path = os.path.join(self.tmp, "x", "launcher")
        install.put([install.Out(path, "#!/bin/sh\n", mode=0o755)], False)
        self.assertEqual(oct(os.stat(path).st_mode & 0o777), "0o755")

    def test_the_codex_config_step_keeps_mode_and_backs_up(self):
        paths = wsl_paths(self.tmp)
        os.makedirs(paths.codex_home)
        cfg = os.path.join(paths.codex_home, "config.toml")
        with open(cfg, "w") as f:
            f.write(HERDR_CONFIG)
        os.chmod(cfg, 0o600)
        install.step_codex_roots(M, "wsl", False, paths, self.run_)
        self.assertEqual(oct(os.stat(cfg).st_mode & 0o777), "0o600")
        with open(cfg + ".stile-bak") as f:
            self.assertEqual(f.read(), HERDR_CONFIG)

    def test_dry_run_over_an_existing_file_shows_a_diff_and_leaves_it(self):
        paths = wsl_paths(self.tmp)
        os.makedirs(paths.codex_home)
        cfg = os.path.join(paths.codex_home, "config.toml")
        with open(cfg, "w") as f:
            f.write(HERDR_CONFIG)
        r = install.step_codex_roots(M, "wsl", True, paths, self.run_)
        self.assertIn("-# BEGIN Herdr development folder defaults", r["detail"])
        self.assertIn("+# BEGIN stile workspace roots", r["detail"])
        with open(cfg) as f:
            self.assertEqual(f.read(), HERDR_CONFIG)
        self.assertFalse(os.path.exists(cfg + ".stile-bak"))


class WindowsAppCurrentTest(TmpCase):
    def test_the_w_shim_and_pwsh_block_name_the_current_junction(self):
        from stile.guard import gen_shim
        app = ntpath.join("C:", ntpath.sep + "L", "stile", "app")
        live = app + ntpath.sep + "current"
        paths = dataclasses.replace(wsl_paths(self.tmp), app=app)
        self.assertEqual(gen_shim.live_app("windows", paths), live)
        self.assertEqual(gen_shim.live_app("wsl", paths), app + "/current")
        self.assertIn("APP='C:/L/stile/app/current'", gen_shim.render_sh(M, "windows", paths))
        self.assertIn(live, gen_shim.render_pwsh_block(M, paths))
        self.assertIn(live, install.render_bridge_xml(M, paths))

    def test_the_bridge_xml_leaves_no_placeholder(self):
        paths = dataclasses.replace(wsl_paths(self.tmp), home="C:\\Users\\you", app="C:\\L\\app")
        text = install.render_bridge_xml(M, paths)
        self.assertNotIn("@@", text)
        self.assertIn("read-only git daemon for D:/repos on 127.0.0.1:9418", text)


class BomTest(TmpCase):
    BOM = b"\xef\xbb\xbf"

    def test_wslconfig_keeps_an_existing_bom_and_adds_none(self):
        path = os.path.join(self.tmp, ".wslconfig")
        paths = dataclasses.replace(wsl_paths(self.tmp), wslconfig=path)
        with open(path, "wb") as f:
            f.write(self.BOM + "[wsl2]\nmemory=8GB\n".encode())
        install.step_wslconfig(M, "windows", False, paths, self.run_)
        with open(path, "rb") as f:
            raw = f.read()
        self.assertTrue(raw.startswith(self.BOM))
        self.assertFalse(raw[3:].startswith(self.BOM))
        self.assertIn(b"networkingMode=mirrored", raw)
        os.remove(path)
        install.step_wslconfig(M, "windows", False, paths, self.run_)
        with open(path, "rb") as f:
            self.assertFalse(f.read().startswith(self.BOM))

    def test_pwsh_profile_keeps_an_existing_bom_like_gen_shim(self):
        profile = os.path.join(self.tmp, "profile.ps1")
        paths = dataclasses.replace(wsl_paths(self.tmp), pwsh_profile=profile)
        with open(profile, "wb") as f:
            f.write(self.BOM + "Write-Host 'h\u00e9'\n".encode())
        install.step_pwsh(M, "windows", False, paths, self.run_)
        with open(profile, "rb") as f:
            raw = f.read()
        self.assertTrue(raw.startswith(self.BOM))
        self.assertFalse(raw[3:].startswith(self.BOM))
        self.assertIn("function git".encode(), raw)
        self.assertFalse(install.step_pwsh(M, "windows", False, paths, self.run_)["changed"])
        os.remove(profile)
        install.step_pwsh(M, "windows", False, paths, self.run_)
        with open(profile, "rb") as f:
            self.assertFalse(f.read().startswith(self.BOM))


class WslconfigTest(TmpCase):
    def test_ini_set_preserves_comments_order_and_endings(self):
        text = "# my wsl\r\n[wsl2]\r\nmemory=20GB ; keep\r\nnetworkingMode=NAT\r\nsparseVhd=false\r\n\r\n" \
               "[experimental]\r\n# note\r\nautoMemoryReclaim=dropcache\r\n"
        out = install.ini_set(text, "wsl2", "networkingMode", "mirrored")
        out = install.ini_set(out, "experimental", "autoMemoryReclaim", "disabled")
        self.assertEqual(out, text.replace("NAT", "mirrored").replace("dropcache", "disabled"))

    def test_ini_set_keeps_an_inline_comment(self):
        self.assertEqual(install.ini_set("[wsl2]\nnetworkingMode=NAT  # why\n", "wsl2", "networkingMode", "mirrored"),
                         "[wsl2]\nnetworkingMode=mirrored  # why\n")

    def test_ini_set_adds_missing_keys_and_sections(self):
        out = install.ini_set("[wsl2]\nmemory=8GB\n\n[user]\nx=1\n", "wsl2", "networkingMode", "mirrored")
        self.assertEqual(out, "[wsl2]\nmemory=8GB\nnetworkingMode=mirrored\n\n[user]\nx=1\n")
        out = install.ini_set("[wsl2]\nmemory=8GB\n", "experimental", "autoMemoryReclaim", "disabled")
        self.assertEqual(out, "[wsl2]\nmemory=8GB\n\n[experimental]\nautoMemoryReclaim=disabled\n")
        self.assertEqual(install.ini_set("", "wsl2", "k", "v"), "[wsl2]\nk=v\n")
        self.assertEqual(install.ini_set("[WSL2]\nNETWORKINGMODE = nat\n", "wsl2", "networkingMode", "mirrored"),
                         "[WSL2]\nnetworkingMode=mirrored\n")

    def test_wslconfig_sets_mirrored_and_reclaim_disabled_keeps_rest(self):
        path = os.path.join(self.tmp, ".wslconfig")
        original = "# tuned by hand\n[wsl2]\nmemory=24GB\nswap=0\nprocessors=12\nsparseVhd=false\n"
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(original)
        paths = dataclasses.replace(wsl_paths(self.tmp), wslconfig=path)
        r = install.step_wslconfig(M, "windows", False, paths, self.run_)
        self.assertTrue(r["changed"])
        with open(path, encoding="utf-8") as f:
            got = f.read()
        self.assertEqual(got, "# tuned by hand\n[wsl2]\nmemory=24GB\nswap=0\nprocessors=12\nsparseVhd=false\n"
                              "networkingMode=mirrored\n\n[experimental]\nautoMemoryReclaim=disabled\n")
        self.assertFalse(install.step_wslconfig(M, "windows", False, paths, self.run_)["changed"])
        self.assertEqual(self.run_.calls, [])  # it never runs wsl --shutdown

    def test_wslconfig_dry_run_writes_nothing(self):
        path = os.path.join(self.tmp, ".wslconfig")
        paths = dataclasses.replace(wsl_paths(self.tmp), wslconfig=path)
        r = install.step_wslconfig(M, "windows", True, paths, self.run_)
        self.assertTrue(r["changed"])
        self.assertFalse(os.path.exists(path))


HERDR_CONFIG = '''model = "x"
default_permissions = "herdr-development"

[projects."/home/you/work/example-app"]
trust_level = "trusted"

# BEGIN Herdr development folder defaults
[permissions.herdr-development]
description = "Repository/worktree, Git metadata and build-cache access for development."
extends = ":workspace"

[permissions.herdr-development.workspace_roots]
"/mnt/d/repos" = true
"/home/you/work" = true

[permissions.herdr-development.filesystem]
"/home/you/.cache" = "write"
"/home/you/.nuget" = "write"
"/mnt/d/repos/example-app/.git" = "write"

[permissions.herdr-development.filesystem.":workspace_roots"]
".git" = "write"

[notice]
hide_rate_limit_model_nudge = true
# END Herdr development folder defaults

[projects."/mnt/d/repos/example-app"]
trust_level = "trusted"
'''


class CodexRootsTest(TmpCase):
    def test_codex_roots_block_replaces_herdr_block_keeps_cache_grants(self):
        out = install.codex_roots_block(HERDR_CONFIG, "/home/you/work", "/home/you")
        self.assertNotIn("Herdr development folder defaults", out)
        self.assertIn("# BEGIN stile workspace roots\n", out)
        self.assertIn("# END stile workspace roots\n", out)
        doc = tomllib.loads(out)
        perm = doc["permissions"]["herdr-development"]
        self.assertEqual(perm["workspace_roots"], {"/home/you/work": True})
        self.assertEqual(perm["filesystem"]["/home/you/.cache"], "write")
        self.assertEqual(perm["filesystem"]["/home/you/.nuget"], "write")
        self.assertNotIn("/mnt/d/repos/example-app/.git", perm["filesystem"])  # W's clones are no longer reachable
        self.assertEqual(perm["filesystem"][":workspace_roots"], {".git": "write"})
        self.assertTrue(doc["notice"]["hide_rate_limit_model_nudge"])
        self.assertEqual(doc["default_permissions"], "herdr-development")
        # everything outside the block is untouched, in place
        self.assertTrue(out.startswith(HERDR_CONFIG.split("# BEGIN Herdr")[0]))
        self.assertTrue(out.rstrip("\n").endswith(install.STILE_END))
        self.assertNotIn('[projects."/mnt/', out)  # trust for the Windows drive is dropped (D-L10)
        self.assertEqual(install.codex_roots_block(out, "/home/you/work", "/home/you"), out)  # idempotent

    def test_a_second_root_after_a_blank_line_is_dropped_too(self):
        cfg = HERDR_CONFIG.replace('"/mnt/d/repos" = true\n', '"/mnt/d/repos" = true\n\n# note\n"/mnt/c/x" = true\n')
        doc = tomllib.loads(install.codex_roots_block(cfg, "/home/you/work", "/home/you"))
        self.assertEqual(doc["permissions"]["herdr-development"]["workspace_roots"], {"/home/you/work": True})

    def test_trust_for_mnt_projects_is_dropped(self):
        cfg = ('[projects."/home/you/work/example-app"]\ntrust_level = "trusted"\n\n'
               '[projects."/mnt/d/repos/example-app"]\ntrust_level = "trusted"\n\n'
               '# kept comment\n[projects."/mnt/c/x"]\ntrust_level = "trusted"\n[features]\nhooks = true\n')
        out = install.codex_roots_block(cfg, "/home/you/work", "/home/you")
        doc = tomllib.loads(out)
        self.assertEqual(list(doc["projects"]), ["/home/you/work/example-app"])
        self.assertEqual(doc["features"], {"hooks": True})
        self.assertIn("# kept comment", out)
        self.assertEqual(install.codex_roots_block(out, "/home/you/work", "/home/you"), out)

    def test_a_missing_or_blockless_config_gets_a_fresh_block(self):
        for old in ("", 'model = "x"\n'):
            out = install.codex_roots_block(old, "/home/you/work", "/home/you")
            doc = tomllib.loads(out)
            self.assertEqual(doc["permissions"]["stile-development"]["workspace_roots"], {"/home/you/work": True})
            self.assertEqual(install.codex_roots_block(out, "/home/you/work", "/home/you"), out)

    def test_step_codex_roots_writes_the_file_once(self):
        paths = wsl_paths(self.tmp)
        os.makedirs(paths.codex_home)
        cfg = os.path.join(paths.codex_home, "config.toml")
        with open(cfg, "w", encoding="utf-8", newline="") as f:
            f.write(HERDR_CONFIG)
        self.assertTrue(install.step_codex_roots(M, "wsl", False, paths, self.run_)["changed"])
        self.assertFalse(install.step_codex_roots(M, "wsl", False, paths, self.run_)["changed"])
        with open(cfg, encoding="utf-8") as f:
            self.assertNotIn("Herdr", f.read())


class BridgeTest(TmpCase):
    EXEC = ("ExecStart=/usr/bin/git daemon --base-path=/home/you/work --export-all --reuseaddr --listen=127.0.0.1 "
            "--port=9419 \\\n  --disable=receive-pack --disable=upload-archive --forbid-override=receive-pack "
            "--max-connections=32 --timeout=60 --init-timeout=10\n")

    def test_bridge_unit_text(self):
        unit = install.render_bridge_unit(M)
        self.assertIn(self.EXEC, unit)
        self.assertIn("User=you\n", unit)
        self.assertIn("Restart=always\nRestartSec=5\nNice=5\n", unit)
        self.assertIn("WantedBy=multi-user.target", unit)
        self.assertIn("127.0.0.1:9419", unit.splitlines()[1])

    def test_bridge_task_xml(self):
        paths = dataclasses.replace(wsl_paths(self.tmp), home="C:\\Users\\you", app="C:\\Users\\you\\AppData\\Local\\stile\\app")
        text = install.render_bridge_xml(M, paths)
        root = ET.fromstring(install.Out("task.xml", text, enc="utf-16").data)
        ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
        self.assertIsNotNone(root.find("t:Triggers/t:LogonTrigger", ns))
        self.assertEqual(root.find("t:Settings/t:RestartOnFailure/t:Interval", ns).text, "PT1M")
        self.assertEqual(root.find("t:Settings/t:RestartOnFailure/t:Count", ns).text, "999")
        self.assertEqual(root.find("t:Principals/t:Principal/t:LogonType", ns).text, "InteractiveToken")
        self.assertEqual(root.find("t:Actions/t:Exec/t:Command", ns).text,
                         "C:\\Users\\you\\AppData\\Local\\Programs\\Python\\Python313\\pythonw.exe")
        self.assertEqual(root.find("t:Actions/t:Exec/t:Arguments", ns).text,
                         install.task_arguments(paths.app + "\\current", "bridge-serve"))
        self.assertEqual(root.find("t:Actions/t:Exec/t:WorkingDirectory", ns).text, paths.app + "\\current")
        data = install.Out("task.xml", text, enc="utf-16").data
        self.assertEqual(data[:2], b"\xff\xfe")
        self.assertIn('<?xml version="1.0" encoding="UTF-16"?>\r\n'.encode("utf-16-le"), data)
        self.assertNotIn("Password", text)

    def test_daemon_argv_is_read_only_and_loopback(self):
        argv = install.daemon_argv(M, "windows")
        self.assertEqual(argv[:2], [M.placements["windows"].git, "daemon"])
        for flag in ("--base-path=D:/repos", "--port=9418", "--listen=127.0.0.1", "--disable=receive-pack",
                     "--disable=upload-archive", "--forbid-override=receive-pack", "--export-all", "--reuseaddr"):
            self.assertIn(flag, argv)
        self.assertIn("--port=9419", install.daemon_argv(M, "wsl"))

    def test_bridge_serve_restarts_after_exit(self):
        paths = dataclasses.replace(wsl_paths(self.tmp), state=os.path.join(self.tmp, "state"))
        started, sleeps = [], []

        class Proc:
            def __init__(self, argv, **kw):
                started.append((argv, kw))

            def wait(self):
                return 7

        install.bridge_serve(M, paths, popen=Proc, sleep=sleeps.append, max_restarts=2)
        self.assertEqual(len(started), 3)
        self.assertEqual(sleeps, [5, 5])
        self.assertEqual(started[0][0], install.daemon_argv(M, "windows"))
        self.assertEqual(started[0][1]["creationflags"], 0x08000000)
        with open(os.path.join(paths.state, "bridge.log"), encoding="utf-8") as f:
            log = f.read()
        self.assertEqual(log.count("git daemon exited with 7"), 3)
        self.assertEqual(log.count("restarting in 5 s"), 2)
        self.assertEqual(log.count(" start "), 3)


class LauncherTest(TmpCase):
    def test_static_stile_execs_python_with_the_arguments_untouched(self):
        text = install.render_static_stile(M, wsl_paths(self.tmp))
        self.assertIn('exec ', text)
        self.assertTrue(text.rstrip().endswith('-P -m stile "$@"'))
        self.assertNotIn("eval", text)
        self.assertNotIn("sh -c", text)
        self.assertIn(".local/share/stile/bin/stile", text)  # what doctor D-L4 looks for
        self.assertIn('[ -x "$U" ] && exec "$U" "$@"', text)  # the user copy first, as 4.1 says
        self.assertIn("HOME=", text)

    def test_installed_launchers_are_the_repo_bin_files_byte_for_byte(self):
        bins = os.path.join(HERE, "..", "bin")
        with open(os.path.join(bins, "stile"), "rb") as f:
            sh = f.read()
        with open(os.path.join(bins, "stile.cmd"), "rb") as f:
            cmd = f.read()
        for p, paths in (("windows", win_paths(self.tmp)), ("wsl", wsl_paths(self.tmp))):
            self.assertEqual(install.Out("x", install.render_sh_launcher(M, p, paths)).data, sh)
        self.assertEqual(install.Out("x", install.render_stile_cmd(M, win_paths(self.tmp))).data, cmd)
        # and a real install writes them, so setup's copy and install's write are one set of bytes
        if ON_NT:  # the W step writes through ntpath, so it only runs where those are real paths
            wp = win_paths(self.tmp)
            install.step_launcher(M, "windows", False, wp)
            with open(os.path.join(wp.bin, "stile.cmd"), "rb") as f:
                self.assertEqual(f.read(), cmd)
            self.assertTrue(os.path.exists(os.path.join(wp.git_bash_bin, "stile.exe")))  # Git Bash gets the native exe
        lp = wsl_paths(self.tmp)
        install.step_launcher(M, "wsl", False, lp)
        with open(os.path.join(lp.bin, "stile"), "rb") as f:
            self.assertEqual(f.read(), sh)
        self.assertFalse(install.step_launcher(M, "wsl", False, lp)["changed"])  # a second run changes nothing

    @unittest.skipUnless(shutil.which("sh") and os.name != "nt" and os.uname().sysname == "Linux", "needs sh on Linux")
    def test_arguments_reach_python_untouched(self):
        fake = os.path.join(self.tmp, "py")
        with open(fake, "w", newline="\n") as f:
            f.write('#!/bin/sh\nfor a in "$@"; do printf "[%s]" "$a"; done\n')
        os.chmod(fake, 0o755)
        env = {**os.environ, "STILE_PYTHON": fake}
        launcher = os.path.join(self.tmp, "stile")
        with open(launcher, "w", newline="\n") as f:
            f.write(install.render_static_stile(M, wsl_paths(self.tmp)).replace(
                "/usr/bin/python3", fake))
        os.chmod(launcher, 0o755)
        evil = ["a b", "$(touch pwned)", "x;y", "`id`", "-c", "it's", "", "*"]
        want = "[-P][-m][stile]" + "".join(f"[{a}]" for a in evil)
        os.makedirs(os.path.join(wsl_paths(self.tmp).app, "current", "stile"))  # the app copy the fallback needs
        # no user copy yet: the static file execs python itself
        out = subprocess.run([launcher, *evil], capture_output=True, text=True, cwd=self.tmp, env=env).stdout
        self.assertEqual(out, want)
        # with the user copy installed: static -> user launcher -> python, still untouched
        user = os.path.join(wsl_paths(self.tmp).bin, "stile")
        os.makedirs(os.path.dirname(user))
        with open(user, "w", newline="\n") as f:
            f.write(install.render_sh_launcher(M, "wsl", wsl_paths(self.tmp)))
        os.chmod(user, 0o755)
        out = subprocess.run([launcher, *evil], capture_output=True, text=True, cwd=self.tmp, env=env).stdout
        self.assertEqual(out, want)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "pwned")))

    def test_stile_cmd_and_static_git(self):
        cmd = install.render_stile_cmd(M, win_paths(self.tmp))
        self.assertIn('set "PYTHONPATH=%LOCALAPPDATA%\\stile\\app\\current"', cmd)
        self.assertIn('-P -m stile %*', cmd)
        git = install.render_static_git(M, wsl_paths(self.tmp))
        self.assertIn("git-guard", git)
        self.assertIn("exec /usr/bin/git", git)  # what doctor D-L4 looks for


class PlacementTest(TmpCase):
    def stub(self, log):
        def local(m, p, scope, *, dry, paths, run):
            log.append((p, scope, dry))
            return {"placement": p, "scope": scope, "steps": [], "changed": True}
        return local

    def test_placement_both_runs_other_with_exact_argv(self):
        bin_ = "/home/you/.local/share/stile/bin/stile"
        # from W: local user, then root --system and user on L through wsl.exe
        remote = {"ok": True, "placement": "wsl", "stile": "x", "dry_run": False, "changed": True, "placements": [
            {"placement": "wsl", "scope": "system", "steps": [{"id": "reclaim", "changed": True, "detail": "d"}],
             "changed": True}]}
        log, run = [], FakeRun(json.dumps(remote))
        res = install.install_placements(M, "windows", "both", "all", dry=False, paths=None, run=run, root=False,
                                         local=self.stub(log))
        self.assertEqual(log, [("windows", "user", False), ("windows", "system", False)])  # W system has no steps
        self.assertEqual(run.calls, [  # user before system: --system refuses until the user install recorded the file
            ["wsl.exe", "-d", "Ubuntu", "--exec", bin_, "install", "--placement", "wsl", "--user", "--json"],
            ["wsl.exe", "-d", "Ubuntu", "-u", "root", "--exec", bin_, "install", "--placement", "wsl", "--system", "--json"]])
        self.assertTrue(res["changed"])
        self.assertEqual([s["id"] for r in res["placements"][1:] for s in r["steps"]], ["reclaim", "reclaim"])
        # from L (not root): local user, root --system through /mnt/c/Windows/System32/wsl.exe, then W --user
        log, run = [], FakeRun('{"ok": true, "steps": [], "changed": false}')
        install.install_placements(M, "wsl", "both", "all", dry=True, paths=None, run=run, root=False,
                                   local=self.stub(log))
        self.assertEqual(log, [("wsl", "user", True)])
        win_py = "/mnt/c/Users/you/AppData/Local/Programs/Python/Python313/python.exe"
        self.assertEqual(run.calls[0], ["/mnt/c/Windows/System32/wsl.exe", "-d", "Ubuntu", "-u", "root", "--exec", bin_,
                                        "install", "--placement", "wsl", "--system", "--json", "--dry-run"])
        self.assertEqual(run.calls[1][0], win_py)
        self.assertEqual(run.calls[1][1], "-c")
        self.assertEqual(run.calls[1][3:], ["install", "--placement", "windows", "--user", "--json", "--dry-run"])
        self.assertEqual(len(run.calls), 2)

    def test_root_on_l_runs_system_locally(self):
        log, run = [], FakeRun('{"steps": []}')
        install.install_placements(M, "wsl", "wsl", "all", dry=False, paths=None, run=run, root=True,
                                   local=self.stub(log))
        self.assertEqual(log, [("wsl", "user", False), ("wsl", "system", False)])
        self.assertEqual(run.calls, [])

    def test_a_failing_remote_step_raises(self):
        class Bad(FakeRun):
            def __call__(self, argv, **kw):
                r = super().__call__(argv, **kw)
                r.returncode = 3
                return r
        with self.assertRaises(Exception):
            install.install_placements(M, "windows", "wsl", "user", dry=False, paths=None, run=Bad(), root=False,
                                       local=self.stub([]))

    def test_cli_parses_install_and_the_hidden_bridge_serve(self):
        args = build_parser().parse_args(["install", "--system", "--dry-run", "--placement", "both"])
        self.assertEqual((args.scope, args.dry_run, args.placement, args._cmd), ("system", True, "both", "install"))
        self.assertEqual(build_parser().parse_args(["install"]).scope, None)
        self.assertEqual(build_parser().parse_args(["bridge-serve"])._cmd, "bridge-serve")
        self.assertNotIn("bridge-serve", build_parser().format_help())


if __name__ == "__main__":
    unittest.main()


class SccacheStepTest(TmpCase):
    """step_sccache downloads the musl tarball, checks the published sha256 and installs idempotently."""

    def setUp(self):
        super().setUp()
        import hashlib, io, tarfile
        asset = install.sccache_asset()
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as t:
            body = b"#!/bin/sh\necho 'sccache 0.20.1'\n"
            ti = tarfile.TarInfo(f"{asset}/sccache")
            ti.size = len(body)
            ti.mode = 0o755
            t.addfile(ti, io.BytesIO(body))
        self.tgz = buf.getvalue()
        self.sha = hashlib.sha256(self.tgz).hexdigest()
        self.paths = dataclasses.replace(wsl_paths(self.tmp), root="/")
        self.dest = os.path.join(self.paths.home, ".local", "bin", "sccache")
        self.calls = []

    def fake_run(self, argv, **kw):
        argv = list(argv)
        self.calls.append(argv)
        if argv[0] == "curl" and "-o" in argv:
            with open(argv[argv.index("-o") + 1], "wb") as f:
                f.write(self.tgz)
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[0] == "curl":
            return subprocess.CompletedProcess(argv, 0, self.sha + "  x\n", "")
        return subprocess.run(argv, **kw)  # the installed stub

    @posix_only
    def test_installs_once(self):
        first = install.step_sccache(M, "wsl", False, self.paths, self.fake_run)
        self.assertTrue(first["changed"])
        self.assertTrue(os.access(self.dest, os.X_OK))
        n = len(self.calls)
        second = install.step_sccache(M, "wsl", False, self.paths, self.fake_run)
        self.assertFalse(second["changed"])
        self.assertEqual(self.calls[n:], [[self.dest, "--version"]])

    def test_dry_run_writes_nothing(self):
        self.assertTrue(install.step_sccache(M, "wsl", True, self.paths, self.fake_run)["changed"])
        self.assertFalse(os.path.exists(self.dest))

    def test_bad_checksum_refuses(self):
        self.sha = "0" * 64
        with self.assertRaises(install.StileError):
            install.step_sccache(M, "wsl", False, self.paths, self.fake_run)
        self.assertFalse(os.path.exists(self.dest))


class FollowMainStepTest(TmpCase):
    UNIT = "stile-follow-main@example-app.service"

    def user(self, machine=M, dry=False):
        for r in M.repos:  # the manifests were read from origin/main (an unread one keeps its unit, see test_manifest)
            manifest.write_cache(wsl_paths(self.tmp).state, r.name, (data_manifests().get(r.name, "") if machine is M else ""), "a" * 40)
        r = install.install(machine, "wsl", "user", dry=dry, paths=wsl_paths(self.tmp), run=self.run_)
        return next(s for s in r["steps"] if s["id"] == "follow_main")

    def without_follow(self):
        repos = tuple(dataclasses.replace(r, follow_main=None) for r in M.repos)
        return dataclasses.replace(M, repos=repos)

    def test_one_instance_list_serves_the_template_the_stop_step_and_the_start_step(self):
        """The seed comes only from the manifest: the repos it declares are the units' instances, in every step."""
        seeded = {r.name for r in M.repos if r.follow_main is not None}
        self.assertEqual(seeded, {r.name for r in followunits.wanted(M, "wsl")})
        paths = wsl_paths(self.tmp)
        names = {u.name for u in install.builtin_units(M, "wsl", paths)}
        self.assertIn("stile-follow-main@.service", names)
        self.run_.enabled.add(self.UNIT)
        for stop_only in (True, False):  # a declared instance is never stopped, by either step
            install.step_follow_main(M, "wsl", False, paths, self.run_, stop_only=stop_only)
        self.assertNotIn(["systemctl", "--user", "disable", "--now", self.UNIT], self.run_.calls)
        bare = self.without_follow()  # the manifest declares no seed: no template, and the instance goes
        self.assertEqual(set(), {r.name for r in followunits.wanted(bare, "wsl")})
        self.assertNotIn("stile-follow-main@.service", {u.name for u in install.builtin_units(bare, "wsl", paths)})

    def test_units_that_run_tools_from_the_home_bin_can_find_them(self):
        """The units' own PATH (the systemd manager's has no ~/.local/bin): gh for the cleanup sweep, the notify command for heal."""
        paths = wsl_paths(self.tmp)
        home = paths.home
        bindir = os.path.join(home, ".local", "bin")
        os.makedirs(bindir)
        for tool in ("gh", "uv", "herdr-x"):
            with open(os.path.join(bindir, tool), "w") as f:
                f.write("#!/bin/sh\n")
            os.chmod(os.path.join(bindir, tool), 0o755)
        by_name = {u.name: u.text for u in install.builtin_units(M, "wsl", paths)}
        for name, tool in (("stile-worktree-cleanup.service", "gh"), ("stile-heal.service", "herdr-x"),
                           ("stile-heal.service", "uv"), ("stile-heal.service", "gh"), ("stile-follow-main@.service", "gh")):
            (line,) = [x for x in by_name[name].splitlines() if x.startswith("Environment=PATH=")]
            unit_path = line[len("Environment=PATH="):]
            if name == "stile-heal.service":  # a system unit: %h would be root's home, so the user's home is written out
                self.assertNotIn("%h", unit_path)
            if name != "stile-follow-main@.service":  # the system directories come before the home bin (a bare python3 stays the system one)
                self.assertLess(unit_path.index("/usr/bin"), unit_path.index(".local/bin"), unit_path)
            self.assertIn(("%h" if name != "stile-heal.service" else home) + "/.local/bin", unit_path)
            if os.name == "posix":  # the units are Linux; a Windows host cannot split their ':' PATH
                self.assertIsNotNone(shutil.which(tool, path=unit_path.replace("%h", home)), (name, unit_path))
            self.assertNotIn("@@", by_name[name])

    def test_every_background_unit_runs_at_idle_priority(self):
        by_name = {u.name: u.text for u in install.builtin_units(M, "wsl", wsl_paths(self.tmp))}
        for name in ("stile-follow-main@.service", "stile-heal.service", "stile-load.service", "wsl-cache-trim.service"):
            for line in ("Nice=19", "IOSchedulingClass=idle", "CPUWeight=idle"):
                self.assertIn(line + "\n", by_name[name], (name, line))
        self.assertNotIn("CPUWeight", install.render_bridge_unit(M))  # the bridge serves callers: not background

    def test_enables_and_starts_the_instance_and_writes_the_template(self):
        step = self.user()
        self.assertTrue(step["changed"])
        unit = os.path.join(self.tmp, "home/.config/systemd/user/stile-follow-main@.service")
        text = open(unit, encoding="utf-8").read()
        self.assertIn("ExecStart=" + os.path.join(self.tmp, "home/.local/share/stile/bin/stile") + " follow-main %i", text)
        self.assertNotIn("@@", text)
        self.assertIn(["systemctl", "--user", "enable", "--now", self.UNIT], self.run_.calls)
        self.assertIn(["systemctl", "--user", "daemon-reload"], self.run_.calls)

    def test_second_run_changes_nothing(self):
        self.user()
        before = len(self.run_.mutating())
        step = self.user()
        self.assertFalse(step["changed"])
        self.assertEqual(len(self.run_.mutating()), before)

    def test_dry_run_changes_nothing(self):
        step = self.user(dry=True)
        self.assertTrue(step["changed"])
        self.assertEqual(self.run_.mutating(), [])
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "home/.config/systemd/user")))
        self.assertIn(f"systemctl --user enable --now {self.UNIT}", step["detail"])

    def test_a_stopped_instance_is_started_again(self):
        self.user()
        self.run_.enabled.discard(self.UNIT)
        step = self.user()
        self.assertTrue(step["changed"])
        self.assertIn(self.UNIT, self.run_.enabled)

    def test_instance_of_a_repo_without_follow_main_is_disabled_and_stopped(self):
        self.run_.enabled.add("stile-follow-main@gone.service")
        self.user()
        self.assertIn(["systemctl", "--user", "disable", "--now", "stile-follow-main@gone.service"], self.run_.calls)
        self.assertNotIn("stile-follow-main@gone.service", self.run_.enabled)
        self.assertIn(self.UNIT, self.run_.enabled)

    def test_no_follow_main_repo_writes_no_template_and_stops_old_instances(self):
        self.run_.enabled.add(self.UNIT)
        for repo in M.repos:  # origin/main was read and declares no seed (an unread manifest keeps the unit)
            manifest.write_cache(wsl_paths(self.tmp).state, repo.name, "", "a" * 40)
        r = install.install(self.without_follow(), "wsl", "user", dry=False, paths=wsl_paths(self.tmp), run=self.run_)
        self.assertTrue(next(s for s in r["steps"] if s["id"] == "follow_main_stop")["changed"])
        self.assertIn(["systemctl", "--user", "disable", "--now", self.UNIT], self.run_.calls)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "home/.config/systemd/user/stile-follow-main@.service")))
        self.assertFalse(self.user(self.without_follow())["changed"])

    def test_a_failing_enable_is_loud(self):
        self.run_.fail.append(["systemctl", "enable", "--now"])
        with self.assertRaises(install.StileError):
            self.user()


class ManifestPathTest(unittest.TestCase):
    def test_the_placement_picks_the_separators_not_the_state_path(self):
        paths = dataclasses.replace(wsl_paths("/t"), state="C:\\Users\\x\\state")  # a WSL placement built from a host path
        self.assertEqual(units.manifest_path("user", paths, "wsl"), posixpath.join(paths.state, "units.json"))
        self.assertEqual(units.manifest_path("user", paths, "windows"), ntpath.join(paths.state, "units.json"))


class SystemGuardTest(TmpCase):
    """--system must refuse, writing nothing, when its static launchers would point at nothing. Temp roots and fakes only."""

    def refuse(self, paths, text):
        before = files_under(self.tmp)
        run_ = FakeRun()
        for dry in (True, False):
            with self.assertRaises(install.Refused) as cm:
                install.install(M, "wsl", "system", dry=dry, paths=paths, run=run_)
            self.assertIn(text, str(cm.exception))
        self.assertEqual(files_under(self.tmp), before)  # nothing written
        self.assertEqual(run_.calls, [])  # nothing run

    def test_refuses_when_the_machine_users_home_is_missing(self):
        paths = wsl_paths(self.tmp)  # home/ was never created
        self.refuse(paths, "has no home directory")
        self.assertFalse(os.path.exists(os.path.join(paths.root, "usr")))

    def test_refuses_when_the_machine_file_differs_from_the_recorded_one(self):
        paths = wsl_paths(self.tmp)
        other = validate(tomllib.loads(M_TEXT), source="machine.toml", digest="f" * 64)
        ready(paths, other)
        self.refuse(paths, "differs from the one the user install recorded")

    def test_refuses_when_no_user_install_is_recorded(self):
        paths = wsl_paths(self.tmp)
        os.makedirs(paths.home)
        self.refuse(paths, "no user install is recorded")

    def test_all_scope_refuses_a_missing_home_before_any_user_step(self):
        paths = wsl_paths(self.tmp)
        with self.assertRaises(install.Refused):
            install.install(M, "wsl", "all", dry=False, paths=paths, run=FakeRun())
        self.assertEqual(files_under(self.tmp), [])

    def test_user_install_records_the_digest_and_system_then_proceeds(self):
        paths = wsl_paths(self.tmp)
        os.makedirs(paths.home)
        install.install(M, "wsl", "user", dry=False, paths=paths, run=FakeRun())
        with open(os.path.join(paths.state, install.RECORD)) as f:
            self.assertEqual(f.read().strip(), M.digest)
        install.install(M, "wsl", "system", dry=False, paths=paths, run=FakeRun())
        self.assertTrue(os.path.exists(os.path.join(paths.root, "usr/local/bin/stile")))

    @unittest.skipUnless(shutil.which("sh") and os.name != "nt", "needs sh")
    def test_static_launchers_fail_clearly_when_the_user_is_not_installed(self):
        paths = wsl_paths(self.tmp)  # no app copy, no home
        for name, text in (("stile", install.render_static_stile(M, paths)), ("git", install.render_static_git(M, paths))):
            f = os.path.join(self.tmp, name)
            with open(f, "w", newline="\n") as fh:
                fh.write(text)
            os.chmod(f, 0o755)
            r = subprocess.run([f, "--version"], capture_output=True, text=True, cwd=self.tmp)
            self.assertEqual(r.returncode, 127)
            self.assertIn("run: stile install --user", r.stderr)
            self.assertNotIn("No module named", r.stderr)


class DeclaredUnitsTest(TmpCase):
    """ADR 0008: contributed entries are installed, a changed schedule restarts a timer, and a removed entry retires its unit."""
    TIMER = "example-cleanup.timer"
    SERVICE = "example-cleanup.service"

    def drop(self, paths, interval="1h", with_service=True):
        os.makedirs(paths.units_dir, exist_ok=True)
        entries = f'''[[unit]]
name = "{self.TIMER}"
owner = "example-tool"
placement = "wsl-user"
template = "t.timer"
'''
        if with_service:
            entries += f'''[[unit]]
name = "{self.SERVICE}"
owner = "example-tool"
placement = "wsl-user"
enabled = false
template = "t.service"
'''
        with open(os.path.join(paths.units_dir, "example.toml"), "w") as f:
            f.write(entries)
        with open(os.path.join(paths.units_dir, "t.timer"), "w") as f:
            f.write(f"[Timer]\nOnUnitActiveSec={interval}\n")
        with open(os.path.join(paths.units_dir, "t.service"), "w") as f:
            f.write("[Service]\nExecStart=@@STILE@@ version\n")

    def user(self, paths):
        return install.install(M, "wsl", "user", dry=False, paths=paths, run=self.run_)

    def test_a_contributed_unit_is_written_enabled_and_started(self):
        paths = wsl_paths(self.tmp)
        self.drop(paths)
        r = self.user(paths)
        d = os.path.join(paths.home, ".config/systemd/user")
        self.assertIn("OnUnitActiveSec=1h", open(os.path.join(d, self.TIMER)).read())
        self.assertIn(posixpath.join(paths.bin, "stile") + " version", open(os.path.join(d, self.SERVICE)).read())
        self.assertIn(["systemctl", "--user", "enable", "--now", self.TIMER], self.run_.calls)
        self.assertNotIn(["systemctl", "--user", "enable", "--now", self.SERVICE], self.run_.calls)
        self.assertTrue(next(s for s in r["steps"] if s["id"] == "units")["changed"])
        self.assertFalse(next(s for s in self.user(paths)["steps"] if s["id"] == "units")["changed"])

    def test_a_timer_declared_before_its_service_enables_both_after_one_daemon_reload(self):
        paths = wsl_paths(self.tmp)
        self.drop(paths, with_service=False)
        with open(os.path.join(paths.units_dir, "example.toml"), "a") as f:  # the service comes after the timer and is enabled too
            f.write(f'[[unit]]\nname = "{self.SERVICE}"\nowner = "example-tool"\nplacement = "wsl-user"\ntemplate = "t.service"\n')
        d = os.path.join(paths.home, ".config/systemd/user")
        loaded, order = set(), []
        inner = self.run_

        def run(argv, **kw):
            argv = list(argv)
            if argv[:3] == ["systemctl", "--user", "daemon-reload"]:
                loaded.update(os.listdir(d))
                order.append("reload")
            if argv[:3] == ["systemctl", "--user", "enable"] and argv[-1] in (self.TIMER, self.SERVICE):
                self.assertIn(argv[-1], loaded, "enabled before it was loaded")  # systemd: 'unit to trigger not loaded'
                self.assertIn(self.SERVICE, loaded)
                order.append(argv[-1])
            return inner(argv, **kw)
        install.install(M, "wsl", "user", dry=False, paths=paths, run=run)
        self.assertEqual(["reload", self.TIMER, self.SERVICE], order[:3])  # one reload, then both enables

    def test_a_changed_schedule_restarts_the_running_timer(self):
        paths = wsl_paths(self.tmp)
        self.drop(paths)
        self.user(paths)
        self.assertNotIn(["systemctl", "--user", "restart", self.TIMER], self.run_.calls)  # first install: not running
        self.drop(paths, interval="2h")
        self.user(paths)
        self.assertIn(["systemctl", "--user", "restart", self.TIMER], self.run_.calls)
        self.assertIn("OnUnitActiveSec=2h", open(os.path.join(paths.home, ".config/systemd/user", self.TIMER)).read())

    def test_a_changed_service_is_try_restarted_but_a_timer_and_a_slice_are_not(self):
        paths = wsl_paths(self.tmp)
        self.drop(paths)
        with open(os.path.join(paths.units_dir, "example.toml"), "a") as f:
            f.write('[[unit]]\nname = "example-run.service"\nowner = "example-tool"\nplacement = "wsl-user"\ntemplate = "r.service"\n'
                    '[[unit]]\nname = "example.slice"\nowner = "example-tool"\nplacement = "wsl-user"\ntemplate = "s.slice"\n')
        for name, body in (("r.service", "[Service]\nExecStart=@@STILE@@ a\n"), ("s.slice", "[Slice]\nCPUWeight=10\n")):
            with open(os.path.join(paths.units_dir, name), "w") as f:
                f.write(body)
        self.user(paths)
        self.assertNotIn("try-restart", " ".join(" ".join(c) for c in self.run_.calls))  # first install: nothing to restart
        with open(os.path.join(paths.units_dir, "r.service"), "w") as f:
            f.write("[Service]\nExecStart=@@STILE@@ b\n")
        with open(os.path.join(paths.units_dir, "s.slice"), "w") as f:
            f.write("[Slice]\nCPUWeight=20\n")
        self.user(paths)
        tries = [c for c in self.run_.calls if "try-restart" in c]
        self.assertEqual(tries, [["systemctl", "--user", "try-restart", "example-run.service"]])
        self.assertNotIn(["systemctl", "--user", "restart", "example.slice"], self.run_.calls)
        self.user(paths)  # unchanged: no further restart
        self.assertEqual(len([c for c in self.run_.calls if "try-restart" in c]), 1)

    def test_no_scope_or_pane_is_ever_restartable(self):
        for name in ("pane-w1-p2.scope", "stile-agents.slice", "x.timer", "stile-follow-main@.service", "pane-x.service"):
            self.assertFalse(install.restartable(install.Unit(name, "o", "wsl-user", "")), name)
        self.assertFalse(install.restartable(install.Unit("a.service", "o", "wsl-system", "")))
        self.assertTrue(install.restartable(install.Unit("a.service", "o", "wsl-user", "")))

    def test_deleting_an_entry_disables_and_removes_its_unit(self):
        paths = wsl_paths(self.tmp)
        self.drop(paths)
        self.user(paths)
        self.drop(paths, with_service=False)  # one line fewer: the service entry is gone
        r = self.user(paths)
        unit = os.path.join(paths.home, ".config/systemd/user", self.SERVICE)
        self.assertFalse(os.path.exists(unit))
        self.assertIn(["systemctl", "--user", "disable", "--now", self.SERVICE], self.run_.calls)
        self.assertTrue(os.path.exists(os.path.join(paths.home, ".config/systemd/user", self.TIMER)))
        self.assertIn(f"removed {self.SERVICE}", next(s for s in r["steps"] if s["id"] == "units")["detail"])
        self.assertFalse(next(s for s in self.user(paths)["steps"] if s["id"] == "units")["changed"])

    def test_a_unit_stile_never_installed_is_never_removed(self):
        paths = wsl_paths(self.tmp)
        d = os.path.join(paths.home, ".config/systemd/user")
        os.makedirs(d)
        with open(os.path.join(d, "mine.timer"), "w") as f:
            f.write("x")
        self.user(paths)
        self.assertTrue(os.path.exists(os.path.join(d, "mine.timer")))

    def test_a_duplicate_name_is_refused_before_anything_is_written(self):
        paths = wsl_paths(self.tmp)
        self.drop(paths)
        with open(os.path.join(paths.units_dir, "b.toml"), "w") as f:
            f.write(f'[[unit]]\nname = "{self.TIMER}"\nowner = "other"\nplacement = "wsl-user"\ntemplate = "t.timer"\n')
        with self.assertRaises(install.StileError):
            self.user(paths)
        self.assertEqual(self.run_.mutating(), [])
        self.assertFalse(os.path.exists(os.path.join(paths.home, ".config/systemd/user", self.TIMER)))

    def units_detail(self, paths):
        return next(s for s in self.user(paths)["steps"] if s["id"] == "units")["detail"]

    def test_a_malformed_drop_in_file_retires_nothing_but_the_readable_entries_converge(self):
        paths = wsl_paths(self.tmp)
        self.drop(paths)
        self.user(paths)
        with open(os.path.join(paths.units_dir, "broken.toml"), "w") as f:
            f.write("[[unit\n")
        os.remove(os.path.join(paths.units_dir, "example.toml"))  # its entries are gone: the list is incomplete, not empty
        with open(os.path.join(paths.units_dir, "new.toml"), "w") as f:
            f.write('[[unit]]\nname = "fresh.timer"\nowner = "example-tool"\nplacement = "wsl-user"\ntemplate = "t.timer"\n')
        self.run_.calls.clear()
        detail = self.units_detail(paths)
        d = os.path.join(paths.home, ".config/systemd/user")
        self.assertIn("broken.toml", detail)
        self.assertIn("no unit is retired", detail)
        self.assertNotIn(["systemctl", "--user", "disable", "--now", self.TIMER], self.run_.calls)
        self.assertTrue(os.path.exists(os.path.join(d, self.TIMER)))
        self.assertTrue(os.path.exists(os.path.join(d, "fresh.timer")))  # the readable entry was converged
        manifest = json.load(open(units.manifest_path("user", paths, "wsl")))["units"]
        self.assertIn(self.TIMER, manifest)
        os.remove(os.path.join(paths.units_dir, "broken.toml"))  # fixed: the list is complete and retirement resumes
        self.units_detail(paths)
        self.assertIn(["systemctl", "--user", "disable", "--now", self.TIMER], self.run_.calls)
        self.assertFalse(os.path.exists(os.path.join(d, self.TIMER)))

    def test_a_vanished_drop_in_folder_is_not_an_empty_list_but_one_that_never_existed_is(self):
        paths = wsl_paths(self.tmp)
        self.assertNotIn("gone", self.units_detail(paths))  # a folder that never existed is no contributions
        self.drop(paths)
        self.user(paths)
        shutil.rmtree(paths.units_dir)
        self.run_.calls.clear()
        detail = self.units_detail(paths)
        self.assertIn("the unit folder is gone", detail)
        self.assertNotIn(["systemctl", "--user", "disable", "--now", self.TIMER], self.run_.calls)
        self.assertTrue(os.path.exists(os.path.join(paths.home, ".config/systemd/user", self.TIMER)))
        os.makedirs(paths.units_dir)  # an existing, empty folder is an owner who removed every entry
        self.units_detail(paths)
        self.assertIn(["systemctl", "--user", "disable", "--now", self.TIMER], self.run_.calls)

    def test_a_unit_that_will_not_disable_keeps_its_files_and_record_and_is_retried(self):
        paths = wsl_paths(self.tmp)
        self.drop(paths)
        self.user(paths)
        self.drop(paths, with_service=False)
        self.run_.fail.append(["systemctl", "disable"])
        detail = self.units_detail(paths)
        unit = os.path.join(paths.home, ".config/systemd/user", self.SERVICE)
        self.assertIn(f"could not retire {self.SERVICE}", detail)
        self.assertTrue(os.path.exists(unit))
        self.assertIn(self.SERVICE, json.load(open(units.manifest_path("user", paths, "wsl")))["units"])
        self.assertIn(f"removed {self.SERVICE}", self.units_detail(paths))  # the next run retries and succeeds
        self.assertFalse(os.path.exists(unit))
        self.assertNotIn(self.SERVICE, json.load(open(units.manifest_path("user", paths, "wsl")))["units"])

    def test_a_task_that_will_not_delete_keeps_its_file(self):
        f = os.path.join(self.tmp, "t.xml")
        open(f, "w").write("x")
        self.run_.fail.append(["schtasks", "/Delete"])
        lines: list[str] = []
        rec = {"owner": "example-tool", "placement": "windows-task", "files": [f]}
        self.assertFalse(install._retire(self.run_, "\\ex\\t", rec, False, lines))
        self.assertTrue(os.path.exists(f))
        self.assertIn("could not retire", lines[0])
        self.assertTrue(install._retire(self.run_, "\\ex\\t", rec, False, lines))
        self.assertFalse(os.path.exists(f))

    def test_the_follow_main_instances_are_disabled_before_the_template_is_retired(self):
        order = [s.__name__ for s in install.STEPS[("wsl", "user")]]
        self.assertLess(order.index("step_follow_main_stop"), order.index("step_units_user"))

    def test_dropping_the_reclaim_table_retires_the_reclaim_timer(self):
        paths = wsl_paths(self.tmp)
        ready(paths)
        install.install(M, "wsl", "system", dry=False, paths=paths, run=self.run_)
        script = os.path.join(paths.root, "usr/local/sbin/wsl-cache-trim")
        self.assertTrue(os.path.exists(script))
        no_reclaim = dataclasses.replace(M, placements={**M.placements, "wsl": dataclasses.replace(M.placements["wsl"], reclaim=None)})
        install.install(no_reclaim, "wsl", "system", dry=False, paths=paths, run=self.run_)
        self.assertIn(["systemctl", "disable", "--now", "wsl-cache-trim.timer"], self.run_.calls)
        self.assertFalse(os.path.exists(script))
        self.assertFalse(os.path.exists(os.path.join(paths.root, "etc/systemd/system/wsl-cache-trim.timer")))
