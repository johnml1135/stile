"""The hook's pre-filter (guard/gen_filter.py, bin/stile): every command the guard refuses still reaches it, and an
ordinary one starts no Python."""
import argparse
import dataclasses
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from stile import install, manifest
from stile.guard import gen_filter, polling, rules
from stile.guard.decide import Call, evaluate
from stile.guard.rules import GitFacts
from stile.guard.state import GuardState
from stile.machine import digest_of
from stile.paths import paths_for
from tests.test_guard_rules import M
from tests.test_repo_rules import DENY, RULES, TABLE

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CWD = "/home/you/work/proj"
# the modules whose calls of the guard are the refusal examples
SOURCES = ("tests.test_guard_rules", "tests.test_guard_final_fix", "tests.test_polling", "tests.test_hook")


class WorstFacts(GitFacts):
    """Every git and filesystem fact answers yes: what could be refused in some state."""

    def __init__(self):
        super().__init__(None, "wsl")

    def head_is_main(self, repo):
        return True

    branch_is_other = repo_on_other_fs = head_is_main

    def dest_on_other_fs(self, paths):
        return True

    def is_worktree_root(self, path, leftover_ok=True):
        return True

    glob_hits_worktree_root = is_worktree_root


def refused(command, ruleset=M.guardrails.rules, cwd=CWD):
    call = Call("claude", "wsl", None, command, cwd, {"HOME": "/home/you"}, "s")
    return evaluate(call, ruleset, GuardState("block"), facts=WorstFacts()).action != "pass" or polling.polls(command)


def hook_input(command, cwd=CWD, **kw):
    return json.dumps({"session_id": "s", "transcript_path": "/home/you/proj.worktrees/sleep/git-rm.jsonl", "cwd": cwd,
                       "tool_name": "Bash", "tool_input": {"command": command, "description": "git worktree prune"}},
                      separators=(",", ":"), ensure_ascii=False, **kw)


def variants(c):
    q = c.replace("'", "'\\''")
    d = c.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")
    yield from (c, f"true && {c}", f"{c} && true", f"true; {c}", f"true || {c}", f"echo x | {c}", f"{c} | tail -1",
                f"echo $({c})", f"x=`{c}`", f"({c})", f"{{ {c}; }}", f"if true; then {c}; fi", f"cd /tmp\n{c}\necho done",
                f"bash -c '{q}'", f'bash -lc "{d}"', f"eval '{q}'",
                f"sudo env X=1 {c}", f"cmd='{q}'; $cmd", f"X='a b' {c}",
                # a backslash that ends a comment, or is itself escaped, does not continue the line
                f"# from C:\\tmp\\\n{c}", f"ls # x\\\n{c}", f"echo a\\\\\n{c}")
    words = c.split(" ")
    for i, w in enumerate(words[:4]):
        if len(w) > 1 and w.replace("-", "").isalnum():
            for x in (f'"{w}"', f"'{w}'", f'{w[0]}""{w[1:]}', f"{w[0]}\\{w[1:]}", f"$'{w}'", f"{w[0]}\\\n{w[1:]}"):
                yield " ".join([*words[:i], x, *words[i + 1:]])
    if len(words) > 1:
        yield " \\\n  ".join(words)
        yield "\t".join(words)
        yield "/usr/bin/" + c


def collected_examples():
    seen: dict[str, None] = {}
    real_hits, real_polls = rules.hits, polling.polls

    def hits(rule, call, *a):
        seen[call.command if call.command is not None else shlex.join(call.argv or ())] = None
        return real_hits(rule, call, *a)

    def polls(command):
        seen[command] = None
        return real_polls(command)

    with mock.patch.object(rules, "hits", hits), mock.patch.object(polling, "polls", polls):
        suite = unittest.defaultTestLoader.loadTestsFromNames(SOURCES)
        result = unittest.TextTestRunner(stream=io.StringIO()).run(suite)
    assert result.wasSuccessful(), result.errors + result.failures
    return list(seen)


@unittest.skipUnless(sys.platform == "linux", "the filter is installed on WSL only")
class FilterTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.program = os.path.join(cls.tmp.name, "filter.awk")
        cls.write(cls.program, gen_filter.render(M.guardrails.rules))

    @staticmethod
    def write(path, text):
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)

    def skips(self, stdin, program=None, awk="awk"):
        r = subprocess.run([awk, "-f", program or self.program], input=stdin + "\n", capture_output=True, text=True,
                           env={**os.environ, "LC_ALL": "C"})
        self.assertEqual(r.stderr, "")
        return r.returncode == gen_filter.SKIP

    def batch(self, inputs, awk="awk"):
        """skips() for many inputs in one awk process."""
        with open(self.program, encoding="utf-8") as f:
            text = f.read()
        self.assertIn(gen_filter.MAIN, text)
        path = os.path.join(self.tmp.name, "batch.awk")
        self.write(path, text.replace(gen_filter.MAIN, "{ s = $0; print verdict() }\n"))
        r = subprocess.run([awk, "-f", path], input="".join(i + "\n" for i in inputs), capture_output=True, text=True,
                           env={**os.environ, "LC_ALL": "C"})
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        out = [line == str(gen_filter.SKIP) for line in r.stdout.splitlines()]
        self.assertEqual(len(out), len(inputs))
        return out

    def test_every_refused_example_and_its_wrapped_forms_reach_the_guard(self):
        examples = [c for c in collected_examples() if refused(c)]
        self.assertGreater(len(examples), 100)
        forms = {v for c in examples for v in variants(c) if refused(v)}
        self.assertGreater(len(forms), 2000)
        forms = sorted(forms)
        # the batch program still skips, so a pass below is not vacuous
        self.assertEqual(self.batch([hook_input("ls"), hook_input("pkill x"), hook_input("ls")]), [True, False, True])
        for awk in filter(shutil.which, ("mawk", "gawk")):
            skipped = self.batch([hook_input(v) for v in forms], awk)
            self.assertEqual([v for v, skip in zip(forms, skipped) if skip], [], awk)

    def test_ordinary_commands_are_skipped(self):
        for c in ("ls -la", "git status --short", "git log --oneline -5 && git diff", "cat a.txt | grep -n foo",
                  "python3 tests/run.py --changed", "find . -name '*.py' | wc -l", "gh pr view 3", "echo \"ünï\"",
                  "printf 'a\\nb'", "cargo build --release", "grep -rn format perm/", "stile worktree state"):
            self.assertTrue(self.skips(hook_input(c)), c)

    def test_input_it_cannot_read_runs_the_guard(self):
        for text in ("", "not json", "{}", hook_input("ls", cwd="/mnt/c/x"), hook_input("ls", cwd="/home/../mnt/c"),
                     hook_input("ls \x1b"), hook_input("ls").replace('"cwd"', '"other"'),
                     hook_input("ls")[:-1] + ',"command":"pkill -f x"}', hook_input("ls").replace(",", ",\n")):
            self.assertFalse(self.skips(text), text)

    def test_a_rule_the_text_cannot_tell_runs_the_guard_every_time(self):
        from stile.machine import Match, Rule
        for match in (Match(regex="(a|b)"), Match(cwd_under="/srv"), Match(flags_any=("-f",))):
            path = os.path.join(self.tmp.name, "all.awk")
            self.write(path, gen_filter.render((Rule("G-X", ("wsl",), match, "u", "w", ("claude",)),)))
            self.assertFalse(self.skips(hook_input("ls"), path), match)

    def test_a_comment_ending_in_a_backslash_hides_nothing(self):
        for c in ("# from C:\\tmp\\\ngit worktree prune", "ls # x\\\npkill -f foo",
                  "# x\\\np\\\nkill -f foo"):
            self.assertFalse(self.skips(hook_input(c)), c)

    def test_a_reads_name_with_an_option_or_a_path_still_reaches_the_guard(self):
        from stile.machine import Match, Rule
        rule = Rule("G-X", ("wsl",), Match(reads=("/opt/bin/tool -f",)), "u", "w", ("claude",))
        path = os.path.join(self.tmp.name, "reads.awk")
        self.write(path, gen_filter.render((rule,)))
        for c in ("tool -xf a", "/usr/bin/tool -f", "python3 -mtool -f"):
            self.assertFalse(self.skips(hook_input(c), path), c)
        self.assertTrue(refused("/opt/bin/tool -xf a", (rule,)))

    def write_inputs(self):
        """A whole-file write as each program sends it, with content that looks like anything."""
        content = 'pkill -f x\n"tool_name":"Bash" "command":"sleep 100" <a> \\u0041 $(git worktree prune)\n' * 3
        claude = {"session_id": "s", "cwd": CWD, "tool_name": "Write",
                  "tool_input": {"file_path": f"{CWD}/a", "content": content}}
        agy = {"conversationId": "s", "cwd": CWD,
               "toolCall": {"name": "write_file", "args": {"Path": f"{CWD}/a", "Content": content, "Overwrite": True}}}
        return [json.dumps(e, separators=(",", ":")) for e in (claude, agy)]

    def test_a_write_is_skipped_only_while_no_repo_declares_a_write_rule(self):
        path = os.path.join(self.tmp.name, "writes.awk")
        self.write(path, gen_filter.render(M.guardrails.rules, writes=True))
        for event in self.write_inputs():
            self.assertTrue(self.skips(event), event)
            self.assertFalse(self.skips(event, path), event)
        agy_command = json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}}}, separators=(",", ":"))
        self.assertFalse(self.skips(agy_command))
        # an agy command reaches the guard even when another argument is named as Claude names the command
        stray = json.dumps({"cwd": CWD, "toolCall": {"name": "run_command", "args": {"CommandLine": "pkill -f x", "command": "ls"}}},
                           separators=(",", ":"))
        self.assertFalse(self.skips(stray))
        both = self.write_inputs()[1][:-1] + ',"name":"write_file"}'
        self.assertFalse(self.skips(both))

    def test_a_rule_the_text_cannot_tell_still_skips_a_write(self):
        from stile.machine import Match, Rule
        path = os.path.join(self.tmp.name, "all-writes.awk")
        self.write(path, gen_filter.render((Rule("G-X", ("wsl",), Match(regex="(a|b)"), "u", "w", ("claude",)),)))
        for event in self.write_inputs():
            self.assertTrue(self.skips(event, path), event)

    def test_the_launcher_starts_no_python_for_a_write_in_either_program(self):
        home = tempfile.mkdtemp(dir=self.tmp.name)
        bin_dir = os.path.join(home, ".local/share/stile/bin")
        config = os.path.join(home, ".config/stile")
        os.makedirs(bin_dir)
        os.makedirs(config)
        shutil.copy(os.path.join(REPO, "bin", "stile"), bin_dir)
        for path in (os.path.join(bin_dir, "guard-filter.toml"), os.path.join(config, "machine.toml")):
            self.write(path, "same\n")
        python = os.path.join(home, "python")
        self.write(python, "#!/bin/sh\ncat >/dev/null\necho ran\n")
        os.chmod(python, 0o755)

        def run(event, *args):
            r = subprocess.run(["/bin/sh", os.path.join(bin_dir, "stile"), "hook", "pre-tool-use", *args],
                               input=event, text=True, capture_output=True,
                               env={"HOME": home, "PATH": os.environ["PATH"], "STILE_PYTHON": python})
            self.assertEqual((r.returncode, r.stderr), (0, ""))
            return r.stdout

        claude, agy = self.write_inputs()
        for writes, ran in ((False, False), (True, True)):
            self.write(os.path.join(bin_dir, "guard-filter.awk"), gen_filter.render(M.guardrails.rules, writes=writes))
            self.assertEqual(run(claude), "ran\n" if ran else "")
            self.assertEqual(run(agy, "--format", "agy"), "ran\n" if ran else "{}\n")

    def test_the_launcher_starts_no_python_before_a_model_call_while_no_warning_waits(self):
        home = tempfile.mkdtemp(dir=self.tmp.name)
        folder = os.path.join(paths_for("wsl", {"HOME": home}).state, "guard", "agy-warnings")
        python = os.path.join(home, "python")
        self.write(python, "#!/bin/sh\necho ran\n")
        os.chmod(python, 0o755)

        def run():
            r = subprocess.run(["/bin/sh", os.path.join(REPO, "bin", "stile"), "hook", "pre-invocation", "--format", "agy"],
                               input='{"conversationId": "c"}', text=True, capture_output=True,
                               env={"HOME": home, "PATH": os.environ["PATH"], "STILE_PYTHON": python})
            self.assertEqual((r.returncode, r.stderr), (0, ""))
            return r.stdout

        self.assertEqual(run(), "{}\n")
        os.makedirs(folder)
        self.assertEqual(run(), "{}\n")
        self.write(os.path.join(folder, "x.jsonl"), "{}\n")
        self.assertEqual(run(), "ran\n")

    def launch(self, command, *, changed=False, filtered=True, between=False, cached=None, then=None):
        """Install the launcher and run it, with a stand-in python that records its input. None: no Python started.
        `cached`: a manifest text for example-app cached before the install; `then(m, paths)` runs after it."""
        home = tempfile.mkdtemp(dir=self.tmp.name)
        paths = paths_for("wsl", {"HOME": home})
        os.makedirs(os.path.dirname(paths.machine_file))
        shutil.copy(os.path.join(REPO, "tests", "data", "machine.toml"), paths.machine_file)
        with open(paths.machine_file, "rb") as f:
            loaded = f.read() + (b"# as loaded, before an edit\n" if between else b"")
        m = dataclasses.replace(M, source=paths.machine_file, digest=digest_of(loaded))
        if cached is not None:
            manifest.write_cache(paths.state, "example-app", cached, "0" * 40)
        install.step_launcher(m, "wsl", False, paths)
        if then:
            then(m, paths)
        if changed:
            with open(paths.machine_file, "a", encoding="utf-8") as f:
                f.write("# edited since the install\n")
        if not filtered:
            os.remove(os.path.join(paths.bin, "guard-filter.awk"))
        launcher = os.path.join(paths.bin, "stile")
        seen = os.path.join(home, "seen")
        self.write(os.path.join(home, "python"), f"#!/bin/sh\ncat > {seen}\necho ran\n")
        os.chmod(os.path.join(home, "python"), 0o755)
        r = subprocess.run(["/bin/sh", launcher, "hook", "pre-tool-use"], input=hook_input(command), text=True,
                           capture_output=True, env={"HOME": home, "PATH": os.environ["PATH"],
                                                     "STILE_PYTHON": os.path.join(home, "python")})
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        if not os.path.exists(seen):
            self.assertEqual(r.stdout, "")
            return None
        self.assertEqual(r.stdout, "ran\n")
        with open(seen, encoding="utf-8") as f:
            return f.read()

    def test_the_launcher_starts_python_only_when_a_rule_can_match(self):
        self.assertIsNone(self.launch("ls -la"))
        self.assertEqual(self.launch("pkill -f x"), hook_input("pkill -f x") + "\n")
        self.assertIsNotNone(self.launch("ls -la", changed=True))
        self.assertIsNotNone(self.launch("ls -la", filtered=False))
        self.assertIsNotNone(self.launch("ls -la", between=True))  # machine.toml edited after install loaded it


    def test_a_repo_rules_refused_rows_reach_the_guard(self):
        rows = [(c, cwd) for c, cwd, expected in TABLE if expected == DENY]
        rules_ = manifest.attach(M, {"example-app": RULES}).repo("example-app").manifest.rules
        path = os.path.join(self.tmp.name, "repo.awk")
        self.write(path, gen_filter.render((*M.guardrails.rules, *rules_)))
        for c, cwd in rows:
            self.assertFalse(self.skips(hook_input(c, cwd), path), c)
        self.assertTrue(self.skips(hook_input("ls -la"), path))

    def test_the_installed_filter_holds_the_repo_rules(self):
        self.assertIsNone(self.launch("cargo build"))  # no repo declares it
        self.assertIsNotNone(self.launch("cargo build", cached=RULES))
        self.assertIsNone(self.launch("ls -la", cached=RULES))

    def test_a_manifest_cache_newer_than_the_filter_runs_the_guard_until_it_is_refreshed(self):
        def change(m, paths):
            manifest.write_cache(paths.state, "example-app", RULES, "1" * 40)

        def refresh(m, paths):
            change(m, paths)
            install.refresh_filter(m, "wsl", paths)

        self.assertIsNotNone(self.launch("ls -la", cached="", then=change))
        self.assertIsNotNone(self.launch("cargo build", cached="", then=refresh))
        self.assertIsNone(self.launch("ls -la", cached="", then=refresh))

    def test_a_cached_manifest_that_does_not_parse_adds_nothing(self):
        self.assertIsNone(self.launch("cargo build", cached="not toml ["))

    def test_manifest_refresh_regenerates_the_filter(self):
        args = argparse.Namespace(action="refresh", repo=None)
        with mock.patch.object(install, "refresh_filter") as refreshed, mock.patch.object(manifest, "refresh", lambda m, p, r, s: r), \
                mock.patch.dict(os.environ, {"HOME": self.tmp.name}):
            manifest.cmd_manifest(M, "wsl", args)
        refreshed.assert_called_once()


if __name__ == "__main__":
    unittest.main()
