"""Guard state: agent time, the review, block and fix, the lock, STILE_ALLOW records (spec 4.7)."""
import json
import os
import tempfile
import threading
import time
import tomllib
import unittest
from unittest import mock

from stile.errors import Refused
from stile.guard import state
from stile.guard.decide import Call, evaluate
from stile.guard.state import GuardState, review_due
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


class AgentTimeTest(StateCase):
    def test_agent_time_and_idle_gap(self):
        agent = {"CLAUDECODE": "1"}
        state.record_call(self.paths, call(agent), 1000.0)
        self.assertEqual(state.load(self.paths).agent_seconds, 0)
        state.record_call(self.paths, call(agent), 1060.0)
        self.assertEqual(state.load(self.paths).agent_seconds, 60)
        state.record_call(self.paths, call(agent), 1060.0 + 301)  # an idle gap is not counted
        self.assertEqual(state.load(self.paths).agent_seconds, 60)
        state.record_call(self.paths, call(agent), 1060.0 + 301 + 10)
        self.assertEqual(state.load(self.paths).agent_seconds, 70)
        # another session keeps its own clock
        state.record_call(self.paths, call(agent, session="s2"), 1400.0)
        self.assertEqual(state.load(self.paths).agent_seconds, 70)
        # a call from no agent (the owner at the shim) is not agent time
        owner = call({}, enforcer="shim", session=None, argv=["git", "commit"])
        state.record_call(self.paths, owner, 1410.0)
        state.record_call(self.paths, owner, 1420.0)
        s = state.load(self.paths)
        self.assertEqual(s.agent_seconds, 70)
        self.assertEqual(set(s.sessions), {"claude:s1", "claude:s2"})
        # the shim's key is its parent pid; idle_gap_s comes from machine.toml
        shim = call({"CODEX_THREAD_ID": "t"}, enforcer="shim", session=None, argv=["git", "commit"])
        state.record_call(self.paths, shim, 2000.0, idle_gap_s=10, ppid=42)
        state.record_call(self.paths, shim, 2020.0, idle_gap_s=10, ppid=42)
        state.record_call(self.paths, shim, 2025.0, idle_gap_s=10, ppid=42)
        s = state.load(self.paths)
        self.assertEqual(s.agent_seconds, 75)
        self.assertIn("shim:42", s.sessions)
        # sessions idle for more than a day are dropped
        state.record_call(self.paths, call(agent, session="s3"), 2025.0 + 86401)
        self.assertEqual(set(state.load(self.paths).sessions), {"claude:s3"})

    def test_review_due_at_warn_hours(self):
        self.assertFalse(review_due(3599.9, 1.0))
        self.assertTrue(review_due(3600, 1.0))
        self.assertTrue(review_due(1800, 0.5))
        agent = {"CLAUDECODE": "1"}
        for t in range(0, 3601, 300):
            state.record_call(self.paths, call(agent), 10_000.0 + t)
        s = state.load(self.paths)
        self.assertEqual(s.agent_seconds, 3600)
        status = state.status(self.paths, 1.0, now=20_000.0)
        self.assertEqual((status["mode"], status["agent_hours"], status["warn_hours"], status["review_due"]),
                         ("warn", 1.0, 1.0, True))
        self.assertFalse(state.status(self.paths, 2.0, now=20_000.0)["review_due"])
        state.set_review_due(self.paths, True)
        self.assertTrue(state.status(self.paths, 2.0, now=20_000.0)["review_due"])  # the persisted total wins

    def test_corrupt_state_reads_as_defaults_and_is_not_overwritten(self):
        os.makedirs(os.path.join(self.paths.state, "guard"))
        path = os.path.join(self.paths.state, "guard", "state.json")
        with open(path, "w") as f:
            f.write("{not json")
        self.assertEqual(state.load(self.paths).mode, "warn")
        state.record_call(self.paths, call({"CLAUDECODE": "1"}), 1.0)
        with open(path) as f:
            self.assertEqual(f.read(), "{not json")
        self.assertIsNone(state.status(paths_for(P, {"HOME": "/nonexistent-x", "USERPROFILE": "Z:\\nope",
                                                     "LOCALAPPDATA": "Z:\\nope", "APPDATA": "Z:\\nope"}),
                                       1.0, now=1.0))


class DoctorWiringTest(StateCase):
    def test_doctor_default_ctx_reads_guard_status(self):
        from stile import doctor
        env = {"HOME": self.tmp.name, "USERPROFILE": self.tmp.name, "LOCALAPPDATA": self.tmp.name,
               "APPDATA": self.tmp.name}
        with mock.patch.dict(os.environ, env):
            ctx = doctor.default_ctx(M, P, local=True)
            self.assertIsNone(ctx.guard_status())  # not installed: D-X5 stays unknown
            state.save(self.paths, GuardState("warn", 1.0, 3600.0))
            g = ctx.guard_status()
        self.assertEqual((g["mode"], g["agent_hours"], g["review_due"]), ("warn", 1.0, True))


class ReviewTest(StateCase):
    def test_block_refused_before_review(self):
        state.create(self.paths, now=1.0)
        with self.assertRaises(Refused):
            state.block(self.paths, now=2.0)
        state.set_review_due(self.paths, True)
        with self.assertRaises(Refused):  # due but not reviewed
            state.block(self.paths, now=3.0)
        state.mark_reviewed(self.paths, now=4.0)
        s = state.block(self.paths, now=5.0)
        self.assertEqual((s.mode, s.mode_since), ("block", 5.0))
        self.assertEqual(state.load(self.paths).mode, "block")
        state.create(self.paths, now=6.0)  # install never resets an existing state
        self.assertEqual(state.load(self.paths).mode, "block")

    def test_fix_resets(self):
        s = GuardState("block", 5.0, 4000.0, True, 4.0, [], {"claude:s1": 9.0})
        state.save(self.paths, s)
        s = state.fix(self.paths, "G-PRUNE", "argv now needs prune itself", now=10.0)
        self.assertEqual((s.mode, s.mode_since, s.agent_seconds, s.review_due, s.reviewed_at),
                         ("warn", 10.0, 0.0, False, None))
        self.assertEqual(s.fixes, [{"rule": "G-PRUNE", "at": 10.0, "note": "argv now needs prune itself"}])
        self.assertEqual(state.load(self.paths).to_json(), s.to_json())
        with self.assertRaises(Refused):  # the next period needs its own review
            state.block(self.paths, now=11.0)


class LockTest(StateCase):
    def test_lock_timeout_fails_open(self):
        agent = {"CLAUDECODE": "1"}
        state.record_call(self.paths, call(agent), 100.0)
        with state.lock(self.paths) as held:
            self.assertTrue(held)
            started = time.monotonic()
            with state.lock(self.paths, timeout_s=0.05) as again:
                self.assertFalse(again)
            # another thread (its own handle) times out too, and record_call skips its write without raising
            out = []
            t = threading.Thread(target=lambda: out.append(state.record_call(self.paths, call(agent), 150.0)))
            t.start()
            t.join(5)
            self.assertLess(time.monotonic() - started, 2.0)
        self.assertEqual(state.load(self.paths).agent_seconds, 0)  # the write was skipped
        state.record_call(self.paths, call(agent), 160.0)
        self.assertEqual(state.load(self.paths).agent_seconds, 60)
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
        status = state.status(self.paths, 1.0, now=6.0)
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
        self.assertEqual(state.status(self.paths, 1.0, now=100.0 + 6 * 86400)["unhonoured_7d"], 1)
        self.assertEqual(state.status(self.paths, 1.0, now=100.0 + 8 * 86400)["unhonoured_7d"], 0)
        # a Claude tool call is an agent's even when the hook's environment names no agent
        c = call({}, command="STILE_ALLOW=1 git worktree prune")
        v = evaluate(c, M.guardrails.rules, GuardState("warn"), agent_env=M.guardrails.agent_env)
        self.assertEqual((v.action, v.stile_allow), ("warn", False))


if __name__ == "__main__":
    unittest.main()
