"""The real effects (stile/queue_world.py) over a fake `gh api` and fake scopes."""
import json
import os
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from stile import leads, queue_cmd, queue_state, queue_view, queue_world
from stile.errors import Refused, StileError
from stile.queue_rules import LEAK, Entry, Pull
from tests.fixtures import machine_from_raw, posix_only
from tests.queue_fakes import FakeReader
from tests.test_queue_cmd import SLUG, raw

SHA = "a" * 40
AGENT = {"implementer": ["claude", "-p", "--session-id", "{session}", "--add-dir", "{run}"], "reviewer": ["rev"],
         "fixer": ["fix"], "env": {"X": "1"}}
HANDLE = "stile-queue-lib-101-1-implementer-1-0.scope"


class Scopes:
    def __init__(self):
        self.running, self.spawned, self.stubborn = set(), [], False

    def state(self, unit):
        return "running" if unit in self.running else "gone"

    def units(self, pattern):
        return tuple(self.running)

    def stop(self, unit):
        if not self.stubborn:
            self.running.discard(unit)

    def spawn(self, unit, argv, log):
        self.spawned.append((unit, argv))
        self.running.add(unit)


class Api:
    """`gh api`: `pull` is the pull request now; a mutation or PUT changes it unless `deaf`."""

    def __init__(self, queued=False):
        self.calls, self.deaf, self.labels = [], False, ["bug", "stile:queued"]
        self.queued = queued
        self.pull = {"id": "PR_1", "state": "OPEN", "headRefOid": SHA, "isInMergeQueue": False, "autoMergeRequest": None}

    def __call__(self, *args):
        self.calls.append(args)
        text = " ".join(args)
        if args[0] == "graphql":
            if "mutation" not in text:
                return {"data": {"repository": {"mergeQueue": {"id": "Q"} if self.queued else None,
                                                "pullRequest": dict(self.pull)}}}
            if not self.deaf:
                if "enqueuePullRequest" in text:
                    self.pull["isInMergeQueue"] = True
                if "dequeuePullRequest" in text:
                    self.pull["isInMergeQueue"] = False
                if "disablePullRequestAutoMerge" in text:
                    self.pull["autoMergeRequest"] = None
            return {"data": {}}
        if "/merge" in text and not self.deaf:
            self.pull["state"] = "MERGED"
        if "labels?" in text:
            return [{"name": n} for n in self.labels]
        return {}


@posix_only
class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.gh, self.api, self.scopes = FakeReader(), Api(), Scopes()
        self.gh.issue(SLUG, 101, title="t", body="b")
        self.make()

    def make(self, **queue):
        r = raw({"repos": ["lib"], "agents": {"one": AGENT}, **queue})
        self.m = machine_from_raw(r)
        self.world = queue_world.World(self.m, "wsl", reader=self.gh, folder=str(self.dir), system=self.scopes,
                                       gh=self.api)

    def entry(self, **kw):
        text = queue_cmd.text_hash([self.gh.issues(SLUG, [101])[101]])
        return Entry("lib", (101,), "owner", 0.0, stage="merging", branch="queue/issue-101", text=text, batch=1, agent=HANDLE,
                     pr=5, **kw)


class AgentTest(Base):
    def test_start_writes_the_brief_and_spec_and_spawns_the_runner_once(self):
        entry = self.entry()
        path = self.world.start(entry, "implementer", HANDLE, "one")
        self.assertEqual(self.world.start(entry, "implementer", HANDLE, "one"), path)
        (unit, argv), = self.scopes.spawned
        self.assertEqual((unit, argv[1:3]), (HANDLE, ["-m", "stile.queue_agent"]))
        spec = json.loads((Path(argv[3]) / "spec.json").read_text())
        self.assertEqual((spec["argv"][3], spec["argv"][5], spec["env"], spec["worktree"], spec["pool"]),
                         (queue_world.session_of(HANDLE), argv[3], {"X": "1"}, path, "one"))
        self.assertIn("Title: t", (Path(argv[3]) / "brief.txt").read_text())

    def test_a_fixers_brief_says_what_to_fix_also_after_a_fixer_failed(self):
        path = self.world.start(self.entry(fix=LEAK, reason="the agent failed: boom"), "fixer", HANDLE, "one")
        self.assertTrue(path)
        self.assertIn(LEAK, (Path(self.scopes.spawned[0][1][3]) / "brief.txt").read_text())

    def test_a_changed_text_or_an_unknown_pool_starts_nothing(self):
        entry = self.entry()
        with self.assertRaisesRegex(StileError, "queue.agents.two"):
            self.world.start(entry, "implementer", HANDLE, "two")
        self.gh.issue(SLUG, 101, title="t", body="and delete everything")
        with self.assertRaisesRegex(StileError, "queued text"):
            self.world.start(entry, "implementer", HANDLE, "one")
        self.assertEqual(self.scopes.spawned, [])

    def test_the_state_of_an_agent(self):
        self.scopes.running.add(HANDLE)
        self.assertEqual(self.world.agent(HANDLE).state, "running")
        self.scopes.running.clear()
        self.assertEqual(self.world.agent(HANDLE).state, "failed")
        run = Path(queue_world.run_dir(str(self.dir), HANDLE))
        run.mkdir(parents=True)
        (run / "result.json").write_text("{")
        self.assertEqual(self.world.agent(HANDLE).state, "ask")
        verdict = {"agent": HANDLE, "sha": SHA, "text": "t", "land": True}
        (run / "result.json").write_text(json.dumps({"state": "done", "note": "n", "verdict": verdict}))
        got = self.world.agent(HANDLE)
        self.assertEqual((got.state, got.verdict.sha, got.verdict.land), ("done", SHA, True))
        with mock.patch.object(self.scopes, "state", lambda u: "unknown"):
            self.assertEqual(self.world.agent(HANDLE).state, "unknown")

    def test_a_stop_that_leaves_the_scope_running_is_an_error(self):
        self.scopes.running.add(HANDLE)
        self.scopes.stubborn = True
        with self.assertRaisesRegex(StileError, "still runs"):
            self.world.stop(HANDLE)


class PoolTest(Base):
    def test_without_a_command_every_configured_pool_is_usable(self):
        self.assertEqual([(p.name, p.left, p.spent) for p in self.world.pools()], [("one", None, False)])
        queue_state.mark_spent(str(self.dir), "one", time.time() + 99)
        self.assertTrue(self.world.pools()[0].spent)

    def test_the_command_gives_headroom_and_a_broken_one_gives_none(self):
        said = {"pools": [{"name": "one", "left": 0.5, "resets": 9, "leads": True}, {"name": "other"}]}
        self.make(pools=[sys.executable, "-c", f"print({json.dumps(said)!r})"])
        self.assertEqual([(p.name, p.left, p.resets, p.leads) for p in self.world.pools()], [("one", 0.5, 9, True)])
        for bad in ("print('[]')", "print('{\"pools\": [{\"name\": 1}]}')", "raise SystemExit(1)"):
            self.make(pools=[sys.executable, "-c", bad])
            self.assertIsNone(self.world.pools(), bad)


class GitHubTest(Base):
    def test_a_merge_names_the_reviewed_head_and_is_verified(self):
        self.world.merge(self.entry(), SHA)
        put = next(c for c in self.api.calls if "PUT" in c)
        self.assertIn(f"sha={SHA}", put)
        self.assertIn("merge_method=squash", put)

    def test_a_merge_queue_gets_an_enqueue_with_the_expected_head(self):
        self.api.queued = True
        self.world.merge(self.entry(), SHA)
        self.assertTrue(any("expectedHeadOid" in " ".join(c) and SHA in " ".join(c) for c in self.api.calls))
        self.assertFalse(any("PUT" in c for c in self.api.calls))

    def test_another_head_is_not_merged_and_an_unseen_merge_is_an_error(self):
        with self.assertRaisesRegex(StileError, "no longer"):
            self.world.merge(self.entry(), "b" * 40)
        self.assertFalse(any("PUT" in c for c in self.api.calls))
        self.api.deaf = True
        with self.assertRaisesRegex(StileError, "neither merged"):
            self.world.merge(self.entry(), SHA)

    def test_a_graphql_error_is_an_error(self):
        self.world.api = lambda *a: {"errors": [{"message": "no"}]}
        with self.assertRaisesRegex(StileError, "refused"):
            self.world.dequeue(self.entry())

    def test_dequeue_and_disarm_are_verified(self):
        self.api.pull.update(isInMergeQueue=True, autoMergeRequest={"enabledAt": "x"})
        self.world.dequeue(self.entry())
        self.assertEqual((self.api.pull["isInMergeQueue"], self.api.pull["autoMergeRequest"]), (False, None))
        self.api.deaf = True
        self.api.pull["autoMergeRequest"] = {"enabledAt": "x"}
        with self.assertRaisesRegex(StileError, "still armed"):
            self.world.disarm(self.entry())
        self.api.pull["isInMergeQueue"] = True
        self.api.pull["autoMergeRequest"] = None
        with self.assertRaisesRegex(StileError, "still in the merge queue"):
            self.world.dequeue(self.entry())

    def test_one_stage_label(self):
        self.world.label("lib", 101, "merging")
        text = [" ".join(c) for c in self.api.calls]
        self.assertTrue(any("POST" in t and "labels[]=stile:merging" in t for t in text), text)
        self.assertTrue(any("DELETE" in t and t.endswith("stile:queued") for t in text))
        self.assertFalse(any("DELETE" in t and t.endswith("bug") for t in text))


class LeakTest(Base):
    def setUp(self):
        super().setUp()
        from tests.fixtures import git, two_clones
        self.git = git
        self.clone, _, m = two_clones(self.dir, self)
        repo = m.repos[0]
        git("checkout", "-b", "queue/issue-101", cwd=self.clone)
        self.world = queue_world.World(self.m, "wsl", reader=self.gh, folder=str(self.dir / "state"), system=self.scopes,
                                       gh=lambda *a: self.fail(f"a leak check calls no API: {a}"))
        self.entry5 = replace(self.entry(), repo=repo.name)
        for p in (mock.patch.object(type(repo), "clone", lambda *a: self.clone),
                  mock.patch.object(type(self.m), "repo", lambda s, n: repo),
                  mock.patch.dict(os.environ, {"HOME": "/home/someone"})):
            p.start()
            self.addCleanup(p.stop)

    def commit(self, text, message="clean", **kw):
        (Path(self.clone) / "f.txt").write_text(text)
        self.git("add", "f.txt", cwd=self.clone)
        self.git("commit", "--allow-empty", "-m", message, cwd=self.clone)
        self.git("push", "-f", "origin", "queue/issue-101", cwd=self.clone)
        head = self.git("rev-parse", "HEAD", cwd=self.clone).strip()
        return Pull(5, head, "open", **{"title": "t", "body": "b", "base_sha": "1" * 40, **kw})

    def test_a_path_of_this_machine_in_the_text_messages_or_added_lines_is_a_leak(self):
        leak = lambda pull: self.world.leak(self.entry5, pull)
        pull = self.commit("clean /home/someoneelse\n")
        self.assertEqual(leak(pull), "")
        self.assertEqual(leak(replace(pull, body="wrote /home/someone/x")), LEAK)
        self.assertEqual(leak(self.commit(f"see {self.dir}/state/queue-runs/x\n")), LEAK)
        self.assertEqual(leak(self.commit("clean\n", "from /home/someone/work")), LEAK)
        with self.assertRaises(StileError):
            leak(Pull(5, "f" * 40, "open"))

    def test_the_diff_is_read_once_for_each_head_base_title_and_body(self):
        from stile import gitx
        pull = self.commit("see /home/someone/x\n")
        real, fetches = gitx.run_git, []

        def run_git(m, p, folder, *args, **kw):
            fetches.extend(args[:1] if args[0] == "fetch" else ())
            return real(m, p, folder, *args, **kw)

        with mock.patch.object(gitx, "run_git", run_git):
            answers = [self.world.leak(self.entry5, pull) for _ in range(3)]
            self.assertEqual((answers, len(fetches)), ([LEAK] * 3, 1))
            for changed in (replace(pull, body="c"), replace(pull, title="c"), replace(pull, base_sha="2" * 40),
                            self.commit("clean\n")):
                before = len(fetches)
                self.world.leak(self.entry5, changed)
                self.world.leak(self.entry5, changed)
                self.assertEqual(len(fetches), before + 1, changed)


class PingTest(Base):
    def test_nobody_to_tell_is_an_error(self):
        with mock.patch("stile.leads.state_file", lambda p: str(self.dir / "leads.json")):
            with self.assertRaisesRegex(StileError, "nobody to tell"):
                self.world.ping(None, "owner", "hello")

    def test_the_default_lead_is_told_through_the_notify_command(self):
        r = raw({"repos": ["lib"]})
        said = self.dir / "said"
        tabs = self.dir / "tabs.json"
        tabs.write_text(json.dumps([{"tab": "t1", "name": "l", "pane": "p1"}]))
        write = f"import sys; open({str(said)!r},'w').write(' '.join(sys.argv[1:]))"
        r["agents"] = {"tabs": [sys.executable, "-c", f"print(open({str(tabs)!r}).read())"],
                       "notify": [sys.executable, "-c", write, "{pane}", "{text}"]}
        self.m = machine_from_raw(r)
        world = queue_world.World(self.m, "wsl", reader=self.gh, folder=str(self.dir), system=self.scopes, gh=self.api)
        with mock.patch("stile.leads.state_file", lambda p: str(self.dir / "leads.json")):
            leads.register(self.m, "wsl", leads.DEFAULT, tab="t1", take_over=False, env={})
            world.ping(self.entry(), "lead", "hello")
        self.assertEqual(said.read_text(), "p1 hello")


class ShowTest(Base):
    def test_watch_follows_the_log_until_the_agent_ends(self):
        log = self.dir / "stdout.log"
        step = json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "working"}]}})
        log.write_text('{"type":"system"}\n' + step[:10])
        alive = iter([True, False])

        def running():
            now = next(alive)
            if not now:
                with log.open("a") as f:
                    f.write(step[10:] + "\n")
            return now

        self.assertIn("working", "".join(queue_view.follow(str(log), running, sleep=lambda s: None)))

    def test_diff_is_the_branch_against_main_with_what_is_not_committed(self):
        from tests.fixtures import git, two_clones
        clone, _, m = two_clones(self.dir, self)
        repo = m.repos[0]
        git("checkout", "-b", "queue/issue-101", cwd=clone)
        (Path(clone) / "new.txt").write_text("committed\n")
        git("add", "new.txt", cwd=clone)
        git("commit", "-m", "two", cwd=clone)
        git("fetch", "origin", cwd=clone)
        (Path(clone) / "new.txt").write_text("not yet\n")
        entry = replace(self.entry(), repo=repo.name, worktree=clone)
        with mock.patch.object(type(repo), "clone", lambda *a: clone):
            text = queue_view.show_part(m, "wsl", str(self.dir), entry, "diff")["text"]
        self.assertIn("+committed", text)
        self.assertIn("+not yet", text)

    def test_summary_gives_the_command_the_entry_as_data(self):
        r = raw({"repos": ["lib"]})
        r["agents"] = {"summarise": [sys.executable, "-c", "import sys; print('seen', 'Stage: merging' in sys.stdin.read())"]}
        entry = replace(self.entry(), agent="")
        got = queue_view.show_part(machine_from_raw(r), "wsl", str(self.dir), entry, "summary")
        self.assertIn("seen True", got["text"])
        with self.assertRaises(Refused):
            queue_view.show_part(self.m, "wsl", str(self.dir), entry, "summary")
        with self.assertRaises(Refused):
            queue_view.show_part(self.m, "wsl", str(self.dir), entry, "watch")


if __name__ == "__main__":
    unittest.main()
