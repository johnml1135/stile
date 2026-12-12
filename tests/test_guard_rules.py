"""Guard rules: command parsing, matching per enforcer and the verdicts (spec 4.6.1, 4.6.2)."""
import fnmatch
import os
import tempfile
import tomllib
import unittest

from stile.guard import rules
from stile.guard.decide import Call, evaluate
from stile.guard.rules import GitFacts, derive_enforcers, parse_command
from stile.guard.state import GuardState
from stile.machine import Match
from tests.fixtures import validate

from tests.fixtures import git

HERE = os.path.dirname(__file__)


def example_machine():
    with open(os.path.join(HERE, "data", "machine.toml"), "rb") as f:
        return validate(tomllib.loads(f.read().decode("utf-8")), source="machine.toml", digest="0" * 64)


M = example_machine()
RULES = M.guardrails.rules
HOME_L = "/home/you/work/proj"
HOME_W = "D:\\repos\\proj"
CWD = {"wsl": HOME_L, "windows": HOME_W}
AGENT = {"CLAUDECODE": "1"}


class FakeFacts(GitFacts):
    """Git state per repo path, from sets, so no git runs."""

    def __init__(self, p, main=(), other=()):
        super().__init__(None, p)
        self.main, self.other = set(main), set(other)
        self.asked: list[str] = []

    def head_is_main(self, repo):
        self.asked.append(repo)
        return repo in self.main

    def branch_is_other(self, repo):
        self.asked.append(repo)
        return repo in self.other


def verdict(cmd=None, *, p="wsl", enforcer="claude", argv=None, cwd=None, mode="warn", facts=None, env=None,
            powershell=False, rules=None):
    call = Call(enforcer=enforcer, placement=p, argv=tuple(argv) if argv is not None else None, command=cmd,
                cwd=cwd or CWD[p], env=dict(AGENT if env is None else env), session="s", powershell=powershell)
    return evaluate(call, rules or RULES, GuardState(mode), facts=facts or FakeFacts(p))


def fired(cmd=None, **kw):
    v = verdict(cmd, **kw)
    return v.rule if v.action in ("warn", "block") else None


class RuleTest(unittest.TestCase):
    """One test per rule of 4.6.1: a positive and a negative for each enforcer it lists, and silence elsewhere."""

    def test_g_prune_positive_and_negative_per_enforcer(self):
        for p in ("wsl", "windows"):
            self.assertEqual(fired("git worktree prune", p=p), "G-PRUNE")
            self.assertEqual(fired("git worktree prune --dry-run -v", p=p), "G-PRUNE")
            self.assertIsNone(fired("git worktree list", p=p))
            self.assertIsNone(fired("echo git worktree prune", p=p))
            self.assertEqual(fired(enforcer="shim", argv=["git", "worktree", "prune"], p=p), "G-PRUNE")
            self.assertIsNone(fired(enforcer="shim", argv=["git", "worktree", "list"], p=p))
            self.assertEqual(fired(enforcer="codex", argv=["git", "worktree", "prune"], p=p), "G-PRUNE")
            self.assertIsNone(fired(enforcer="codex", argv=["git", "status"], p=p))

    def test_each_default_agent_env_name_marks_a_shim_call_as_an_agents(self):
        from stile.guard.decide import DEFAULT_AGENT_ENV, is_agent
        self.assertEqual(M.guardrails.agent_env, DEFAULT_AGENT_ENV)
        for name in ("CLAUDECODE", "CODEX_THREAD_ID", "CODEX_SANDBOX", "PI_CODING_AGENT"):  # pi sets PI_CODING_AGENT=true
            call = Call(enforcer="shim", placement="wsl", argv=("git", "status"), command=None, cwd=HOME_L,
                        env={name: "1"}, session=None)
            self.assertTrue(is_agent(call), name)
        self.assertFalse(is_agent(Call(enforcer="shim", placement="wsl", argv=("git", "status"), command=None,
                                       cwd=HOME_L, env={}, session=None)))

    def test_g_wt_add_positive_and_negative_per_enforcer(self):
        # dest on the other filesystem, or the repo (-C or cwd) on it
        self.assertEqual(fired("git worktree add -b feat /mnt/d/repos/wt"), "G-WT-ADD")
        self.assertEqual(fired("git worktree add ../wt", cwd="/mnt/d/repos/proj"), "G-WT-ADD")
        self.assertEqual(fired("git -C /mnt/d/repos/proj worktree add /home/you/wt"), "G-WT-ADD")
        self.assertEqual(fired("cd /mnt/d/repos/proj && git worktree add ../wt"), "G-WT-ADD")
        self.assertEqual(fired(enforcer="shim", argv=["git", "worktree", "add", "/mnt/c/x"]), "G-WT-ADD")
        # negatives: own filesystem, relative paths, option values that look like paths
        self.assertIsNone(fired("git worktree add -b feat ../wt"))
        self.assertIsNone(fired("git worktree add ~/wt"))
        self.assertIsNone(fired("git worktree add -b /mnt/d/x ../wt"))
        self.assertIsNone(fired("git worktree add --reason=/mnt/d/x --lock ../wt"))
        self.assertIsNone(fired(enforcer="shim", argv=["git", "worktree", "add", "../wt"]))
        # windows: a WSL UNC path is the other filesystem; Git Bash drive paths are this one
        self.assertEqual(fired("git worktree add //wsl.localhost/Ubuntu/home/you/wt", p="windows"), "G-WT-ADD")
        self.assertEqual(fired(r"git worktree add \\wsl$\Ubuntu\home\you\wt", p="windows", powershell=True),
                         "G-WT-ADD")
        self.assertIsNone(fired("git worktree add /h/repos/proj.worktrees/x", p="windows"))
        self.assertIsNone(fired("git worktree add ../x", p="windows"))
        self.assertIsNone(fired(r"git worktree add D:\repos\proj.worktrees\x", p="windows", powershell=True))
        # codex is not an enforcer of this rule
        self.assertIsNone(fired(enforcer="codex", argv=["git", "worktree", "add", "/mnt/c/x"]))

    def test_g_wt_other_positive_and_negative_per_enforcer(self):
        self.assertEqual(fired("git worktree remove /mnt/d/repos/wt"), "G-WT-OTHER")
        self.assertEqual(fired("git worktree move /home/you/wt /mnt/d/wt"), "G-WT-OTHER")  # any path argument
        self.assertEqual(fired("git worktree lock --reason x /mnt/d/wt"), "G-WT-OTHER")
        self.assertEqual(fired(enforcer="shim", argv=["git", "worktree", "remove", "--force", "/mnt/d/wt"]),
                         "G-WT-OTHER")
        self.assertEqual(fired("git worktree remove ../wt"), "G-WT-REMOVE")  # same placement: the hand-removal rule
        self.assertIsNone(fired("git worktree lock --reason /mnt/d/x /home/you/wt"))
        self.assertEqual(fired(enforcer="shim", argv=["git", "worktree", "remove", "/home/you/wt"]), "G-WT-REMOVE")
        self.assertEqual(fired("git worktree remove //wsl.localhost/Ubuntu/home/you/wt", p="windows"),
                         "G-WT-OTHER")
        self.assertEqual(fired("git worktree remove /h/repos/proj.worktrees/x", p="windows"), "G-WT-REMOVE")
        self.assertEqual(fired(enforcer="codex", argv=["git", "worktree", "remove", "/mnt/d/wt"]), "G-WT-REMOVE")

    def test_g_main_commit_positive_and_negative_per_enforcer(self):
        main = FakeFacts("wsl", main=[HOME_L, "/home/you/work/other"])
        for sub in ("commit -m x", "merge feat", "cherry-pick abc", "revert abc", "am p.patch", "rebase feat"):
            self.assertEqual(fired(f"git {sub}", facts=main), "G-MAIN-COMMIT", sub)
        self.assertEqual(fired("git -C ../other commit -m x", facts=main), "G-MAIN-COMMIT")
        self.assertEqual(fired(enforcer="shim", argv=["git", "commit", "-m", "x"], facts=main), "G-MAIN-COMMIT")
        # not on main, or not a committing subcommand, or a cd away from the main checkout first
        self.assertIsNone(fired("git commit -m x", facts=FakeFacts("wsl")))
        self.assertIsNone(fired("git status", facts=main))
        self.assertIsNone(fired("git log --merge", facts=main))
        self.assertIsNone(fired("cd ../proj.worktrees/feat && git commit -m x", facts=main))
        self.assertIsNone(fired(enforcer="shim", argv=["git", "commit"], facts=FakeFacts("wsl")))
        self.assertIsNone(fired(enforcer="codex", argv=["git", "commit"], facts=main))
        # recovery is exempt (flags_none): --abort and --quit of merge, rebase, cherry-pick, revert and am
        for sub in ("merge", "rebase", "cherry-pick", "revert", "am"):
            for flag in ("--abort", "--quit"):
                self.assertIsNone(fired(f"git {sub} {flag}", facts=main), (sub, flag))
                self.assertIsNone(fired(enforcer="shim", argv=["git", sub, flag], facts=main), (sub, flag))
        for cmd in ("git rebase --continue", "git cherry-pick --skip", "git merge feat", "git am --continue"):
            self.assertEqual(fired(cmd, facts=main), "G-MAIN-COMMIT", cmd)
        # git pull on main fires unless it only fast-forwards
        self.assertEqual(fired("git pull", facts=main), "G-MAIN-COMMIT")
        self.assertEqual(fired("git pull --rebase origin main", facts=main), "G-MAIN-COMMIT")
        self.assertIsNone(fired("git pull --ff-only", facts=main))
        self.assertIsNone(fired("git pull --ff-only", facts=FakeFacts("wsl")))
        # git state is read only after the argv prefix matched
        quiet = FakeFacts("wsl", main=[HOME_L])
        verdict("ls -la && echo done", facts=quiet)
        self.assertEqual(quiet.asked, [])

    def test_g_other_branch_positive_and_negative_per_enforcer(self):
        other = FakeFacts("wsl", other=[HOME_L])
        self.assertEqual(fired("git commit -am x", facts=other), "G-OTHER-BRANCH")
        self.assertEqual(fired("git rebase main", facts=other), "G-OTHER-BRANCH")
        self.assertEqual(fired(enforcer="shim", argv=["git", "merge", "x"], facts=other), "G-OTHER-BRANCH")
        self.assertIsNone(fired("git commit -am x", facts=FakeFacts("wsl")))
        self.assertIsNone(fired("git fetch windows", facts=other))
        for sub in ("merge", "rebase", "cherry-pick", "revert", "am"):
            self.assertIsNone(fired(f"git {sub} --abort", facts=other), sub)
            self.assertIsNone(fired(f"git {sub} --quit", facts=other), sub)
        self.assertEqual(fired("git rebase --continue", facts=other), "G-OTHER-BRANCH")
        self.assertIsNone(fired(enforcer="codex", argv=["git", "commit"], facts=other))

    def test_block_mode_blocks_only_destructive_rules(self):
        warn_only = {r.id for r in RULES if not r.blocks}
        self.assertEqual(warn_only, {"G-OTHER-BRANCH", "G-FS-CWD", "G-FS-BUILD", "G-FS-UNC", "G-DROP-CACHES"})
        v = verdict("ls", cwd="/mnt/d/repos/proj", mode="block")
        self.assertEqual((v.rule, v.action), ("G-FS-CWD", "warn"))
        self.assertNotIn("will be blocked", v.message)
        v = verdict("git worktree prune", mode="block")
        self.assertEqual((v.rule, v.action), ("G-PRUNE", "block"))
        # a blocking rule wins over an earlier warn-only one that also fired
        v = verdict("git worktree prune", cwd="/mnt/d/repos/proj", mode="block")
        self.assertEqual((v.rule, v.action, v.rules[0]), ("G-PRUNE", "block", "G-PRUNE"))
        self.assertIn("G-FS-CWD", v.rules)
        other = FakeFacts("wsl", other=[HOME_L])
        v = verdict(enforcer="shim", argv=["git", "commit", "-m", "x"], facts=other, mode="block")
        self.assertEqual((v.rule, v.action), ("G-OTHER-BRANCH", "warn"))

    def test_g_fs_cwd_positive_and_negative_per_enforcer(self):
        self.assertEqual(fired("ls", cwd="/mnt/d/repos/proj"), "G-FS-CWD")
        self.assertEqual(fired("dir", p="windows", cwd=r"\\wsl.localhost\Ubuntu\home\you"), "G-FS-CWD")
        self.assertIsNone(fired("ls", cwd="/home/you/work"))
        self.assertIsNone(fired("dir", p="windows", cwd=r"C:\Users\you"))
        self.assertIsNone(fired(enforcer="shim", argv=["git", "status"], cwd="/mnt/d/repos/proj"))

    def test_g_fs_build_positive_and_negative_per_enforcer(self):
        self.assertEqual(fired("cargo build --manifest-path /mnt/d/repos/x/Cargo.toml"), "G-FS-BUILD")
        self.assertEqual(fired("cd /tmp && dotnet build /mnt/d/repos/x/x.sln"), "G-FS-BUILD")
        self.assertIsNone(fired("cargo build --release"))
        self.assertIsNone(fired("cargo build --manifest-path /mnt/d/repos/x/Cargo.toml", p="windows"))

    def test_g_fs_unc_positive_and_negative_per_enforcer(self):
        self.assertEqual(fired(r"Get-ChildItem \\wsl.localhost\Ubuntu\home", p="windows", powershell=True),
                         "G-FS-UNC")
        self.assertEqual(fired(r"type \\wsl$\Ubuntu\etc\hosts", p="windows", powershell=True), "G-FS-UNC")
        self.assertIsNone(fired(r"Get-ChildItem D:\repos", p="windows", powershell=True))
        self.assertIsNone(fired(r"ls \\wsl.localhost\Ubuntu\home", p="wsl"))

    def test_g_pkill_positive_and_negative_per_enforcer(self):
        self.assertEqual(fired("pkill -f 'python -m http.server'"), "G-PKILL")
        self.assertEqual(fired("sudo killall node"), "G-PKILL")
        self.assertIsNone(fired("pkill python"))
        for cmd in ("pkill -9 -f node", "pkill -fx node", "pkill -9f node", "pkill --full node", "pkill node -f"):
            self.assertEqual(fired(cmd), "G-PKILL", cmd)
        self.assertIsNone(fired("pkill -HUP nginx"))
        self.assertIsNone(fired("pkill -- -f"))
        self.assertIsNone(fired("pgrep -af python"))
        self.assertEqual(fired(enforcer="codex", argv=["pkill", "-f", "x"]), "G-PKILL")
        self.assertEqual(fired(enforcer="codex", argv=["killall", "x"]), "G-PKILL")
        self.assertIsNone(fired(enforcer="codex", argv=["kill", "123"]))
        self.assertIsNone(fired(enforcer="shim", argv=["git", "status"]))

    def test_g_wsl_stop_positive_and_negative_per_enforcer(self):
        for cmd in ("wsl --shutdown", "wsl.exe --shutdown", "wsl -t Ubuntu", "wsl.exe --terminate Ubuntu"):
            self.assertEqual(fired(cmd, p="windows", powershell=True), "G-WSL-STOP", cmd)
            self.assertEqual(fired(cmd), "G-WSL-STOP", cmd)
        self.assertEqual(fired("/mnt/c/Windows/System32/wsl.exe --shutdown"), "G-WSL-STOP")
        self.assertIsNone(fired("wsl -l -v", p="windows", powershell=True))
        self.assertIsNone(fired("wsl.exe -d Ubuntu --exec ls"))
        for cmd in ("wsl -d Ubuntu --shutdown", "wsl.exe -d Ubuntu --terminate Ubuntu", "wsl -u root -t Ubuntu"):
            self.assertEqual(fired(cmd, p="windows", powershell=True), "G-WSL-STOP", cmd)
        for cmd in ("wsl -d Ubuntu --exec ls -t", "wsl -d Ubuntu -- ls -t", "wsl ls -t", "wsl -e kill --shutdown"):
            self.assertIsNone(fired(cmd, p="windows", powershell=True), cmd)
        self.assertEqual(fired(enforcer="codex", argv=["wsl.exe", "--shutdown"]), "G-WSL-STOP")
        self.assertIsNone(fired(enforcer="codex", argv=["wsl.exe", "-l"]))

    def test_g_drop_caches_positive_and_negative_per_enforcer(self):
        self.assertEqual(fired("echo 3 | sudo tee /proc/sys/vm/drop_caches"), "G-DROP-CACHES")
        self.assertIsNone(fired("cat /proc/meminfo"))
        self.assertIsNone(fired("echo drop_caches", p="windows"))

    def test_g_secret_positive_and_negative_per_enforcer(self):
        self.assertEqual(fired("cat ~/.creds/owner.key"), "G-SECRET")
        self.assertEqual(fired(r"Get-Content $HOME\.creds\owner.key", p="windows", powershell=True), "G-SECRET")
        self.assertEqual(fired("cat owner.unlock"), "G-SECRET")
        # a name hits an unquoted word or a path-like one; quoted messages and patterns never hit (ruling I-2)
        self.assertEqual(fired("cat < ~/.creds/owner.key"), "G-SECRET")
        self.assertEqual(fired("x=$(< ~/.creds/owner.key)"), "G-SECRET")
        self.assertEqual(fired(r"type C:\Users\x\.creds\owner.key", p="windows", powershell=True), "G-SECRET")
        self.assertEqual(fired(r'Get-Content "$HOME\.creds\owner.key"', p="windows", powershell=True), "G-SECRET")
        self.assertEqual(fired('bash -c "cat ~/.creds/owner.key"'), "G-SECRET")
        self.assertEqual(fired("cd ~/.creds && cat owner.key"), "G-SECRET")
        self.assertIsNone(fired('git commit -m "rotate owner.key"'))
        self.assertIsNone(fired('grep "owner.key" file.txt'))
        self.assertIsNone(fired("git commit -m 'rotate owner.key handling'", p="windows", powershell=True))
        self.assertIsNone(fired("git commit -m @'\nrotate owner.key\n'@", p="windows", powershell=True))
        # unparseable text keeps the raw substring
        self.assertEqual(fired('echo "owner.key'), "G-SECRET")
        self.assertIsNone(fired("cat ~/.creds/config.toml"))
        self.assertIsNone(fired(enforcer="codex", argv=["cat", "/home/you/.creds/owner.key"]))

    def test_g_allow_positive_and_negative_per_enforcer(self):
        self.assertEqual(fired("STILE_ALLOW=1 ls"), "G-ALLOW")
        self.assertEqual(fired("export STILE_ALLOW=1; ls"), "G-ALLOW")
        self.assertIsNone(fired("echo STILE_ALLOW is owner-only"))
        self.assertEqual(fired('$env:STILE_ALLOW = "1"; git worktree list', p="windows", powershell=True), "G-ALLOW")
        self.assertEqual(fired('$env:STILE_ALLOW="1"', p="windows", powershell=True), "G-ALLOW")
        v = verdict("STILE_ALLOW=1 true")  # the owner-only note is not repeated (M-1)
        self.assertEqual(v.message.count("owner-only"), 1)
        # codex is listed beyond the derived set: its form is the prefix env STILE_ALLOW=1
        self.assertEqual(fired(enforcer="codex", argv=["env", "STILE_ALLOW=1", "ls"]), "G-ALLOW")
        self.assertIsNone(fired(enforcer="codex", argv=["env", "FOO=1", "ls"]))
        self.assertIsNone(fired(enforcer="shim", argv=["git", "status"], env={"STILE_ALLOW": "0"}))


class ParseTest(unittest.TestCase):
    def test_global_git_options_skipped(self):
        for cmd in ("git -C p worktree prune", "git -c k=v worktree prune", "git --git-dir=/x/.git worktree prune",
                    "git --no-pager worktree prune", "git -P --literal-pathspecs worktree prune",
                    "git --work-tree=/x -C a -C b -c a.b=c --no-pager worktree prune",
                    "/usr/bin/git --git-dir /x/.git worktree prune"):
            self.assertEqual(fired(cmd), "G-PRUNE", cmd)
        self.assertEqual(rules.git_argv(["git", "-C", "p", "-c", "k=v", "--no-pager", "worktree", "prune"]),
                         ("git", "worktree", "prune"))
        self.assertEqual(fired(enforcer="shim", argv=["git", "-c", "core.x=y", "-C", "/r", "worktree", "prune"]),
                         "G-PRUNE")
        # the -C chain sets the repo whose state is read
        facts = FakeFacts("wsl", main=["/home/you/work/a/b"])
        self.assertEqual(fired("git -C /home/you/work/a -C b commit -m x", facts=facts), "G-MAIN-COMMIT")

    def test_compound_split(self):
        self.assertEqual(parse_command("a 1; b && c || d | e\nf & g", powershell=False),
                         [["a", "1"], ["b"], ["c"], ["d"], ["e"], ["f"], ["g"]])
        self.assertEqual(parse_command("echo 'a; b' \"c && d\" e\\;f", powershell=False),
                         [["echo", "a; b", "c && d", "e;f"]])
        self.assertEqual(parse_command("echo hi # git worktree prune\nls", powershell=False), [["echo", "hi"], ["ls"]])
        self.assertEqual(parse_command("echo a#b", powershell=False), [["echo", "a#b"]])
        self.assertEqual(fired("echo hi && git worktree prune"), "G-PRUNE")
        self.assertEqual(fired("ls | grep x; git worktree prune"), "G-PRUNE")
        self.assertEqual(fired("true\ngit worktree prune"), "G-PRUNE")
        self.assertEqual(fired("false || (cd /tmp; git worktree prune)"), "G-PRUNE")
        self.assertEqual(fired("echo $(git worktree prune)"), "G-PRUNE")
        self.assertEqual(fired("if true; then git worktree prune; fi"), "G-PRUNE")
        self.assertEqual(fired("FOO=1 env BAR=2 git worktree prune 2>/dev/null"), "G-PRUNE")
        # heredoc bodies and quoted text are data, not commands
        self.assertIsNone(fired("cat > notes.md <<'EOF'\ngit worktree prune\npkill -f x\nEOF\nls"))
        self.assertIsNone(fired("echo 'git worktree prune; pkill -f x'"))
        # Claude Code's commit form parses, so the main-branch rule sees it
        commit = "git commit -m \"$(cat <<'EOF'\nIt's a \"fix\"; (really)\n\nCo-Authored-By: x\nEOF\n)\""
        cmds = parse_command(commit, powershell=False)
        self.assertEqual(cmds[0][:3], ["git", "commit", "-m"])
        self.assertIn(["cat"], cmds)
        self.assertEqual(fired(commit, facts=FakeFacts("wsl", main=[HOME_L])), "G-MAIN-COMMIT")
        self.assertIsNone(fired(commit, facts=FakeFacts("wsl")))

    def test_powershell_tokenising_simple_quotes(self):
        self.assertEqual(parse_command("git commit -m 'it''s; fine'; wsl.exe --shutdown", powershell=True),
                         [["git", "commit", "-m", "it's; fine"], ["wsl.exe", "--shutdown"]])
        self.assertEqual(parse_command(r'Get-ChildItem "C:\a b\" | Select-Object -First 1', powershell=True),
                         [["Get-ChildItem", "C:\\a b\\"], ["Select-Object", "-First", "1"]])
        self.assertEqual(parse_command('echo "a`"b" && ls', powershell=True), [["echo", 'a"b'], ["ls"]])
        self.assertEqual(fired(r"& 'C:\Program Files\Git\cmd\git.exe' worktree prune", p="windows", powershell=True),
                         "G-PRUNE")
        self.assertEqual(fired("GIT.EXE worktree prune", p="windows", powershell=True), "G-PRUNE")
        self.assertIsNone(parse_command("echo 'open", powershell=True))
        # here-strings are one word, whatever quotes and commands their lines hold
        here = "git commit -m @'\nDon't do this\npkill -f stuff isn't allowed\n'@; git status"
        self.assertEqual(parse_command(here, powershell=True),
                         [["git", "commit", "-m", "Don't do this\npkill -f stuff isn't allowed"], ["git", "status"]])
        self.assertIsNone(fired(here, p="windows", powershell=True))
        self.assertEqual(parse_command('$m = @"\ngit worktree prune "x"\n"@', powershell=True),
                         [["$m", "=", 'git worktree prune "x"']])
        self.assertIsNone(parse_command("echo @'\nnever closed", powershell=True))

    def test_unparseable_uses_regex_and_reads_only(self):
        self.assertIsNone(parse_command("git worktree prune 'unterminated", powershell=False))
        self.assertIsNone(parse_command('echo "open', powershell=False))
        self.assertIsNone(parse_command("echo $(ls", powershell=False))
        self.assertIsNone(fired("git worktree prune 'unterminated"))
        self.assertIsNone(fired("ls 'x", cwd="/mnt/d/repos/proj"))  # cwd_under needs a parse too (4.6.2)
        self.assertEqual(fired("cat ~/.creds/owner.key 'oops"), "G-SECRET")
        self.assertEqual(fired("echo 3 > /proc/sys/vm/drop_caches \"oops"), "G-DROP-CACHES")

    def test_derived_enforcers_and_narrowing_only(self):
        expected = {
            "G-PRUNE": ("shim", "claude", "codex"), "G-WT-ADD": ("shim", "claude"), "G-WT-OTHER": ("shim", "claude"),
            "G-MAIN-COMMIT": ("shim", "claude"), "G-OTHER-BRANCH": ("shim", "claude"), "G-FS-CWD": ("claude",),
            "G-FS-BUILD": ("claude",), "G-FS-UNC": ("claude",), "G-PKILL": ("claude", "codex"),
            "G-WSL-STOP": ("claude", "codex"), "G-DROP-CACHES": ("claude",), "G-SECRET": ("claude",),
            "G-ALLOW": ("claude",), "G-WT-REMOVE": ("shim", "claude", "codex"), "G-RM-WORKTREE": ("claude",),
        }
        self.assertEqual({r.id: derive_enforcers(r.match) for r in RULES}, expected)
        for r in RULES:
            if r.id == "G-ALLOW":  # the one exception: codex enforces it with its own prefix form (4.6.1)
                self.assertEqual(r.enforcers, ("claude", "codex"))
                continue
            self.assertLessEqual(set(r.enforcers), set(derive_enforcers(r.match)), r.id)
        self.assertEqual(rules.codex_prefixes(next(r for r in RULES if r.id == "G-ALLOW")), [("env", "STILE_ALLOW=1")])
        self.assertEqual(rules.codex_prefixes(next(r for r in RULES if r.id == "G-PKILL")),
                         [("pkill", "-f"), ("pkill", "--full"), ("killall",)])
        # flags_none (the --abort exemption) cannot be a codex prefix rule
        self.assertEqual(derive_enforcers(Match(argv=("git", "merge"), flags_none=("--abort",))), ("shim", "claude"))

    def test_flags_none_validated(self):
        from stile.errors import MachineError
        from tests.fixtures import machine_from_raw, min_raw
        raw = min_raw()
        raw["guardrails"] = {"rules": [{"id": "G-X", "use": "u", "why": "w",
                                        "match": {"argv": ["git", "merge"], "flags_none": ["--abort"]}}]}
        r = machine_from_raw(raw).guardrails.rules[0]
        self.assertEqual((r.match.flags_none, r.enforcers), (("--abort",), ("shim", "claude")))
        raw["guardrails"]["rules"][0]["match"] = {"regex": "x", "flags_none": ["--abort"]}
        with self.assertRaises(MachineError):
            machine_from_raw(raw)
        raw["guardrails"]["rules"][0]["match"] = {"argv": ["git"], "flags_none": []}
        with self.assertRaises(MachineError):
            machine_from_raw(raw)

    def test_stile_land_command_matches_no_git_rule(self):
        everything = FakeFacts("wsl", main=[HOME_L], other=[HOME_L])
        self.assertEqual(verdict("stile land proj feat", facts=everything).action, "pass")
        self.assertEqual(verdict("stile land proj wsl/feat --dry-run", facts=everything).action, "pass")
        self.assertEqual(verdict("stile.cmd land proj feat", p="windows", powershell=True,
                                 facts=FakeFacts("windows", main=[HOME_W])).action, "pass")
        self.assertEqual(verdict("git commit -m x", facts=everything).rule, "G-MAIN-COMMIT")


class WrapperTest(unittest.TestCase):
    """Ruling I-4: shell wrappers are unwrapped and their commands matched as calls of their own."""

    def test_shell_wrappers_unwrapped(self):
        sh = [('bash -c "git worktree prune"', "G-PRUNE"), ("bash -lc 'cd /x && git worktree prune'", "G-PRUNE"),
              ("sh -c 'git worktree prune'", "G-PRUNE"), ("zsh -ec 'pkill -f node'", "G-PKILL"),
              ("cmd.exe /c wsl --shutdown", "G-WSL-STOP"), ("xargs git worktree prune", "G-PRUNE"),
              ("find . | xargs -n 1 pkill -f", "G-PKILL"), ("env FOO=1 sudo -u root git worktree prune", "G-PRUNE"),
              ('powershell.exe -NoProfile -Command "wsl --shutdown"', "G-WSL-STOP"),
              ("bash -c \"sh -c 'pwsh -c wsl.exe --shutdown'\"", "G-WSL-STOP")]
        for cmd, rule in sh:
            self.assertEqual(fired(cmd, p="windows"), rule, cmd)
        ps = [('pwsh -Command "git worktree prune"', "G-PRUNE"), ("pwsh -NoProfile -c 'git worktree prune'", "G-PRUNE"),
              ("powershell.exe -Command git worktree prune", "G-PRUNE"), ("cmd /c git worktree prune", "G-PRUNE"),
              ("powershell -ExecutionPolicy Bypass wsl --shutdown", "G-WSL-STOP"),
              ('cmd /c "cd /d D:\\x && git worktree prune"', "G-PRUNE")]
        for cmd, rule in ps:
            self.assertEqual(fired(cmd, p="windows", powershell=True), rule, cmd)
        for cmd in ("bash script.sh", "pwsh -File x.ps1", "pwsh x.ps1", "bash -c 'git worktree list'", "cmd /c dir"):
            self.assertIsNone(fired(cmd, p="windows"), cmd)
        # unwrapping stops at depth 3; an unparseable inner string is ignored
        q = "'"
        deep = 'bash -c "bash -c ' + q + r'bash -c \"bash -c pkill\ -f\ x\"' + q + '"'
        self.assertEqual(parse_command(deep, powershell=False)[0][:2], ["bash", "-c"])
        self.assertIsNone(fired(deep))
        self.assertEqual(fired('bash -c "bash -c ' + q + r'bash -c \"pkill -f x\"' + q + '"'), "G-PKILL")
        self.assertIsNone(fired('bash -c "echo ' + q + 'open"'))


class EvalEncodedCmdTest(unittest.TestCase):
    """Fix round 2: eval and Invoke-Expression (I-7), -EncodedCommand (I-8), cmd's own splitter (I-9), the quoted-name
    rule for quoted secret names (I-10) and the raw fallback for inner text that is not parsed (M-7)."""

    def test_eval_and_invoke_expression_unwrapped(self):
        self.assertEqual(fired("eval 'git worktree prune'"), "G-PRUNE")
        self.assertEqual(fired('eval "wsl.exe --shutdown"', p="windows"), "G-WSL-STOP")
        self.assertEqual(fired("true && eval pkill -f node"), "G-PKILL")
        for cmd in ('Invoke-Expression "wsl --shutdown"', "iex 'wsl --shutdown'",
                    "Invoke-Expression -Command 'git worktree prune'", "IEX 'pkill -f x'"):
            self.assertIsNotNone(fired(cmd, p="windows", powershell=True), cmd)
        # only string literals: a variable is not followed
        self.assertIsNone(fired('eval "$CMD"'))
        self.assertIsNone(fired("Invoke-Expression $cmd", p="windows", powershell=True))
        self.assertIsNone(fired("eval 'git worktree list'"))
        # eval counts toward the depth limit
        q = "'"
        self.assertEqual(fired('bash -c "eval ' + q + r'bash -c \"pkill -f x\"' + q + '"'), "G-PKILL")
        self.assertIsNone(fired('bash -c "eval ' + q + r'bash -c \"eval pkill\\ -f\\ x\"' + q + '"'))

    def test_encoded_command_decoded(self):
        import base64

        def enc(text):
            return base64.b64encode(text.encode("utf-16-le")).decode("ascii")
        payload = enc("wsl --shutdown")
        for flag in ("-EncodedCommand", "-encodedcommand", "-e", "-ec", "-en", "-enc", "-encodedc", "-EnCoDeD"):
            for ps in (True, False):
                self.assertEqual(fired(f"pwsh -NoProfile {flag} {payload}", p="windows", powershell=ps),
                                 "G-WSL-STOP", (flag, ps))
        self.assertEqual(fired(f"powershell.exe -enc {enc('git worktree prune; ls')}", p="windows", powershell=True),
                         "G-PRUNE")
        self.assertIsNone(fired(f"pwsh -enc {enc('Get-ChildItem')}", p="windows", powershell=True))
        # an undecodable payload is unparseable inner text (raw fallback); the outer command stays parsed
        simples = rules.simple_commands(Call("claude", "windows", None, "git worktree prune; pwsh -enc !!notbase64!!",
                                             HOME_W, {}, "s", powershell=True))
        self.assertIsNotNone(simples)
        self.assertIn("!!notbase64!!", simples.raw)
        self.assertEqual(fired("git worktree prune; pwsh -enc !!notbase64!!", p="windows", powershell=True), "G-PRUNE")
        self.assertEqual(fired("pwsh -enc owner.key!!", p="windows", powershell=True), "G-SECRET")
        # -ex is -ExecutionPolicy, not -EncodedCommand
        self.assertEqual(fired("powershell -ex Bypass -c 'wsl --shutdown'", p="windows", powershell=True),
                         "G-WSL-STOP")

    def test_cmd_has_its_own_splitter(self):
        for ps in (True, False):
            for cmd in ('cmd /c "echo it\'s & wsl --shutdown"', 'cmd /c "echo #1 & wsl --shutdown"',
                        "cmd /c wsl ^--shutdown", "cmd /cwsl --shutdown", 'cmd /k "dir || wsl --shutdown"',
                        'cmd /c "type x | wsl --shutdown"', 'cmd /s /c "@wsl --shutdown >nul 2>&1"'):
                self.assertEqual(fired(cmd, p="windows", powershell=ps), "G-WSL-STOP", (cmd, ps))
            self.assertIsNone(fired('cmd /c "echo wsl --shutdown ^& more"', p="windows", powershell=ps))
            self.assertIsNone(fired('cmd /c "echo "a & b" done"', p="windows", powershell=ps))
        self.assertEqual(rules.parse_cmd('echo "a & b" ^& c & git "worktree" prune'),
                         [["echo", "a & b", "&", "c"], ["git", "worktree", "prune"]])
        self.assertEqual(fired('cmd /c "type C:\\Users\\x\\.creds\\owner.key"', p="windows", powershell=True),
                         "G-SECRET")

    def test_quoted_secret_name_never_fires(self):
        for cmd, p, ps in (
                ("python3 -c \"open('x', 'owner.key')\"", "wsl", False),
                ("Get-Content (Join-Path $HOME 'owner.key')", "windows", True),
                ("cat 'owner.key'", "wsl", False)):
            self.assertIsNone(fired(cmd, p=p, powershell=ps), cmd)
        self.assertIsNone(fired('git commit -m "rotate owner.key"'))
        self.assertIsNone(fired("grep 'owner.key' notes.md"))

    def test_inner_text_not_parsed_gets_the_raw_fallback(self):
        self.assertEqual(fired("bash -c 'echo \"x; cat owner.key'"), "G-SECRET")
        q = "'"
        # past the depth limit: the depth-3 word is the quoted "cat owner.key", which only the raw fallback sees
        deep = 'bash -c "bash -c ' + q + r'bash -c \"bash -c \\\"cat owner.key\\\"\"' + q + '"'
        self.assertEqual(fired(deep), "G-SECRET")
        self.assertIn("cat owner.key", rules.simple_commands(Call("claude", "wsl", None, deep, HOME_L, {}, "s")).raw)
        # an encoded payload is matched by the regex rules after decoding
        import base64
        payload = base64.b64encode("echo 3 > /proc/sys/vm/drop_caches".encode("utf-16-le")).decode("ascii")
        self.assertEqual(fired(f"pwsh -enc {payload}"), "G-DROP-CACHES")
        self.assertIsNone(fired("bash -c 'echo \"x; cat notes'"))


class PowerShellFormsTest(unittest.TestCase):
    """Ruling I-5: assignment, grouping and sub-expressions."""

    def test_powershell_assignment_grouping_and_subexpressions(self):
        main = FakeFacts("windows", main=[HOME_W])
        self.assertEqual(fired(r"$out = git -C D:\repos\proj commit -m x 2>&1", p="windows", powershell=True,
                               facts=main), "G-MAIN-COMMIT")
        for cmd in ("$x = wsl --shutdown", "(wsl --shutdown)", "$null = wsl --shutdown", "[void](wsl --shutdown)",
                    "$x=wsl --shutdown", "Write-Output $(wsl --shutdown)", '"$(wsl --shutdown)"',
                    "@(wsl --shutdown)", "$r = (git worktree prune) 2>&1 | Out-String"):
            self.assertIn(fired(cmd, p="windows", powershell=True), ("G-WSL-STOP", "G-PRUNE"), cmd)
        self.assertIsNone(fired("$x = git status 2>&1", p="windows", powershell=True, facts=main))
        self.assertIsNone(fired("'(wsl --shutdown)'", p="windows", powershell=True))
        self.assertEqual(parse_command("$a = (git status) 2>&1 > out.txt", powershell=True),
                         [["$a", "="], ["git", "status"]])


class CwdScopeTest(unittest.TestCase):
    """Ruling I-6: a cd stays inside its subshell or substitution; pushd and popd push and pop."""

    def test_cd_scopes(self):
        wt = "/home/you/work/proj.worktrees/feat"
        wt_w = r"D:\repos\proj.worktrees\feat"
        main = FakeFacts("wsl", main=[HOME_L])
        main_w = FakeFacts("windows", main=[HOME_W])
        # the cwd is a worktree (not main): a cd into main inside a scope must not leak out
        for cmd in ("(cd /home/you/work/proj && git status) && git commit -m x",
                    "x=$(cd /home/you/work/proj && git rev-parse HEAD); git commit -m x",
                    "echo `cd /home/you/work/proj; pwd`; git commit -m x",
                    "pushd /home/you/work/proj && git status && popd && git commit -m x",
                    "bash -c 'cd /home/you/work/proj' && git commit -m x"):
            self.assertIsNone(fired(cmd, cwd=wt, facts=main), cmd)
        self.assertIsNone(fired(r"Push-Location D:\repos\proj; git status; Pop-Location; git commit -m x",
                                p="windows", powershell=True, cwd=wt_w, facts=main_w))
        # the cwd is main: leaving it only inside a scope does not hide the commit
        self.assertEqual(fired("(cd /home/you/wt && make) && git commit -m x", facts=main), "G-MAIN-COMMIT")
        self.assertEqual(fired("pushd /home/you/wt; popd; git commit -m x", facts=main), "G-MAIN-COMMIT")
        self.assertEqual(fired("cd /home/you/work/proj && git commit -m x", cwd=wt, facts=main), "G-MAIN-COMMIT")
        self.assertEqual(fired("pushd /home/you/work/proj && git commit -m x", cwd=wt, facts=main),
                         "G-MAIN-COMMIT")
        self.assertIsNone(fired("popd; git commit -m x", facts=main))  # an empty stack: unknown cwd, fail open
        # PowerShell scopes do not isolate: Set-Location is process-wide
        self.assertEqual(fired(r"(Set-Location D:\repos\proj); git commit -m x", p="windows", powershell=True,
                               cwd=wt_w, facts=main_w), "G-MAIN-COMMIT")


class VerdictTest(unittest.TestCase):
    def test_message_forms(self):
        w = verdict("git worktree prune")
        self.assertEqual(w.action, "warn")
        self.assertEqual(w.message, "stile: warning [G-PRUNE] A hand prune drops registrations whose folders only "
                         "look missing. Use: stile worktree remove <path> for a finished worktree; never prune (this will be "
                         "blocked after the warn period)")
        b = verdict("git worktree prune", mode="block")
        self.assertEqual(b.action, "block")
        self.assertEqual(b.message, "stile: blocked [G-PRUNE] A hand prune drops registrations whose folders only "
                         "look missing. Use: stile worktree remove <path> for a finished worktree; never prune")
        p = verdict("git status")
        self.assertEqual((p.action, p.rule, p.message), ("pass", None, ""))


def _machine_rooted_at(root, p):
    """The test machine with placement `p`'s repos_root at `root`: repo `r` is the clone `root/r`."""
    import dataclasses
    from types import MappingProxyType
    from tests.fixtures import machine_from_raw, min_raw
    m = machine_from_raw(min_raw())
    repo = dataclasses.replace(m.repos[0], worktrees=MappingProxyType(
        {**m.repos[0].worktrees, p: os.path.join(str(root), "r.worktrees")}))
    placements = dict(m.placements)
    placements[p] = dataclasses.replace(placements[p], repos_root=str(root))
    return dataclasses.replace(m, placements=MappingProxyType(placements), repos=(repo,))


class GitFactsTest(unittest.TestCase):
    """The lazy facts against real repos (read through real_git)."""

    def test_head_is_main_and_branch_is_other(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "r")
            os.mkdir(repo)
            git("init", "-q", "-b", "main", cwd=repo)
            git("commit", "-q", "--allow-empty", "-m", "a", cwd=repo)
            head = git("rev-parse", "HEAD", cwd=repo)
            git("update-ref", "refs/remotes/windows/feat", head, cwd=repo)
            p = "wsl" if os.name != "nt" else "windows"
            MM = _machine_rooted_at(tmp, p)  # the temp repo `r` is the machine's clone `r`
            self.assertFalse(GitFacts(M, p).head_is_main(repo))  # a repo that is not the machine's is never "main"
            facts = GitFacts(MM, p)
            self.assertTrue(facts.head_is_main(repo))
            self.assertFalse(facts.branch_is_other(repo))
            git("switch", "-q", "-c", "mine", cwd=repo)
            self.assertTrue(facts.head_is_main(repo))  # cached per repo in one GitFacts; a fresh one rereads
            facts = GitFacts(MM, p)
            self.assertFalse(facts.head_is_main(repo))
            self.assertFalse(facts.branch_is_other(repo))
            other = "wsl" if p == "windows" else "windows"
            git("update-ref", f"refs/remotes/{other}/feat", head, cwd=repo)
            git("branch", "--no-track", "feat", f"{other}/feat", cwd=repo)
            git("switch", "-q", "feat", cwd=repo)
            self.assertTrue(GitFacts(MM, p).branch_is_other(repo))
            git("switch", "-q", "-c", "tracked", cwd=repo)
            git("config", "branch.tracked.remote", other, cwd=repo)
            self.assertTrue(GitFacts(MM, p).branch_is_other(repo))
            git("switch", "-q", "--detach", cwd=repo)
            self.assertFalse(GitFacts(MM, p).head_is_main(repo))
            self.assertFalse(GitFacts(MM, p).branch_is_other(repo))
            self.assertFalse(GitFacts(MM, p).head_is_main(os.path.join(tmp, "missing")))
            git("switch", "-q", "main", cwd=repo)
            self.assertTrue(GitFacts(MM, p).head_is_main(repo))
            self.assertFalse(GitFacts(MM, p, budget_s=0).head_is_main(repo))  # the git-time budget is spent: fail open

    def test_main_guard_covers_managed_clones_and_worktrees_only(self):
        p = "wsl" if os.name != "nt" else "windows"
        with tempfile.TemporaryDirectory() as tmp:
            tmp = os.path.realpath(tmp)
            clone = os.path.join(tmp, "r")
            os.mkdir(clone)
            git("init", "-q", "-b", "main", cwd=clone)
            git("commit", "-q", "--allow-empty", "-m", "a", cwd=clone)
            wt = os.path.join(tmp, "r.worktrees", "feat-main-twin")
            git("worktree", "add", "-q", "--detach", wt, cwd=clone)
            m = _machine_rooted_at(tmp, p)
            self.assertTrue(GitFacts(m, p).head_is_main(clone))  # the managed clone on main: guarded
            # A real worktree is guarded too (a second worktree cannot hold main, so check the guard by detached->branch)
            git("switch", "-q", "-c", "work", cwd=wt)
            self.assertFalse(GitFacts(m, p).head_is_main(wt))  # on its own branch: not main
            # Throwaway repos under the clone, under the worktrees root and as a clone of the managed repo: not guarded.
            for where in (os.path.join(tmp, "r.worktrees", ".scratch", "origin"), os.path.join(clone, "sub", "fixture"),
                          os.path.join(tmp, "r.worktrees", ".scratch", "one")):
                os.makedirs(os.path.dirname(where), exist_ok=True)
                if where.endswith("one"):
                    git("clone", "-q", clone, where, cwd=tmp)
                else:
                    os.mkdir(where)
                    git("init", "-q", "-b", "main", cwd=where)
                    git("commit", "-q", "--allow-empty", "-m", "a", cwd=where)
                self.assertFalse(GitFacts(m, p).head_is_main(where), where)
            outside = os.path.join(tmp, "elsewhere")
            os.mkdir(outside)
            git("init", "-q", "-b", "main", cwd=outside)
            git("commit", "-q", "--allow-empty", "-m", "a", cwd=outside)
            self.assertFalse(GitFacts(m, p).head_is_main(outside))  # not under any managed root


if __name__ == "__main__":
    unittest.main()


WTW = "D:\\repos\\example-app.worktrees\\feat"


class RegisteredFacts(GitFacts):
    """GitFacts whose registered worktrees are a fixed set of paths, so no disk is read."""

    def __init__(self, p, registered):
        super().__init__(M, p)
        self.registered = {self._norm(x) for x in registered}

    def _registered_worktree(self, path):
        return self._norm(path) in self.registered

    def _glob(self, pattern):
        mod = self._mod()
        segs = self._norm(pattern).split(mod.sep)
        return [x for x in self.registered if len(x.split(mod.sep)) == len(segs)
                and all(fnmatch.fnmatchcase(a, b) for a, b in zip(x.split(mod.sep), segs))]


class WorktreeDeleteTest(unittest.TestCase):
    """G-WT-REMOVE and G-RM-WORKTREE (#52): no hand removal of a worktree, however it is spelled."""

    ROOT = "/home/you/work"
    WTS = ROOT + "/example-app.worktrees"
    WT = WTS + "/feat"

    def facts(self, p="wsl"):
        return RegisteredFacts(p, [self.WT] if p == "wsl" else [WTW])

    def blocked(self, cmd, rule="G-RM-WORKTREE", **kw):
        kw.setdefault("facts", self.facts(kw.get("p", "wsl")))
        kw.setdefault("cwd", self.ROOT)
        self.assertEqual(fired(cmd, **kw), rule, cmd)

    def allowed(self, cmd, **kw):
        kw.setdefault("facts", self.facts(kw.get("p", "wsl")))
        kw.setdefault("cwd", self.ROOT)
        self.assertIsNone(fired(cmd, **kw), cmd)

    def test_git_worktree_remove_blocked_on_any_placement(self):
        for cmd in ("git worktree remove ../wt", "git worktree remove --force /home/you/wt",
                    "git -C /home/you/work/example-app worktree remove -f ../x", "git worktree remove -- x"):
            self.assertEqual(fired(cmd), "G-WT-REMOVE", cmd)
        self.assertEqual(fired(r"git worktree remove D:\repos\example-app.worktrees\x", p="windows", powershell=True),
                         "G-WT-REMOVE")
        self.assertEqual(fired(enforcer="shim", argv=["git", "worktree", "remove", "/home/you/wt"]), "G-WT-REMOVE")
        self.assertEqual(fired(enforcer="codex", argv=["git", "worktree", "remove", "--force", "x"]), "G-WT-REMOVE")
        self.assertEqual(fired("bash -c 'git worktree remove x'"), "G-WT-REMOVE")
        # the cross-placement rule still names itself first
        self.assertEqual(fired("git worktree remove /mnt/d/repos/wt"), "G-WT-OTHER")
        for cmd in ("git worktree list", "git worktree add ../x", "git worktree lock x", "git status"):
            self.assertIsNone(fired(cmd), cmd)
        self.assertIn("stile worktree remove <path>", verdict("git worktree remove x", mode="block").message)

    def test_rm_of_a_worktree_root_is_blocked_in_every_spelling(self):
        for cmd in (f"rm -rf {self.WT}", f"rm -rf {self.WT}/", f"rm -rf {self.WT}/.", f"rm -r -f {self.WT}//",
                    "rm -rf example-app.worktrees/feat", "rm -rf ./example-app.worktrees/feat",
                    "rm -rf example-app.worktrees/feat/", "rm -rf example-app.worktrees/other/../feat",
                    f"rm -rf '{self.WT}'", f'rm -rf "{self.WT}"', f"rm -rf -- {self.WT}", f"rm -- -f {self.WT}",
                    f"rm -rf /tmp/x {self.WT}", f"rm -rf {self.WT} /tmp/x", f"rm -rf /tmp/x; rm -rf {self.WT}",
                    f"rm -rf /tmp/x && rm -rf {self.WT}", f"sudo rm -rf {self.WT}", f"bash -c 'rm -rf {self.WT}'",
                    f"rmdir {self.WT}", f"unlink {self.WT}", f"cd {self.WTS} && rm -rf feat",
                    f"cd {self.WTS}/feat && rm -rf .", f"cd {self.WTS}/feat && rm -rf ../feat",
                    "rm -rf example-app.worktrees/f*", "rm -rf example-app.worktrees/*", f"rm -rf {self.WTS}/*",
                    "rm -rf example-app.worktrees/?eat", "rm -rf example-app.worktrees/[f]eat"):
            self.blocked(cmd)

    def test_rm_of_clone_worktrees_folder_and_repos_root_is_blocked(self):
        for cmd in (f"rm -rf {self.ROOT}/example-app", f"rm -rf {self.WTS}", f"rm -rf {self.WTS}/", f"rm -rf {self.ROOT}",
                    f"rm -rf {self.ROOT}/", "rm -rf .", "rm -rf ../work", f"rm -rf {self.ROOT}/example-app/.",
                    f"rm -rf {self.ROOT}/assistant.worktrees", f"rm -rf {self.ROOT}/conformance.worktrees"):
            self.blocked(cmd)

    def test_rm_inside_a_worktree_or_elsewhere_is_allowed(self):
        for cmd in (f"rm -rf {self.WT}/bin", f"rm -rf {self.WT}/obj/Debug", f"rm -rf {self.WT}/.git/index.lock",
                    f"rm {self.WT}/a.txt", f"rm -rf {self.WT}/bin/", f"rm -rf {self.WT}/x/..//bin",
                    f"cd {self.WT} && rm -rf bin obj", f"cd {self.WT} && rm -rf ./build", f"cd {self.WT} && rm -rf *",
                    f"cd {self.WT} && rm -rf node_modules", "rm -rf /tmp/scratch", "rm -rf /tmp/scratch/",
                    "rm -rf ~/scratch", "rm -rf $X", f"rm -rf $HOME/work/example-app.worktrees/feat", f"rm -rf {self.WT}-old", f"rm -rf {self.WTS}/feat-old",
                    f"rm -rf {self.WTS}/feat.stile-removing-1", f"rm -rf {self.WTS}/other",
                    "rm -rf /home/you/work/other", "rm -f file.txt",
                    "rm -rf /home/you", "rm -rf /home", "rm", "rm -rf", "rm -rf --", f"rm -n {self.WT}/x",
                    f"echo rm -rf {self.WT}", f"ls {self.WT}", f"cat {self.WT}",
                    f"rm -rf \"$(echo {self.WT})\"", f"grep -r 'rm -rf {self.WT}' .",
                    "rm -rf example-app.worktrees/feat/bin", "rm -rf example-app.worktrees/feat/../../x"):
            self.allowed(cmd)

    def test_multiple_targets_one_a_worktree_blocks(self):
        self.blocked(f"rm -rf {self.WT}/bin {self.WT} {self.WT}/obj")
        self.blocked(f"rm -rf a b {self.WT}")
        self.blocked(f"rm -rf -- {self.WT}/bin {self.WT}")
        self.allowed(f"rm -rf {self.WT}/bin {self.WT}/obj /tmp/x")

    def test_rm_globs_resolve_per_segment(self):
        self.blocked("rm -rf example-app.worktrees/f*")
        self.blocked("rm -rf example-app.worktrees/?eat")
        self.blocked("rm -rf example-app.worktrees/[f]eat")
        self.blocked("rm -rf example-app.worktrees/*")
        self.blocked(f"rm -rf {self.ROOT}/*")
        self.blocked(f"rm -rf {self.ROOT}/*.worktrees")
        self.blocked(f"rm -rf '{self.WTS}/*'")
        self.allowed(f"rm -rf {self.WT}/*")
        self.allowed(f"rm -rf {self.WT}/bin/*")
        self.allowed(f"rm -rf {self.WT}/*.o")
        self.allowed("rm -rf /tmp/*")
        self.allowed("rm -rf example-app.worktrees/feat/*/x")
        self.allowed(f"rm -rf {self.ROOT}/*/bin")  # a literal last segment that is no worktree

    @unittest.skipIf(os.name == "nt", "reads this machine's WSL-spelled paths")
    def test_registered_worktree_outside_the_worktrees_folder_is_found_by_its_git_file(self):
        with tempfile.TemporaryDirectory() as d:
            clone = os.path.join(self.ROOT, "example-app")
            wt = os.path.join(d, "somewhere", "wt")
            os.makedirs(wt)
            with open(os.path.join(wt, ".git"), "w") as f:
                f.write(f"gitdir: {clone}/.git/worktrees/wt\n")
            os.makedirs(os.path.join(d, "plain"))
            with open(os.path.join(d, "plain", ".git"), "w") as f:
                f.write("gitdir: /elsewhere/.git/worktrees/plain\n")
            os.makedirs(os.path.join(d, "dir", ".git"))
            real = GitFacts(M, "wsl")
            self.blocked(f"rm -rf {wt}", facts=real)
            self.blocked(f"rm -rf {wt}/", facts=real)
            self.blocked(f"rm -rf {d}/somewhere/*", facts=real)
            self.allowed(f"rm -rf {wt}/bin", facts=real)
            self.allowed(f"rm -rf {d}/plain", facts=real)  # another repo's worktree: not a machine-file repo
            self.allowed(f"rm -rf {d}/dir", facts=real)
            self.allowed(f"rm -rf {d}/missing", facts=real)
            left = os.path.join(d, "somewhere", "wt.stile-removing-42")  # a part-way removal's remainder
            os.makedirs(left)
            with open(os.path.join(left, ".git"), "w") as f:
                f.write(f"gitdir: {clone}/.git/worktrees/wt\n")
            self.allowed(f"rm -rf {left}", facts=real)

    def test_powershell_remove_item(self):
        W = WTW
        kw = dict(p="windows", powershell=True, cwd="D:\\repos", facts=RegisteredFacts("windows", [WTW]))
        for cmd in (f"Remove-Item -Recurse -Force {W}", f"Remove-Item -Recurse -Force '{W}'", f'Remove-Item -Recurse "{W}\\"',
                    f"Remove-Item -Path {W} -Recurse", f"Remove-Item -LiteralPath {W} -Recurse -Force",
                    f"Remove-Item -Path:{W} -Recurse", f"ri -r -fo {W}", f"rm -Recurse -Force {W}", f"rd /s /q {W}",
                    f"rmdir /s /q {W}", f"del {W}", f"Remove-Item -Recurse {W}\\.", f"Remove-Item -Recurse .\\example-app.worktrees\\feat",
                    f"Remove-Item -Recurse -Force example-app.worktrees\\other\\..\\feat", f"Remove-Item -Recurse d:/repos/example-app.worktrees/feat",
                    f"Remove-Item -Recurse -Force D:\\repos\\example-app.worktrees", "Remove-Item -Recurse -Force D:\\repos",
                    "Remove-Item -Recurse -Force D:\\repos\\example-app", f"Remove-Item -Recurse -Force C:\\x,{W}",
                    f"Remove-Item -Recurse -Force -Exclude a {W}", "Remove-Item -Recurse -Force D:\\repos\\example-app.worktrees\\f*",
                    f"Get-ChildItem x; Remove-Item -Recurse -Force {W}"):
            self.assertEqual(fired(cmd, **kw), "G-RM-WORKTREE", cmd)
        for cmd in (f"Remove-Item -Recurse -Force {W}\\bin", f"Remove-Item -Recurse -Force '{W}\\obj\\'",
                    f"Remove-Item -Path {W}\\bin -Recurse", "Remove-Item -Recurse -Force C:\\scratch",
                    "Remove-Item -Recurse -Force $env:TEMP\\x", f"Get-ChildItem {W}", f"Remove-Item -Recurse -Include {W} C:\\x",
                    f"cd {W}; Remove-Item -Recurse -Force bin", f"Remove-Item {W}\\a.txt", "Remove-Item -Recurse -Force D:\\other"):
            self.assertIsNone(fired(cmd, **kw), cmd)

    def test_windows_case_and_separators_do_not_hide_a_root(self):
        kw = dict(p="windows", cwd="D:\\repos", facts=RegisteredFacts("windows", [WTW]))
        self.assertEqual(fired("rm -rf D:/repos/EXAMPLE-APP.worktrees/Feat/", **kw), "G-RM-WORKTREE")
        self.assertEqual(fired("rm -rf /d/repos/example-app.worktrees/feat", **kw), "G-RM-WORKTREE")
        self.assertIsNone(fired("rm -rf /tmp/x", **kw))  # an MSYS path we cannot place: allowed

    def test_enforcers_and_unparseable_text(self):
        # the rule is for the Claude hook only: the shim sees git, codex has no way to say it
        self.assertIsNone(fired(enforcer="shim", argv=["rm", "-rf", self.WT], facts=self.facts()))
        self.assertIsNone(fired(enforcer="codex", argv=["rm", "-rf", self.WT], facts=self.facts()))
        self.assertEqual([r.enforcers for r in RULES if r.id == "G-RM-WORKTREE"], [("claude",)])
        self.allowed(f"rm -rf '{self.WT}")  # unparseable quote: the command-level rules do not guess
        self.allowed(f"rm -rf {self.WT}", facts=GitFacts(None, "wsl"))  # no machine: nothing is known
        self.assertIn("stile worktree remove", verdict(f"rm -rf {self.WT}", mode="block", cwd=self.ROOT,
                                                       facts=self.facts()).message)
        self.assertEqual(verdict(f"rm -rf {self.WT}", mode="block", cwd=self.ROOT, facts=self.facts()).action,
                         "block")

    def test_a_match_with_target_is_worktree_needs_an_argv(self):
        raw = tomllib.loads(open(os.path.join(HERE, "data", "machine.toml"), "rb").read().decode())
        raw["guardrails"]["rules"] = [{"id": "G-X", "match": {"target_is_worktree": True}, "use": "u", "why": "w"}]
        with self.assertRaises(Exception):
            validate(raw, source="machine.toml", digest="0" * 64)


class WorktreeDeleteBypassTest(unittest.TestCase):
    """The cheap bypasses of #52: find, xargs, $PWD, mv, and the glob cap."""
    ROOT, WTS, WT = WorktreeDeleteTest.ROOT, WorktreeDeleteTest.WTS, WorktreeDeleteTest.WT
    facts, blocked, allowed = WorktreeDeleteTest.facts, WorktreeDeleteTest.blocked, WorktreeDeleteTest.allowed

    def test_find_that_deletes_a_root_is_blocked(self):
        for cmd in (f"find {self.WT} -delete", f"find {self.WT}/ -depth -delete",
                    f"find -L {self.WT} -exec rm -rf {{}} +", f"find {self.WT} -exec rm -rf {{}} \;",
                    f"find {self.WT} -execdir rmdir {{}} \;", f"find /tmp/x {self.WT} -delete",
                    f"find {self.WT} -type f -delete", f"find {self.WT} -mindepth 1 -delete"):
            self.blocked(cmd)
        for cmd in ("find . -delete", "find -delete", "find . -type f -delete", "find . -mindepth 1 -delete",
                    "find . -maxdepth 1 -depth -xdev -delete", "find -L . -print -delete", "find . -type f -exec rm {} +",
                    "find -exec rmdir {} \\;"):
            self.blocked(cmd, cwd=self.WT)
        for cmd in ("find . -name '*.pyc' -delete", "find . -type d -name __pycache__ -exec rm -rf {} +",
                    "find . -maxdepth 1 -name 'x*' -delete", "find . -name '*.o' -exec rm {} \\;",
                    "find -name '*.o' -delete", "find . -mtime +3 -delete", "find . -empty -delete",
                    "find . -newer a -type f -delete", f"find {self.WT} -name '*.o' -delete", "find . -iname x -exec unlink {} +"):
            self.allowed(cmd, cwd=self.WT)
        self.allowed("find . -type f -delete", cwd="/tmp/x")  # not a protected root
        self.allowed("find . -type f -delete", cwd=self.WT + "/bin")
        for cmd in (f"find {self.WT} -name x", f"find {self.WT} -exec ls {{}} \;", f"find {self.WT}/bin -delete",
                    f"find {self.WT}/obj -exec rm -rf {{}} +", "find /tmp/x -delete", f"find {self.WT}",
                    f"find {self.WT} -name x | wc -l", "find -delete"):
            self.allowed(cmd, cwd="/tmp/x")

    def test_xargs_rm_of_a_visible_root_is_blocked(self):
        self.blocked(f"echo {self.WT} | xargs rm -rf")
        self.blocked(f"printf '%s\\n' {self.WT} | xargs rm -rf")
        self.blocked(f"echo -n {self.WT} | xargs -r rm -rf")
        self.blocked(f"xargs rm -rf {self.WT} < /dev/null")
        self.allowed(f"echo {self.WT}/bin | xargs rm -rf")
        self.allowed("echo /tmp/x | xargs rm -rf")
        self.allowed(f"find {self.WT} -name x | xargs rm -rf")  # input not visible: allowed
        self.allowed("cat list | xargs rm -rf")
        self.allowed(f"echo {self.WT} | xargs ls")

    def test_pwd_forms_resolve_against_the_cwd(self):
        for cmd in ("rm -rf $PWD", "rm -rf ${PWD}", 'rm -rf "$PWD"', "rm -rf $(pwd)", 'rm -rf "$(pwd)"', "rm -rf `pwd`",
                    "rm -rf $PWD/", "rm -rf ."):
            self.blocked(cmd, cwd=self.WT)
        self.blocked(f"cd {self.WT} && rm -rf $PWD")
        self.blocked("rm -rf $PWD/../feat", cwd=self.WT)
        self.allowed("rm -rf $PWD", cwd="/tmp/x")
        self.allowed("rm -rf $PWD/bin", cwd=self.WT)
        self.allowed("rm -rf $(pwd)/bin", cwd=self.WT)
        self.allowed("rm -rf $(date)", cwd=self.WT)
        self.allowed("rm -rf $OTHER", cwd=self.WT)
        kw = dict(p="windows", powershell=True, cwd=WTW, facts=RegisteredFacts("windows", [WTW]))
        self.assertEqual(fired("Remove-Item -Recurse -Force $PWD", **kw), "G-RM-WORKTREE")
        self.assertIsNone(fired("Remove-Item -Recurse -Force $PWD\\bin", **kw))

    def test_mv_of_a_root_is_blocked_even_to_a_leftover_name(self):
        for cmd in (f"mv {self.WT} {self.WT}.stile-removing-1", f"mv {self.WT}/ /tmp/x", f"mv -f {self.WT} /tmp/x",
                    f"mv -- {self.WT} /tmp/x", f"mv /tmp/a {self.WT} /tmp/dest", f"mv -t /tmp/x {self.WT}",
                    f"mv -t /tmp/x /tmp/a {self.WT}", "mv . /tmp/x", f"mv {self.WTS} /tmp/x", f"mv {self.ROOT}/example-app /tmp/x",
                    f"cd {self.WTS} && mv feat gone"):
            self.blocked(cmd, **({"cwd": self.WT} if cmd == "mv . /tmp/x" else {}))
        for cmd in (f"mv {self.WT}/a.txt {self.WT}/b.txt", f"mv {self.WT}/bin /tmp/x", f"mv /tmp/a {self.WT}",
                    "mv /tmp/a /tmp/b", f"mv {self.WT}/x {self.WT}", "mv a", "mv"):
            self.allowed(cmd)
        kw = dict(p="windows", powershell=True, cwd="D:\\repos", facts=RegisteredFacts("windows", [WTW]))
        self.assertEqual(fired(f"Move-Item {WTW} D:\\x", **kw), "G-RM-WORKTREE")
        self.assertEqual(fired(f"Move-Item -Path {WTW} -Destination D:\\x", **kw), "G-RM-WORKTREE")
        self.assertIsNone(fired(f"Move-Item {WTW}\\a.txt D:\\x", **kw))

    @unittest.skipIf(os.name == "nt", "reads this machine's WSL-spelled paths")
    def test_mv_never_gets_the_leftover_exemption_but_rm_does(self):
        real = GitFacts(M, "wsl")
        with tempfile.TemporaryDirectory() as d:
            left = os.path.join(d, "wt.stile-removing-7")
            os.makedirs(left)
            with open(os.path.join(left, ".git"), "w") as f:
                f.write(f"gitdir: {self.ROOT}/example-app/.git/worktrees/wt\n")
            self.allowed(f"rm -rf {left}", facts=real)
            self.blocked(f"mv {left} {d}/other", facts=real)

    @unittest.skipIf(os.name == "nt", "reads this machine's WSL-spelled paths")
    def test_a_glob_over_the_cap_is_not_walked_past_it_and_is_allowed(self):
        real = GitFacts(M, "wsl")
        with tempfile.TemporaryDirectory() as d:
            for i in range(rules._GLOB_CAP + 1):
                os.mkdir(os.path.join(d, f"e{i}"))
            wt = os.path.join(d, "e0")
            with open(os.path.join(wt, ".git"), "w") as f:
                f.write(f"gitdir: {self.ROOT}/example-app/.git/worktrees/e0\n")
            self.assertEqual(real._glob(f"{d}/e*"), [])  # 201 entries: over the cap, unresolvable
            self.allowed(f"rm -rf {d}/e*", facts=real)
            os.rmdir(os.path.join(d, f"e{rules._GLOB_CAP}"))
            self.assertEqual(len(real._glob(f"{d}/e*")), rules._GLOB_CAP)  # at the cap: still resolved
            self.blocked(f"rm -rf {d}/e*", facts=real)

    def test_the_glob_expansion_stops_at_the_cap(self):
        seen = []

        def many(pattern):
            for i in range(10_000):
                seen.append(i)
                yield f"/x/{i}"
        real = GitFacts(M, "wsl")
        real.m = M
        orig, rules.glob.iglob = rules.glob.iglob, many
        try:
            self.assertEqual(real._glob("/x/*"), [] if os.name != "nt" else [])
        finally:
            rules.glob.iglob = orig
        self.assertLessEqual(len(seen), rules._GLOB_CAP + 1)
