"""The Claude hook and the git shim: output contracts, fail-open, and the exec seam (spec 4.4.16 and 4.6.3)."""
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest import mock

import stile
from stile import cli
from stile.errors import MachineError
from stile.guard import hook, shim, state
from tests.fixtures import GIT, git, validate
from stile.paths import paths_for

HERE = os.path.dirname(__file__)
with open(os.path.join(HERE, "data", "machine.toml"), "rb") as _f:
    M = validate(tomllib.loads(_f.read().decode("utf-8")), source="machine.toml", digest="0" * 64)
P = "windows" if os.name == "nt" else "wsl"
CWD = "D:\\repos\\proj" if P == "windows" else "/home/you/work/proj"


class Exec(Exception):
    def __init__(self, real, argv):
        super().__init__(real)
        self.real, self.argv = real, argv


def fake_execv(real, argv):
    raise Exec(real, list(argv))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = {"HOME": self.tmp.name, "USERPROFILE": self.tmp.name, "LOCALAPPDATA": self.tmp.name,
               "APPDATA": self.tmp.name}
        self.env = env
        self.paths = paths_for(P, env)

    def set_warn(self):
        state.update(self.paths, lambda s: setattr(s, "mode", "warn"))

    def set_block(self):
        def change(s):
            s.mode = "block"
        state.update(self.paths, change)

    def errors(self):
        path = os.path.join(self.paths.state, "guard", "errors.log")
        if not os.path.exists(path):
            return ""
        with open(path, encoding="utf-8") as f:
            return f.read()


def hook_json(command, tool="Bash"):
    return json.dumps({"tool_name": tool, "tool_input": {"command": command}, "cwd": CWD, "session_id": "sess1"})


class PreToolUseTest(Base):
    def run_hook(self, stdin, **kw):
        return hook.pre_tool_use(stdin, m=M, p=P, paths=self.paths, now=1000.0, **kw)

    def test_pre_tool_use_pass_warn_block_outputs(self):
        self.set_warn()
        self.assertEqual(self.run_hook(hook_json("git status")), ("", 0))
        out, code = self.run_hook(hook_json("git worktree prune"))
        self.assertEqual(code, 0)
        obj = json.loads(out)
        self.assertEqual(set(obj), {"systemMessage", "hookSpecificOutput"})  # for the user, and for the model
        self.assertEqual(obj["hookSpecificOutput"], {"hookEventName": "PreToolUse", "additionalContext": obj["systemMessage"]})
        self.assertTrue(obj["systemMessage"].startswith("stile: warning [G-PRUNE] "), obj)
        self.assertEqual(obj["systemMessage"].count("G-PRUNE"), 1)
        self.set_block()
        out, code = self.run_hook(hook_json("git worktree prune"))
        self.assertEqual(code, 0)
        obj = json.loads(out)
        self.assertEqual(set(obj), {"hookSpecificOutput"})
        inner = obj["hookSpecificOutput"]
        self.assertEqual(set(inner), {"hookEventName", "permissionDecision", "permissionDecisionReason"})
        self.assertEqual((inner["hookEventName"], inner["permissionDecision"]), ("PreToolUse", "deny"))
        self.assertIn("[G-PRUNE]", inner["permissionDecisionReason"])
        events = state.read_jsonl(os.path.join(self.paths.state, "guard", "events.jsonl"))
        self.assertEqual([e["action"] for e in events], ["warn", "block"])

    def test_hook_other_tools_pass_and_powershell_is_evaluated(self):
        self.assertEqual(self.run_hook(json.dumps({"tool_name": "Read", "tool_input": {"file_path": "x"}})), ("", 0))
        out, _ = self.run_hook(hook_json("git worktree prune", tool="PowerShell"))
        self.assertIn("G-PRUNE", out)

    def test_hook_fails_open_on_bad_machine_and_bad_stdin(self):
        with mock.patch.object(hook, "load", side_effect=MachineError("machine", "load", "gone")):
            self.assertEqual(hook.pre_tool_use(hook_json("git worktree prune"), p=P, paths=self.paths), ("", 0))
        self.assertIn("MachineError", self.errors())
        before = self.errors()
        for bad in ("not json", "[1]", json.dumps({"tool_name": "Bash", "tool_input": "x"})):
            self.assertEqual(self.run_hook(bad), ("", 0))
        self.assertGreater(len(self.errors()), len(before))

    def test_main_pre_tool_use_prints_nothing_on_any_error_and_session_start_prints_empty_object(self):
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.env), mock.patch("sys.stdin", io.StringIO("junk")), \
                mock.patch("sys.stdout", out), mock.patch("stile.guard.hook.detect", return_value=P), \
                mock.patch("stile.guard.hook.load", side_effect=MachineError("machine", "load", "gone")):
            code = cli.main(["hook", "pre-tool-use"])
        self.assertEqual((code, out.getvalue()), (0, ""))
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.env), mock.patch("sys.stdin", io.StringIO("{}")), \
                mock.patch("sys.stdout", out), mock.patch("stile.guard.hook.detect", return_value=P), \
                mock.patch("stile.guard.hook.load", side_effect=MachineError("machine", "load", "gone")):
            code = cli.main(["hook", "session-start"])
        self.assertEqual((code, out.getvalue().strip()), (0, "{}"))
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            code = cli.main(["hook", "pre-tool-use", "--bogus"])
        self.assertEqual((code, out.getvalue()), (0, ""))

    def test_bookkeeping_failure_never_changes_the_verdict(self):
        self.set_warn()
        with mock.patch.object(state, "append_event", side_effect=OSError("disk full")):
            out, code = self.run_hook(hook_json("git worktree prune"))
            self.assertIn("systemMessage", json.loads(out))
            self.set_block()
            out, code = self.run_hook(hook_json("git worktree prune"))
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("disk full", self.errors())

    def test_stdin_read_failure_is_logged_and_prints_nothing(self):
        class Bad:
            def read(self):
                raise OSError("pipe closed")
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.env), mock.patch("sys.stdin", Bad()), mock.patch("sys.stdout", out),                 mock.patch("stile.guard.hook.detect", return_value=P):
            code = cli.main(["hook", "pre-tool-use"])
        self.assertEqual((code, out.getvalue()), (0, ""))
        self.assertIn("pipe closed", self.errors())

def snapshot(root):
    """Every file and folder under root with what a write, a rename or a temp file would change."""
    out = {}
    for folder, dirs, files in os.walk(root):
        for name in ["."] + dirs + files:
            path = os.path.normpath(os.path.join(folder, name))
            st = os.stat(path)
            out[os.path.relpath(path, root)] = (st.st_ino, st.st_size, st.st_mtime_ns)
    return out


class AllowedCallWritesNothingTest(Base):
    """An agent's allowed call, through the real hook and shim processes, leaves every file of the home alone."""

    def test_hook_and_shim(self):
        with open(os.path.join(HERE, "data", "machine.toml"), "rb") as f:
            machine = f.read()
        os.makedirs(os.path.dirname(self.paths.machine_file))
        with open(self.paths.machine_file, "wb") as f:
            f.write(machine)
        os.makedirs(os.path.join(self.paths.state, "guard"))
        with open(os.path.join(self.paths.state, "guard", "state.json"), "w", encoding="utf-8") as f:
            json.dump({"mode": "block", "sessions": {"claude:old": 1.0}, "agent_seconds": 5.0}, f)
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        repo = work.name
        git("init", "-q", cwd=repo)
        env = {**os.environ, **self.env, "CLAUDECODE": "1", "WSL_DISTRO_NAME": "test",
               "PYTHONPATH": os.path.dirname(os.path.dirname(stile.__file__)), "GIT_AUTHOR_NAME": "t",
               "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
               "GIT_COMMITTER_EMAIL": "t@example.invalid"}
        env.pop("STILE_ALLOW", None)

        def run(*argv, **kw):
            return subprocess.run([sys.executable, "-m", *argv], cwd=repo, env=env, text=True, capture_output=True,
                                  timeout=60, **kw)

        # the system git: a `git` found on PATH may itself be an installed stile shim
        real = shutil.which("git", path=os.defpath) or shutil.which(GIT)
        before = snapshot(self.tmp.name)
        payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": "git commit -m x"}, "cwd": repo,
                              "session_id": "sess1"})
        r = run("stile", "hook", "pre-tool-use", input=payload)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))
        r = run("stile.guard.shim", "--real", real, "--", "commit", "-q", "--allow-empty", "-m", "x")
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.assertEqual(snapshot(self.tmp.name), before)


class SessionStartTest(Base):
    def test_session_start_prints_profile_in_hook_form(self):
        out = hook.session_start("{}", m=M, p=P, paths=self.paths, now=1000.0)
        obj = json.loads(out)
        inner = obj["hookSpecificOutput"]
        self.assertEqual(inner["hookEventName"], "SessionStart")
        self.assertTrue(inner["additionalContext"].startswith("# stile: EXAMPLE-PC"))


class SessionStartInputTest(Base):
    def start(self, **data):
        out = hook.session_start(json.dumps(data), m=M, p=P, paths=self.paths, now=1000.0)
        return json.loads(out)["hookSpecificOutput"]["additionalContext"]

    def test_cwd_selects_the_repo_note(self):
        root = "D:\\repos" if P == "windows" else "/home/you/work"
        sep = "\\" if P == "windows" else "/"
        inside = self.start(cwd=f"{root}{sep}example-direct{sep}sub", source="startup")
        self.assertIn("- example-direct: tool fixes", inside)
        outside = self.start(cwd=root, source="startup")
        self.assertNotIn("tool fixes", outside)
        self.assertIn("Repos with notes", outside)

    def test_source_compact_trims(self):
        full = self.start(source="startup")
        compact = self.start(source="compact")
        self.assertIn("## Landing", full)
        self.assertNotIn("## Landing", compact)
        self.assertLess(len(compact.split()), len(full.split()) // 2)

    def test_bad_input_still_gives_a_profile(self):
        for text in ("", "not json", "[]", json.dumps({"cwd": 5, "source": None})):
            out = hook.session_start(text, m=M, p=P, paths=self.paths, now=1000.0)
            self.assertIn("## Landing", json.loads(out)["hookSpecificOutput"]["additionalContext"], text)


class ShimTest(Base):
    def run_shim(self, *args, **kw):
        err = io.StringIO()
        kw.setdefault("env", {"CLAUDECODE": "1"})
        with self.assertRaises((Exec, SystemExit)) as cm:
            shim.main(["--real", "/real/git", "--", *args], execv=fake_execv, m=M, p=P, paths=self.paths,
                      cwd=CWD, stderr=err, **kw)
        return cm.exception, err.getvalue()

    def test_shim_execs_real_git_on_pass_and_warn(self):
        self.set_warn()
        e, err = self.run_shim("status")
        self.assertEqual((e.real, e.argv, err), ("/real/git", ["/real/git", "status"], ""))
        e, err = self.run_shim("worktree", "prune")
        self.assertEqual(e.argv, ["/real/git", "worktree", "prune"])
        self.assertIn("[G-PRUNE]", err)
        self.assertIn("warning", err)

    def test_shim_block_exit_1(self):
        self.set_block()
        e, err = self.run_shim("worktree", "prune")
        self.assertIsInstance(e, SystemExit)
        self.assertEqual(e.code, 1)
        self.assertIn("blocked [G-PRUNE]", err)

    def test_shim_owner_allow_execs(self):
        e, err = self.run_shim("worktree", "prune", env={"STILE_ALLOW": "1"})
        self.assertEqual(e.argv, ["/real/git", "worktree", "prune"])

    def test_shim_execs_real_git_when_machine_missing(self):
        with mock.patch.object(shim, "load", side_effect=MachineError("machine", "load", "gone")):
            err = io.StringIO()
            with self.assertRaises(Exec) as cm:
                shim.main(["--real", "/real/git", "--", "worktree", "prune"], execv=fake_execv, p=P,
                          paths=self.paths, cwd=CWD, stderr=err, env={})
        self.assertEqual(cm.exception.argv, ["/real/git", "worktree", "prune"])
        self.assertIn("MachineError", self.errors())

    def test_shim_bookkeeping_failure_keeps_block_and_warn(self):
        self.set_warn()
        with mock.patch.object(state, "append_event", side_effect=OSError("disk full")):
            e, err = self.run_shim("worktree", "prune")
            self.assertIsInstance(e, Exec)
            self.assertIn("warning [G-PRUNE]", err)
            self.set_block()
            e, err = self.run_shim("worktree", "prune")
        self.assertEqual(getattr(e, "code", None), 1)
        self.assertIn("disk full", self.errors())

    def test_shim_requires_real_and_reports_a_failing_execv(self):
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm:
            shim.main(["--", "status"], execv=fake_execv, m=M, p=P, paths=self.paths, cwd=CWD, stderr=err, env={})
        self.assertEqual(cm.exception.code, 127)
        self.assertIn("--real", err.getvalue())

        def gone(real, argv):
            raise FileNotFoundError(real)
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm:
            shim.main(["--real", "/nope/git", "--", "status"], execv=gone, m=M, p=P, paths=self.paths, cwd=CWD,
                      stderr=err, env={})
        self.assertEqual(cm.exception.code, 127)
        self.assertIn("/nope/git", err.getvalue())

    def test_shim_ctrl_c_exits_130(self):
        def interrupted(real, argv):
            raise KeyboardInterrupt
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm:
            shim.main(["--real", "/real/git", "--", "status"], execv=interrupted, m=M, p=P, paths=self.paths,
                      cwd=CWD, stderr=err, env={})
        self.assertEqual(cm.exception.code, 130)

    def test_guard_shim_subcommand_runs_the_shim(self):
        seen = []
        with mock.patch.object(shim, "main", side_effect=lambda argv, **kw: seen.append(argv) or (_ for _ in ()).throw(SystemExit(7))):
            code = cli.main(["guard", "shim", "--real", "/real/git", "--", "commit", "-m", "x"])
        self.assertEqual((code, seen), (7, [["--real", "/real/git", "--", "commit", "-m", "x"]]))

    def test_shim_internal_error_execs_real_git_once(self):
        with mock.patch.object(shim, "evaluate", side_effect=RuntimeError("boom")):
            with self.assertRaises(Exec) as cm:
                shim.main(["--real", "/real/git", "--", "status"], execv=fake_execv, m=M, p=P,
                          paths=self.paths, cwd=CWD, stderr=io.StringIO(), env={})
        self.assertEqual(cm.exception.argv, ["/real/git", "status"])
        self.assertIn("RuntimeError", self.errors())

    def test_shim_recognizes_antigravity_agent_env(self):
        self.set_block()
        e, err = self.run_shim("worktree", "prune", env={"ANTIGRAVITY_AGENT": "1"})
        self.assertIsInstance(e, SystemExit)
        self.assertEqual(e.code, 1)
        self.assertIn("blocked [G-PRUNE]", err)


def agy_hook_json(command, tool="run_command", **extra_args):
    args = {"CommandLine": command, **extra_args}
    return json.dumps({
        "hookEventName": "PreToolUse",
        "toolCall": {"id": "toolu_1", "name": tool, "args": args},
        "cwd": CWD,
        "conversationId": "conv-123",
    })


class AgyHookTest(Base):
    def run_hook(self, stdin, **kw):
        return hook.pre_tool_use(stdin, m=M, p=P, paths=self.paths, now=1000.0, fmt="agy", **kw)

    def test_session_start_emits_inject_steps_system_message(self):
        out = hook.session_start(json.dumps({"cwd": CWD, "conversationId": "conv-1"}),
                                 m=M, p=P, paths=self.paths, now=1000.0, fmt="agy")
        obj = json.loads(out)
        self.assertEqual(set(obj), {"injectSteps"})
        steps = obj["injectSteps"]
        self.assertEqual(len(steps), 1)
        self.assertIn("## Landing", steps[0]["systemMessage"]["systemMessage"])

    def test_pre_tool_use_pass_warn_block_and_other_tools(self):
        self.set_warn()
        self.assertEqual(self.run_hook(agy_hook_json("git status")), ("{}", 0))
        self.assertEqual(self.run_hook(agy_hook_json("x", tool="read_file")), ("{}", 0))
        # warn mode logs to events.jsonl and emits "{}" (never "decision": "allow")
        out, code = self.run_hook(agy_hook_json("git worktree prune"))
        self.assertEqual((out, code), ("{}", 0))
        self.set_block()
        out, code = self.run_hook(agy_hook_json("git worktree prune"))
        self.assertEqual(code, 0)
        obj = json.loads(out)
        self.assertEqual(set(obj), {"decision", "reason"})
        self.assertEqual(obj["decision"], "deny")
        self.assertIn("[G-PRUNE]", obj["reason"])
        events = state.read_jsonl(os.path.join(self.paths.state, "guard", "events.jsonl"))
        self.assertEqual([e["action"] for e in events], ["warn", "block"])
        self.assertEqual(events[0]["session"], "conv-123")

    def shown(self, conversation="conv-123", now=1001.0):
        out = json.loads(hook.pre_invocation(json.dumps({"conversationId": conversation, "invocationNum": 1}),
                                             paths=self.paths, now=now))
        return [s["systemMessage"]["systemMessage"] for s in out.get("injectSteps", [])]

    def test_a_warning_is_shown_once_to_its_own_conversation(self):
        self.set_warn()
        for _ in range(2):  # the same warning twice before a model call is shown once
            self.assertEqual(self.run_hook(agy_hook_json("git worktree prune")), ("{}", 0))
        self.assertEqual(self.shown("conv-other"), [])
        [text] = self.shown()
        self.assertIn("warning [G-PRUNE]", text)
        self.assertEqual(self.shown(), [])
        self.assertEqual(hook.pre_invocation(json.dumps({"conversationId": "conv-123"}), paths=self.paths), "{}")

    def test_two_conversations_keep_their_own_warnings(self):
        self.set_warn()
        other = agy_hook_json("pkill -f x").replace("conv-123", "conv-456")
        self.run_hook(agy_hook_json("git worktree prune"))
        self.run_hook(other)
        [mine] = self.shown()
        [theirs] = self.shown("conv-456")
        self.assertIn("G-PRUNE", mine)
        self.assertIn("G-PKILL", theirs)

    def test_old_warnings_are_not_shown_and_their_files_go(self):
        self.assertEqual(state.WARNING_TTL_S, 24 * 3600)  # a permission prompt may wait overnight
        self.set_warn()
        self.run_hook(agy_hook_json("git worktree prune"))
        folder = os.path.join(self.paths.state, "guard", state.WARNINGS_DIR)
        [name] = os.listdir(folder)
        later = os.path.getmtime(os.path.join(folder, name)) + state.WARNING_TTL_S + 1
        self.assertEqual(self.shown("conv-other", now=later), [])
        self.assertEqual(os.listdir(folder), [])
        self.run_hook(agy_hook_json("git worktree prune"))  # stored at 1000.0
        self.assertEqual(self.shown(now=1001.0 + state.WARNING_TTL_S), [])

    def test_a_warning_that_cannot_be_stored_or_read_changes_no_decision(self):
        self.set_warn()
        os.makedirs(os.path.join(self.paths.state, "guard"), exist_ok=True)
        with open(os.path.join(self.paths.state, "guard", state.WARNINGS_DIR), "w") as f:
            f.write("a file where the folder should be")
        self.assertEqual(self.run_hook(agy_hook_json("git worktree prune")), ("{}", 0))
        self.assertEqual(self.shown(), [])
        self.set_block()
        self.assertEqual(json.loads(self.run_hook(agy_hook_json("git worktree prune"))[0])["decision"], "deny")
        with open(os.path.join(self.paths.state, "guard", "errors.log")) as f:
            self.assertIn("warning", f.read())
        for stdin in ("junk", "[]", "{}"):
            self.assertEqual(hook.pre_invocation(stdin, paths=self.paths), "{}", stdin)

    def test_cli_pre_invocation_prints_one_json_object(self):
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.env), mock.patch("sys.stdin", io.StringIO('{"conversationId": "c"}')), \
                mock.patch("sys.stdout", out), mock.patch("stile.guard.hook.detect", return_value=P):
            code = cli.main(["hook", "pre-invocation", "--format", "agy"])
        self.assertEqual((code, out.getvalue().strip()), (0, "{}"))

    def test_polling_respects_is_daemon_and_uses_agy_hint(self):
        self.set_block()
        out, code = self.run_hook(agy_hook_json("sleep 120"))
        self.assertEqual(code, 0)
        obj = json.loads(out)
        self.assertEqual(obj["decision"], "deny")
        self.assertIn("[G-POLL]", obj["reason"])
        self.assertIn("WaitMsBeforeAsync", obj["reason"])
        self.assertIn("schedule", obj["reason"])
        self.assertNotIn("run_in_background", obj["reason"])
        # IsDaemon: true bypasses foreground polling check
        self.assertEqual(self.run_hook(agy_hook_json("sleep 120", IsDaemon=True)), ("{}", 0))

    def test_cli_format_agy_fails_open_with_empty_json_object(self):
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.env), mock.patch("sys.stdin", io.StringIO("junk")), \
                mock.patch("sys.stdout", out), mock.patch("stile.guard.hook.detect", return_value=P), \
                mock.patch("stile.guard.hook.load", side_effect=MachineError("machine", "load", "gone")):
            code = cli.main(["hook", "pre-tool-use", "--format", "agy"])
        self.assertEqual((code, out.getvalue().strip()), (0, "{}"))
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.env), mock.patch("sys.stdin", io.StringIO("{}")), \
                mock.patch("sys.stdout", out), mock.patch("stile.guard.hook.detect", return_value=P), \
                mock.patch("stile.guard.hook.load", side_effect=MachineError("machine", "load", "gone")):
            code = cli.main(["hook", "session-start", "--format", "agy"])
        self.assertEqual((code, out.getvalue().strip()), (0, "{}"))


if __name__ == "__main__":
    unittest.main()
