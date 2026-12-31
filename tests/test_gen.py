"""The generators: git shim, PowerShell block, Codex rules and AGENTS.md, Claude settings (spec 4.6.3 to 4.6.5)."""
import dataclasses
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest import mock

from stile.guard import gen_agy, gen_claude, gen_codex, gen_shim, hook
from tests.fixtures import validate
from stile.paths import paths_for

HERE = os.path.dirname(__file__)
with open(os.path.join(HERE, "data", "machine.toml"), "rb") as _f:
    M = validate(tomllib.loads(_f.read().decode("utf-8")), source="machine.toml", digest="8d41e0b2" + "0" * 56)
P = "windows" if os.name == "nt" else "wsl"


def find_sh():
    for cand in (shutil.which("sh"), "C:/Program Files/Git/usr/bin/sh.exe", "C:/Program Files/Git/bin/sh.exe"):
        if cand and os.path.exists(cand):
            return cand
    return None


SH = find_sh()


def fwd(path):
    return path.replace("\\", "/")


class ShimTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = fwd(self.tmp.name)
        self.paths = paths_for(P, {"HOME": self.tmp.name, "USERPROFILE": self.tmp.name,
                                   "LOCALAPPDATA": self.tmp.name, "APPDATA": self.tmp.name})

    def script(self, name, body):
        path = f"{self.dir}/{name}"
        with open(path, "w", newline="\n") as f:
            f.write("#!/bin/sh\n" + body)
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
        return path

    def shim(self, real, py):
        m = dataclasses.replace(M, placements={**M.placements, P: dataclasses.replace(
            M.placements[P], git=real, python=py)})
        text = gen_shim.render_sh(m, P, self.paths)
        path = f"{self.dir}/git-guard"
        with open(path, "w", newline="\n") as f:
            f.write(text)
        os.chmod(path, 0o755)
        return text, path

    def app_copy(self):
        app = gen_shim.live_app(P, self.paths)
        os.makedirs(os.path.join(app, "stile"), exist_ok=True)
        with open(os.path.join(app, "stile", "__init__.py"), "w") as f:
            f.write("")
        return app

    def run_sh(self, path, *args):
        return subprocess.run([SH, path, *args], capture_output=True, text=True, cwd=self.tmp.name)

    @unittest.skipUnless(SH, "no sh on this machine")
    def test_shim_is_valid_sh(self):
        text, path = self.shim("/usr/bin/git", "/usr/bin/python3")
        self.assertIn(f"from machine.toml {M.digest[:8]};", text.splitlines()[1])
        r = subprocess.run([SH, "-n", path], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    @unittest.skipUnless(SH, "no sh on this machine")
    def test_fast_path_execs_real_git_without_python(self):
        real = self.script("realgit", 'echo "real: $*"\n')
        bad = self.script("badpython", f"echo python-ran > {self.dir}/py-ran\nexit 9\n")
        _, path = self.shim(real, bad)
        for args in (("status",), ("-C", "/x", "-c", "a.b=c", "status", "-s"), ("--no-pager", "log")):
            r = self.run_sh(path, *args)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(r.stdout.strip(), "real: " + " ".join(args))
        self.assertFalse(os.path.exists(f"{self.dir}/py-ran"))

    @unittest.skipUnless(SH, "no sh on this machine")
    def test_slow_path_for_worktree_prune(self):
        real = self.script("realgit", "echo REAL\n")
        py = self.script("fakepython", f'echo "$@" > {self.dir}/py-args\nexit 0\n')
        _, path = self.shim(real, py)
        self.app_copy()
        r = self.run_sh(path, "-C", "/some dir", "worktree", "prune", "$(touch pwned)")
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(f"{self.dir}/py-args") as f:
            got = f.read().strip()
        self.assertIn("-P -m stile.guard.shim --real " + gen_shim._unix_view(real, P) + " -- -C /some dir worktree prune $(touch pwned)", got)
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "pwned")))
        # a missing python fails open to real git
        _, path = self.shim(real, f"{self.dir}/nope")
        self.assertEqual(self.run_sh(path, "commit", "-m", "x").stdout.strip(), "REAL")

    @unittest.skipUnless(SH, "no sh on this machine")
    def test_slow_path_fails_open_when_the_app_copy_is_missing(self):
        real = self.script("realgit", 'echo "REAL $*"\n')
        py = self.script("fakepython", f"echo python-ran > {self.dir}/py-ran\nexit 9\n")
        _, path = self.shim(real, py)
        r = self.run_sh(path, "commit", "-m", "x")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "REAL commit -m x"), r.stderr)
        self.assertIn("app copy is missing", r.stderr)
        self.assertFalse(os.path.exists(f"{self.dir}/py-ran"))

    @unittest.skipUnless(SH, "no sh on this machine")
    def test_real_git_path_with_space_and_quote(self):
        os.makedirs(f"{self.dir}/it's a dir")
        real = self.script("it's a dir/real git", 'echo "REAL $*"\n')
        _, path = self.shim(real, "/nonexistent")
        self.assertEqual(self.run_sh(path, "status").stdout.strip(), "REAL status")

    def test_fast_path_subcommands_come_from_the_shim_rules(self):
        text = gen_shim.render_sh(M, P, self.paths)
        case = re.search(r"\n\s*([a-z|-]+)\)\s*# slow path", text)
        self.assertIsNotNone(case, text)
        subs = set(case.group(1).split("|"))
        want = {a[1] for r in M.guardrails.rules if "shim" in r.enforcers
                for a in ([r.match.argv] if r.match.argv else []) + list(r.match.argv_any) if len(a) > 1}
        self.assertEqual(subs, want)
        self.assertGreaterEqual(subs, {"worktree", "commit", "merge", "cherry-pick", "revert", "am", "rebase"})

    def test_pwsh_block_replaces_only_its_block(self):
        block = gen_shim.render_pwsh_block(M, self.paths)
        lines = block.splitlines()
        self.assertEqual(lines[0], f"# BEGIN stile (generated from machine.toml {M.digest[:8]}; "
                                   "do not edit inside this block)")
        self.assertEqual(lines[-1], "# END stile")
        self.assertIn("guard shim --real " + gen_shim._quote_ps(M.placements["windows"].git) + " -- @a", block)
        self.assertNotIn("stile.cmd", block)
        self.assertIn(M.placements["windows"].python, block)
        self.assertIn("'worktree'", block)
        mine = "Set-Alias ll Get-ChildItem\n"
        theirs = "function prompt { 'x> ' }\n"
        once = gen_shim.install_pwsh(mine + "\n" + theirs, block)
        self.assertIn(mine, once)
        self.assertIn(theirs, once)
        self.assertEqual(gen_shim.install_pwsh(once, block), once)
        newer = dataclasses.replace(M, digest="aaaaaaaa" + "0" * 56)
        block2 = gen_shim.render_pwsh_block(newer, self.paths)
        twice = gen_shim.install_pwsh(once, block2)
        self.assertEqual(twice, once.replace(block, block2))
        self.assertEqual(twice.count("# BEGIN stile"), 1)
        crlf = gen_shim.install_pwsh(mine.replace("\n", "\r\n"), block)
        self.assertNotIn("\n", crlf.replace("\r\n", ""))

    def test_managed_block_edges(self):
        b, e = "# BEGIN x (d1)", "# END x"
        self.assertEqual(gen_shim.managed_block("", b, e, "body"), f"{b}\nbody\n{e}\n")
        t = gen_shim.managed_block("keep\n", b, e, "body")
        self.assertEqual(t, f"keep\n{b}\nbody\n{e}\n")
        t2 = gen_shim.managed_block(t + "after\n", "# BEGIN x (d2)", e, "new")
        self.assertEqual(t2, f"keep\n# BEGIN x (d2)\nnew\n{e}\nafter\n")


PWSH = shutil.which("pwsh")


@unittest.skipUnless(PWSH and os.name == "nt", "needs pwsh and the Windows placement")
class PwshBlockTest(unittest.TestCase):
    """Runs the rendered block in a real pwsh. The fast path's native git is python running a script that prints its
    argv one per line; the slow path runs the real stub against a fake stile package that prints its argv."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = self.tmp.name
        env = {"USERPROFILE": self.d, "LOCALAPPDATA": self.d, "APPDATA": self.d}
        self.paths = paths_for("windows", env)
        self.env = {**os.environ, **env}
        self.printer = os.path.join(self.d, "argv.py")
        with open(self.printer, "w") as f:
            f.write("import sys\nfor a in sys.argv[1:]: print('[' + a + ']')\n")
        py = sys.executable
        w = M.placements["windows"]
        self.m = dataclasses.replace(M, placements={**M.placements, "windows": dataclasses.replace(
            w, python=py, git=os.path.join(self.d, "fakegit.exe"))})
        block = gen_shim.render_pwsh_block(self.m, self.paths)
        quoted = gen_shim._quote_ps(self.m.placements["windows"].git)
        want = f"& {quoted} @a"
        self.assertEqual(block.count(want), 2)  # the guarded-but-unavailable path and the fast path
        self.block = block.replace(want, f"& '{py}' '{self.printer}' @a")

    def app_copy(self):
        app = gen_shim.live_app("windows", self.paths)
        os.makedirs(os.path.join(app, "stile"), exist_ok=True)
        open(os.path.join(app, "stile", "__init__.py"), "w").close()
        with open(os.path.join(app, "stile", "cli.py"), "w") as f:
            f.write("def main(argv):\n    print('SLOW')\n    for a in argv:\n        print('[' + a + ']')\n    return 0\n")

    def run_ps(self, line):
        script = os.path.join(self.d, "run.ps1")
        with open(script, "w", encoding="utf-8") as f:
            f.write(self.block + "\n" + line + "\n")
        r = subprocess.run([PWSH, "-NoProfile", "-File", script], capture_output=True, text=True, env=self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        return [ln for ln in r.stdout.splitlines() if ln], r.stderr

    def test_fast_path_arguments_arrive_intact(self):
        out, _ = self.run_ps("git checkout -- f; git log -- p; git -c a=b status -s; git diff -- -- x")
        self.assertEqual(out, ["[checkout]", "[--]", "[f]", "[log]", "[--]", "[p]", "[-c]", "[a=b]", "[status]", "[-s]",
                               "[diff]", "[--]", "[--]", "[x]"])

    def test_slow_path_arguments_arrive_intact(self):
        self.app_copy()
        out, _ = self.run_ps('git -c a=b commit -m "x y" -- f')
        git = self.m.placements["windows"].git
        self.assertEqual(out, ["SLOW", "[guard]", "[shim]", "[--real]", f"[{git}]", "[--]", "[-c]", "[a=b]",
                               "[commit]", "[-m]", "[x y]", "[--]", "[f]"])

    def test_slow_path_fails_open_without_the_app_copy(self):
        out, err = self.run_ps("git commit -m hi -- f")
        self.assertEqual(out, ["[commit]", "[-m]", "[hi]", "[--]", "[f]"])
        self.assertIn("app copy is missing", err)


class CodexTest(unittest.TestCase):
    def test_codex_block_empty_in_warn_mode(self):
        text = gen_codex.render_rules(M, P, "warn")
        lines = text.strip().splitlines()
        self.assertEqual(len(lines), 2, text)
        self.assertRegex(lines[0], r"^# BEGIN stile \(generated from machine\.toml 8d41e0b2[^)]*\)$")
        self.assertEqual(lines[1], "# END stile")

    def test_codex_block_block_mode_prefixes(self):
        text = gen_codex.render_rules(M, P, "block")
        rules = [line for line in text.splitlines() if line.startswith("prefix_rule(")]
        pats = [re.search(r"pattern=(\[[^\]]*\])", line).group(1) for line in rules]
        for want in ('["git", "worktree", "prune"]', '["pkill", "-f"]', '["killall"]', '["wsl", "--shutdown"]',
                     '["wsl.exe", "--shutdown"]', '["env", "STILE_ALLOW=1"]'):
            self.assertIn(want, pats)
        self.assertEqual(len(pats), len(set(pats)))
        self.assertTrue(all('decision="forbidden"' in line for line in rules))
        prune = next(line for line in rules if '"prune"' in line)
        self.assertIn("stile: blocked [G-PRUNE] ", prune)
        self.assertIn(" Use: stile worktree remove <path> for a finished worktree; never prune", prune)
        self.assertEqual(text.splitlines()[-1], "# END stile")
        codex = shutil.which("codex")
        if codex:
            with tempfile.TemporaryDirectory() as d:
                f = os.path.join(d, "default.rules")
                with open(f, "w") as fh:
                    fh.write(text)
                r = subprocess.run([codex, "execpolicy", "check", "--rules", f, "git", "worktree", "prune"],
                                   capture_output=True, text=True)
                self.assertIn("forbidden", (r.stdout + r.stderr).lower())

    def test_rules_file_keeps_foreign_rules_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as d:
            paths = paths_for(P, {"HOME": d, "USERPROFILE": d, "LOCALAPPDATA": d, "APPDATA": d})
            f = os.path.join(paths.codex_home, "rules", "default.rules")
            self.assertTrue(gen_codex.write_rules(M, P, "block", paths))
            with open(f, "a") as fh:
                fh.write('prefix_rule(pattern=["rm"], decision="prompt")\n')
            self.assertTrue(gen_codex.write_rules(M, P, "warn", paths))
            self.assertFalse(gen_codex.write_rules(M, P, "warn", paths))
            with open(f) as fh:
                text = fh.read()
            self.assertIn('prefix_rule(pattern=["rm"]', text)
            self.assertNotIn("worktree", text)

    def test_agents_md_carries_digest_profile_and_pointer(self):
        text = gen_codex.render_agents(M, P)
        self.assertIn(f"machine.toml {M.digest[:8]}", text.splitlines()[0])
        self.assertIn("# Machine profile: EXAMPLE-PC", text)
        self.assertIn("see `stile profile`", text)
        self.assertIn("AGENTS.md", text.splitlines()[-1])

    def test_mode_change_hook_rewrites_codex_files_and_notice_calls_it(self):
        with tempfile.TemporaryDirectory() as d:
            env = {"HOME": d, "USERPROFILE": d, "LOCALAPPDATA": d, "APPDATA": d}
            paths = paths_for(P, env)
            with mock.patch.dict(os.environ, env):
                hook.on_mode_change(M, P, "block")
            self.assertTrue(os.path.isfile(os.path.join(paths.codex_home, "AGENTS.md")))
            with open(os.path.join(paths.codex_home, "rules", "default.rules")) as f:
                self.assertIn("prefix_rule", f.read())
            calls = []
            from stile import notice
            with mock.patch.object(hook, "on_mode_change", lambda m, p, mode: calls.append(mode)), \
                    mock.patch("stile.notice._paths", return_value=paths):
                notice.rerender(M, P)
            self.assertEqual(calls, ["block"])


class ClaudeTest(unittest.TestCase):
    def entries(self):
        return gen_claude.entries_for(P, paths_for(P, {"HOME": "/h", "USERPROFILE": "C:\\u",
                                                      "LOCALAPPDATA": "C:\\u\\AppData\\Local", "APPDATA": "C:\\a"}))

    def test_entries_match_what_doctor_expects(self):
        e = {x.event: x for x in self.entries()}
        self.assertEqual(e["SessionStart"].matcher, "startup|resume|clear|compact")
        self.assertEqual(e["PreToolUse"].matcher, "Bash|PowerShell|Write" if P == "windows" else "Bash|Write")
        want = '"C:\\u\\AppData\\Local\\stile\\bin\\stile.cmd" hook pre-tool-use' if P == "windows" \
            else "/usr/local/bin/stile hook pre-tool-use"
        self.assertEqual(e["PreToolUse"].command, want)

    def test_claude_merge_idempotent_keeps_foreign_backs_up_once(self):
        foreign = {"matcher": "Bash", "hooks": [{"type": "command", "command": "delegation-guard check"}]}
        herdr = {"matcher": "startup", "hooks": [{"type": "command", "command": "herdr-resume go"}]}
        old = {"matcher": "Bash", "hooks": [{"type": "command", "command": "/old/stile hook pre-tool-use"}]}
        original = {"model": "x", "hooks": {"PreToolUse": [foreign, old], "SessionStart": [herdr], "Stop": [foreign]}}
        with tempfile.TemporaryDirectory() as d:
            f = os.path.join(d, "settings.json")
            with open(f, "w") as fh:
                json.dump(original, fh)
            entries = self.entries()
            self.assertTrue(gen_claude.merge(f, entries))
            with open(f + ".stile-bak") as fh:
                self.assertEqual(json.load(fh), original)
            with open(f) as fh:
                first = fh.read()
            doc = json.loads(first)
            self.assertEqual(doc["model"], "x")
            self.assertEqual(doc["hooks"]["Stop"], [foreign])
            pre = doc["hooks"]["PreToolUse"]
            self.assertEqual(pre[0], foreign)
            self.assertEqual(len([g for g in pre if gen_claude.is_stile_command(g["hooks"][0]["command"])]), 1)
            self.assertNotIn("/old/stile", first)
            self.assertIn(herdr, doc["hooks"]["SessionStart"])
            self.assertFalse(gen_claude.merge(f, entries))
            with open(f) as fh:
                self.assertEqual(fh.read(), first)
            # a second real change does not overwrite the first backup
            doc["hooks"]["Stop"].append(herdr)
            with open(f, "w") as fh:
                json.dump(doc, fh)
            changed = [dataclasses.replace(entries[0], command=entries[0].command + " ")]
            self.assertTrue(gen_claude.merge(f, changed))
            with open(f + ".stile-bak") as fh:
                self.assertEqual(json.load(fh), original)

    def test_ownership_is_anchored_and_mixed_groups_keep_foreign_hooks(self):
        def grp(*cmds):
            return {"matcher": "Bash", "hooks": [{"type": "command", "command": c} for c in cmds]}
        keep = [grp(c) for c in ("my-stile hook x", 'echo "see stile hook docs"', "/opt/stile-tools/run hook y",
                                 "stile-x hook z")]
        mixed = grp("herdr go", "/usr/local/bin/stile hook pre-tool-use")
        old = [grp(c) for c in ('"C:\\Users\\x\\stile.cmd" hook pre-tool-use', "stile hook pre-tool-use",
                               "python3 -m stile hook pre-tool-use")]
        with tempfile.TemporaryDirectory() as d:
            f = os.path.join(d, "settings.json")
            with open(f, "w") as fh:
                json.dump({"hooks": {"PreToolUse": [*keep, mixed, *old]}}, fh)
            self.assertTrue(gen_claude.merge(f, self.entries()))
            with open(f) as fh:
                pre = json.load(fh)["hooks"]["PreToolUse"]
            cmds = [[h["command"] for h in g["hooks"]] for g in pre]
            for g in keep:
                self.assertIn([g["hooks"][0]["command"]], cmds)
            self.assertIn(["herdr go"], cmds)
            self.assertEqual(sum(1 for c in cmds for x in c if gen_claude.is_stile_command(x)), 1)
            self.assertFalse(any("python3 -m stile" in x for c in cmds for x in c))
            self.assertFalse(gen_claude.merge(f, self.entries()))

    def test_is_stile_command(self):
        yes = ("stile hook x", "/usr/local/bin/stile hook x", '"C:\\a b\\stile.cmd" hook pre-tool-use',
               "python.exe -m stile hook x", "/usr/bin/python3 -m stile.cli hook x")
        no = ("my-stile hook x", 'echo "see stile hook docs"', "stile-x hook z", "stile status", "echo stile hook x")
        for c in yes:
            self.assertTrue(gen_claude.is_stile_command(c), c)
        for c in no:
            self.assertFalse(gen_claude.is_stile_command(c), c)

    def test_merge_creates_missing_file_and_refuses_broken_json(self):
        with tempfile.TemporaryDirectory() as d:
            f = os.path.join(d, "sub", "settings.json")
            self.assertTrue(gen_claude.merge(f, self.entries()))
            self.assertFalse(os.path.exists(f + ".stile-bak"))
            bad = os.path.join(d, "bad.json")
            with open(bad, "w") as fh:
                fh.write("{nope")
            from stile.errors import StileError
            with self.assertRaises(StileError):
                gen_claude.merge(bad, self.entries())
            with open(bad) as fh:
                self.assertEqual(fh.read(), "{nope")


class AgyMergeTest(unittest.TestCase):
    def spec(self, p=P):
        return gen_agy.hook_spec(p, paths_for(p, {"HOME": "/h", "USERPROFILE": "C:\\u",
                                                  "LOCALAPPDATA": "C:\\u\\AppData\\Local", "APPDATA": "C:\\a"}))

    def test_hook_spec_commands_for_windows_and_wsl(self):
        w = self.spec("windows")
        self.assertEqual(w["SessionStart"][0]["command"], '"C:\\u\\AppData\\Local\\stile\\bin\\stile.cmd" hook session-start --format agy')
        self.assertEqual(w["PreToolUse"][0]["matcher"], "run_command|write_file")
        self.assertEqual(w["PreToolUse"][0]["hooks"][0]["command"], '"C:\\u\\AppData\\Local\\stile\\bin\\stile.cmd" hook pre-tool-use --format agy')
        l = self.spec("wsl")
        self.assertEqual(l["SessionStart"][0]["command"], "/usr/local/bin/stile hook session-start --format agy")
        self.assertEqual(l["PreToolUse"][0]["hooks"][0]["command"], "/usr/local/bin/stile hook pre-tool-use --format agy")
        self.assertEqual(l["PreInvocation"], [{"type": "command", "timeout": 10,
                                               "command": "/usr/local/bin/stile hook pre-invocation --format agy"}])
        self.assertEqual(w["PreInvocation"][0]["command"],
                         '"C:\\u\\AppData\\Local\\stile\\bin\\stile.cmd" hook pre-invocation --format agy')

    def test_merge_is_idempotent_keeps_foreign_bundles_and_backs_up_once(self):
        original = {
            "herdr": {"PreInvocation": [{"type": "command", "command": "herdr-agent-state.sh", "timeout": 10}]},
            "herdr-inbox": {"Stop": [{"type": "command", "command": "herdr-inbox.py", "timeout": 10}]},
            "stile": {"SessionStart": [{"type": "command", "command": "/old/stile hook session-start --format agy"}]},
        }
        with tempfile.TemporaryDirectory() as d:
            f = os.path.join(d, "hooks.json")
            with open(f, "w") as fh:
                json.dump(original, fh)
            spec = self.spec()
            self.assertTrue(gen_agy.merge(f, spec))
            with open(f + ".stile-bak") as fh:
                self.assertEqual(json.load(fh), original)
            with open(f) as fh:
                first = fh.read()
            doc = json.loads(first)
            self.assertEqual(doc["herdr"], original["herdr"])
            self.assertEqual(doc["herdr-inbox"], original["herdr-inbox"])
            self.assertEqual(doc["stile"], spec)
            self.assertFalse(gen_agy.merge(f, spec))
            with open(f) as fh:
                self.assertEqual(fh.read(), first)

    def test_merge_creates_missing_file_and_refuses_broken_json(self):
        with tempfile.TemporaryDirectory() as d:
            f = os.path.join(d, "sub", "hooks.json")
            self.assertTrue(gen_agy.merge(f, self.spec()))
            self.assertFalse(os.path.exists(f + ".stile-bak"))
            bad = os.path.join(d, "bad.json")
            with open(bad, "w") as fh:
                fh.write("[1, 2]")
            from stile.errors import StileError
            with self.assertRaises(StileError):
                gen_agy.merge(bad, self.spec())
            with open(bad) as fh:
                self.assertEqual(fh.read(), "[1, 2]")


if __name__ == "__main__":
    unittest.main()
