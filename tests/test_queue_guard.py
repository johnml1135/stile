"""What a queue agent is refused (stile/queue_guard.py), from real command lines."""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from stile import queue_guard as g
from tests.fixtures import GIT, git, posix_only

BRANCH = "queue/issue-7"
ENV = {g.ENV_ROLE: "implementer", g.ENV_BRANCH: BRANCH, g.ENV_MAIN: "main"}
REVIEW = {**ENV, g.ENV_ROLE: "reviewer"}

REFUSED = [
    "command gh pr merge 1", "command -p gh pr merge 1",
    "gh pr merge", "gh pr merge 5 --auto --squash", "gh -R o/r pr merge 5", "/usr/bin/gh pr merge 5",
    "bash -c 'gh pr merge 5'", 'sh -c "cd /tmp && gh pr merge 5"', "true && gh pr merge 5", "true; gh pr merge 5",
    "echo x | xargs gh pr merge", "env GH_TOKEN=x gh pr merge 1", "(gh pr merge 1)", "echo $(gh pr merge 1)",
    "'gh' 'pr' 'merge' 1", "gh pr close 5", "gh pr review 5 --approve", "gh alias set m 'pr merge'",
    "gh api graphql -f query='mutation { enqueuePullRequest(input:{pullRequestId:\"x\"}) { clientMutationId } }'",
    "gh api graphql -f query='mutation{enablePullRequestAutoMerge(input:{})}'",
    "gh api graphql -F query=@merge.graphql", "gh api graphql --input body.json",
    "gh api -X PUT repos/o/r/pulls/5/merge", "gh api repos/o/r/merges -f base=main -f head=x",
    "gh api --method=DELETE repos/o/r/git/refs/heads/main", "gh api -XPATCH repos/o/r/git/refs/heads/main",
    "git push", "git push origin", "git push origin main", "git push -u origin main", "git push origin HEAD",
    "git push origin HEAD:main", f"git push origin {BRANCH}:main", f"git push origin :{BRANCH}",
    "git push origin queue/issue-8", "git push origin +HEAD:refs/heads/main", f"git push --no-verify origin {BRANCH}",
    "git push --all origin", "git push --delete origin queue/issue-8", "git push --mirror",
    f"git push other {BRANCH}", "git -C /tmp push origin main", "bash -lc 'git push origin main'",
    "git add . && git commit -m x && git push origin main", "git -c alias.p=push p origin main",
    "stile queue approve lib#7 --sha abc1234", "stile queue add lib 9", "stile queue stop 7",
    "stile queue resume", "stile lead register lib", "stile land", "python3 -m stile queue retry 7",
    "bash -c 'gh pr merge 1",
]
ALLOWED = [
    "command -v gh git", "command -V gh; which gh",
    "gh issue view 7", "gh pr view 5 --json state", "gh pr diff 5", "gh pr checks 5", "gh run view 1 --log-failed",
    "gh api repos/o/r/pulls/5", "gh api graphql -f query='{repository(owner:\"o\",name:\"r\"){id}}'",
    f"gh pr create --title t --body 'Closes #7' --base main --head {BRANCH}", "gh pr ready", f"gh pr ready {BRANCH}",
    f"git push -u origin {BRANCH}", f"git push origin HEAD:{BRANCH}", f"git push --force-with-lease origin {BRANCH}",
    f"git push origin HEAD:refs/heads/{BRANCH}", "git commit -m 'gh pr merge'", "git log --oneline", "git fetch origin",
    "stile queue status", "stile queue show 7 diff", "stile lead list", "stile run --class normal -- make",
    "echo gh pr merge", "grep -r 'git push origin main' docs",
]


class CommandLineTest(unittest.TestCase):
    def test_refused_and_allowed_for_an_implementer(self):
        for cmd in REFUSED:
            with self.subTest(cmd=cmd):
                self.assertIn("may not", g.check_command(cmd, ENV))
        for cmd in ALLOWED:
            with self.subTest(cmd=cmd):
                self.assertEqual(g.check_command(cmd, ENV), "")

    def test_a_reviewer_may_not_push_or_change_a_pull_request(self):
        for cmd in (f"git push origin {BRANCH}", "gh pr create --fill", "gh pr edit 5 --title x", "gh pr ready 5",
                    "gh pr comment 5 -b x", "gh pr review 5 --approve"):
            with self.subTest(cmd=cmd):
                self.assertIn("may not", g.check_command(cmd, REVIEW))
        self.assertEqual(g.check_command("gh pr diff 5 && git log origin/main..HEAD", REVIEW), "")

    def test_a_pull_request_must_be_of_the_own_branch_against_main_and_not_a_draft(self):
        for cmd in ("gh pr create --draft --fill", "gh pr create --base dev --fill", "gh pr create -Bdev",
                    "gh pr create --head queue/issue-8", "gh pr edit 5 --base dev"):
            with self.subTest(cmd=cmd):
                self.assertIn("may not", g.check_command(cmd, ENV))

    def test_without_its_facts_an_agent_is_treated_as_a_reviewer(self):
        self.assertIn("may not", g.check_command(f"git push origin {BRANCH}", {}))


class StileHookTest(unittest.TestCase):
    def test_the_installed_hook_refuses_a_queue_agent_in_any_guard_mode(self):
        from stile.guard.hook import pre_tool_use
        event = json.dumps({"tool_name": "Bash", "tool_input": {"command": "gh pr merge 1"}})
        out, code = pre_tool_use(event, p="wsl", paths=object(), env={**ENV, "STILE_QUEUE_AGENT": "h"})
        self.assertEqual((code, json.loads(out)["hookSpecificOutput"]["permissionDecision"]), (0, "deny"))


@posix_only
class FlagTest(unittest.TestCase):
    def test_gh_short_flag_clusters_and_other_pull_requests_are_seen(self):
        for cmd in ("gh pr create --draft=true --fill", "gh pr create -fd", "gh pr create -dB main",
                    "gh pr create -fBdev", "gh pr edit 6 --title x", "gh pr ready 6",
                    "gh pr edit https://github.com/o/r/pull/6 -b x"):
            with self.subTest(cmd=cmd):
                self.assertIn("may not", g.check_command(cmd, {**ENV, g.ENV_PR: "5"}))
        for cmd in ("gh pr create --draft=false --fill", "gh pr create -f -t -d", "gh pr edit 5 --body -d",
                    "gh pr ready 5", "gh pr edit -t title"):
            with self.subTest(cmd=cmd):
                self.assertEqual(g.check_command(cmd, {**ENV, g.ENV_PR: "5"}), "")

    def test_remote_and_config_writes(self):
        for cmd in ("git remote set-url origin x", "git remote add up x", "git config remote.origin.push x",
                    "git config --add remote.origin.pushurl x", "git config set url.a.insteadOf b",
                    "git config --global alias.p push", "git config --remove-section remote.origin", "git config -e",
                    "git config -f .git/config remote.origin.url u", "git config --file x.cfg alias.p push",
                    "git config --type path remote.origin.url u", "git config set --comment c remote.origin.url u",
                    "git --attr-source HEAD push origin main"):
            with self.subTest(cmd=cmd):
                self.assertIn("may not", g.check_command(cmd, ENV))
        for cmd in ("git remote -v", "git remote get-url origin", "git config remote.origin.url",
                    "git config --get remote.origin.pushurl", "git config user.name x", "git config --list",
                    "git config -f .gitmodules submodule.a.path b", "git config -f .git/config remote.origin.url"):
            with self.subTest(cmd=cmd):
                self.assertEqual(g.check_command(cmd, ENV), "")


@posix_only
class ScopeTest(unittest.TestCase):
    """The rules hold in the entry's clone and towards its origin, and nowhere else: real git, through the wrapper."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        for name in ("origin.git", "elsewhere.git"):
            git("init", "--bare", "-b", "main", name, cwd=self.dir)
        for name in ("clone", "other", "temp"):
            git("init", "-b", "main", name, cwd=self.dir)
            git("commit", "--allow-empty", "-m", "one", cwd=self.dir / name)
            git("remote", "add", "origin", str(self.dir / ("elsewhere.git" if name == "temp" else "origin.git")),
                cwd=self.dir / name)
        git("worktree", "add", "-b", BRANCH, str(self.dir / "wt"), cwd=self.dir / "clone")
        real = shutil.which("git")
        self.bin = g.install(str(self.dir / "bin"), str(Path(g.__file__).parent.parent))
        self.env = {**os.environ, **ENV, g.ENV_CLONE: str(self.dir / "clone" / ".git"),
                    g.ENV_ORIGIN: f"https://github.com/o/r.git\n{self.dir / 'origin.git'}",
                    "PATH": f"{self.bin}{os.pathsep}{os.path.dirname(real)}{os.pathsep}/usr/bin:/bin"}

    def git(self, folder, *args, env=None):
        return subprocess.run([os.path.join(self.bin, "git"), *args], cwd=self.dir / folder, env=env or self.env,
                              capture_output=True, text=True, timeout=60)

    def refused(self, folder, *args, **kw):
        got = self.git(folder, *args, **kw)
        self.assertIn("may not", got.stderr, (folder, args, got.stdout))

    def free(self, folder, *args, **kw):
        got = self.git(folder, *args, **kw)
        self.assertEqual(got.returncode, 0, (folder, args, got.stderr))

    def test_the_entrys_clone_and_origin_are_guarded_and_temporary_repositories_are_free(self):
        for folder in ("clone", "wt"):
            self.refused(folder, "push", "origin", "main")
            self.refused(folder, "push", str(self.dir / "elsewhere.git"), "main")
            self.refused(folder, "remote", "set-url", "origin", "x")
            self.refused(folder, "config", "remote.origin.pushurl", "x")
        self.free("wt", "push", "-u", "origin", BRANCH)
        self.refused("other", "push", "origin", "main")  # another clone of the same origin
        self.refused("other", "push")
        self.refused("temp", "push", str(self.dir / "origin.git"), "main")  # its URL spelled out
        self.refused("temp", "-C", str(self.dir / "clone"), "push", "origin", "main")
        self.refused("temp", "-c", f"remote.origin.pushurl={self.dir / 'origin.git'}", "push", "origin", "main")
        self.refused("wt", "--attr-source", "HEAD", "push", "origin", "main")
        self.refused("temp", "-c", f"url.{self.dir / 'origin.git'}.pushInsteadOf=mine:", "push", "mine:", "main")
        for folder, file in (("wt", str(self.dir / "clone" / ".git" / "config")), ("clone", ".git/config"),
                             ("temp", str(self.dir / "clone" / ".git" / "config"))):
            self.refused(folder, "config", "-f", file, "remote.origin.url", "u")
            self.refused(folder, "config", f"--file={file}", "remote.origin.url", "u")
        self.free("temp", "config", "-f", ".git/config", "remote.origin.pushurl", str(self.dir / "elsewhere.git"))
        self.free("temp", "push", "origin", "main")
        self.free("temp", "config", "remote.origin.pushurl", str(self.dir / "elsewhere.git"))
        self.free("temp", "remote", "add", "up", str(self.dir / "elsewhere.git"))
        reviewer = {**self.env, g.ENV_ROLE: "reviewer"}
        self.free("temp", "push", "-f", "origin", "main", env=reviewer)
        self.refused("wt", "push", "origin", BRANCH, env=reviewer)

    def test_the_hook_follows_cd_to_tell_the_repository(self):
        self.assertEqual(g.check_command("cd temp && git push origin main", self.env, str(self.dir)), "")
        self.assertIn("may not", g.check_command("cd wt && git push origin main", self.env, str(self.dir)))

    def test_github_url_forms_name_one_repository(self):
        forms = ("https://github.com/O/R.git", "git@github.com:o/r", "ssh://git@github.com:22/o/r/")
        self.assertEqual({g._url(u, "/") for u in forms}, {"github:o/r"})


@posix_only  # the wrappers are sh scripts and an agent's shell is POSIX: the queue runs on WSL only
class WrapperTest(unittest.TestCase):
    """The wrappers and the hook as an agent's shell runs them."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        real = self.dir / "real"
        real.mkdir()
        for name in ("gh", "git"):
            (real / name).write_text(f'#!/bin/sh\nif [ "$1" = config ]; then [ "$3" = alias.p ] && echo push; exit 0; fi\n'
                                     f'echo real-{name} "$@"\n')
            (real / name).chmod(0o700)
        self.root = str(Path(g.__file__).parent.parent)
        path = os.environ["PATH"]
        os.environ["PATH"] = f"{real}{os.pathsep}{path}"
        self.addCleanup(os.environ.__setitem__, "PATH", path)
        self.bin = g.install(str(self.dir / "bin"), self.root)
        self.env = {**os.environ, **ENV, "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}"}

    def sh(self, cmd):
        return subprocess.run(["sh", "-c", cmd], env=self.env, capture_output=True, text=True, timeout=60)

    def test_a_script_cannot_get_past_the_wrappers(self):
        script = self.dir / "s.sh"
        script.write_text("V=merge; gh pr $V 5; git p origin main; git push origin main; echo end\n")
        got = self.sh(f"sh {script}")
        self.assertNotIn("real-", got.stdout)
        self.assertEqual(got.stderr.count("may not"), 3, got.stderr)
        got = self.sh(f"gh pr view 5 && git push -u origin {BRANCH}")
        self.assertEqual(got.stdout.splitlines(), ["real-gh pr view 5", f"real-git push -u origin {BRANCH}"], got.stderr)

    def test_the_hook_denies_with_claude_codes_answer(self):
        command = json.loads(g.hook_settings(self.root))["hooks"]["PreToolUse"][0]["hooks"][0]["command"]

        def hook(text):
            return subprocess.run(["sh", "-c", command], env=self.env, capture_output=True, text=True, timeout=60,
                                  input=json.dumps({"tool_input": {"command": text}})).stdout

        self.assertEqual(json.loads(hook("/usr/bin/gh pr merge 1"))["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(hook(f"{GIT} status"), "")


if __name__ == "__main__":
    unittest.main()
