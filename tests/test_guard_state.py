"""Guard state: block and fix, the lock, STILE_ALLOW records (spec 4.7)."""
import json
import os
import tempfile
import time
import tomllib
import unittest
from unittest import mock

from stile.errors import Refused, StileError
from stile.guard import hook, state
from stile.guard.decide import Call, evaluate
from stile.guard.state import GuardState
from tests.fixtures import validate
from stile.paths import paths_for

HERE = os.path.dirname(__file__)
with open(os.path.join(HERE, "data", "machine.toml"), "rb") as _f:
    M = validate(tomllib.loads(_f.read().decode("utf-8")), source="machine.toml", digest="0" * 64)
P = "windows" if os.name == "nt" else "wsl"
CWD = "D:\\repos\\proj" if P == "windows" else "/home/you/work/proj"


def call(env, *, session="s1", enforcer="claude", command=None, argv=None):
    return Call(enforcer=enforcer, placement=P, argv=tuple(argv) if argv else None, command=command, cwd=CWD,
                env=env, session=session)


class StateCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = {"HOME": self.tmp.name, "USERPROFILE": self.tmp.name, "LOCALAPPDATA": self.tmp.name,
               "APPDATA": self.tmp.name}
        self.paths = paths_for(P, env)

    def lines(self, name):
        path = os.path.join(self.paths.state, "guard", name)
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]


class LoadTest(StateCase):
    EXAMPLES = ("git worktree prune", "pkill -f x", "git worktree remove /tmp/x", "sleep 90")

    def assert_blocks(self):
        for command in self.EXAMPLES:
            out, _ = hook.pre_tool_use(json.dumps({"tool_name": "Bash", "tool_input": {"command": command},
                                                   "cwd": CWD}), m=M, p=P, paths=self.paths, now=1.0)
            self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "deny", command)

    def write_state(self, text):
        path = os.path.join(self.paths.state, "guard", "state.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)
        return path

    def errors(self):
        path = os.path.join(self.paths.state, "guard", "errors.log")
        if not os.path.exists(path):
            return ""
        with open(path) as f:
            return f.read()

    def test_a_new_state_blocks(self):
        self.assertEqual(state.create(self.paths, 1.0).mode, "block")
        self.assert_blocks()

    def test_a_missing_state_blocks(self):
        self.assert_blocks()
        self.assertEqual(self.errors(), "")

    def test_an_empty_state_blocks_and_is_logged(self):
        self.write_state("")
        self.assert_blocks()
        self.assertIn("state.json is corrupt", self.errors())
        self.assertTrue(state.status(self.paths, 1.0)["corrupt"])

    def test_a_deeply_nested_state_blocks(self):
        self.write_state("[" * 100_000)
        self.assert_blocks()
        self.assertIn("state.json is corrupt", self.errors())

    def test_a_corrupt_state_blocks_is_logged_and_is_not_overwritten(self):
        path = self.write_state("{not json")
        self.assert_blocks()
        self.assertIn("state.json is corrupt", self.errors())
        self.assertTrue(state.status(self.paths, 1.0)["corrupt"])
        with self.assertRaises(StileError):
            state.block(self.paths, now=1.0)
        with open(path) as f:
            self.assertEqual(f.read(), "{not json")

    def test_old_state_loads_and_shrinks_on_the_next_write(self):
        path = os.path.join(self.paths.state, "guard", "state.json")
        os.makedirs(os.path.dirname(path))
        with open(path, "w") as f:
            json.dump({"mode": "warn", "mode_since": 2.0, "agent_seconds": 9.0, "review_due": True, "reviewed_at": 3.0,
                       "fixes": [], "sessions": {"claude:s1": 1.0}}, f)
        self.assertEqual(state.load(self.paths), GuardState("warn", 2.0))
        state.block(self.paths, now=4.0)
        with open(path) as f:
            self.assertEqual(json.load(f), {"mode": "block", "mode_since": 4.0, "fixes": []})


class DoctorWiringTest(StateCase):
    def test_doctor_default_ctx_reads_guard_status(self):
        from stile import doctor
        env = {"HOME": self.tmp.name, "USERPROFILE": self.tmp.name, "LOCALAPPDATA": self.tmp.name,
               "APPDATA": self.tmp.name}
        with mock.patch.dict(os.environ, env):
            ctx = doctor.default_ctx(M, P, local=True)
            self.assertIsNone(ctx.guard_status())  # not installed: D-X5 stays unknown
            state.save(self.paths, GuardState("warn", 1.0))
            g = ctx.guard_status()
        self.assertEqual((g["mode"], g["unhonoured_7d"]), ("warn", 0))


class ModeTest(StateCase):
    def test_block_leaves_fix_and_install_never_resets(self):
        state.fix(self.paths, "G-PRUNE", "n", now=1.0)
        s = state.block(self.paths, now=5.0)
        self.assertEqual((s.mode, s.mode_since), ("block", 5.0))
        self.assertEqual(state.load(self.paths).mode, "block")
        state.create(self.paths, now=6.0)  # install never resets an existing state
        self.assertEqual(state.load(self.paths).mode, "block")

    def test_fix_goes_back_to_warn(self):
        state.save(self.paths, GuardState("block", 5.0))
        s = state.fix(self.paths, "G-PRUNE", "argv now needs prune itself", now=10.0)
        self.assertEqual((s.mode, s.mode_since), ("warn", 10.0))
        self.assertEqual(s.fixes, [{"rule": "G-PRUNE", "at": 10.0, "note": "argv now needs prune itself"}])
        self.assertEqual(state.load(self.paths).to_json(), s.to_json())


class LockTest(StateCase):
    def test_a_busy_lock_refuses_the_change(self):
        with state.lock(self.paths) as held:
            self.assertTrue(held)
            started = time.monotonic()
            with state.lock(self.paths, timeout_s=0.05) as again:
                self.assertFalse(again)
            with self.assertRaises(Refused):
                state.update(self.paths, lambda s: None, timeout_s=0.05)
            self.assertLess(time.monotonic() - started, 2.0)
        with state.lock(self.paths) as held:  # released after use
            self.assertTrue(held)

    def test_events_rotate_and_errors_rotate(self):
        ev = state.GuardEvent(1.0, P, "claude", "G-PRUNE", "warn", True, None, "git worktree prune", CWD, "s")
        with mock.patch.object(state, "EVENTS_MAX", 300):
            for _ in range(5):
                state.append_event(self.paths, ev)
        self.assertLessEqual(len(self.lines("events.jsonl")), 2)
        self.assertTrue(self.lines("events.1.jsonl"))
        self.assertEqual(self.lines("events.jsonl")[0]["rule"], "G-PRUNE")
        with mock.patch.object(state, "ERRORS_MAX", 50):
            for i in range(5):
                state.log_error(self.paths, f"boom {i} " + "x" * 30)
        self.assertTrue(os.path.exists(os.path.join(self.paths.state, "guard", "errors.1.log")))


class AllowTest(StateCase):
    def test_stile_allow_honoured_for_owner_recorded(self):
        c = Call(enforcer="shim", placement=P, argv=("git", "worktree", "prune"), command=None, cwd=CWD,
                 env={"STILE_ALLOW": "1", "USERNAME": "you", "USER": "you"}, session=None)
        state.create(self.paths, now=1.0)
        v = evaluate(c, M.guardrails.rules, GuardState("block"), agent_env=M.guardrails.agent_env)
        self.assertEqual((v.action, v.rule, v.stile_allow), ("allow", "G-PRUNE", True))
        state.record_verdict(self.paths, c, v, now=5.0)
        allows = self.lines("allow.jsonl")
        self.assertEqual(len(allows), 1)
        self.assertEqual({k: allows[0][k] for k in ("rule", "honoured", "user", "argv", "placement")},
                         {"rule": "G-PRUNE", "honoured": True, "user": "you",
                          "argv": ["git", "worktree", "prune"], "placement": P})
        self.assertEqual(self.lines("events.jsonl"), [])
        status = state.status(self.paths, now=6.0)
        self.assertEqual((status["allow"], status["unhonoured_7d"]), ({"honoured": 1, "refused": 0}, 0))

    def test_stile_allow_refused_for_agent_recorded_and_g_allow_fires(self):
        state.create(self.paths, now=1.0)
        for mode, action in (("warn", "warn"), ("block", "block")):
            c = call({"CLAUDECODE": "1"}, command="STILE_ALLOW=1 git worktree prune")
            v = evaluate(c, M.guardrails.rules, GuardState(mode), agent_env=M.guardrails.agent_env)
            self.assertEqual((v.action, v.rule, v.stile_allow), (action, "G-PRUNE", False))
            self.assertIn("G-ALLOW", v.rules)
            self.assertIn("STILE_ALLOW is owner-only", v.message)
        # the shim, from an agent's environment: the override is refused and G-ALLOW fires as well
        shim = call({"STILE_ALLOW": "1", "CODEX_THREAD_ID": "t"}, enforcer="shim", session=None,
                    argv=["git", "worktree", "prune"])
        v = evaluate(shim, M.guardrails.rules, GuardState("warn"), agent_env=M.guardrails.agent_env)
        self.assertEqual((v.action, v.stile_allow, v.rules), ("warn", False, ("G-PRUNE", "G-ALLOW")))
        state.record_verdict(self.paths, shim, v, now=100.0)
        allows = self.lines("allow.jsonl")
        self.assertEqual([(a["rule"], a["honoured"]) for a in allows], [("G-PRUNE", False)])
        self.assertEqual(sorted(e["rule"] for e in self.lines("events.jsonl")), ["G-ALLOW", "G-PRUNE"])
        self.assertTrue(all(e["agent"] for e in self.lines("events.jsonl")))
        self.assertEqual(state.status(self.paths, now=100.0 + 6 * 86400)["unhonoured_7d"], 1)
        self.assertEqual(state.status(self.paths, now=100.0 + 8 * 86400)["unhonoured_7d"], 0)
        # a Claude tool call is an agent's even when the hook's environment names no agent
        c = call({}, command="STILE_ALLOW=1 git worktree prune")
        v = evaluate(c, M.guardrails.rules, GuardState("warn"), agent_env=M.guardrails.agent_env)
        self.assertEqual((v.action, v.stile_allow), ("warn", False))


if __name__ == "__main__":
    unittest.main()
