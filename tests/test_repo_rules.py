"""Refusal rules a repo declares in .stile/manifest.toml (docs/adr/0007, 0014) and the repo a command acts on: one table
of commands, run through the Claude and the agy hook formats with the same decision."""
import json
import os
import tempfile
import unittest
from unittest import mock

from stile import manifest, runclass
from stile.errors import MachineError
from stile.guard import hook
from stile.paths import paths_for
from tests.test_guard_rules import M

ROOT = "/home/you/work"
CLONE = f"{ROOT}/example-app"
WT = f"{ROOT}/example-app.worktrees/topic"
OTHER = f"{ROOT}/example-lib"

RULES = """schema = 1
[[guard.rules]]
id = "G-CARGO"
match = { argv_any = [["cargo", "build"], ["cargo", "test"]] }
use = "pwsh -File ./pg.ps1 -Mode test"
why = "Plain cargo builds use every core."
allow_env = "EXAMPLE_ALLOW_CARGO"

[[guard.rules]]
id = "G-FIND-ROOT"
match = { argv = ["find", "/"] }
use = "find ."
why = "A search of the whole disk."
"""
APP = manifest.attach(M, {"example-app": RULES})

DENY, ALLOW = "deny", "allow"
MP = f"{WT}/Cargo.toml"
TABLE = (
    ("cargo test", CLONE, DENY),
    ("cargo test", WT, DENY),
    ("cargo test", f"{CLONE}/crates/x", DENY),
    (f"cargo test --manifest-path {MP}", ROOT, DENY),
    (f"cargo test --manifest-path={MP}", ROOT, DENY),
    ("cargo test --manifest-path example-app/Cargo.toml", ROOT, DENY),
    (f'cargo test --manifest-path "$PWD/Cargo.toml"', CLONE, DENY),
    ("cargo test", ROOT, ALLOW),
    (f"stile run --class normal -- cargo test --manifest-path {MP}", ROOT, DENY),
    ("stile run --class normal -- cargo test", CLONE, DENY),
    ("stile run --class=normal --name t cargo test", CLONE, DENY),
    (f"stile run --class normal --cwd {CLONE} -- cargo test", ROOT, DENY),
    (f"env -C {CLONE} cargo test", ROOT, DENY),
    ("env RUSTFLAGS=-g cargo build", CLONE, DENY),
    ("timeout 600 cargo build", CLONE, DENY),
    ("bash -c 'cargo build'", CLONE, DENY),
    (f"bash -c 'cd {CLONE} && cargo build'", ROOT, DENY),
    (f"cd {CLONE} && cargo build", ROOT, DENY),
    ("cd example-app && cargo build", ROOT, DENY),
    (f"cargo build --manifest-path {MP}", OTHER, DENY),
    ("cargo fmt", CLONE, ALLOW),
    ("pwsh -File ./pg.ps1 -Mode test", CLONE, ALLOW),
    (f"pwsh -File {CLONE}/pg.ps1 -Mode test", ROOT, ALLOW),
    ('echo "cargo build"', CLONE, ALLOW),
    ("grep 'cargo test' notes.md", CLONE, ALLOW),
    ('git commit -m "cargo build is refused now"', CLONE, ALLOW),
    ("cargo test", OTHER, ALLOW),
    (f"cd {OTHER} && cargo build", CLONE, ALLOW),
    (f"cd {CLONE} && ls && cd {OTHER} && cargo build", ROOT, ALLOW),
    ("find / -name x", CLONE, DENY),
    ("find . -name x", CLONE, ALLOW),
    ("EXAMPLE_ALLOW_CARGO=1 cargo test", CLONE, DENY),  # only the hook's own environment turns a rule off
)


def decide(command, cwd, fmt, m=APP, env=None):
    """The decision and message of one PreToolUse event, as `fmt` sends and reads it."""
    with tempfile.TemporaryDirectory() as home:
        paths = paths_for("wsl", {"HOME": home})
        if fmt == "agy":
            event = {"conversationId": "s", "cwd": cwd, "toolCall": {"name": "run_command", "args": {"CommandLine": command}}}
        else:
            event = {"session_id": "s", "cwd": cwd, "tool_name": "Bash", "tool_input": {"command": command}}
        out, code = hook.pre_tool_use(json.dumps(event), m=m, p="wsl", paths=paths, env={"HOME": "/home/you", **(env or {})}, fmt=fmt)
        assert code == 0
        errors = os.path.join(paths.state, "guard", "errors.log")
        assert not os.path.exists(errors), open(errors).read()
    d = json.loads(out or "{}")
    if fmt == "agy":
        return (DENY, d["reason"]) if d.get("decision") == "deny" else (ALLOW, "")
    inner = d.get("hookSpecificOutput", {})
    return (DENY, inner["permissionDecisionReason"]) if inner.get("permissionDecision") == "deny" else (ALLOW, "")


class HookTableTest(unittest.TestCase):
    def test_the_table_gives_the_same_decision_in_both_formats(self):
        for command, cwd, expected in TABLE:
            with self.subTest(command=command, cwd=cwd):
                claude, agy = decide(command, cwd, "claude"), decide(command, cwd, "agy")
                self.assertEqual(claude, agy)
                self.assertEqual(claude[0], expected)

    def test_the_message_names_the_repo_the_rule_and_what_to_use(self):
        _, why = decide("cargo test", CLONE, "claude")
        self.assertIn("[example-app:G-CARGO]", why)
        self.assertIn("Use: pwsh -File ./pg.ps1 -Mode test", why)

    def test_allow_env_in_the_hooks_environment_turns_the_rule_off(self):
        env = {"EXAMPLE_ALLOW_CARGO": "1"}
        self.assertEqual(decide("cargo test", CLONE, "claude", env=env)[0], ALLOW)
        self.assertEqual(decide("cargo test", CLONE, "agy", env=env)[0], ALLOW)
        self.assertEqual(decide("find / -name x", CLONE, "claude", env=env)[0], DENY)

    def test_the_rules_of_two_repos_both_apply(self):
        lib = 'schema = 1\n[[guard.rules]]\nid = "G-LIB"\nmatch = { argv = ["cargo"] }\nuse = "u"\nwhy = "w."\n'
        command = f"cargo build --manifest-path {MP}"
        for texts in ({"example-app": RULES}, {"example-lib": lib}, {"example-app": RULES, "example-lib": lib}):
            self.assertEqual(decide(command, OTHER, "claude", m=manifest.attach(M, texts))[0], DENY, list(texts))

    def test_a_manifest_that_does_not_parse_refuses_nothing(self):
        for text in ("not toml [", RULES + "nope = 1\n"):
            m = manifest.attach(M, {"example-app": text})
            self.assertTrue(m.repo("example-app").manifest_error, text)
            self.assertEqual(decide("cargo test", CLONE, "claude", m=m)[0], ALLOW)


class SchemaTest(unittest.TestCase):
    def bad(self, text, key):
        with self.assertRaises(MachineError) as e:
            manifest.parse(text, M.repo("example-app"), taken={r.id for r in M.guardrails.rules})
        self.assertIn(key, str(e.exception), text)

    def test_bad_rules_name_the_key(self):
        def rule(match='{ argv = ["x"] }', rid="G-X", extra=""):
            return f'schema = 1\n[[guard.rules]]\nid = "{rid}"\nmatch = {match}\nuse = "u"\nwhy = "w"\n{extra}'
        self.bad(rule('{ cwd_under = "/srv" }'), "guard.rules[0].match")
        self.bad(rule('{ argv = ["x"], reads = ["k"] }'), "reads")
        self.bad(rule(rid="G-PRUNE"), "guard.rules[0].id")
        self.bad(rule() + '[[guard.rules]]\nid = "G-X"\nmatch = { argv = ["y"] }\nuse = "u"\nwhy = "w"\n', "guard.rules[1].id")
        self.bad(rule(extra='enforcers = ["shim"]\n'), "enforcers")
        self.bad(rule(extra='allow_env = "a b"\n'), "allow_env")
        self.bad("schema = 1\n[guard]\nx = 1\n", "guard.x")


class ExampleTest(unittest.TestCase):
    def test_the_example_manifest_parses(self):
        with open(os.path.join(os.path.dirname(os.path.dirname(__file__)), "examples", "manifest.example.toml"), encoding="utf-8") as f:
            self.assertEqual([r.id for r in manifest.parse(f.read(), M.repo("example-app")).rules], ["G-CARGO"])


class LabelTest(unittest.TestCase):
    """stile#220: a run started outside every declared repo is labelled with the repo its command names."""

    def label(self, cmd, cwd=ROOT):
        with mock.patch.object(runclass.admit, "repo_of", return_value="work"), \
                mock.patch.object(runclass, "worktree_of", return_value="-"):
            return runclass.labels(M, "wsl", cmd, cwd)

    def test_a_manifest_path_into_a_worktree_gives_that_repo_and_worktree(self):
        for cmd in (["cargo", "test", "--manifest-path", MP], ["cargo", "test", f"--manifest-path={MP}"],
                    ["bash", "-c", f"cd {WT} && cargo test"]):
            self.assertEqual(self.label(cmd), ("example-app", "topic"), cmd)

    def test_two_repos_or_none_keep_the_old_label(self):
        for cmd in (["diff", f"{CLONE}/a", f"{OTHER}/a"], ["ls"], ["cargo", "test", "--manifest-path", "/srv/x/Cargo.toml"]):
            self.assertEqual(self.label(cmd), ("work", "-"), cmd)

    def test_a_start_folder_in_a_declared_repo_keeps_its_label(self):
        self.assertEqual(self.label(["cargo", "test", "--manifest-path", MP], cwd=OTHER), ("work", "-"))

    def test_two_worktrees_of_one_repo_give_the_repo_only(self):
        self.assertEqual(self.label(["diff", f"{WT}/a", f"{CLONE}/a"]), ("example-app", "-"))


if __name__ == "__main__":
    unittest.main()
