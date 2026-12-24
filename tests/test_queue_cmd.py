"""`stile queue` commands (stile/queue_cmd.py), with GitHub and the effects faked."""
import io
import json
import os
import sys
import tempfile
import time
import unittest
from argparse import Namespace
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from stile import cli, leads, queue_cmd, queue_state
from stile.errors import MachineError, Refused, StileError, Usage
from stile.queue_github import BlockedBy
from stile.queue_rules import Check, Pull, Verdict
from tests.fixtures import machine_from_raw, min_raw, posix_only
from tests.queue_fakes import FakeEffects, FakeReader

SLUG = "example/lib"
HEAD = "a" * 40
OWNER: dict = {}


def raw(queue=None, tabs_cmd=()):
    r = min_raw()
    r["repos"].append({"name": "lib", "merge": "pr", "placements": ["wsl"], "origin": f"https://github.com/{SLUG}.git"})
    r["queue"] = {"repos": ["lib"]} if queue is None else queue
    r["agents"] = {"tabs": list(tabs_cmd)} if tabs_cmd else {}
    return r


class MachineKeyTest(unittest.TestCase):
    def test_off_unless_a_repo_is_enabled(self):
        r = raw()
        del r["queue"]
        q = machine_from_raw(r).queue
        self.assertEqual((q.repos, q.per_repo, q.max_agents, q.implement_hours, q.merge_hours), ((), 3, 3, 4.0, 6.0))

    def test_only_pr_repos_and_at_most_three_per_repo(self):
        for bad in ({"repos": ["r"]}, {"repos": ["nope"]}, {"ask_before_merge": ["r"]}, {"per_repo": 4},
                    {"max_agents": 0}, {"review_hours": 0}, {"rounds": 3}):
            with self.assertRaises(MachineError, msg=bad):
                machine_from_raw(raw(bad))


@posix_only
class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.state = os.path.join(self.dir, "state")
        self.gh, self.world = FakeReader(), FakeEffects()
        for n in (101, 102, 104):
            self.gh.issue(SLUG, n, title=f"issue {n}")
        for target, value in (("stile.queue_state.state_dir", lambda p: self.state),
                              ("stile.leads.state_file", lambda p: os.path.join(self.state, "leads.json")),
                              ("stile.leads.queue_agent", self.queue_agent),
                              ("stile.queue_cmd.reader", lambda m, p: self.gh),
                              ("stile.queue_cmd.effects", lambda m, p: self.world)):
            patch = mock.patch(target, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.tabs_file = os.path.join(self.dir, "tabs.json")
        self.tabs(("t1", "lib-lead", "p1"), ("t2", "other", "p2"), ("t1", "lib-lead", "p-worker"))
        script = "import sys; sys.stdout.write(open(sys.argv[1]).read())"
        self.m = machine_from_raw(raw(tabs_cmd=[sys.executable, "-c", script, self.tabs_file]))
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for k in (*leads.AGENT_ENV, *self.m.guardrails.agent_env, "HERDR_PANE_ID", leads.QUEUE_ENV):
            os.environ.pop(k, None)

    def queue_agent(self, env, proc_cgroup=None):
        return bool(env.get(leads.QUEUE_ENV))

    def tabs(self, *rows):
        Path(self.tabs_file).write_text(json.dumps([{"tab": t, "name": n, "pane": p} for t, n, p in rows]))

    def add(self, *words, one_pr=False, ask=False, env=OWNER, repo="lib"):
        return queue_cmd.add(self.m, "wsl", repo, words, one_pr=one_pr, ask=ask, env=env)

    def run_cmd(self, fn, **args):
        return fn(self.m, "wsl", Namespace(**args))

    def ledger(self):
        return queue_state.load_ledger(self.state)

    def put(self, key="lib#101", **kw):
        import dataclasses
        ledger = self.ledger()
        ledger.put(dataclasses.replace(ledger.entries[key], **kw))
        queue_state.save_ledger(self.state, ledger)

    def open_pull(self, n=101, **kw):
        base = dict(number=7, head=HEAD, state="open", conflicting=False, behind=False, in_queue=False,
                    merge_queue=False, checks=(Check("build", "green"),), base="main", draft=False)
        self.gh.pull_of[f"queue/issue-{n}"] = Pull(**{**base, **kw})


class AddTest(Base):
    def test_a_batch_with_then_records_the_order_and_writes_labels_and_links(self):
        new, missed = self.add("101", "#102", "then", "104")
        self.assertEqual(missed, [])
        self.assertEqual([(e.key, e.stage, e.after, e.batch) for e in new], [
            ("lib#101", "queued", (), 1), ("lib#102", "queued", (), 1),
            ("lib#104", "queued", ("example/lib#101", "example/lib#102"), 1)])
        self.assertEqual((new[0].queued_by, new[0].branch), ("owner", "queue/issue-101"))
        self.assertIn(("link", "lib", 104, 101), self.world.writes)
        self.assertIn(("label", "lib", 101, "queued"), self.world.writes)
        self.assertEqual(queue_state.load_marks(self.state), {"issues": {}})

    def test_without_effects_the_issues_are_queued_and_the_answer_says_what_was_not_written(self):
        self.world = FakeEffects(on=False)
        new, missed = self.add("101", "then", "102")
        self.assertEqual(len(new), 2)
        self.assertEqual(missed, ["label is not switched on yet", "link is not switched on yet"])

    def test_one_pr_is_one_entry_and_takes_no_then(self):
        new, _ = self.add("101", "102", one_pr=True, ask=True)
        self.assertEqual([(e.numbers, e.ask_before_merge) for e in new], [((101, 102), True)])
        with self.assertRaises(Usage):
            self.add("104", "then", "101", one_pr=True)

    def test_refuses_a_repo_that_does_not_land_by_pull_request_or_is_not_enabled(self):
        with self.assertRaisesRegex(Refused, 'merge = "pr"'):
            self.add("101", repo="r")
        self.m = machine_from_raw(raw({"repos": []}))
        with self.assertRaisesRegex(Refused, "not enabled"):
            self.add("101")

    def test_refuses_closed_and_already_queued_issues_and_reads_nothing_into_the_ledger_on_failure(self):
        self.gh.issue(SLUG, 103, open=False)
        with self.assertRaisesRegex(Refused, "#103 is closed"):
            self.add("101", "103")
        self.gh.fail = True
        with self.assertRaises(StileError):
            self.add("101")
        self.assertEqual(self.ledger().entries, {})
        self.gh.fail = False
        self.add("101", "102", one_pr=True)
        for words in (["101"], ["102"]):
            with self.assertRaisesRegex(Refused, "already queued"):
                self.add(*words)

    def test_bad_words(self):
        for words in (["x"], ["0"], ["then", "101"], ["101", "then"], ["101", "101"]):
            with self.assertRaises(Usage, msg=words):
                self.add(*words)

    def test_what_exists_already_goes_to_the_lead_instead_of_a_second_start(self):
        self.gh.issue(SLUG, 101, open_pulls=(9,))
        self.gh.branches.add("queue/issue-102")
        new, _ = self.add("101", "102")
        self.assertEqual([e.stage for e in new], ["needs-lead", "needs-lead"])
        self.assertIn("#9", new[0].reason)
        self.assertIn("branch queue/issue-102", new[1].reason)
        self.world.found = "a local worktree"
        self.assertEqual(self.add("104")[0][0].reason, "found a local worktree")

    def test_a_queue_agent_may_not_and_an_agent_must_be_the_registered_lead_in_its_pane(self):
        with self.assertRaisesRegex(Refused, "agent of the queue"):
            self.add("101", env={leads.QUEUE_ENV: "h"})
        agent = {"CLAUDECODE": "1", "HERDR_PANE_ID": "p1"}
        with self.assertRaisesRegex(Refused, "no lead is registered"):
            self.add("101", env=agent)
        leads.register(self.m, "wsl", "lib", tab="t1", take_over=False, env=OWNER)  # two panes: none stored
        with self.assertRaises(Refused):
            self.add("101", env=agent)
        leads.register(self.m, "wsl", "lib", tab=None, take_over=False, env=agent)
        for other in ("p2", "p-worker", "p-unknown"):
            with self.assertRaises(Refused, msg=other):
                self.add("101", env={**agent, "HERDR_PANE_ID": other})
        with self.assertRaises(Refused):
            self.add("101", env={"CODEX_THREAD_ID": "1"})  # any agent program of the machine file
        self.assertEqual(self.add("101", env=agent)[0][0].queued_by, "lib-lead (tab t1)")
        leads.register(self.m, "wsl", "lib#102", tab="t2", take_over=False, env=OWNER)
        with self.assertRaises(Refused):
            self.add("102", env=agent)  # the issue's own lead wins


class CommandTest(Base):
    def setUp(self):
        super().setUp()
        self.add("101", "102")

    def reviewed(self, land=True, **kw):
        entry = self.ledger().entries["lib#101"]
        self.put(**{**dict(stage="merging", verdict=Verdict("h", HEAD, entry.text, land), pr=7, seen=time.time()), **kw})

    def test_status_says_what_each_waits_for(self):
        self.open_pull()
        self.put(stage="merging", verdict=None)
        got = self.run_cmd(queue_cmd.cmd_status, target=None)
        self.assertEqual([r["issue"] for r in got["queue"]], ["lib#101", "lib#102"])
        self.assertIn("no LAND review", got["queue"][0]["waits"])
        self.assertEqual(len(self.run_cmd(queue_cmd.cmd_status, target="102")["queue"]), 1)
        self.assertEqual(len(self.run_cmd(queue_cmd.cmd_status, target="lib")["queue"]), 2)

    def test_show_gives_the_entry_the_pull_request_and_the_marks(self):
        self.open_pull()
        self.reviewed()
        got = self.run_cmd(queue_cmd.cmd_show, issue="lib#101")
        self.assertEqual((got["pull"]["head"], got["entry"]["verdict"]["sha"]), (HEAD, HEAD))
        for part in ("https://github.com/example/lib/issues/101", "build=green", "LAND",
                     f"stile queue approve lib#101 --sha {HEAD}"):
            self.assertIn(part, got["text"])
        json.dumps(got)

    def test_approve_allows_the_commit_that_was_looked_at_only(self):
        with self.assertRaisesRegex(Refused, "reviewed commit"):
            self.run_cmd(queue_cmd.cmd_approve, issue="101", sha=HEAD)
        self.reviewed(ask_before_merge=True, spent=50.0)
        self.open_pull()
        for sha in ("b" * 40, HEAD[:6], HEAD[:7] + "b"):
            with self.assertRaisesRegex(Refused, "not the reviewed commit", msg=sha):
                self.run_cmd(queue_cmd.cmd_approve, issue="101", sha=sha)
        self.assertEqual(self.run_cmd(queue_cmd.cmd_approve, issue="101", sha=HEAD[:7].upper())["approved"], HEAD)
        self.assertEqual(queue_state.load_marks(self.state)["issues"]["lib#101"]["approvals"], [HEAD])
        self.assertEqual(self.ledger().entries["lib#101"].spent, 0.0)
        os.unlink(os.path.join(self.state, "queue-marks.json"))
        with self.assertRaises(StileError):
            self.run_cmd(queue_cmd.cmd_approve, issue="101", sha=HEAD)

    def test_retry_refuses_while_an_agent_of_the_issue_runs(self):
        self.put(stage="needs-lead", reason="found an agent")
        self.world.running = ("stile-queue-lib-101-x.scope",)
        with self.assertRaisesRegex(Refused, "still runs"):
            self.run_cmd(queue_cmd.cmd_retry, issue="101")
        self.world.running = ()
        self.gh.last["queue/issue-101"] = 9
        self.run_cmd(queue_cmd.cmd_retry, issue="101")
        self.assertEqual(self.ledger().entries["lib#101"].past, 9)

    def test_remove_drops_an_entry_without_a_live_agent_and_its_approvals(self):
        self.put(stage="needs-lead", agent="h")
        with self.assertRaisesRegex(Refused, "stop"):
            self.run_cmd(queue_cmd.cmd_remove, issue="101")
        self.put(agent="", enqueued=HEAD)
        with self.assertRaisesRegex(Refused, "asked GitHub to merge"):
            self.run_cmd(queue_cmd.cmd_remove, issue="101")
        self.put(enqueued="")
        self.world.running = ("h",)
        with self.assertRaisesRegex(Refused, "still runs"):
            self.run_cmd(queue_cmd.cmd_remove, issue="101")
        self.world.running = ()
        queue_state.save_marks(self.state, {"issues": {"lib#101": {"approvals": [HEAD], "holds": [{"sha": HEAD}]}}})
        writes = list(self.world.writes)
        self.run_cmd(queue_cmd.cmd_remove, issue="101")
        self.assertEqual(sorted(self.ledger().entries), ["lib#102"])
        self.assertEqual(queue_state.load_marks(self.state)["issues"]["lib#101"], {"holds": [{"sha": HEAD}]})
        self.assertEqual(self.world.writes, writes)
        self.add("101")

    def test_retry_queues_again_with_fresh_limits_and_the_present_text(self):
        with self.assertRaisesRegex(Refused, "needs-lead"):
            self.run_cmd(queue_cmd.cmd_retry, issue="101")
        old = self.ledger().entries["lib#101"]
        self.put(stage="needs-lead", rounds=2, starts={"reviewing": 3}, serial=3, pr=7, reason="x",
                 verdict=Verdict("h", HEAD, old.text, True))
        self.gh.issue(SLUG, 101, title="new title")
        self.assertTrue(self.run_cmd(queue_cmd.cmd_retry, issue="101")["text_changed"])
        e = self.ledger().entries["lib#101"]
        self.assertEqual((e.stage, e.rounds, e.starts, e.serial, e.pr, e.verdict, e.reason),
                         ("queued", 0, {}, 3, None, None, ""))
        self.assertNotEqual(e.text, old.text)

    def test_stop_marks_the_issue_and_stops_its_agent_or_says_it_could_not(self):
        self.put(stage="implementing", agent="h")
        self.assertIsNone(self.run_cmd(queue_cmd.cmd_stop, issue="101")["not_done"])
        self.assertIn(("stop", "h"), self.world.writes)
        e = self.ledger().entries["lib#101"]
        self.assertEqual((e.stage, e.agent, e.reason), ("needs-lead", "", "stopped by owner"))
        self.world.on = False
        self.put("lib#102", stage="implementing", agent="g")
        self.assertIn("not switched on", self.run_cmd(queue_cmd.cmd_stop, issue="102")["not_done"])
        self.assertEqual(self.ledger().entries["lib#102"].agent, "g")  # it still counts against the caps
        with self.assertRaisesRegex(Refused, "not switched on"):
            self.run_cmd(queue_cmd.cmd_retry, issue="102")

    def test_queue_agents_and_strangers_change_nothing(self):
        self.put(stage="needs-lead")
        for env in ({leads.QUEUE_ENV: "h"}, {"CLAUDECODE": "1", "HERDR_PANE_ID": "p2"}):
            with mock.patch.dict(os.environ, env):
                for fn in (queue_cmd.cmd_stop, queue_cmd.cmd_retry, queue_cmd.cmd_approve, queue_cmd.cmd_remove):
                    with self.assertRaises(Refused, msg=(env, fn)):
                        self.run_cmd(fn, issue="101", sha=HEAD)
        self.assertEqual(self.ledger().entries["lib#101"].stage, "needs-lead")

    def test_step_shows_the_next_actions_and_changes_nothing(self):
        before = {p.name: p.read_bytes() for p in Path(self.state).iterdir()}
        writes = list(self.world.writes)
        got = self.run_cmd(queue_cmd.cmd_step, dry_run=True)
        self.assertEqual([(s["issue"], s["action"], s["role"]) for s in got["steps"]],
                         [("lib#101", "start", "implementer"), ("lib#102", "start", "implementer")])
        self.assertIn("pool headroom could not be read", got["text"])
        self.assertEqual({p.name: p.read_bytes() for p in Path(self.state).iterdir()}, before)
        self.assertEqual(self.world.writes, writes)
        with mock.patch.dict(os.environ, {leads.QUEUE_ENV: "h"}), self.assertRaisesRegex(Refused, "cannot run"):
            self.run_cmd(queue_cmd.cmd_step, dry_run=False)

    def test_pause_and_resume_are_for_the_owner_and_registered_leads(self):
        for env in ({leads.QUEUE_ENV: "h"}, {"CLAUDECODE": "1", "HERDR_PANE_ID": "p2"}):
            with mock.patch.dict(os.environ, env), self.assertRaises(Refused):
                self.run_cmd(queue_cmd.cmd_pause)
        self.run_cmd(queue_cmd.cmd_pause)
        self.assertTrue(queue_state.paused(self.state))
        got = self.run_cmd(queue_cmd.cmd_status, target=None)
        self.assertIn("PAUSED", got["text"])
        agent = {"CLAUDECODE": "1", "HERDR_PANE_ID": "p1"}
        leads.register(self.m, "wsl", "lib", tab=None, take_over=False, env=agent)
        with mock.patch.dict(os.environ, agent):
            self.run_cmd(queue_cmd.cmd_resume)
        self.assertFalse(queue_state.paused(self.state))

    def test_a_failed_read_and_a_missing_holds_file_start_and_merge_nothing(self):
        self.gh.fail = True
        got = self.run_cmd(queue_cmd.cmd_step, dry_run=True)
        self.assertEqual({s["action"] for s in got["steps"]}, {"wait"})
        self.assertIn("GitHub could not be read", got["text"])
        self.gh.fail = False
        self.open_pull()
        self.reviewed()
        self.assertEqual(self.run_cmd(queue_cmd.cmd_step, dry_run=True)["steps"][0]["action"], "merge")
        os.unlink(os.path.join(self.state, "queue-marks.json"))
        self.assertEqual(self.run_cmd(queue_cmd.cmd_step, dry_run=True)["steps"][0]["action"], "wait")


class BlockerTest(Base):
    def step(self):
        return {s["issue"]: s for s in self.run_cmd(queue_cmd.cmd_step, dry_run=True)["steps"]}

    def test_a_blocked_by_link_is_waited_for_until_a_pull_request_merged_it(self):
        for blocker, want in ((BlockedBy("o/x", 3, True, False), "wait"), (BlockedBy("o/x", 3, False, False), "needs-lead"),
                              (BlockedBy("o/x", 3, False, True), "start")):
            self.gh.issue(SLUG, 101, blockers=(blocker,))
            self.gh.issue("o/x", 3, open=blocker.open)
            if not self.ledger().entries:
                self.add("101")
            self.assertEqual(self.step()["lib#101"]["action"], want, blocker)

    def test_one_issue_github_no_longer_answers_for_does_not_stop_the_others(self):
        self.add("101", "102")
        del self.gh.numbers[SLUG, 101]
        got = self.step()
        self.assertEqual((got["lib#101"]["action"], got["lib#102"]["action"]), ("wait", "start"))

    def test_then_waits_and_a_done_blocker_counts_as_merged(self):
        self.add("101", "then", "102")
        self.assertEqual(self.step()["lib#102"]["action"], "wait")
        self.put(stage="done")
        self.assertEqual(self.step()["lib#102"]["action"], "start")

    def test_what_was_merged_into_another_branch_still_blocks(self):
        self.gh.issue(SLUG, 102, blockers=(BlockedBy(SLUG, 101, False, True),))
        self.add("101", "102")
        self.gh.issue(SLUG, 101, open=False, merged=True)
        self.open_pull(state="merged", base="feature")
        for stray in ("", "feature"):  # before the step that saves it, and after, when the pull request is not found
            self.put(stray=stray, stage="needs-lead" if stray else "queued")
            got = self.step()["lib#102"]
            self.assertEqual((got["action"], got["reason"]), ("wait", f"blocked by {SLUG}#101"), stray)
            self.gh.pull_of.clear()

    def test_a_cycle_among_queued_issues_goes_to_the_lead_and_one_outside_waits_by_name(self):
        self.gh.issue(SLUG, 101, blockers=(BlockedBy(SLUG, 102, True, False),))
        self.gh.issue(SLUG, 102, blockers=(BlockedBy(SLUG, 101, True, False),))
        self.gh.issue(SLUG, 104, blockers=(BlockedBy("o/x", 3, True, False),))
        self.add("101", "102", "104")
        got = self.step()
        self.assertIn("cycle", got["lib#101"]["reason"])
        self.assertEqual((got["lib#104"]["action"], got["lib#104"]["reason"]), ("wait", "blocked by o/x#3"))


class CliTest(Base):
    def test_the_commands_take_json(self):
        with mock.patch("stile.cli.detect", lambda: "wsl"), mock.patch("stile.cli.load", lambda: self.m):
            for argv in (["queue", "add", "lib", "101"], ["queue", "status"], ["queue", "show", "101"],
                         ["queue", "step", "--dry-run"], ["queue", "stop", "101"], ["queue", "retry", "101"],
                         ["queue", "remove", "101"]):
                out = io.StringIO()
                with redirect_stdout(out):
                    self.assertEqual(cli.main([*argv, "--json"]), 0, (argv, out.getvalue()))
                self.assertTrue(json.loads(out.getvalue())["ok"])


if __name__ == "__main__":
    unittest.main()
