import dataclasses
import json
import os
import sys
import tempfile
import time
import unittest
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from stile import agents, doctor, heal, machine as machine_mod, reap
from stile.errors import MachineError, Usage
from tests.fixtures import machine_from_raw, min_raw, posix_only, validate

NOW = 1_800_000_000.0
HOME = "/home/someone"


def bad(test, mutate, needle):
    raw = min_raw()
    mutate(raw)
    with test.assertRaises(MachineError) as ctx:
        validate(raw, source="t")
    test.assertIn(needle, str(ctx.exception))


def proc(pid, *, ppid=1, ticks=None, age=3600, comm="worker", argv=None, cwd="/elsewhere", cpu=0.0, env=None, rss=1024):
    return agents.Proc(pid, ppid, ticks if ticks is not None else pid * 10, NOW - age, comm,
                       tuple(argv or [comm]), cwd, "S", cpu, rss, env or {})


def harness(script):
    return ["/bin/bash", "-c", "source /x/shell-snapshots/s.sh 2>/dev/null || true && { 'eval' 'case x' ; } && "
            f"eval '{script}' < /dev/null && pwd -P >| /tmp/cwd"]


class AgentsConfigTest(unittest.TestCase):
    def test_defaults_and_overrides(self):
        m = machine_from_raw(min_raw())
        self.assertEqual((m.agents.config_dirs, m.agents.pane_env, m.agents.notify), (("~/.claude",), ("HERDR_PANE_ID",), ()))
        raw = min_raw()
        raw["agents"] = {"config_dirs": ["~/.a", "/opt/b"], "pane_env": ["PANE"], "notify": ["send", "{target}", "{text}"],
                         "idle_hours": 2, "default_target": "t0",
                         "owners": [{"repo": "r", "target": "t1"}, {"path": "/work/lane", "target": "t2"}]}
        m = machine_from_raw(raw)
        self.assertEqual((m.agents.idle_hours, m.agents.default_target, len(m.agents.owners)), (2.0, "t0", 2))
        self.assertEqual(m.agents.owners[1].path, "/work/lane")

    def test_bad_values_are_refused_by_key(self):
        bad(self, lambda r: r.update(agents={"colour": 1}), "agents.colour")
        bad(self, lambda r: r.update(agents={"config_dirs": ["rel/path"]}), "agents.config_dirs")
        bad(self, lambda r: r.update(agents={"notify": ["send", "no text"]}), "{text}")
        bad(self, lambda r: r.update(agents={"idle_hours": 0}), "agents.idle_hours")
        bad(self, lambda r: r.update(agents={"pane_env": ["not a name"]}), "agents.pane_env")
        bad(self, lambda r: r.update(agents={"owners": [{"target": "x"}]}), "exactly one")
        bad(self, lambda r: r.update(agents={"owners": [{"repo": "nope", "target": "x"}]}), "owners[0].repo")
        bad(self, lambda r: r.update(agents={"owners": [{"repo": "r", "path": "/a", "target": "x"}]}), "exactly one")


class WaitLoopTest(unittest.TestCase):
    def test_pure_wait_scripts(self):
        for s in ("until [ -f /tmp/x.done ]; do sleep 5; done",
                  "timeout 3000 until [ -f /tmp/o ]; do sleep 10; done",
                  "tail --pid=123 -f /dev/null", "timeout 175 tail --pid=$(pgrep -of run.py | head -1) -f /dev/null",
                  "while kill -0 99 2>/dev/null; do sleep 2; done", "tail --pid=$(cat /tmp/x.pid) -f /dev/null",
                  "until kill -0 $(cat /tmp/x.pid) 2>/dev/null; do sleep 2; done >/dev/null"):
            self.assertTrue(agents.pure_wait_script(s), s)

    def test_anything_else_is_not_pure(self):
        for s in ("sleep 100; echo waited", "timeout 3000 bash -c 'until grep -q ^done= /tmp/o; do sleep 10; done'", "sleep 1; echo make | sh", "pgrep -f x -a | sh", "sleep 1 | bash", 'eval "$X"', "sleep 1; exec make",
                  "sleep 1 | xargs make", "source x.sh; sleep 1", "sleep 3; echo $(echo a; rm -rf x)", "sleep 3; echo $(pgrep x && make)", "sleep 3; echo $(pgrep x)",
                  "echo hi >/dev/null_log", "echo hi >/dev/nullx", "sleep 1; echo hi 2>/dev/null_log",
                  "tail --pid=$(pgrep -of x; make) -f /dev/null", "sleep 5; dotnet test", "until [ -f x ]; do sleep 5; done; cat out", "dotnet build",
                  "sleep 5 > out.txt", "sleep $(cat /etc/passwd)", "tail -f log", "echo hi", "", None,
                  "until true; do sleep 1; done; rm -rf /tmp/x"):
            self.assertFalse(agents.pure_wait_script(s), s)

    def test_the_harness_wrapper_is_unwrapped(self):
        self.assertEqual(agents.user_script(harness("sleep 9; echo hi")), "sleep 9; echo hi")
        self.assertTrue(agents.is_wait_proc(proc(5, comm="bash", argv=harness("sleep 9"))))
        self.assertFalse(agents.is_wait_proc(proc(5, comm="bash", argv=harness("sleep 9; make"))))
        self.assertFalse(agents.is_wait_proc(proc(5, comm="dotnet")))


class FixtureTree:
    """A fake Claude config root with the file formats the survey reads."""

    def __init__(self, root):
        self.root = root

    def record(self, pid, session, *, start="500", status="idle", updated=NOW - 60, cwd="/work/lane", kind="interactive"):
        d = Path(self.root, "sessions")
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{pid}.json").write_text(json.dumps({"pid": pid, "sessionId": session, "cwd": cwd, "procStart": start,
                                                   "kind": kind, "status": status, "name": f"n{pid}",
                                                   "startedAt": (NOW - 9999) * 1000, "updatedAt": updated * 1000}))

    def transcript(self, session, mtime):
        d = Path(self.root, "projects", "-work-lane")
        d.mkdir(parents=True, exist_ok=True)
        f = d / f"{session}.jsonl"
        f.write_text('{"type":"user"}\n')
        os.utime(f, (mtime, mtime))

    def subagent(self, session, agent, entries, *, finished=None, mtime=NOW - 7200, desc="a task"):
        d = Path(self.root, "projects", "-work-lane", session, "subagents")
        d.mkdir(parents=True, exist_ok=True)
        f = d / f"agent-{agent}.jsonl"
        f.write_text("".join(json.dumps(e) + "\n" for e in entries))
        os.utime(f, (mtime, mtime))
        meta = {"agentType": "sonnet-implementer", "description": desc}
        if finished is not None:
            meta["finished"] = finished
        (d / f"agent-{agent}.meta.json").write_text(json.dumps(meta))


def user(text):
    return {"type": "user", "timestamp": "2026-12-07T10:00:00Z", "cwd": "/work/lane", "gitBranch": "feat",
            "message": {"role": "user", "content": [{"type": "text", "text": text}]}}


def tool_use(cmd, name="Bash"):
    return {"type": "assistant", "cwd": "/work/lane", "gitBranch": "feat",
            "message": {"content": [{"type": "tool_use", "name": name, "input": {"command": cmd} if name == "Bash" else {"message": cmd}}]}}


def said(text):
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}


class NoTrees:
    def lookup(self, cwd):
        return None


@posix_only
class SurveyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = os.path.join(self.tmp.name, "claude")
        self.t = FixtureTree(self.root)
        self.m = machine_from_raw(min_raw())

    def survey(self, procs, m=None, trees=None):
        return agents.survey(m or self.m, "wsl", config_dirs=[self.root], now=NOW, procs=procs, trees=trees or NoTrees(),
                             home=HOME)

    def rows(self, res, cls):
        return [r for r in res["items"] if r["class"] == cls]

    def test_live_idle_working_and_stale_records(self):
        self.t.record(11, "s-idle", start="110", updated=NOW - 20 * 3600)
        self.t.transcript("s-idle", NOW - 20 * 3600)
        self.t.record(12, "s-work", start="120", updated=NOW - 60)
        self.t.record(13, "s-run", start="130", updated=NOW - 20 * 3600, status="busy")
        self.t.record(14, "s-dead", start="140")
        self.t.record(15, "s-reused", start="999")  # pid 15 now has another start time
        self.t.record(16, "s-nostart", start="")
        procs = {p.pid: p for p in (proc(11), proc(12), proc(13), proc(14 + 100), proc(15), proc(16),
                                    proc(99, ppid=13, comm="dotnet"))}
        res = self.survey(procs)
        self.assertEqual([r["pid"] for r in self.rows(res, "idle-session")], [11])
        self.assertEqual(sorted(r["pid"] for r in self.rows(res, "working")), [12, 13])
        self.assertEqual(sorted(r["pid"] if "pid" in r else int(r["id"]) for r in self.rows(res, "stale-record")), [14, 15])
        self.assertEqual(self.rows(res, "idle-session")[0]["children"]["processes"], 1)

    def test_subagent_classes(self):
        self.t.record(11, "live", start="110")
        procs = {11: proc(11, env={"HERDR_PANE_ID": "w1:p1"})}
        done = [user("go"), tool_use("sent", "SubagentHandback")]
        self.t.subagent("dead", "fin", [user("x"), said("ok")], finished=True)
        self.t.subagent("dead", "hb", done)  # no finished flag but a handback
        self.t.subagent("dead", "lost", [user("Fix the thing\nsecond line"), tool_use("cargo test")], desc="Fix thing", mtime=NOW - 7200)
        self.t.subagent("live", "quiet", [user("q"), said("I am done thinking")], mtime=NOW - 3 * 3600)
        self.t.subagent("live", "busy", [user("b"), tool_use("sleep 1")], mtime=NOW - 120)
        self.t.subagent("dead", "ancient", [user("old")], mtime=NOW - 200 * 3600)  # outside the window
        res = self.survey(procs)
        self.assertEqual(res["finished_subagents"], 2)
        lost = {r["id"]: r for r in self.rows(res, "lost-subagent")}
        self.assertEqual(sorted(lost), ["lost"])  # the quiet one has a live parent: never lost
        self.assertEqual(lost["lost"]["prompt"], "Fix the thing")
        self.assertIn("cargo test", lost["lost"]["last"])
        self.assertEqual((lost["lost"]["description"], lost["lost"]["branch"], lost["lost"]["parent_alive"]),
                         ("Fix thing", "feat", False))
        self.assertIn("idle-subagent (1)", agents.render(res))
        quiet = self.rows(res, "idle-subagent")
        self.assertEqual([(r["id"], r["parent_alive"]) for r in quiet], [("quiet", True)])
        self.assertNotIn("quiet", [r["id"] for r in agents.notable(res)])  # never notified as orphaned work
        self.assertEqual([r["id"] for r in self.rows(res, "working") if r["kind"] == "subagent"], ["busy"])

    def unfinished(self, session="live"):
        """The subagents of one session by what they are doing; the parent record decides whether it is alive."""
        self.t.record(11, "live", start="110")
        back = [user("go"), tool_use("sent", "SubagentHandback"),
                {"type": "user", "message": {"content": [{"type": "tool_result", "content": "delivered"}]}}]

        def ran(task, how="running in background with ID: "):
            return [user("go"), tool_use("make &"),
                    {"type": "user", "message": {"content": [{"type": "tool_result", "content":
                        f"stile run: waiting\nCommand {how}{task}. Output is being written to: /x"}]}},
                    said("I will look when it ends.")]
        notice = {"type": "user", "message": {"content": "<task-notification>\n<task-id>b1</task-id>\n</task-notification>"}}
        cases = {"back": (back, False), "resumed": (back + [user("one more thing"), tool_use("sleep 1")], False),
                 "bg": (ran("b1"), True), "moved": (ran("b2", "was moved to the background (ID: "), True),
                 "said": ([user("go"), said("WAITING for the build")], True),
                 "notified": (ran("b1") + [notice, said("all done")], True),
                 "done": ([user("go"), said("done")], True)}
        for name, (entries, ended) in cases.items():
            self.t.subagent(session, name, entries, finished=ended, mtime=NOW - 120)

    def classes(self, res):
        return {r["id"]: r["class"] for r in res["items"] if r.get("kind") == "subagent"}

    def test_resumed_and_waiting_agents_are_shown_and_finished_ones_are_not(self):
        self.unfinished()
        res = self.survey({11: proc(11)})
        self.assertEqual(self.classes(res), {"resumed": "working", "bg": "waiting", "moved": "waiting", "said": "waiting"})
        self.assertEqual(res["finished_subagents"], 3)
        self.assertIn("waiting (3)", agents.render(res))
        self.assertEqual(agents.notable(res), [])

    def test_a_wait_expires_under_a_live_parent_and_is_lost_work_under_a_dead_one(self):
        self.unfinished("dead")
        late = NOW + 2 * 3600
        res = agents.survey(self.m, "wsl", config_dirs=[self.root], now=late, procs={}, trees=NoTrees(), home=HOME)
        self.assertEqual(self.classes(res), dict.fromkeys(("resumed", "bg", "moved", "said"), "lost-subagent"))
        self.unfinished()
        res = agents.survey(self.m, "wsl", config_dirs=[self.root], now=late, procs={11: proc(11)}, trees=NoTrees(),
                            home=HOME)
        self.assertEqual({k: v for k, v in self.classes(res).items() if v != "lost-subagent"}, {"resumed": "idle-subagent"})

    def test_orphans_are_judged_by_claude_pid_never_by_ppid(self):
        self.t.record(11, "live", start="110")
        procs = {
            11: proc(11),
            20: proc(20, ppid=1, env={"CLAUDE_PID": "11"}),                  # live owner, re-parented to init: not an orphan
            21: proc(21, ppid=11),                                           # no CLAUDE_PID: not ours to judge
            22: proc(22, ppid=1, env={"CLAUDE_PID": "777"}),                  # owner gone
            23: proc(23, ppid=1, env={"CLAUDE_PID": "11"}, ticks=5, age=99999),  # owner pid started after: reused
            24: proc(24, ppid=1, comm="sccache", env={"CLAUDE_PID": "777"}),  # a build server meant to outlive sessions
        }
        procs[11] = proc(11, ticks=110, age=100)  # owner 11 started after pid 23
        res = self.survey(procs)
        self.assertEqual(sorted(r["pid"] for r in self.rows(res, "orphan-process")), [22, 23])

    def test_a_resumed_session_keeps_its_old_background_work(self):
        self.t.record(11, "sess-a", start="110")  # the session lives on under pid 11
        old = proc(40, comm="sleep", argv=["sleep", "5"], age=3600, env={"CLAUDE_PID": "777", "CLAUDE_CODE_SESSION_ID": "sess-a"})
        gone = proc(41, comm="sleep", argv=["sleep", "5"], age=3600, env={"CLAUDE_PID": "778", "CLAUDE_CODE_SESSION_ID": "sess-z"})
        res = self.survey({11: proc(11, ticks=110), 40: old, 41: gone})
        by = {r["pid"]: r for r in self.rows(res, "orphan-process")}
        self.assertEqual((by[40]["reapable"], by[40]["session_live"], by[41]["reapable"]), (False, True, True))
        self.assertEqual([r["pid"] for r in agents.notable(res) if r["class"] == "orphan-process"], [41])

    def test_a_stale_record_in_another_root_never_makes_a_live_owner_dead(self):
        other = FixtureTree(os.path.join(self.tmp.name, "other"))
        other.record(11, "old-session", start="999")  # stale: pid 11 is live under another start time here
        self.t.record(11, "live", start="110")
        kid = proc(40, comm="sleep", argv=["sleep", "5"], age=3600, env={"CLAUDE_PID": "11"})
        res = agents.survey(self.m, "wsl", config_dirs=[self.root, other.root], now=NOW, trees=NoTrees(), home=HOME,
                            procs={11: proc(11, ticks=110, age=7200), 40: kid})
        self.assertEqual(self.rows(res, "orphan-process"), [])

    def test_unknown_parent_state_and_recent_writes_are_never_lost(self):
        self.t.record(11, "nostart", start="")  # no procStart: liveness unknown
        self.t.subagent("nostart", "u", [user("x"), tool_use("ls")], mtime=NOW - 7200)
        self.t.subagent("dead", "fresh", [user("x"), tool_use("ls")], mtime=NOW - 5)  # parent just died
        self.t.subagent("dead", "old", [user("x"), tool_use("ls")], mtime=NOW - 7200)
        res = self.survey({11: proc(11)})
        self.assertEqual([r["id"] for r in self.rows(res, "lost-subagent")], ["old"])
        self.assertEqual([r["id"] for r in self.rows(res, "idle-subagent")], ["u"])
        self.assertEqual([r["id"] for r in self.rows(res, "working") if r["kind"] == "subagent"], ["fresh"])

    def test_reapable_only_when_a_pure_wait_loop_old_enough(self):
        loop = proc(30, comm="bash", argv=harness("until [ -f /x ]; do sleep 5; done"), env={"CLAUDE_PID": "777"}, age=3600)
        kid = proc(31, ppid=30, comm="sleep", argv=["sleep", "5"], env={"CLAUDE_PID": "777"}, age=3600)
        young = proc(32, comm="sleep", argv=["sleep", "5"], env={"CLAUDE_PID": "777"}, age=60)
        build = proc(33, comm="bash", argv=harness("dotnet test"), env={"CLAUDE_PID": "777"}, age=3600, cpu=3000)
        res = self.survey({p.pid: p for p in (loop, kid, young, build)})
        by = {r["pid"]: r for r in self.rows(res, "orphan-process")}
        self.assertEqual(sorted(by), [30, 32, 33])
        self.assertEqual((by[30]["reapable"], by[32]["reapable"], by[33]["reapable"]), (True, False, False))
        self.assertTrue(by[33]["burning"])
        self.assertEqual(by[30]["children"]["processes"], 2)

    def test_domain_attribution_follows_the_path_not_the_pane(self):
        raw = min_raw()
        raw["agents"] = {"default_target": "t-default", "owners": [
            {"path": "/work", "target": "t-work"}, {"path": "/work/lane", "target": "t-lane"}]}
        m = machine_from_raw(raw)
        self.t.subagent("dead", "a", [user("x"), tool_use("ls")], mtime=NOW - 7200)
        res = self.survey({}, m)
        row = self.rows(res, "lost-subagent")[0]
        self.assertEqual((row["domain"], row["responsible"]), ("path:/work/lane", "t-lane"))
        self.assertEqual(agents.domain_of(m, "wsl", ["/work/other"], HOME), ("path:/work", "t-work"))
        self.assertEqual(agents.domain_of(m, "wsl", ["/srv/x"], HOME), (None, "t-default"))

    def test_the_repo_entry_claims_its_clone_and_worktrees(self):
        raw = min_raw()
        raw["agents"] = {"owners": [{"repo": "r", "target": "t-r"}]}
        m = machine_from_raw(raw)
        repo = m.repos[0]
        with mock.patch.object(machine_mod.Machine, "repo_at", lambda self, path, p: repo if path.startswith("/clones/r") else None):
            self.assertEqual(agents.domain_of(m, "wsl", ["/clones/r/sub"], HOME), ("r", "t-r"))
            self.assertEqual(agents.domain_of(m, "wsl", ["/other"], HOME), (None, None))


class NotifyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patch = mock.patch("stile.agents.state_dir", lambda p: os.path.join(self.tmp.name, "agents"))
        patch.start()
        self.addCleanup(patch.stop)
        self.cfg = machine_mod.AgentsFacts(notify=("send", "{target}", "{text}"))
        self.ledger = os.path.join(self.tmp.name, "agents", "notified.json")
        os.makedirs(os.path.dirname(self.ledger))
        Path(self.ledger).write_text(json.dumps({agents.SEEDED: NOW - 1}))  # an already-seeded machine

    def lost(self, id, responsible, pane="w9:dead"):
        return {"class": "lost-subagent", "id": id, "session": "s", "description": "d", "idle_s": 7200, "last": "x",
                "pane": pane, "domain": "r", "responsible": responsible}

    def ok(self, sent):
        return lambda argv: sent.append(argv)  # append returns None: success

    def test_a_lost_subagent_from_a_dead_pane_goes_to_the_mapped_target(self):
        sent = []
        res = {"items": [self.lost("a", "t-mapped"), self.lost("b", None)]}
        out = agents.notify(res, self.cfg, "wsl", NOW, run=self.ok(sent))
        self.assertEqual([a[1] for a in sent], ["t-mapped"])  # never the starter's pane
        self.assertEqual(len(out["sent"]), 1)
        digest = Path(self.tmp.name, "agents", "digest.md").read_text()
        self.assertIn("responsible t-mapped", digest)
        self.assertIn("responsible no owner", digest)  # unmapped items are listed, not dropped

    def test_unmapped_items_go_to_no_pane(self):
        sent = []
        out = agents.notify({"items": [self.lost("a", None)]}, self.cfg, "wsl", NOW, run=self.ok(sent))
        self.assertEqual((sent, out["sent"], out["digest_items"]), ([], [], 1))

    def test_one_message_per_pane_lists_its_items(self):
        sent = []
        res = {"items": [self.lost("a1", "t1"), self.lost("a2", "t1"), self.lost("b1", "t2")]}
        agents.notify(res, self.cfg, "wsl", NOW, run=self.ok(sent))
        self.assertEqual(sorted(a[1] for a in sent), ["t1", "t2"])
        t1 = next(a[2] for a in sent if a[1] == "t1")
        self.assertIn("a1", t1)
        self.assertIn("a2", t1)
        self.assertNotIn("b1", t1)
        self.assertIn("lost subagent", t1)
        self.assertIn("idle 2h00m", t1)
        self.assertIn("action:", t1)

    def test_argv_substitution_is_per_element_without_a_shell(self):
        argv = agents._argv(("send", "--to={pane}", "{target}", "{text}"), "w1:p2", "hi; rm -rf /")
        self.assertEqual(argv, ["send", "--to=w1:p2", "w1:p2", "hi; rm -rf /"])

    def test_an_item_is_sent_once_however_old_and_a_new_item_is_sent_alone(self):
        sent = []
        res = {"items": [self.lost("a", "t")]}
        agents.notify(res, self.cfg, "wsl", NOW, run=self.ok(sent))
        agents.notify(res, self.cfg, "wsl", NOW + 3600, run=self.ok(sent))
        agents.notify(res, self.cfg, "wsl", NOW + 25 * 3600, run=self.ok(sent))
        self.assertEqual(len(sent), 1)
        res["items"].append(self.lost("c", "t"))
        agents.notify(res, self.cfg, "wsl", NOW + 26 * 3600, run=self.ok(sent))
        self.assertEqual(len(sent), 2)
        self.assertIn("c", sent[1][2])
        self.assertNotIn("id a", sent[1][2])
        digest = Path(self.tmp.name, "agents", "digest.md").read_text()
        self.assertEqual(digest.count("lost subagent a"), 1)  # the digest lists an item once too

    def test_first_run_seeds_current_items_and_sends_only_later_ones(self):
        os.unlink(self.ledger)
        sent = []
        res = {"items": [self.lost("old", "t")]}
        out = agents.notify(res, self.cfg, "wsl", NOW, run=self.ok(sent))
        self.assertEqual((sent, out["sent"], out["seeded"]), ([], [], 1))
        res["items"].append(self.lost("new", "t"))
        agents.notify(res, self.cfg, "wsl", NOW + 60, run=self.ok(sent))
        self.assertEqual(len(sent), 1)
        self.assertIn("new", sent[0][2])
        self.assertNotIn("id old", sent[0][2])

    def test_a_corrupt_ledger_seeds_without_sending_and_warns(self):
        Path(self.ledger).write_text('{"trunc')
        sent = []
        out = agents.notify({"items": [self.lost("a", "t")]}, self.cfg, "wsl", NOW, run=self.ok(sent))
        self.assertEqual((sent, out["seeded"]), ([], 1))
        self.assertIn("(ledger)", agents.notify_failures("wsl"))  # doctor D-A2 reads this
        self.assertIn(agents.SEEDED, json.loads(Path(self.ledger).read_text()))
        agents.notify({"items": [self.lost("a", "t")]}, self.cfg, "wsl", NOW + 60, run=self.ok(sent))
        self.assertEqual((sent, agents.notify_failures("wsl")), ([], {}))

    def test_a_corrupt_ledger_without_a_notify_command_still_writes_the_digest(self):
        Path(self.ledger).write_text('{"trunc')
        agents.notify({"items": [self.lost("a", "t")]}, machine_mod.AgentsFacts(), "wsl", NOW)
        self.assertIn("lost subagent a", Path(self.tmp.name, "agents", "digest.md").read_text())

    def test_the_ledger_is_written_atomically_and_each_pane_is_recorded_after_its_send(self):
        seen_at_send = []
        def run(argv):
            seen_at_send.append((argv[1], sorted(k for k in json.loads(Path(self.ledger).read_text()) if "/" in k and not k.startswith("d:"))))
            return None
        res = {"items": [self.lost("a", "t1"), self.lost("b", "t2")]}
        agents.notify(res, self.cfg, "wsl", NOW, run=run)
        self.assertEqual(seen_at_send[0][1], [])  # nothing recorded before the first send
        self.assertEqual(len(seen_at_send[1][1]), 1)  # the first pane's item was recorded before the second send
        self.assertEqual([f for f in os.listdir(os.path.dirname(self.ledger)) if f.endswith(".tmp")], [])
        with mock.patch("os.replace", side_effect=OSError("boom")):
            agents.notify(res, self.cfg, "wsl", NOW + 1, run=lambda a: None)  # never raises, never leaves a temp
        self.assertEqual([f for f in os.listdir(os.path.dirname(self.ledger)) if f.endswith(".tmp")], [])

    def test_a_concurrent_run_that_sent_an_item_meanwhile_is_not_duplicated(self):
        sent = []
        def run(argv):
            sent.append(argv)
            return None
        res = {"items": [self.lost("a", "t1"), self.lost("b", "t2")]}
        def first(argv):  # while t1 is being sent, another run records t2's item
            d = json.loads(Path(self.ledger).read_text())
            d[agents.item_key(res["items"][1])] = NOW
            Path(self.ledger).write_text(json.dumps(d))
            return run(argv)
        agents.notify(res, self.cfg, "wsl", NOW, run=first)
        self.assertEqual([a[1] for a in sent], ["t1"])

    def test_a_failed_send_is_recorded_not_raised_and_retried(self):
        res = {"items": [self.lost("a", "t")]}
        out = agents.notify(res, self.cfg, "wsl", NOW, run=lambda argv: "exit 1: no such pane")
        self.assertEqual((out["sent"], list(out["failed"])), ([], ["t"]))
        self.assertEqual(agents.notify_failures("wsl")["t"]["error"], "exit 1: no such pane")
        sent = []
        out = agents.notify(res, self.cfg, "wsl", NOW + 60, run=self.ok(sent))
        self.assertEqual(len(sent), 1)  # not marked sent, so resent
        self.assertEqual(agents.notify_failures("wsl"), {})

    def test_run_notify_reports_a_missing_command_and_a_nonzero_exit(self):
        self.assertIn("FileNotFoundError", agents._run_notify(["/nonexistent/stile-sender"]))
        self.assertIn("exit 3", agents._run_notify([sys.executable, "-c", "import sys; sys.exit(3)"]))
        self.assertIsNone(agents._run_notify([sys.executable, "-c", "pass"]))

    def test_idle_subagent_under_a_live_parent_is_not_sent(self):
        sent = []
        row = dict(self.lost("a", "t"), **{"class": "idle-subagent"})
        agents.notify({"items": [row]}, self.cfg, "wsl", NOW, run=self.ok(sent))
        self.assertEqual(sent, [])

    def test_without_a_notify_command_only_the_digest_is_written(self):
        sent = []
        agents.notify({"items": [self.lost("a", "t")]}, machine_mod.AgentsFacts(), "wsl", NOW, run=self.ok(sent))
        self.assertEqual(sent, [])
        self.assertTrue(Path(self.tmp.name, "agents", "digest.md").exists())


@posix_only
class ReapOrphansTest(unittest.TestCase):
    def result(self, pids, starts):
        return {"items": [{"class": "orphan-process", "reapable": True, "pid": pids[0], "pids": pids, "starts": starts}]}

    def rp(self, pid, comm="sleep", start=1000.0, argv=None, uid=None):
        return reap.Proc(pid, 1, pid, os.getuid() if uid is None else uid, "me", start, "/", argv or [comm, "5"], comm, "S")

    def run_reap(self, procs, res, dry=False):
        live = {p.pid: p for p in procs}
        killed = []

        def killer(pid, sig):
            killed.append(pid)
            live.pop(pid, None)
        with mock.patch("stile.reap.log_records"):
            out = agents.reap_orphans(res, "wsl", dry, reader=lambda pid: live.get(pid), killer=killer, grace=0.2)
        return out, killed

    def test_a_dead_owner_wait_tree_is_signalled_root_first(self):
        a, b = self.rp(40, "bash", argv=["bash", "-c", "x"]), self.rp(41)
        out, killed = self.run_reap([a, b], self.result([40, 41], [1000.0, 1000.0]))
        self.assertEqual(killed, [40, 41])
        self.assertEqual([r["status"] for r in out[0]["results"]], ["reaped", "reaped"])

    def test_dry_run_signals_nothing(self):
        out, killed = self.run_reap([self.rp(40)], self.result([40], [1000.0]), dry=True)
        self.assertEqual((killed, out[0]["results"][0]["status"]), ([], "would-reap"))

    def test_a_protected_member_stops_the_whole_tree(self):
        out, killed = self.run_reap([self.rp(40), self.rp(41, "claude", argv=["claude"])], self.result([40, 41], [1000.0, 1000.0]))
        self.assertEqual(killed, [])
        self.assertTrue(all(r["status"] == "refused" for r in out[0]["results"]))

    def test_a_pid_that_changed_hands_is_not_signalled(self):
        out, killed = self.run_reap([self.rp(40, start=2000.0)], self.result([40], [1000.0]))
        self.assertEqual(killed, [])
        self.assertEqual(out[0]["results"][0]["status"], "gone")

    def test_builds_are_never_in_the_result_to_reap(self):
        res = {"items": [{"class": "orphan-process", "reapable": False, "pid": 50, "pids": [50], "starts": [1.0]}]}
        out, killed = self.run_reap([self.rp(50, "dotnet")], res)
        self.assertEqual((out, killed), ([], []))


class CommandTest(unittest.TestCase):
    def test_windows_is_refused(self):
        m = machine_from_raw(min_raw())
        with self.assertRaises(Usage):
            agents.cmd_agents(m, "windows", Namespace(config_dir=None, reap_orphans=False, notify=False, dry_run=False))

    def test_read_only_run_renders_text_and_json_shape(self):
        m = machine_from_raw(min_raw())
        with tempfile.TemporaryDirectory() as d:
            out = agents.cmd_agents(m, "wsl", Namespace(config_dir=[d], reap_orphans=False, notify=False, dry_run=False))
        self.assertIn("stile agents:", out["text"])
        self.assertEqual(set(out["agents"]["counts"]), set(agents.CLASSES))

    @posix_only
    def test_scan_procs_reads_this_process(self):
        procs = agents.scan_procs(("HOME",))
        me = procs[os.getpid()]
        self.assertEqual((me.ppid, me.cwd), (os.getppid(), os.path.realpath(os.getcwd())))
        self.assertGreater(me.rss_kb, 0)


@posix_only
class StaleRecordHealTest(unittest.TestCase):
    DAY = 86400

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = os.path.join(self.tmp.name, "claude")
        self.t = FixtureTree(self.root)
        self.m = machine_from_raw(min_raw())
        state = os.path.join(self.tmp.name, "state")
        env = mock.patch.dict(os.environ, {"XDG_STATE_HOME": state, "HOME": self.tmp.name})
        env.start()
        self.addCleanup(env.stop)

    def age(self, path, days):
        t = NOW - days * self.DAY
        os.utime(path, (t, t))

    def rec(self, pid, session, days, transcript_days=None):
        self.t.record(pid, session, start="1")
        self.age(os.path.join(self.root, "sessions", f"{pid}.json"), days)
        if transcript_days is not None:
            self.t.transcript(session, NOW - transcript_days * self.DAY)

    def survey(self, procs=None):
        return agents.survey(self.m, "wsl", config_dirs=[self.root], now=NOW, procs=procs or {}, trees=NoTrees(), home=HOME)

    def stale(self, res):
        return {r["session"]: r for r in res["items"] if r["class"] == "stale-record"}

    def test_age_boundary(self):
        self.rec(1, "old", 7.01, 7.01)
        self.rec(2, "edge", 6.99, 7.01)
        self.rec(3, "new", 1, 8)
        rows = self.stale(self.survey())
        self.assertEqual({k: v["heal_deletes"] for k, v in rows.items()}, {"old": True, "edge": False, "new": False})

    def test_live_session_and_recent_transcript_are_kept(self):
        self.rec(1, "livesid", 30, 30)       # dead pid, but another process carries the session id
        self.rec(2, "active", 30, 1)         # transcript written yesterday
        self.rec(3, "gone", 30)              # no transcript at all
        rows = self.stale(self.survey({50: proc(50, env={"CLAUDE_CODE_SESSION_ID": "livesid"})}))
        self.assertEqual({k: v["heal_deletes"] for k, v in rows.items()}, {"livesid": False, "active": False, "gone": True})
        self.assertIn("live process", rows["livesid"]["heal_keeps"])
        self.assertIn("transcript", rows["active"]["heal_keeps"])

    def test_only_record_files_are_removed_and_the_log_is_written(self):
        self.rec(1, "old", 30, 30)
        keep = [Path(self.root, "projects", "-work-lane", "old.jsonl"), Path(self.root, "settings.json"),
                Path(self.root, "projects", "-work-lane", "old", "subagents", "agent-x.jsonl"),
                Path(self.root, "projects", "-work-lane", "memory", "m.md")]
        for f in keep:
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("x")
            self.age(f, 30)
        res = self.survey()
        acts = heal.heal_agents(self.m, "wsl", True, survey=lambda m, p: res, reaper=lambda *a: [])
        self.assertEqual([(a["kind"], a["status"]) for a in acts], [("agents-stale-records", "would")])
        self.assertTrue(os.path.exists(os.path.join(self.root, "sessions", "1.json")))  # dry run deletes nothing
        acts = heal.heal_agents(self.m, "wsl", False, survey=lambda m, p: res, reaper=lambda *a: [])
        self.assertEqual([(a["kind"], a["status"]) for a in acts], [("agents-stale-records", "fixed")])
        self.assertFalse(os.path.exists(os.path.join(self.root, "sessions", "1.json")))
        self.assertTrue(all(f.exists() for f in keep))
        from stile import removal_log
        rows = [json.loads(x) for x in Path(removal_log.log_path("wsl")).read_text().splitlines()]
        self.assertEqual([(r["phase"], r["kind"], r.get("outcome")) for r in rows],
                         [("intent", "claude-session-record", None), ("result", "claude-session-record", "deleted")])
        self.assertEqual((rows[0]["by"], rows[0]["session"]), ("heal", "old"))

    def test_a_record_that_changed_since_the_survey_is_kept(self):
        self.rec(1, "old", 30, 30)
        res = self.survey()
        self.age(os.path.join(self.root, "sessions", "1.json"), 0)
        out = agents.delete_stale_records(res, "wsl")
        self.assertEqual([o["status"] for o in out], ["kept"])

    def _guarded(self, mutate):
        self.rec(1, "old", 30, 30)
        res = self.survey()
        mutate(os.path.join(self.root, "sessions", "1.json"))
        out = agents.delete_stale_records(res, "wsl")
        self.assertEqual([o["status"] for o in out], ["kept"])

    def test_a_symlinked_record_file_is_not_deleted(self):
        outside = os.path.join(self.tmp.name, "outside.json")
        def mutate(path):
            Path(outside).write_text("{}")
            self.age(outside, 30)
            os.remove(path)
            os.symlink(outside, path)
        self._guarded(mutate)
        self.assertTrue(os.path.exists(outside))

    def test_a_symlinked_sessions_dir_is_not_deleted_through(self):
        elsewhere = os.path.join(self.tmp.name, "elsewhere")
        def mutate(path):
            sessions = os.path.dirname(path)
            os.rename(sessions, elsewhere)
            os.symlink(elsewhere, sessions)
        self._guarded(mutate)
        self.assertTrue(os.path.exists(os.path.join(elsewhere, "1.json")))

    def test_a_record_path_outside_the_roots_sessions_dir_is_not_deleted(self):
        self.rec(1, "old", 30, 30)
        res = self.survey()
        stray = os.path.join(self.tmp.name, "stray.json")
        Path(stray).write_text("{}")
        self.age(stray, 30)
        res["items"] = [dict(r, path=stray) for r in res["items"]]
        out = agents.delete_stale_records(res, "wsl")
        self.assertEqual([o["status"] for o in out], ["kept"])
        self.assertTrue(os.path.exists(stray))

    def test_render_says_how_many_heal_would_delete(self):
        self.rec(1, "old", 30, 30)
        self.rec(2, "new", 1)
        self.assertIn("would delete 1 of them", agents.render(self.survey()))

    def test_days_is_configurable(self):
        raw = min_raw()
        raw["agents"] = {"stale_record_days": 2}
        self.m = machine_from_raw(raw)
        self.rec(1, "mid", 3, 3)
        self.assertTrue(self.stale(self.survey())["mid"]["heal_deletes"])


class HealDoctorTest(unittest.TestCase):
    def setUp(self):
        self.m = machine_from_raw(min_raw())

    def result(self, lost=0, burning=False):
        items = [{"class": "orphan-process", "pid": 7, "burning": True}] if burning else []
        return {"counts": {"lost-subagent": lost}, "items": items}

    def test_heal_reaps_the_safe_class_and_reports_lost_subagents(self):
        reaper = lambda res, p, dry: [{"root": 7, "results": [{"pid": 7, "status": "reaped"}]}]  # noqa: E731
        acts = heal.heal_agents(self.m, "wsl", False, survey=lambda m, p: self.result(lost=3), reaper=reaper)
        self.assertEqual([(a["kind"], a["status"]) for a in acts], [("agents-orphan", "fixed"), ("agents-lost", "skipped")])
        self.assertIn("3 subagent", acts[1]["detail"])

    def test_a_failing_survey_is_a_failed_act_and_heal_goes_on(self):
        def boom(m, p):
            raise KeyError("odd data")
        acts = heal.heal_agents(self.m, "wsl", False, survey=boom)
        self.assertEqual([(a["kind"], a["status"]) for a in acts], [("agents", "failed")])

    def test_heal_dry_run_and_windows_do_nothing_to_processes(self):
        called = []
        reaper = lambda *a: called.append(a)  # noqa: E731
        heal.heal_agents(self.m, "wsl", True, survey=lambda m, p: self.result(), reaper=reaper)
        self.assertEqual((called, heal.heal_agents(self.m, "windows", False)), ([], []))

    def ctx(self, got):
        return SimpleNamespace(agents_survey=lambda: got)

    def test_d_a1(self):
        self.assertIsNone(doctor.check_da1(self.m, "wsl", self.ctx(None)))
        self.assertEqual(doctor.check_da1(self.m, "wsl", self.ctx(self.result())).status, "ok")
        r = doctor.check_da1(self.m, "wsl", self.ctx(self.result(lost=2)))
        self.assertEqual((r.id, r.status), ("D-A1", "warn"))
        self.assertEqual(doctor.check_da1(self.m, "wsl", self.ctx(self.result(burning=True))).status, "warn")


    def test_heal_sends_notices_and_reports_a_failed_send(self):
        raw = min_raw()
        raw["agents"] = {"notify": ["send", "{target}", "{text}"]}
        m = machine_from_raw(raw)
        calls = []
        with mock.patch("stile.agents.notify", lambda *a, **k: calls.append(a) or
                        {"sent": ["k"], "failed": {"t2": {"error": "exit 1"}}}):
            acts = heal.heal_agents(m, "wsl", False, survey=lambda m, p: self.result(), reaper=lambda *a: [])
            heal.heal_agents(m, "wsl", True, survey=lambda m, p: self.result(), reaper=lambda *a: [])
        self.assertEqual(len(calls), 1)  # a dry run sends nothing
        self.assertEqual([(a["kind"], a["status"]) for a in acts], [("agents-notify", "fixed"), ("agents-notify", "failed")])

    def test_d_a2_reports_an_undelivered_notice_only_when_sending_is_configured(self):
        bad = SimpleNamespace(agents_notify_failures=lambda: {"t": {"error": "exit 1"}})
        self.assertIsNone(doctor.check_da2(self.m, "wsl", bad))
        raw = min_raw()
        raw["agents"] = {"notify": ["send", "{target}", "{text}"]}
        m = machine_from_raw(raw)
        r = doctor.check_da2(m, "wsl", bad)
        self.assertEqual((r.id, r.status), ("D-A2", "warn"))
        self.assertEqual(doctor.check_da2(m, "wsl", SimpleNamespace(agents_notify_failures=lambda: {})).status, "ok")


if __name__ == "__main__":
    unittest.main()
