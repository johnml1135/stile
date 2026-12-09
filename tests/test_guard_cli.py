"""stile guard status, events, review, block, fix and check (spec 4.4.15)."""
import argparse
import contextlib
import io
import json
import os
import tempfile
import tomllib
import unittest
from unittest import mock

from stile import cli
from stile.errors import Refused, Unreachable, Usage
from stile.guard import hook, state
from tests.fixtures import validate
from stile.paths import paths_for
from stile.placement import other

HERE = os.path.dirname(__file__)
with open(os.path.join(HERE, "data", "machine.toml"), "rb") as _f:
    M = validate(tomllib.loads(_f.read().decode("utf-8")), source="machine.toml", digest="0" * 64)
P = "windows" if os.name == "nt" else "wsl"
O = other(P)


def ns(**kw):
    base = dict(this_only=False, set_review_due=False, since=None, rule=None, limit=200, note="n", argv=[],
                command=None, enforcer=None, powershell=False)
    base.update(kw)
    return argparse.Namespace(**base)


class GuardCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = {"HOME": self.tmp.name, "USERPROFILE": self.tmp.name, "LOCALAPPDATA": self.tmp.name,
                    "APPDATA": self.tmp.name}
        p = mock.patch.dict(os.environ, self.env)
        p.start()
        self.addCleanup(p.stop)
        self.paths = paths_for(P, self.env)
        self.relays = []
        self.remote = {}

    def seed(self, **fields):
        def change(s):
            for k, v in fields.items():
                setattr(s, k, v)
        return state.update(self.paths, change)

    def relay(self, argv):
        self.relays.append(argv)
        handler = self.remote.get(argv[argv.index("guard") + 1])
        if handler is None:
            raise AssertionError(f"unexpected relay {argv}")
        return handler(argv)

    def patched(self):
        return mock.patch.object(cli, "run_other", side_effect=lambda argv: self.relay(argv))

    def summary(self, seconds, **kw):
        d = {"placement": O, "mode": "warn", "agent_seconds": seconds, "agent_hours": round(seconds / 3600, 3),
             "review_due": False, "reviewed_at": None, "events_since_fix": 0,
             "allow": {"honoured": 0, "refused": 0}, "unhonoured_7d": 0}
        d.update(kw)
        return cli.Relayed({"ok": True, "stile": "x", **d}, 0)


class StatusTest(GuardCase):
    def test_guard_status_totals_both_placements_and_persists_review_due(self):
        self.seed(agent_seconds=2000.0)
        self.remote["status"] = lambda argv: self.summary(1700.0)
        with self.patched():
            out = hook.cmd_guard_status(M, P, ns())
        self.assertEqual(out["agent_hours"], round(3700 / 3600, 3))
        self.assertTrue(out["review_due"])
        self.assertEqual(out["warn_hours"], 1.0)
        self.assertEqual(set(out["per_placement"]), {P, O})
        self.assertEqual(out["per_placement"][O]["agent_seconds"], 1700.0)
        self.assertTrue(state.load(self.paths).review_due)
        persist = [a for a in self.relays if "--set-review-due" in a]
        self.assertEqual(len(persist), 1)
        self.assertIn("--this-only", persist[0])

    def test_status_under_the_limit_persists_nothing(self):
        self.seed(agent_seconds=100.0)
        self.remote["status"] = lambda argv: self.summary(100.0)
        with self.patched():
            out = hook.cmd_guard_status(M, P, ns())
        self.assertFalse(out["review_due"])
        self.assertFalse(state.load(self.paths).review_due)
        self.assertEqual(len(self.relays), 1)

    def test_status_this_only_answers_for_this_placement(self):
        self.seed(agent_seconds=50.0)
        out = hook.cmd_guard_status(M, P, ns(this_only=True))
        self.assertEqual(out["agent_seconds"], 50.0)
        self.assertEqual(out["placement"], P)

    def test_status_other_unreachable_is_an_error(self):
        with mock.patch.object(cli, "run_other", side_effect=Unreachable("down")):
            with self.assertRaises(Unreachable):
                hook.cmd_guard_status(M, P, ns())


class BlockFixTest(GuardCase):
    def test_block_refused_until_reviewed_then_acts_on_both_and_calls_hook(self):
        calls = []
        self.remote["block"] = lambda argv: cli.Relayed({"ok": True, "mode": "block"}, 0)
        with self.patched(), mock.patch.object(hook, "on_mode_change", lambda m, p, mode: calls.append((p, mode))):
            with self.assertRaises(Refused):
                hook.cmd_guard_block(M, P, ns())
            self.seed(review_due=True, reviewed_at=5.0)
            self.assertEqual(hook.cmd_guard_block(M, P, ns()), {"mode": "block"})
        self.assertEqual(state.load(self.paths).mode, "block")
        self.assertEqual(calls, [(P, "block")])
        self.assertEqual(len(self.relays), 1)
        self.assertIn("--this-only", self.relays[0])

    def test_block_relays_the_other_placements_refusal(self):
        self.seed(review_due=True, reviewed_at=5.0)
        self.remote["block"] = lambda argv: cli.Relayed(
            {"ok": False, "error": {"kind": "refused", "message": "needs a review"}}, 1)
        with self.patched():
            with self.assertRaises(Refused):
                hook.cmd_guard_block(M, P, ns())

    def test_fix_resets_both_and_calls_hook(self):
        calls = []
        self.seed(mode="block", agent_seconds=4000.0, review_due=True, reviewed_at=1.0)
        self.remote["fix"] = lambda argv: cli.Relayed({"ok": True}, 0)
        with self.patched(), mock.patch.object(hook, "on_mode_change", lambda m, p, mode: calls.append((p, mode))):
            out = hook.cmd_guard_fix(M, P, ns(rule="G-PRUNE", note="narrowed"))
        s = state.load(self.paths)
        self.assertEqual((s.mode, s.agent_seconds, s.review_due), ("warn", 0.0, False))
        self.assertEqual(s.fixes[0]["rule"], "G-PRUNE")
        self.assertEqual(out["mode"], "warn")
        self.assertEqual(calls, [(P, "warn")])
        self.assertIn("--note=narrowed", self.relays[0])

    def test_fix_unknown_rule_is_usage(self):
        with self.assertRaises(Usage):
            hook.cmd_guard_fix(M, P, ns(rule="G-NOPE", note="x", this_only=True))


class EventsReviewTest(GuardCase):
    def event(self, at, rule, command, placement=P):
        return {"at": at, "placement": placement, "enforcer": "claude", "rule": rule, "action": "warn", "agent": True,
                "argv": None, "command": command, "cwd": "c", "session": "s"}

    def write_events(self, rows):
        d = os.path.join(self.paths.state, "guard")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "events.jsonl"), "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")

    def test_events_merge_both_placements_by_time_with_filters(self):
        self.write_events([self.event(10, "G-PRUNE", "git worktree prune"), self.event(30, "G-X", "x")])
        self.remote["events"] = lambda argv: cli.Relayed(
            {"ok": True, "events": [self.event(20, "G-PRUNE", "git worktree prune", O)]}, 0)
        with self.patched():
            out = hook.cmd_guard_events(M, P, ns())
            self.assertEqual([e["at"] for e in out["events"]], [10, 20, 30])
            out = hook.cmd_guard_events(M, P, ns(rule="G-PRUNE", since=15.0))
            self.assertEqual([e["at"] for e in out["events"]], [20])
            out = hook.cmd_guard_events(M, P, ns(limit=1))
            self.assertEqual([e["at"] for e in out["events"]], [30])

    def test_review_groups_by_rule_and_shape_and_marks_reviewed_on_both(self):
        self.write_events([self.event(10, "G-PRUNE", "git worktree prune"),
                           self.event(11, "G-PRUNE", "git -C /x worktree prune"),
                           self.event(12, "G-PRUNE", "git commit -m hi")])
        self.remote["review"] = lambda argv: cli.Relayed({"ok": True, "groups": [
            {"rule": "G-PRUNE", "shape": "git worktree", "count": 2, "examples": ["git worktree prune"]}]}, 0)
        with self.patched():
            out = hook.cmd_guard_review(M, P, ns())
        by = {(g["rule"], g["shape"]): g["count"] for g in out["groups"]}
        self.assertEqual(by[("G-PRUNE", "git worktree")], 4)
        self.assertEqual(by[("G-PRUNE", "git commit")], 1)
        self.assertIsNotNone(state.load(self.paths).reviewed_at)
        self.assertIn("--this-only", self.relays[0])


class ShapeTest(unittest.TestCase):
    def test_two_commits_with_different_messages_share_one_group(self):
        rows = [{"command": "git commit -m one"}, {"argv": ["git", "-C", "/x", "commit", "-m", "two"]},
                {"command": "cd /x && git -c a=b commit -m three"}, {"command": "git worktree prune"}]
        self.assertEqual([hook.shape(r) for r in rows], ["git commit"] * 3 + ["git worktree"])
        self.assertEqual(hook.shape({"command": "pkill -f foo"}), "pkill")


class CheckTest(GuardCase):
    def run_main(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch("stile.cli.detect", return_value=P), \
                mock.patch("stile.cli.load", return_value=M):
            code = cli.main(list(argv))
        return code, out.getvalue()

    def test_guard_check_exit_10_when_blocked(self):
        self.seed(mode="block")
        code, out = self.run_main("guard", "check", "--", "git", "worktree", "prune")
        self.assertEqual(code, 10)
        self.assertEqual(out.splitlines()[0], "verdict: block")
        code, out = self.run_main("guard", "check", "--json", "--", "git", "worktree", "prune")
        obj = json.loads(out)
        self.assertEqual((code, obj["action"], obj["rule"], obj["ok"]), (10, "block", "G-PRUNE", True))

    def test_guard_check_warn_pass_and_command_form(self):
        code, out = self.run_main("guard", "check", "--", "git", "worktree", "prune")
        self.assertEqual((code, out.splitlines()[0]), (0, "verdict: warn"))
        code, out = self.run_main("guard", "check", "--", "git", "status")
        self.assertEqual((code, out.splitlines()[0]), (0, "verdict: pass"))
        code, out = self.run_main("guard", "check", "--command", "git worktree prune")
        self.assertEqual(out.splitlines()[0], "verdict: warn")

    def test_check_writes_nothing(self):
        self.run_main("guard", "check", "--", "git", "worktree", "prune")
        self.assertFalse(os.path.exists(os.path.join(self.paths.state, "guard", "events.jsonl")))


if __name__ == "__main__":
    unittest.main()
