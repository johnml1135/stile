"""Refusal rules a repo declares in .stile/manifest.toml (docs/adr/0007, 0014) and the repo a command acts on: one table
of commands, run through the Claude and the agy hook formats with the same decision, and a row for every shipped rule."""
import argparse
import contextlib
import dataclasses
import json
import os
import re
import tempfile
import tomllib
import unittest
from unittest import mock

from stile import doctor, manifest, run, runclass
from stile.errors import MachineError
from stile.guard import gen_agy, gen_claude, hook, polling, writes
from stile.paths import paths_for
from tests.test_guard_rules import M, FakeFacts

ROOT = "/home/you/work"
CLONE = f"{ROOT}/example-app"
WT = f"{ROOT}/example-app.worktrees/topic"
OTHER = f"{ROOT}/example-lib"

RULES = """schema = 1
[[guard.rules]]
id = "G-CARGO"
match = { argv_any = [["cargo", "build"], ["cargo", "test"], ["cargo", "run"]] }
use = "pwsh -File ./pg.ps1 -Mode test"
why = "Plain cargo builds use every core."
allow_env = "EXAMPLE_ALLOW_CARGO"

[[guard.rules]]
id = "G-FIND-ROOT"
match = { argv = ["find", "/"] }
use = "find ."
why = "A search of the whole disk."

[[guard.rules]]
id = "G-BY-REGEX"
match = { regex = 'cargo (build|test|clippy)' }
use = "pwsh -File ./pg.ps1 -Mode test"
why = "Plain cargo builds use every core."
allow_env = "EXAMPLE_ALLOW_CARGO"
"""
APP = manifest.attach(M, {"example-app": RULES})

DENY, WARN, ALLOW = "deny", "warn", "allow"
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
    # a regex meets each command that acts on the repo, from its start: a mention is not the command
    ("cargo clippy", CLONE, DENY),
    ("/usr/bin/cargo clippy", CLONE, DENY),
    ("bash -c 'cargo clippy'", CLONE, DENY),
    ('cargo clippy "', CLONE, ALLOW),  # a line that does not parse
    ('grep "cargo test" notes.md', CLONE, ALLOW),
    ('git commit -m "cargo build is refused"', CLONE, ALLOW),
    ("cat > notes.md <<'EOF'\nrun cargo test\nEOF", CLONE, ALLOW),
    (f"cd {OTHER} && cargo test && ls {CLONE}", ROOT, ALLOW),
    (f'gh pr comment 1 --body "do not cargo test" ; ls {CLONE}/x', ROOT, ALLOW),
    # options before the rule's next word
    ("cargo +nightly test", CLONE, DENY),
    ("cargo --locked test", CLONE, DENY),
    ("cargo --manifest-path a/Cargo.toml test", CLONE, DENY),
    ("cargo --config k=v test", CLONE, DENY),
    ("find -L / -name x", CLONE, DENY),
    ("cargo --offline nextest run", CLONE, ALLOW),
    ("cargo fmt -- test", CLONE, ALLOW),
    # wrappers
    (f"stile run --class normal -- env -C {CLONE} cargo test", ROOT, DENY),
    (f"stile run --class normal -- env --chdir={CLONE} cargo test", ROOT, DENY),
    (f"env -C {ROOT} stile run --class normal --cwd example-app -- cargo test", OTHER, DENY),
    ("timeout --kill-after 5 100 cargo test", CLONE, DENY),
    ('pwsh -NoProfile -Command "cargo test"', CLONE, DENY),
    (f"pwsh -Command 'Set-Location {CLONE}; cargo test'", ROOT, DENY),
)


def decide(command, cwd, fmt, m=APP, env=None, p="wsl", tool="Bash", facts=None):
    """The decision and message of one PreToolUse event, as `fmt` sends and reads it."""
    if fmt == "agy":
        event = {"conversationId": "s", "cwd": cwd, "toolCall": {"name": "run_command", "args": {"CommandLine": command}}}
    else:
        event = {"session_id": "s", "cwd": cwd, "tool_name": tool, "tool_input": {"command": command}}
    return send(event, fmt, m, env, p, facts)


def send(event, fmt, m, env=None, p="wsl", facts=None):
    with tempfile.TemporaryDirectory() as home:
        paths = paths_for("wsl", {"HOME": home})
        with mock.patch.object(hook, "GitFacts", lambda *_: facts) if facts else contextlib.nullcontext():
            out, code = hook.pre_tool_use(json.dumps(event), m=m, p=p, paths=paths,
                                          env={"HOME": "/home/you", **(env or {})}, fmt=fmt)
        assert code == 0
        # agy's answer has no place for a warning: it is shown before the conversation's next model call
        later = json.loads(hook.pre_invocation(json.dumps({"conversationId": "s"}), paths=paths)) if fmt == "agy" else {}
        errors = os.path.join(paths.state, "guard", "errors.log")
        assert not os.path.exists(errors), open(errors).read()
    d = json.loads(out or "{}")
    if fmt == "agy":
        assert d.get("decision", "deny") == "deny", d  # never an "allow"
        if d:
            return DENY, d["reason"]
        steps = later.get("injectSteps", [])
        return (WARN, "\n".join(s["systemMessage"]["systemMessage"] for s in steps)) if steps else (ALLOW, "")
    inner = d.get("hookSpecificOutput", {})
    if inner.get("permissionDecision") == "deny":
        return DENY, inner["permissionDecisionReason"]
    # Claude's model reads additionalContext only; the top-level systemMessage is for the user
    if "additionalContext" not in inner:
        assert "systemMessage" not in d, d
        return ALLOW, ""
    assert inner["hookEventName"] == "PreToolUse" and "permissionDecision" not in inner, d
    assert d.get("systemMessage") == inner["additionalContext"], d
    return WARN, inner["additionalContext"]


# Every shipped rule, refused or warned at least once, with polling and the queue agents' limits.
OTHER_FS = "/mnt/d/repos/proj"
ON_MAIN, ON_OTHER = FakeFacts("wsl", main=[CLONE]), FakeFacts("wsl", other=[CLONE])
REVIEWER = {"STILE_QUEUE_AGENT": "q", "STILE_QUEUE_ROLE": "reviewer"}
IMPLEMENTER = {"STILE_QUEUE_AGENT": "q", "STILE_QUEUE_ROLE": "implementer", "STILE_QUEUE_BRANCH": "topic"}
EVERY_RULE = (
    ("git worktree prune", CLONE, DENY, {}),
    (f"git worktree add -b feat {OTHER_FS}-wt", CLONE, DENY, {}),
    (f"git worktree remove {OTHER_FS}-wt", CLONE, DENY, {}),
    ("git worktree remove ../wt", CLONE, DENY, {}),
    (f"rm -rf {CLONE}", ROOT, DENY, {}),
    ("git commit -m x", CLONE, DENY, {"facts": ON_MAIN}),
    ("git commit -m x", CLONE, WARN, {"facts": ON_OTHER}),
    ("ls", OTHER_FS, WARN, {}),
    ("npm run build", OTHER_FS, WARN, {}),
    (f"dotnet build {OTHER_FS}/x.sln", ROOT, WARN, {}),
    (r"Get-ChildItem \\wsl.localhost\Ubuntu\home", "D:\\repos", WARN, {"p": "windows", "tool": "PowerShell"}),
    ("pkill -f server", CLONE, DENY, {}),
    ("wsl --shutdown", CLONE, DENY, {}),
    ("echo 3 > /proc/sys/vm/drop_caches", CLONE, WARN, {}),
    ("cat owner.key", CLONE, DENY, {}),
    ("STILE_ALLOW=1 ls", CLONE, DENY, {}),
    ("sleep 120", CLONE, DENY, {}),
    ("cargo test", CLONE, DENY, {}),
    ("find / -name x", CLONE, DENY, {}),
    ("cargo clippy", CLONE, DENY, {}),
    ("git push origin topic", CLONE, DENY, {"env": REVIEWER}),
    ("gh pr merge 1", CLONE, DENY, {"env": IMPLEMENTER}),
    ("git push origin other", CLONE, DENY, {"env": IMPLEMENTER}),
    ("git push -u origin topic", CLONE, ALLOW, {"env": IMPLEMENTER}),
)


def shipped_rule_ids() -> set[str]:
    """The rules of the test machine file, the example files, this file's manifest and the built-in polling rule."""
    ids = {r.id for r in M.guardrails.rules} | {polling.RULE_ID}
    examples = os.path.join(os.path.dirname(os.path.dirname(__file__)), "examples")
    for name in ("machine.example.toml", "manifest.example.toml"):
        with open(os.path.join(examples, name), "rb") as f:
            data = tomllib.load(f)
        guard = data.get("guardrails", data.get("guard"))
        ids |= {r["id"] for r in (*guard["rules"], *guard.get("write_rules", ()))}
    return ids | {r.id for r in APP.repo("example-app").manifest.rules}


class EveryRuleTest(unittest.TestCase):
    def test_every_rule_gives_the_same_decision_and_message_in_both_formats(self):
        differ = {d.name for d in gen_agy.DIFFERENCES if d.kind == "message"}  # the declared messages may differ
        named = set()
        for command, cwd, expected, kw in EVERY_RULE:
            with self.subTest(command=command, cwd=cwd, env=kw.get("env")):
                claude = decide(command, cwd, "claude", **kw)
                agy = decide(command, cwd, "agy", **{k: v for k, v in kw.items() if k != "tool"})
                found = re.search(r"\[(?:[\w-]+:)?(G-[A-Z0-9-]+)\]", claude[1])
                rule = found.group(1) if found else None
                named.add(rule)
                self.assertEqual((claude[0], agy[0]), (expected, expected))
                if rule not in differ:
                    self.assertEqual(claude[1], agy[1])
        with open(EXAMPLE, encoding="utf-8") as f:
            example = f.read()
        with write_tree() as root:
            m = machine_at(root, {"example-app": example})
            big = lines(root, "example-app/big.py", 2000)
            claude, agy = (write(big, root, fmt, m=m) for fmt in ("claude", "agy"))
            self.assertEqual(claude, agy)
            self.assertEqual(claude[0], DENY)
            named.add(re.search(r"\[[\w-]+:(G-[A-Z0-9-]+)\]", claude[1]).group(1))
        self.assertEqual(shipped_rule_ids() - named, set(), "rules with no refused or warned row in EVERY_RULE")

    def test_the_programs_differ_only_in_the_hook_events_the_list_declares(self):
        paths = paths_for("wsl", {"HOME": "/h"})
        claude = {e.event for e in gen_claude.entries_for("wsl", paths)}
        agy = set(gen_agy.hook_spec("wsl", paths))
        declared = {d.name for d in gen_agy.DIFFERENCES if d.kind == "event"}
        self.assertEqual((claude ^ agy) - declared, set())
        self.assertIn("PreInvocation", agy)
        for d in gen_agy.DIFFERENCES:
            self.assertTrue(d.reason and d.instead, d.name)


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

    def test_an_option_the_prefix_names_still_counts_when_it_is_stepped_over(self):
        text = 'schema = 1\n[[guard.rules]]\nid = "G-R"\nmatch = { argv = ["cargo", "test", "--release"] }\nuse = "u"\nwhy = "w"\n'
        m = manifest.attach(M, {"example-app": text})
        for command, expected in (("cargo --release test", DENY), ("cargo +nightly test --release", DENY),
                                  ("cargo test --release", DENY), ("cargo +nightly test", ALLOW)):
            with self.subTest(command):
                self.assertEqual(decide(command, CLONE, "claude", m=m)[0], expected)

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
        self.bad(rule('{ flags_any = ["-f"] }'), "cannot narrow")
        self.bad(rule("{ regex = 'a.b' }"), "cannot narrow")
        self.bad(rule() + '[[guard.rules]]\nid = "G-X"\nmatch = { argv = ["y"] }\nuse = "u"\nwhy = "w"\n', "guard.rules[1].id")
        self.bad(rule(extra='enforcers = ["shim"]\n'), "enforcers")
        self.bad(rule(extra='allow_env = "a b"\n'), "allow_env")
        self.bad("schema = 1\n[guard]\nx = 1\n", "guard.x")

    def test_a_rule_the_filter_can_narrow_is_accepted(self):
        for match in ("{ argv = ['x'], regex = 'a.b' }", "{ regex = 'abc' }", "{ argv = ['x'], flags_any = ['-f'] }"):
            text = f'schema = 1\n[[guard.rules]]\nid = "G-X"\nmatch = {match}\nuse = "u"\nwhy = "w"\n'
            self.assertEqual(len(manifest.parse(text, M.repo("example-app")).rules), 1, match)

    def test_a_rule_with_a_machine_rules_id_is_the_only_thing_dropped(self):
        text = RULES + '\n[[guard.rules]]\nid = "G-PRUNE"\nmatch = { argv = ["x"] }\nuse = "u"\nwhy = "w"\n'
        m = manifest.attach(M, {"example-app": text})
        mf = m.repo("example-app").manifest
        self.assertEqual([r.id for r in mf.rules], ["G-CARGO", "G-FIND-ROOT", "G-BY-REGEX"])
        self.assertEqual(mf.dropped_rules, ("G-PRUNE",))
        self.assertEqual(decide("cargo test", CLONE, "claude", m=m)[0], DENY)
        [result] = [r for r in doctor.check_dm1(m, "wsl", None) if r.detail["repo"] == "example-app"]
        self.assertEqual(result.status, "warn")
        self.assertIn("G-PRUNE", result.summary)


class RegexThatNeverMatchesTest(unittest.TestCase):
    def dm1(self, regex):
        text = f"schema = 1\n[[guard.rules]]\nid = \"G-R\"\nmatch = {{ argv = [\"x\"], regex = '{regex}' }}\nuse = \"u\"\nwhy = \"w\"\n"
        m = manifest.attach(M, {"example-app": text})
        self.assertEqual(m.repo("example-app").manifest_error, "", regex)
        [result] = [r for r in doctor.check_dm1(m, "wsl", None) if r.detail["repo"] == "example-app"]
        return result

    def test_a_regex_no_command_can_meet_is_warned(self):
        for regex in (r"./build\.sh", r"\./build\.sh", r"^\./build", "MSBuild /t", "^dotNet test", "--release build",
                      r"-Mode test", r"\bMake all"):
            with self.subTest(regex):
                result = self.dm1(regex)
                self.assertEqual(result.status, "warn")
                self.assertIn("G-R", result.summary)

    def test_a_regex_that_can_meet_one_is_not(self):
        for regex in ("cargo (build|test)", r"make\s+All", "git commit -S", "(?i)MSBuild", "Make all|make all", "X?make all",
                      r"\S+ build", "[Mm]ake all", r".cargo test"):
            with self.subTest(regex):
                self.assertEqual(self.dm1(regex).status, "ok")


# TOML and regex text that raises something other than a schema error
BLOWS_UP = (
    RULES.replace("cargo (build|test|clippy)", "a{99999999999}"),
    RULES.replace("cargo (build|test|clippy)", "(" * 3000 + "abc" + ")" * 3000),
    "schema = 1\nx = " + "[" * 100_000,
)


class BrokenManifestTest(unittest.TestCase):
    def test_any_error_is_this_repos_manifest_error_and_a_refresh_recovers(self):
        for i, text in enumerate(BLOWS_UP):
            with self.subTest(i), tempfile.TemporaryDirectory() as state:
                manifest.write_cache(state, "example-app", text, "0" * 40)
                m = manifest.attach_cached(M, "wsl", state)
                self.assertTrue(m.repo("example-app").manifest_error)
                self.assertEqual(decide("git worktree prune", CLONE, "claude", m=m)[0], DENY)
                head = mock.Mock(code=0, out="1" * 40 + "\n", err="")
                listed = mock.Mock(code=0, out=manifest.MANIFEST_PATH, err="")
                shown = mock.Mock(code=0, out=RULES, err="")
                with mock.patch.object(manifest.gitx, "run_git", side_effect=[head, listed, shown]), \
                        mock.patch.object(manifest.os.path, "isdir", return_value=True):
                    repo, status = manifest.refresh_status(m, "wsl", m.repo("example-app"), state)
                self.assertEqual((status, repo.manifest_error, len(repo.manifest.rules)), ("ok", "", 3))


class MachineRulesBehindStileRunTest(unittest.TestCase):
    def test_a_machine_rule_sees_the_command_on_this_placement_only(self):
        for command, expected in (
                ("stile run --class normal -- git worktree prune", DENY),
                (f"stile run --class normal -- rm -rf {CLONE}", DENY),
                ("stile run --placement wsl -- git worktree prune", DENY),
                ("stile run --placement windows -- git worktree prune", ALLOW),
                ("stile run --placement windows --cwd 'D:\\repos\\example-app' -- git worktree add 'D:\\repos\\x'", ALLOW)):
            with self.subTest(command):
                self.assertEqual(decide(command, CLONE, "claude", m=M)[0], expected)


class WindowsTest(unittest.TestCase):
    def test_powershell_on_windows_in_both_formats(self):
        clone = "D:\\repos\\example-app"
        for command, cwd, expected in (("cargo test", clone, DENY), (f"Set-Location {clone}; cargo test", "D:\\repos", DENY),
                                       ("cargo +nightly test --manifest-path D:\\repos\\example-app\\Cargo.toml", "D:\\repos", DENY),
                                       ('Select-String "cargo test" notes.md', clone, ALLOW)):
            with self.subTest(command):
                self.assertEqual(decide(command, cwd, "claude", p="windows", tool="PowerShell")[0], expected)
                self.assertEqual(decide(command, cwd, "agy", p="windows")[0], expected)


HOST = "windows" if os.name == "nt" else "wsl"
EXAMPLE = os.path.join(os.path.dirname(os.path.dirname(__file__)), "examples", "manifest.example.toml")
WRITE_RULES = """schema = 1
[[guard.write_rules]]
id = "G-BIG"
max_lines = 3
use = "edit the part that changes"
why = "A whole-file write drops code."
allow_env = "EXAMPLE_ALLOW_BIG"
"""


@contextlib.contextmanager
def write_tree():
    """A real repos root: example-app with a linked worktree, and example-lib."""
    with tempfile.TemporaryDirectory() as tmp:
        root = os.path.realpath(tmp)
        for folder in ("example-app/.git", "example-app/src", "example-app.worktrees/topic/src", "example-lib/.git"):
            os.makedirs(os.path.join(root, folder))
        with open(os.path.join(root, "example-app.worktrees/topic/.git"), "w") as f:
            f.write(f"gitdir: {root}/example-app/.git/worktrees/topic\n")
        yield root


def lines(root, name, n, end="\n"):
    path = os.path.join(root, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(("\n".join("x" for _ in range(n)) + end).encode())
    return path


def machine_at(root, texts):
    """M with its repos under `root`, carrying these manifests."""
    repos = tuple(dataclasses.replace(r, worktrees={**r.worktrees, HOST: os.path.join(root, f"{r.name}.worktrees")})
                  if r.name in ("example-app", "example-lib") else r for r in M.repos)
    placements = {**M.placements, HOST: dataclasses.replace(M.placements[HOST], repos_root=root)}
    return manifest.attach(dataclasses.replace(M, repos=repos, placements=placements), texts)


def write(path, cwd, fmt, m, env=None, append=None, edit=False):
    """The decision for one whole-file write (or, with `edit`, a part replacement)."""
    if fmt == "agy":
        args = {"Path": path, "Content": "new\n", **({} if append is None else {"Append": append})}
        event = {"conversationId": "s", "cwd": cwd, "toolCall": {"name": "edit_file" if edit else "write_file", "args": args}}
    else:
        event = {"session_id": "s", "cwd": cwd, "tool_name": "Edit" if edit else "Write",
                 "tool_input": {"file_path": path, "content": "new\n"}}
    return send(event, fmt, m, env, HOST)


class WriteRuleTest(unittest.TestCase):
    def setUp(self):
        tree = write_tree()
        self.root = tree.__enter__()
        self.addCleanup(tree.__exit__, None, None, None)
        self.m = machine_at(self.root, {"example-app": WRITE_RULES})
        self.big = lines(self.root, "example-app/src/big.py", 4)
        lines(self.root, "example-app/src/at-limit.py", 3)
        lines(self.root, "example-app.worktrees/topic/src/big.py", 4)
        lines(self.root, "example-lib/big.py", 40)

    def both(self, path, cwd=None, **kw):
        cwd = cwd or self.root
        claude, agy = (write(path, cwd, fmt, self.m, **kw) for fmt in ("claude", "agy"))
        self.assertEqual(claude, agy)
        return claude

    def test_the_table(self):
        app, other = os.path.join(self.root, "example-app"), os.path.join(self.root, "example-lib")
        for path, cwd, expected in (
                (self.big, None, DENY),
                ("src/big.py", app, DENY),
                ("big.py", os.path.join(app, "src"), DENY),
                (os.path.join(self.root, "example-app.worktrees/topic/src/big.py"), None, DENY),
                (os.path.join(app, "src/at-limit.py"), None, ALLOW),
                (os.path.join(app, "src/new.py"), None, ALLOW),
                (os.path.join(app, "src"), None, ALLOW),
                (os.path.join(other, "big.py"), app, ALLOW),
                (os.path.join(other, "../example-app/src/big.py"), None, DENY),
                ("../example-app/src/big.py", other, DENY),
                (os.path.join(app, "../example-lib/big.py"), None, ALLOW)):
            with self.subTest(path=path, cwd=cwd):
                self.assertEqual(self.both(path, cwd)[0], expected)

    @unittest.skipIf(os.name == "nt", "symbolic links need a privilege on Windows")
    def test_a_link_is_judged_by_the_file_it_would_write(self):
        into = os.path.join(self.root, "example-lib", "link.py")
        os.symlink(self.big, into)
        self.assertEqual(self.both(into)[0], DENY)
        out = os.path.join(self.root, "example-app", "out.py")
        os.symlink(os.path.join(self.root, "example-lib", "big.py"), out)
        self.assertEqual(self.both(out)[0], ALLOW)

    def test_an_edit_replaces_a_part_and_passes(self):
        self.assertEqual(self.both(self.big, edit=True)[0], ALLOW)

    def test_an_append_in_agy_is_not_an_overwrite(self):
        for append, expected in ((True, ALLOW), ("true", ALLOW), (False, DENY), ("false", DENY)):
            with self.subTest(append=append):
                self.assertEqual(write(self.big, self.root, "agy", self.m, append=append)[0], expected)

    def test_the_message_names_the_rule_the_reason_and_what_to_use(self):
        _, why = self.both(self.big)
        for part in ("[example-app:G-BIG]", "A whole-file write drops code.", "Use: edit the part that changes"):
            self.assertIn(part, why)

    def test_allow_env_turns_the_rule_off_and_blocks_false_only_warns(self):
        self.assertEqual(self.both(self.big, env={"EXAMPLE_ALLOW_BIG": "1"})[0], ALLOW)
        self.m = machine_at(self.root, {"example-app": WRITE_RULES + "blocks = false\n"})
        self.assertEqual(self.both(self.big)[0], WARN)

    def test_placements_and_stile_allow(self):
        self.assertEqual(self.both(self.big, env={"STILE_ALLOW": "1"})[0], DENY)
        away = "windows" if HOST == "wsl" else "wsl"
        self.m = machine_at(self.root, {"example-app": WRITE_RULES + f'placements = ["{away}"]\n'})
        self.assertEqual(self.both(self.big)[0], ALLOW)

    def test_paths_are_globs_from_the_root_of_the_clone_or_worktree(self):
        self.m = machine_at(self.root, {"example-app": WRITE_RULES + 'paths = ["src/*.py"]\n'})
        for name, expected in (("example-app/src/big.py", DENY), ("example-app.worktrees/topic/src/big.py", DENY),
                               ("example-app/big.py", ALLOW), ("example-app/lib/src/big.py", ALLOW),
                               ("example-app.worktrees/fix/a/src/big.py", ALLOW),
                               ("example-app.worktrees/fix/src/big.py", DENY)):
            with self.subTest(name):
                self.assertEqual(self.both(lines(self.root, name, 4))[0], expected)

    def test_a_linked_worktree_inside_the_clone_is_a_root_of_its_own(self):
        self.m = machine_at(self.root, {"example-app": WRITE_RULES + 'paths = ["src/*.py"]\n'})
        path = lines(self.root, "example-app/.claude/worktrees/x/src/big.py", 4)
        with open(os.path.join(self.root, "example-app/.claude/worktrees/x/.git"), "w") as f:
            f.write(f"gitdir: {self.root}/example-app/.git/worktrees/x\n")
        self.assertEqual(self.both(path)[0], DENY)


class LineCountTest(unittest.TestCase):
    def test_lines_are_counted_up_to_the_limit_and_a_bounded_number_of_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            for n, end, longer in ((3, "\n", False), (3, "", False), (4, "\n", True), (4, "", True)):
                self.assertEqual(writes.longer_than(lines(tmp, "f", n, end), 3), longer, (n, end))
            long_line = os.path.join(tmp, "long")
            with open(long_line, "wb") as f:
                f.write(b"x" * (writes.MAX_BYTES + 10) + b"\n" * 10)
            self.assertFalse(writes.longer_than(long_line, 3))
            self.assertFalse(writes.longer_than(os.path.join(tmp, "none"), 3))
            self.assertFalse(writes.longer_than(tmp, 3))

    @unittest.skipUnless(hasattr(os, "mkfifo"), "no named pipes")
    def test_a_named_pipe_is_not_opened(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.mkfifo(os.path.join(tmp, "p"))
            self.assertFalse(writes.longer_than(os.path.join(tmp, "p"), 0))


class WriteSchemaTest(unittest.TestCase):
    bad = SchemaTest.bad

    def test_bad_write_rules_name_the_key(self):
        def rule(rid="G-X", limit="max_lines = 3", extra=""):
            return f'schema = 1\n[[guard.write_rules]]\nid = "{rid}"\n{limit}\nuse = "u"\nwhy = "w"\n{extra}'
        self.bad(rule(limit=""), "max_lines")
        self.bad(rule(limit="max_lines = 0"), "max_lines")
        self.bad(rule(limit='max_lines = "3"'), "max_lines")
        self.bad(rule(extra='match = { argv = ["x"] }\n'), "match")
        self.bad(rule(extra='paths = ["/abs"]\n'), "paths")
        self.bad(rule(extra="paths = []\n"), "paths")
        self.bad(rule() + rule()[len("schema = 1\n"):], "guard.write_rules[1].id")
        command = '[[guard.rules]]\nid = "G-X"\nmatch = { argv = ["y"] }\nuse = "u"\nwhy = "w"\n'
        self.bad(rule() + command, "guard.write_rules[0].id")

    def test_a_write_rule_with_a_machine_rules_id_is_dropped(self):
        text = WRITE_RULES.replace("G-BIG", "G-PRUNE")
        m = manifest.attach(M, {"example-app": text})
        mf = m.repo("example-app").manifest
        self.assertEqual((mf.write_rules, mf.dropped_rules), ((), ("G-PRUNE",)))

    def test_bad_value_options_name_the_key(self):
        def rule(extra, match='{ argv = ["x", "y"] }'):
            return f'schema = 1\n[[guard.rules]]\nid = "G-X"\nmatch = {match}\nuse = "u"\nwhy = "w"\n{extra}\n'
        self.bad(rule('value_options = ["color"]'), "value_options")
        self.bad(rule("value_options = []"), "value_options")
        self.bad(rule('value_options = ["-Z"]', "{ regex = 'abc' }"), "value_options")


class ValueOptionsTest(unittest.TestCase):
    def test_the_value_of_a_listed_option_is_stepped_over_and_no_other(self):
        text = ('schema = 1\n[[guard.rules]]\nid = "G-C"\nmatch = { argv = ["cargo", "test"] }\n'
                'value_options = ["--color", "-Z"]\nuse = "u"\nwhy = "w"\n')
        m = manifest.attach(M, {"example-app": text})
        for command, expected in (("cargo --color always test", DENY), ("cargo -Z unstable-options test", DENY),
                                  ("cargo +nightly --color never --locked test", DENY), ("cargo --color=never test", DENY),
                                  ("cargo --colour always test", ALLOW), ("cargo --color test", ALLOW),
                                  ("cargo -Z test fmt", ALLOW)):
            with self.subTest(command):
                self.assertEqual(decide(command, CLONE, "claude", m=m)[0], expected)


class ExampleTest(unittest.TestCase):
    def test_the_example_manifest_parses(self):
        with open(os.path.join(os.path.dirname(os.path.dirname(__file__)), "examples", "manifest.example.toml"), encoding="utf-8") as f:
            mf = manifest.parse(f.read(), M.repo("example-app"))
        self.assertEqual(([r.id for r in mf.rules], [r.id for r in mf.write_rules]), (["G-CARGO"], ["G-LARGE-WRITE"]))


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

    def test_a_keyed_run_keeps_the_start_folders_reuse_scope_and_counts_for_the_named_repo(self):
        args = argparse.Namespace(klass="normal", placement=None, timeout=None, cwd=None, memory_max=None, key="k",
                                  reuse_pass="1h", detach=False, name=None, json=False)
        for cwd in ("/srv/a", "/srv/b"):
            with mock.patch.object(run.admit, "safe_cwd", return_value=cwd), mock.patch.object(run.detached, "sweep"), \
                    mock.patch.object(run, "_dirs", return_value=("/nowhere", "/nowhere")), \
                    mock.patch.object(run.results, "keyed", return_value=(0, "reused", None)) as keyed, \
                    mock.patch.object(runclass, "record_reuse") as counted:
                run._cmd_classed(M, "wsl", args, ["cargo", "test", "--manifest-path", MP])
            self.assertEqual(keyed.call_args.kwargs["repo"], os.path.basename(cwd))
            self.assertEqual(counted.call_args.args[3], "example-app")

    def test_two_worktrees_of_one_repo_give_the_repo_only(self):
        self.assertEqual(self.label(["diff", f"{WT}/a", f"{CLONE}/a"]), ("example-app", "-"))


if __name__ == "__main__":
    unittest.main()
