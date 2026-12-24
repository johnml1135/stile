import json
import os
import stat
import sys
import tempfile
import threading
import unittest
from argparse import Namespace
from pathlib import Path
from unittest import mock

from stile import admit, agents, leads, machine as machine_mod, viewdata
from stile.errors import MachineError, Refused, StileError, UnknownRepo, Usage
from tests.fixtures import machine_from_raw, min_raw, posix_only, validate

OWNER: dict = {}  # the owner's plain shell


def tab(tid, name, pane=None, **more):
    return {"tab": tid, "name": name, "pane": pane or "p-" + tid, **more}


def agent_in(pane):
    return {"CLAUDECODE": "1", "HERDR_PANE_ID": pane}


@posix_only
class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        patch = mock.patch("stile.leads.state_file", lambda p: os.path.join(self.dir, "state", "leads.json"))
        patch.start()
        self.addCleanup(patch.stop)
        self.tabs_file = os.path.join(self.dir, "tabs.json")
        script = "import sys; sys.stdout.write(open(sys.argv[1]).read())"
        raw = min_raw()
        raw["agents"] = {"tabs": [sys.executable, "-c", script, self.tabs_file]}
        self.m = machine_from_raw(raw)
        self.tabs(tab("t1", "app-lead"), tab("t2", "other-lead"))

    def tabs(self, *rows):
        Path(self.tabs_file).write_text(json.dumps(list(rows)))

    def broken(self):
        os.unlink(self.tabs_file)  # the command now exits non-zero

    def stored(self):
        return leads.load(leads.state_file("wsl"))

    def reg(self, claim, tab_=None, env=OWNER, take_over=False):
        return leads.register(self.m, "wsl", claim, tab=tab_, take_over=take_over, env=env)

    def who(self, repo="r", issue=None):
        return leads.lead_for(self.m, "wsl", repo, issue)


class RegisterTest(Base):
    def test_the_calling_tab_is_found_from_its_pane(self):
        lead, old = self.reg("r", env=agent_in("p-t1"))
        self.assertEqual((lead.tab, lead.name, lead.pane, old), ("t1", "app-lead", "p-t1", None))

    def test_the_owner_names_another_tab_by_id_or_name(self):
        self.assertEqual(self.reg("r", "t2")[0].name, "other-lead")
        self.assertEqual(self.reg("r#1", "app-lead")[0].tab, "t1")
        with self.assertRaises(Refused):
            self.reg("r#2", "nobody")

    def test_no_pane_and_no_tab_is_refused(self):
        for env in (OWNER, {"HERDR_PANE_ID": "p-gone"}):
            with self.assertRaises(Refused):
                self.reg("r", env=env)

    def test_an_issue_wins_over_its_repo_even_when_its_lead_is_gone(self):
        self.reg("r", "t1")
        self.reg("r#7", "t2")
        self.assertEqual((self.who(issue=7).name, self.who(issue=8).name, self.who().name),
                         ("other-lead", "app-lead", "app-lead"))
        self.tabs(tab("t1", "app-lead"))
        got = self.who(issue=7)
        self.assertEqual((got.name, got.pane), ("other-lead", None))  # not the repo's lead: never a guess
        self.assertIn("no tab has its name", got.problem)
        self.assertIsNone(self.who("elsewhere"))

    def test_a_live_lead_is_taken_over_only_on_request_and_says_from_whom(self):
        self.reg("r", "t1")
        with self.assertRaises(Refused) as ctx:
            self.reg("r", "t2")
        self.assertIn("'app-lead' (tab t1)", str(ctx.exception))
        self.assertEqual(self.stored()["r"]["tab"], "t1")
        _, old = self.reg("r", "t2", take_over=True)
        self.assertEqual((old.name, self.stored()["r"]["tab"]), ("app-lead", "t2"))

    def test_a_gone_lead_needs_no_take_over(self):
        self.reg("r", "t1")
        self.tabs(tab("t2", "other-lead"))
        self.assertEqual(self.reg("r", "t2")[1].name, "app-lead")

    def test_unregister(self):
        self.reg("r", "t1")
        with self.assertRaises(Refused):
            leads.unregister(self.m, "wsl", "r", take_over=False, env=OWNER)
        leads.unregister(self.m, "wsl", "r", take_over=False, env=agent_in("p-t1"))  # its own
        self.assertEqual(self.stored(), {})
        with self.assertRaises(Refused):
            leads.unregister(self.m, "wsl", "r", take_over=False, env=OWNER)

    def test_the_owner_can_unregister_while_the_tabs_command_fails(self):
        self.reg("r", "t1")
        self.broken()
        leads.unregister(self.m, "wsl", "r", take_over=False, env=OWNER)
        self.assertEqual(self.stored(), {})

    def test_an_agent_that_leads_nothing_cannot_act_on_another_tab(self):
        with self.assertRaises(Refused):
            self.reg("r", "t2", env=agent_in("p-t1"))
        with self.assertRaises(Refused):
            self.reg("r", "t2", env={"CLAUDE_PID": "1"})  # in no tab
        self.reg("r#1", env=agent_in("p-t1"))  # now it leads something
        self.reg("r", "t2", env=agent_in("p-t1"))
        self.assertEqual(self.stored()["r"]["tab"], "t2")

    def test_the_claim_is_one_of_three_kinds_and_the_repo_must_be_declared(self):
        def claim(target=None, path=None, default=False):
            return leads.claim_of(self.m, Namespace(target=target, path=path, default=default), declared=True)
        self.assertEqual((claim("r"), claim("r#12"), claim(path="/work/x/"), claim(default=True)),
                         ("r", "r#12", "path:/work/x", "default:"))
        for bad in ({}, {"target": "r", "default": True}, {"target": "r#0"}, {"target": "r#x"}, {"path": "rel"}):
            with self.assertRaises(Usage):
                claim(**bad)
        with self.assertRaises(UnknownRepo):
            claim("nope")

    def test_two_registrations_racing_keep_both_and_give_one_claim_to_one_tab(self):
        def race(calls):
            gate, out = threading.Barrier(len(calls)), []

            def go(call):
                gate.wait()
                try:
                    out.append(self.reg(*call))
                except Refused as e:
                    out.append(e)
            threads = [threading.Thread(target=go, args=(c,)) for c in calls]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            return out
        race([(f"r#{n}", "t1") for n in range(1, 9)])
        self.assertEqual(len(self.stored()), 8)
        out = race([("r", "t1"), ("r", "t2")])
        self.assertEqual(sum(isinstance(x, Refused) for x in out), 1)
        self.assertEqual(len(self.stored()), 9)


class ResolveTest(Base):
    def setUp(self):
        super().setUp()
        self.reg("r", "t1")

    def test_the_id_decides_and_a_new_name_is_kept(self):
        self.tabs(tab("t1", "renamed"), tab("t3", "app-lead"))
        got = self.who()
        self.assertEqual((got.tab, got.name, got.pane), ("t1", "renamed", "p-t1"))
        self.assertEqual(self.stored()["r"], {"tab": "t1", "name": "renamed", "pane": "p-t1"})

    def test_a_lead_never_moves_to_another_agent_in_its_tab(self):
        self.tabs(tab("t1", "app-lead", "p-worker"), tab("t1", "app-lead", "p-t1"))
        self.assertEqual(self.who().pane, "p-t1")
        self.tabs(tab("t1", "app-lead", "p-worker"))  # the lead's agent is between processes
        got = self.who()
        self.assertEqual((got.pane, got.there), (None, True))
        self.assertIn("no agent is listed in pane p-t1", got.problem)
        self.assertEqual(self.stored()["r"]["pane"], "p-t1")
        self.tabs(tab("t1", "app-lead", "p-worker"), tab("t1", "app-lead", "p-t1"))
        self.assertEqual((self.who().pane, self.who().problem), ("p-t1", ""))

    def test_a_tab_without_an_agent_registers_and_its_first_agent_is_the_lead(self):
        self.tabs({"tab": "t4", "name": "idle-lead", "pane": None, "session": None, "program": None, "status": None})
        lead, _ = self.reg("r#5", "idle-lead")
        self.assertEqual((lead.tab, lead.pane, lead.there), ("t4", None, True))
        self.tabs(tab("t4", "idle-lead"))
        self.assertEqual(self.who(issue=5).pane, "p-t4")
        self.assertEqual(self.stored()["r#5"]["pane"], "p-t4")

    def test_an_unlabelled_listing_keeps_the_name_and_unknown_keys_stay(self):
        path = leads.state_file("wsl")
        data = self.stored()
        data["r"]["later"] = 1
        Path(path).write_text(json.dumps(data))
        self.tabs(tab("t1", "t1", "p-t1"))
        self.assertEqual(self.who().name, "app-lead")
        self.tabs(tab("t1", "renamed", "p-t1"))
        self.who()
        self.assertEqual(self.stored()["r"], {"tab": "t1", "name": "renamed", "pane": "p-t1", "later": 1})

    def test_list_says_a_tab_took_over_by_name(self):
        self.tabs(tab("t9", "app-lead"))
        self.who()
        out = leads.cmd_list(self.m, "wsl", Namespace())  # a later run, from the stored entry
        self.assertEqual(out["leads"][0]["replaced_tab"], "t1")
        self.assertIn("took over from tab t1", out["text"])
        self.reg("r", "t9")
        self.assertEqual(leads.cmd_list(self.m, "wsl", Namespace())["leads"][0]["replaced_tab"], "")

    def test_a_vanished_tab_is_replaced_by_the_one_tab_with_its_name(self):
        self.tabs(tab("t9", "app-lead"))
        got = self.who()
        self.assertEqual((got.tab, got.pane, got.problem), ("t9", "p-t9", ""))
        self.assertEqual(self.stored()["r"]["tab"], "t9")

    def test_with_none_or_several_of_that_name_it_is_unresolved_and_unchanged(self):
        before = self.stored()
        for rows, why in (((tab("t2", "other-lead"),), "no tab has its name"),
                          ((tab("t8", "app-lead"), tab("t9", "app-lead")), "2 tabs have its name")):
            self.tabs(*rows)
            got = self.who()
            self.assertEqual((got.pane, got.there), (None, False))
            self.assertIn(why, got.problem)
            self.assertEqual(self.stored(), before)
        with self.assertRaises(Refused):
            self.reg("r", "t8")  # one of the two may be it

    def test_a_failing_or_empty_tabs_command_changes_nothing(self):
        before = self.stored()
        for fail, why in ((self.broken, "exit 1"), (self.tabs, "listed no tabs")):
            fail()
            got = self.who()
            self.assertEqual((got.tab, got.name, got.pane, got.there), ("t1", "app-lead", None, None))
            self.assertIn(why, got.problem)
            self.assertEqual(self.stored(), before)
            with self.assertRaises(StileError):
                self.reg("r", "t2", take_over=True)
            self.assertEqual(self.stored(), before)

    def test_a_tab_with_several_agents_and_no_registered_pane_is_unresolved(self):
        self.tabs(tab("t9", "app-lead", "p-a"), tab("t9", "app-lead", "p-b"))  # replaced by name: no pane is known
        self.assertIn("2 agent panes", self.who().problem)

    def test_the_file_is_private_and_an_unreadable_one_is_an_error(self):
        path = leads.state_file("wsl")
        for f in (path, os.path.join(os.path.dirname(path), "leads.lock")):
            self.assertEqual(stat.S_IMODE(os.stat(f).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(path)).st_mode), 0o700)
        for text in ("{", "[]", '{"r": {"tab": 1}}'):
            Path(path).write_text(text)
            with self.assertRaises(StileError):
                self.who()
            with self.assertRaises(StileError):
                self.reg("r#1", "t1")
            self.assertEqual(Path(path).read_text(), text)


class ListTest(Base):
    def test_one_row_per_tab_with_what_it_leads_and_whether_it_is_there(self):
        self.reg("r", "t1")
        self.reg("r#3", "t1")
        self.reg("default:", "t2")
        self.tabs(tab("t1", "app-lead"))
        out = leads.cmd_list(self.m, "wsl", Namespace())
        self.assertEqual([(r["name"], r["tab"], r["pane"], r["leads"], r["there"]) for r in out["leads"]],
                         [("app-lead", "t1", "p-t1", ["r", "r#3"], True),
                          ("other-lead", "t2", None, ["default"], False)])
        self.assertIn("unresolved: tab 'other-lead' (t2) is gone", out["text"])

    def test_windows_is_refused(self):
        with self.assertRaises(Usage):
            leads.cmd_list(self.m, "windows", Namespace())


class UseTest(Base):
    """`stile agents` notices and `stile view` go by the registrations."""

    def test_the_longest_path_then_the_repo_then_the_default(self):
        self.tabs(tab("t1", "app-lead"), tab("t2", "other-lead"), tab("t3", "lane"), tab("t4", "rest"))
        for claim, t in (("path:/work", "t1"), ("path:/work/lane", "t3"), ("r", "t2"), ("default:", "t4")):
            self.reg(claim, t)
        directory = leads.Directory(self.m, "wsl")
        repo = self.m.repos[0]

        def domain(path):
            d, lead = agents.domain_of(self.m, "wsl", [path], "/home/you", directory)
            return d, lead and lead.pane
        with mock.patch.object(machine_mod.Machine, "repo_at", lambda self, x, p: repo if x.startswith("/clones/r") else None):
            self.assertEqual(domain("/work/lane/x"), ("path:/work/lane", "p-t3"))
            self.assertEqual(domain("/work/y"), ("path:/work", "p-t1"))
            self.assertEqual(domain("/clones/r/sub"), ("r", "p-t2"))
            self.assertEqual(domain("/srv/x"), (None, "p-t4"))

    def survey(self):
        with tempfile.TemporaryDirectory() as config:
            sub = Path(config, "projects", "p", "dead", "subagents")
            sub.mkdir(parents=True)
            path = sub / "agent-a.jsonl"
            path.write_text(json.dumps({"type": "user", "cwd": "/srv/x", "message": {"content": "do it"}}) + "\n")
            os.utime(path, (1, 1_000_000))
            return agents.survey(self.m, "wsl", config_dirs=[config], now=1_100_000, procs={})

    def test_a_lost_agent_goes_to_the_lead_of_the_worktree_it_worked_in_not_of_its_cwd(self):
        self.tabs(tab("t1", "app-lead"), tab("t2", "research-lead"))
        self.reg("r", "t1")
        self.reg("path:/wt/research-", "t2")  # one prefix, before any such worktree exists
        self.reg("path:/wt/research-old", "t1")
        repo = self.m.repos[0]

        def used(tool, **inp):
            return {"type": "assistant", "cwd": "/clones/r", "message": {"content": [
                {"type": "tool_use", "id": "x", "name": tool, "input": inp}]}}
        work = {"edited": [used("Edit", file_path="/wt/research-new/src/a.py"), used("Bash", command="cd /clones/r && git log")],
                "changed": [used("Bash", command="cd /wt/research-new && ls")],
                "longer": [used("Bash", command="cd /wt/research-old && ls")],
                "stayed": [used("Bash", command="ls")]}
        with tempfile.TemporaryDirectory() as config:
            sub = Path(config, "projects", "p", "dead", "subagents")
            sub.mkdir(parents=True)
            for name, entries in work.items():
                path = sub / f"agent-{name}.jsonl"
                path.write_text("".join(json.dumps(e) + "\n" for e in entries))
                os.utime(path, (1, 1_000_000))
            with mock.patch.object(machine_mod.Machine, "repo_at",
                                   lambda self, x, p: repo if x.startswith("/clones/r") else None):
                result = agents.survey(self.m, "wsl", config_dirs=[config], now=1_100_000, procs={})
        self.assertEqual({r["id"]: r["responsible"] for r in result["items"] if r["class"] == "lost-subagent"},
                         {"edited": "p-t2", "changed": "p-t2", "longer": "p-t1", "stayed": "p-t1"})
        self.reg("r#4", "t1")
        self.assertEqual(leads.lead_for(self.m, "wsl", "r", 4, "/wt/research-new").name, "research-lead")
        self.assertEqual(leads.lead_for(self.m, "wsl", "r", 4, "/wt/other").name, "app-lead")

    def test_a_notice_goes_to_the_leads_present_pane_and_waits_while_unresolved(self):
        self.reg("default:", "t2")
        notify = machine_mod.AgentsFacts(notify=("send", "wsl:{pane}", "{text}"))
        state = os.path.join(self.dir, "agents")
        os.makedirs(state)
        Path(state, "notified.json").write_text(json.dumps({agents.SEEDED: 1}))
        sent = []
        with mock.patch("stile.agents.state_dir", lambda p: state):
            self.tabs(tab("t1", "app-lead"))
            out = agents.notify(self.survey(), notify, "wsl", 1_100_000, run=sent.append)
            self.assertEqual((sent, out["sent"]), ([], []))
            self.assertIn("no tab has its name", agents.notify_failures("wsl")["lead of default"]["error"])
            self.tabs(tab("t5", "other-lead", "p9"))
            agents.notify(self.survey(), notify, "wsl", 1_100_060, run=sent.append)
        self.assertEqual([a[1] for a in sent], ["wsl:p9"])

    def test_items_without_a_lead_are_named_for_doctor(self):
        notify = machine_mod.AgentsFacts(notify=("send", "{pane}", "{text}"))
        state = os.path.join(self.dir, "agents")
        os.makedirs(state)
        Path(state, "notified.json").write_text(json.dumps({agents.SEEDED: 1}))
        rows = [{"class": "lost-subagent", "id": f"agent{n}", "session": "s", "idle_s": 9, "last": "x", "description": "d",
                 "domain": "r", "responsible": None, "lead": None} for n in range(20)]
        sent = []
        with mock.patch("stile.agents.state_dir", lambda p: state):
            out = agents.notify({"items": rows}, notify, "wsl", 1_100_000, run=sent.append)
            got = agents.notify_failures("wsl")["(no lead)"]
        self.assertEqual((sent, out["sent"], got["items"]), ([], [], 20))
        self.assertIn("agent0", got["error"])
        self.assertIn("and 17 more", got["error"])
        self.assertLessEqual(len(got["error"]), agents.UNLED_CHARS + 1)

    def test_a_failed_refresh_is_said_and_does_not_raise(self):
        self.reg("r", "t1")
        with mock.patch("stile.leads._locked", side_effect=OSError("disk full")):
            self.assertIn("disk full", leads.keep_current(self.m, "wsl"))
        with mock.patch("stile.leads._locked", side_effect=admit.LockBusy("held")):
            self.assertIn("held", leads.keep_current(self.m, "wsl"))

    def test_the_viewer_shows_each_registered_lead_once_when_the_tabs_fail(self):
        self.reg("r", "t1")
        self.broken()
        directory = leads.Directory(self.m, "wsl")
        row = {"kind": "session", "class": "working", "id": "s1", "pane": "p-t1", "status": "busy"}
        snap = viewdata.build_snapshot({"now": 0, "items": [row]}, [], lambda cwd: "r", agents.Reads(),
                                       registered=directory.by_tab())
        self.assertEqual([(a.name, a.leads) for a in snap.agents], [("app-lead", "r")])

    def test_the_viewer_does_not_give_the_lead_to_a_worker_in_its_tab(self):
        self.reg("r", "t1")
        self.tabs(tab("t1", "app-lead", "p-worker", session="s2", program="claude"))
        directory = leads.Directory(self.m, "wsl")
        row = {"kind": "session", "class": "working", "id": "s2", "pane": "p-worker", "status": "busy"}
        snap = viewdata.build_snapshot({"now": 0, "items": [row]}, leads.listing(self.m)[0], lambda cwd: "r",
                                       agents.Reads(), registered=directory.by_tab())
        self.assertEqual([(a.leads, a.state) for a in snap.agents], [("", "working"), ("r", "needs you")])

    def test_unreadable_registrations_are_said_not_taken_as_none(self):
        self.reg("default:", "t2")
        Path(leads.state_file("wsl")).write_text("{")
        result = self.survey()
        self.assertIn("cannot be read", result["leads_error"])
        self.assertIn("error: the lead registrations", agents.render(result))

    def test_the_viewer_marks_what_a_lead_leads_and_shows_an_absent_one(self):
        self.reg("r", "t1")
        self.reg("r#2", "t2")
        self.tabs(tab("t1", "app-lead", session="s1", program="claude"))
        directory = leads.Directory(self.m, "wsl")
        row = {"kind": "session", "class": "working", "id": "s1", "pane": "p-t1", "status": "busy"}
        snap = viewdata.build_snapshot({"now": 0, "items": [row]}, leads.listing(self.m)[0], lambda cwd: "r",
                                       agents.Reads(), registered=directory.by_tab())
        self.assertEqual([(a.name, a.leads, a.state) for a in snap.agents],
                         [("app-lead", "r", "working"), ("other-lead", "r#2", "needs you")])


class MachineFileTest(unittest.TestCase):
    def test_the_removed_owner_keys_say_what_replaced_them(self):
        for key, value in (("owners", []), ("default_target", "x")):
            raw = min_raw()
            raw["agents"] = {key: value}
            with self.assertRaises(MachineError) as ctx:
                validate(raw, source="t")
            self.assertIn(f"agents.{key}: was replaced by registered leads", str(ctx.exception))
            self.assertIn("stile lead register", str(ctx.exception))


class QueueAgentTest(unittest.TestCase):
    def test_a_queue_agent_is_known_by_its_scope_or_variable(self):
        with tempfile.TemporaryDirectory() as d:  # a NamedTemporaryFile cannot be opened a second time on Windows
            cgroup = os.path.join(d, "cgroup")
            for path, want in (("/a/stile-agents.slice/stile-queue-r-1-1-fixer-2.scope", True),
                               ("/a/stile-queue-r.scope/sub", True), ("/a/pane-w1-p1.scope", False),
                               ("/a/stile-normal.slice/stile-normal-queue-x.scope", False)):
                with open(cgroup, "w", encoding="utf-8") as f:
                    f.write(f"0::{path}\n")
                self.assertEqual(leads.queue_agent({}, cgroup), want, path)
        self.assertTrue(leads.queue_agent({leads.QUEUE_ENV: "h"}, "/nonexistent"))
        self.assertFalse(leads.queue_agent({}, "/nonexistent"))

    def test_it_cannot_register_a_lead(self):
        with mock.patch("stile.leads.queue_agent", lambda env: True), self.assertRaises(Refused):
            leads._guard({}, "t1", False, {})


if __name__ == "__main__":
    unittest.main()
