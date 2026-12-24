"""The dispatcher's decisions (stile/queue_rules.py): one test per rule, then a random walk that checks the invariants."""
import random
import unittest
from dataclasses import replace

from stile.queue_github import check_states
from stile.queue_rules import (ACTIVE, DAY, DONE, FIXING, IMPLEMENTING, MAX_STARTS, MAX_TOTAL_STARTS, MERGING, NEEDS_LEAD,
                               LEAK, MAX_LIMITS, QUEUED, REVIEWING, STAGES, Action, Agent, Blocker, Check, Entry, Facts, Limits, Pool,
                               Pull, Room, Verdict, WAITS, advance, choose_pool, cycles, decide, due_ping, failed,
                               handle_for, plan)

NOW = 1_000_000.0
HEAD = "a" * 40
NEW = "b" * 40
TEXT = "text-hash"
ROOM = Room(pools=(Pool("one"),))
LIMITS = Limits()
GREEN = (Check("build", "green"),)


def entry(**kw):
    base = dict(repo="r", numbers=(1,), queued_by="owner", queued_at=1.0, text=TEXT, batch=1, branch="queue/issue-1",
                seen=NOW)
    return Entry(**{**base, **kw})


def pull(**kw):
    base = dict(number=5, head=HEAD, state="open", conflicting=False, behind=False, in_queue=False, merge_queue=False,
                checks=GREEN, base="main", draft=False)
    return Pull(**{**base, **kw})


def facts(**kw):
    return Facts(**{"now": NOW, "text": TEXT, **kw})


LAND = Verdict("h", HEAD, TEXT, True)


def merging(**kw):
    return entry(stage=MERGING, verdict=LAND, **kw)


def reviewing(**kw):
    return entry(stage=REVIEWING, agent="h", **kw)


def done_agent(verdict=None):
    return Agent("done", verdict=verdict)


class Base(unittest.TestCase):
    def act(self, e, f=None, room=ROOM, limits=LIMITS, **kw):
        return decide(e, f or facts(**kw), room, limits)

    def kind(self, e, kind, *words, **kw):
        a = self.act(e, **kw)
        self.assertEqual(a.kind, kind, a)
        for word in words:
            self.assertIn(word, a.reason)
        return a


class StageTest(Base):
    def test_a_queued_issue_starts_an_implementer_in_a_scope_named_before_the_start(self):
        a = self.kind(entry(), "start")
        self.assertEqual((a.role, a.to, a.pool, a.handle),
                         ("implementer", IMPLEMENTING, "one", "stile-queue-r-1-1-implementer-1-f4240.scope"))
        e = advance(entry(), a, facts())
        self.assertEqual((e.stage, e.agent, e.starts, e.serial, e.total),
                         (IMPLEMENTING, a.handle, {IMPLEMENTING: 1}, 1, 1))
        self.assertNotEqual(handle_for(e, "implementer", NOW), a.handle)
        self.assertNotEqual(handle_for(entry(), "implementer", NOW + 1), a.handle)  # after a lost ledger

    def test_a_queued_issue_with_an_open_pull_request_on_its_branch_is_reviewed_not_implemented(self):
        self.assertEqual(self.kind(entry(), "enter", pull=pull()).to, REVIEWING)

    def test_a_running_agent_is_waited_for_and_an_unreadable_one_too(self):
        e = entry(stage=IMPLEMENTING, agent="h")
        self.kind(e, "wait", "running", agent=Agent("running"))
        self.kind(e, "wait", "cannot tell", agent=Agent("unknown"))
        self.kind(e, "wait", "cannot tell", agent=None)
        self.kind(e, "wait", "cannot tell", agent=Agent("something new"))

    def test_an_implementer_that_ends_without_a_pull_request_has_failed(self):
        e = entry(stage=IMPLEMENTING, agent="h")
        a = self.kind(e, "enter", "without a pull request", agent=done_agent())
        self.assertEqual(a.to, IMPLEMENTING)
        self.assertEqual(self.kind(e, "enter", agent=done_agent(), pull=pull()).to, REVIEWING)

    def test_a_crash_or_hang_drops_the_agent_and_a_question_goes_to_the_lead(self):
        e = entry(stage=FIXING, agent="h", spent=5.0)
        for state in ("failed", "hung"):
            a = self.kind(e, "enter", state, agent=Agent(state))
            after = advance(e, a, facts(agent=Agent(state)))
            self.assertEqual((after.agent, after.stage, after.spent, after.report.handle, after.report.state),
                             ("", FIXING, 5.0, "h", state))
        self.kind(e, "needs-lead", "which way?", agent=Agent("ask", "which way?"))

    def test_a_verdict_counts_only_from_the_started_reviewer_for_the_head_and_the_queued_text(self):
        for bad, why in ((None, "without a verdict"), (replace(LAND, agent="other"), "without a verdict"),
                         (replace(LAND, sha=NEW), "the head is"), (replace(LAND, text="old"), "the head is")):
            a = self.kind(reviewing(), "enter", why, agent=done_agent(bad), pull=pull())
            self.assertEqual(a.to, REVIEWING, bad)
        a = self.kind(reviewing(), "enter", "LAND", agent=done_agent(LAND), pull=pull())
        self.assertEqual((a.to, a.verdict), (MERGING, LAND))

    def test_two_fix_rounds_then_the_lead(self):
        objects = replace(LAND, land=False)
        for rounds in (0, 1):
            a = self.kind(reviewing(rounds=rounds), "enter", agent=done_agent(objects), pull=pull())
            self.assertEqual((a.to, a.new_round), (FIXING, True))
            self.assertEqual(advance(reviewing(rounds=rounds), a, facts()).rounds, rounds + 1)
        self.kind(reviewing(rounds=2), "needs-lead", "after 2 fix rounds", agent=done_agent(objects), pull=pull())

    def test_reviewing_sends_red_checks_and_conflicts_to_the_fixer_without_a_round(self):
        e = entry(stage=REVIEWING)
        for bad, why in ((dict(conflicting=True), "conflicts"), (dict(checks=(Check("build", "red"),)), "build")):
            a = self.kind(e, "enter", why, pull=pull(**bad))
            self.assertEqual((a.to, a.new_round), (FIXING, False))
        self.assertEqual(self.kind(e, "start", pull=pull()).role, "reviewer")
        self.kind(e, "needs-lead", "no open pull request")

    def test_a_fixer_must_add_a_commit(self):
        e = entry(stage=FIXING, agent="h", start_sha=HEAD)
        self.assertEqual(self.kind(e, "enter", "without a new commit", agent=done_agent(), pull=pull()).to, FIXING)
        self.assertEqual(self.kind(e, "enter", agent=done_agent(), pull=pull(head=NEW)).to, REVIEWING)


class LimitTest(Base):
    def test_three_starts_per_stage_then_the_lead_with_the_last_failure(self):
        for stage, extra in ((IMPLEMENTING, {}), (REVIEWING, {"pull": pull()}), (FIXING, {})):
            self.kind(entry(stage=stage, starts={stage: MAX_STARTS - 1}), "start", **extra)
            self.kind(entry(stage=stage, starts={stage: MAX_STARTS}, reason="the agent hung"), "needs-lead",
                      "3 starts", "hung", **extra)

    def test_the_reviewer_and_fixer_count_again_only_after_a_new_round(self):
        used = {IMPLEMENTING: 1, REVIEWING: 3, FIXING: 2}
        e = reviewing(starts=used)
        a = self.act(e, agent=done_agent(replace(LAND, land=False)), pull=pull())
        self.assertEqual(advance(e, a, facts(pull=pull())).starts, {IMPLEMENTING: 1})
        for to in (MERGING, REVIEWING, FIXING):
            after = advance(e, Action("enter", to=to), facts())
            self.assertEqual(after.starts, used, to)

    def test_twelve_starts_per_issue_whatever_the_rounds(self):
        self.kind(entry(stage=REVIEWING, total=MAX_TOTAL_STARTS - 1), "start", pull=pull())
        self.kind(entry(stage=REVIEWING, total=MAX_TOTAL_STARTS), "needs-lead", "12 starts", pull=pull())

    def test_each_stage_has_a_time_limit(self):
        for stage, hours in LIMITS.hours.items():
            e = merging() if stage == MERGING else entry(stage=stage, agent="h")
            f = facts(agent=Agent("running"), pull=pull(checks=(Check("build", "pending"),)))
            self.assertEqual(self.act(replace(e, spent=hours * 3600 + 1), f).kind, "needs-lead", stage)
            self.assertEqual(self.act(replace(e, spent=hours * 3600 - 60), f).kind, "wait", stage)
            self.assertEqual(self.act(replace(e, spent=hours * 3600 - 60), replace(f, now=NOW + 61)).kind,
                             "needs-lead", stage)

    def test_a_clock_that_goes_back_gives_no_extra_time(self):
        e = entry(stage=IMPLEMENTING, agent="h", spent=3.5 * 3600)
        back = facts(agent=Agent("running"), now=NOW - 5 * 3600)
        e = advance(e, self.act(e, back), back)
        self.assertEqual((e.spent, e.seen), (3.5 * 3600, back.now))
        self.kind(e, "needs-lead", "took more than", agent=Agent("running"), now=back.now + 3600)

    def test_the_clock_does_not_run_while_waiting_for_a_place_a_hold_an_approval_a_blocker_or_a_reviewer(self):
        long = 1e6
        self.kind(entry(stage=REVIEWING, spent=long), "start", pull=pull())
        waits = [(merging(spent=long), dict(holds=1), pull()), (merging(spent=long), dict(holds=None), pull()),
                 (merging(spent=long), {"blockers": (Blocker("o/r#2", "open"),)}, pull()),
                 (merging(spent=long, ask_before_merge=True), {}, pull()),
                 (merging(spent=long), {}, pull(objectors=("someone",))),
                 (entry(stage=REVIEWING, spent=long), {}, None)]
        for e, kw, p in waits[:-1]:
            a = self.kind(e, "wait", pull=p, **kw)
            after = advance(e, a, facts(pull=p, **kw))
            self.assertEqual(after.spent, 0.0, a)
            self.kind(after, "merge", pull=pull(), approved=frozenset({HEAD}))  # it cleared: not out of time
        full = Room(pools=(Pool("x", spent=True),))
        e = entry(stage=REVIEWING, spent=60.0)
        self.assertEqual(advance(e, self.act(e, room=full, pull=pull()), facts()).spent, 0.0)

    def test_unread_github_is_bounded_too(self):
        hung = entry(stage=IMPLEMENTING, agent="h", spent=4 * 3600 + 1)
        self.kind(hung, "needs-lead", "403", unknown="403", agent=Agent("running"))
        self.kind(hung, "needs-lead", "not enabled", enabled=False, agent=Agent("running"))
        for e in (entry(), merging()):
            f = facts(unknown="403")
            e = advance(e, self.act(e, f), f)
            later = facts(unknown="403", now=NOW + 3600)
            a = self.kind(e, "wait", "403", unknown="403", now=later.now)
            e = advance(e, a, later)
            self.kind(e, "needs-lead", "unread for more than 2 h", unknown="403", now=NOW + 7300)
            self.assertIsNone(advance(e, Action("wait"), facts()).unread)
        e = merging(spent=60.0)
        self.assertEqual(advance(e, self.act(e, unknown="403"), facts(unknown="403")).spent, 60.0)

    def test_a_first_failed_read_after_a_pause_does_not_ask_the_lead(self):
        self.kind(entry(), "wait", unknown="403", now=NOW + 1e6)

    def test_per_repo_and_machine_caps(self):
        e = entry(stage=REVIEWING)
        self.kind(e, "wait", "3 agents already run for r", room=replace(ROOM, repo_agents=3), pull=pull())
        self.kind(e, "wait", "on this machine", room=replace(ROOM, machine_agents=3), pull=pull())
        self.kind(entry(), "wait", "already in progress", room=replace(ROOM, places=3))
        self.kind(entry(), "wait", "already in progress", room=replace(ROOM, places=3), pull=pull())

    def test_plan_gives_out_places_and_agents_once_and_work_in_progress_first(self):
        entries = [entry(numbers=(n,), queued_at=float(n)) for n in range(1, 6)]
        entries.append(entry(numbers=(9,), queued_at=9.0, stage=REVIEWING))
        entries.append(entry(repo="s", numbers=(1,), queued_at=10.0))
        world = {e.key: facts(pull=pull() if e.stage == REVIEWING else None) for e in entries}
        got = {e.key: a.kind for e, a in plan(entries, world, Limits(max_agents=4), ROOM.pools)}
        self.assertEqual(got, {"r#9": "start", "r#1": "start", "r#2": "start", "r#3": "wait", "r#4": "wait",
                               "r#5": "wait", "s#1": "start"})
        got = {e.key: a.kind for e, a in plan(entries, world, LIMITS, ROOM.pools)}
        self.assertEqual(got["s#1"], "wait")

    def test_a_pull_request_in_the_merge_queue_frees_its_place(self):
        queued = [entry(numbers=(n,)) for n in (1, 2, 3)]
        inside = merging(numbers=(9,))
        world = {e.key: facts() for e in queued}
        world["r#9"] = facts(pull=pull(in_queue=True, merge_queue=True))
        started = [e.key for e, a in plan([*queued, inside], world, LIMITS, ROOM.pools) if a.kind == "start"]
        self.assertEqual(started, ["r#1", "r#2", "r#3"])


class DispatchStateTest(Base):
    def test_a_usage_limit_starts_again_without_using_up_a_start(self):
        e = entry(stage=IMPLEMENTING, agent="h", starts={IMPLEMENTING: 3}, total=12)
        a = self.kind(e, "enter", "usage limit", agent=Agent("limit"))
        after = advance(e, a, facts(agent=Agent("limit")))
        self.assertEqual((after.starts[IMPLEMENTING], after.total, after.agent), (2, 11, ""))

    def test_a_paused_queue_starts_and_merges_nothing_and_takes_its_merge_request_back(self):
        self.kind(entry(), "wait", "paused", paused=True)
        self.kind(merging(), "wait", "paused", paused=True, pull=pull())
        self.kind(merging(), "dequeue", paused=True, pull=pull(in_queue=True, merge_queue=True))

    def test_a_held_entry_whose_agent_cannot_be_stopped_still_leaves_the_merge_queue(self):
        e = entry(stage=NEEDS_LEAD, agent="h", failures={"stop": 1}, enqueued=HEAD)
        self.kind(e, "dequeue", holds=1, pull=pull(in_queue=True))


class OrderTest(Base):
    def test_a_blocker_counts_as_done_only_when_merged(self):
        for state, kind in (("open", "wait"), ("unknown", "wait"), ("closed", "needs-lead"), ("merged", "start")):
            self.kind(entry(), kind, blockers=(Blocker("o/r#2", state),))
        self.kind(entry(stage=IMPLEMENTING), "wait", "blocked by", blockers=(Blocker("o/r#2", "open"),))

    def test_a_cycle_goes_to_the_lead(self):
        self.kind(entry(), "needs-lead", "cycle", cycle=True)
        self.assertEqual(cycles({"a": ["b"], "b": ["c"], "c": ["a"], "d": ["a"], "e": ["e"], "f": ["gone"]}),
                         {"a", "b", "c", "e"})


class GuardTest(Base):
    def test_finished_entries_stay_finished_and_lose_their_agent(self):
        self.kind(entry(stage=DONE), "done")
        self.kind(entry(stage=NEEDS_LEAD, reason="why"), "needs-lead", "why")
        for stage in (DONE, NEEDS_LEAD):
            a = self.kind(entry(stage=stage, agent="h"), "stop-agent")
            self.assertEqual(advance(entry(stage=stage, agent="h"), a, facts()).agent, "")

    def test_a_repo_taken_out_of_the_queue_is_wound_down(self):
        self.kind(entry(), "needs-lead", "not enabled", enabled=False)
        self.kind(reviewing(), "needs-lead", "not enabled", enabled=False, agent=Agent("running"))
        self.kind(merging(enqueued=HEAD), "dequeue", "not enabled", enabled=False, pull=pull(in_queue=True))
        self.kind(merging(), "disarm", "not enabled", enabled=False, pull=pull(auto=True))

    def test_a_third_usage_limit_in_a_row_asks_the_lead(self):
        e = entry()
        for _ in range(MAX_LIMITS - 1):
            e = advance(e, self.act(e), facts())
            a = self.kind(e, "enter", "usage limit", agent=Agent("limit"))
            e = advance(e, a, facts(agent=Agent("limit")))
            self.assertEqual(e.total, 0)
        e = advance(e, self.act(e), facts())
        self.kind(e, "needs-lead", "3 times in a row", agent=Agent("limit"))
        ended = advance(e, Action("enter", to=REVIEWING), facts())
        self.assertNotIn("limit", ended.failures)

    def test_a_leaking_pull_request_goes_to_a_fixer_and_a_title_fix_needs_no_commit(self):
        leaking = pull(leak=LEAK)
        self.kind(entry(stage=REVIEWING), "enter", "path of this machine", pull=leaking)
        self.kind(merging(), "enter", "path of this machine", pull=leaking)
        fixing = entry(stage=FIXING, agent="h", start_sha=HEAD, reason=LEAK)
        self.assertEqual(self.kind(fixing, "enter", pull=pull(), agent=Agent("done")).to, REVIEWING)
        self.assertEqual(self.kind(fixing, "enter", pull=leaking, agent=Agent("done")).to, FIXING)

    def test_a_failed_read_neither_starts_nor_merges(self):
        for e in (entry(), merging(), reviewing()):
            self.kind(e, "wait", "no network", unknown="no network", pull=pull())

    def test_a_merged_pull_request_is_done_even_if_merged_by_hand(self):
        self.kind(merging(merge_sha=HEAD), "done", "merged", pull=pull(state="merged"))
        self.kind(entry(stage=FIXING, agent="h"), "done", "outside the queue", pull=pull(state="merged"), open=False)

    def test_a_changed_text_goes_to_the_lead_before_any_start_or_merge(self):
        for e in (entry(), entry(stage=FIXING), merging()):
            self.kind(e, "needs-lead", "changed", text="other", pull=pull())
            self.kind(e, "wait", "could not be read", text="", pull=pull())

    def test_a_pull_request_against_another_base_is_neither_reviewed_nor_merged(self):
        for e, kw in ((entry(stage=REVIEWING), {}), (merging(), {}), (reviewing(), {"agent": done_agent(LAND)})):
            self.kind(e, "needs-lead", "against release, not main", pull=pull(base="release"), **kw)
        self.kind(merging(), "merge", pull=pull(base="trunk"), main="trunk")
        self.kind(merging(enqueued=HEAD), "dequeue", pull=pull(base="release", in_queue=True))

    def test_a_draft_is_waited_for_until_the_stage_runs_out_of_time(self):
        for e in (entry(stage=REVIEWING), merging()):
            self.kind(e, "wait", "is a draft", pull=pull(draft=True))
            self.kind(e, "wait", "draft", pull=pull(draft=None))
            self.kind(replace(e, spent=1e6), "needs-lead", "draft", pull=pull(draft=True))

    def test_armed_auto_merge_is_disarmed(self):
        armed = pull(auto=True)
        for e in (entry(), entry(stage=FIXING), reviewing(), merging()):
            self.kind(e, "disarm", pull=armed)
        self.kind(entry(stage=NEEDS_LEAD, reason="r"), "needs-lead", pull=armed)  # a lead's own, by hand
        self.kind(entry(stage=NEEDS_LEAD, reason="r"), "disarm", pull=armed, holds=1)

    def test_a_closed_issue_or_pull_request_goes_to_the_lead(self):
        self.kind(entry(), "needs-lead", "closed", open=False)
        self.kind(merging(), "needs-lead", "closed without a merge", pull=pull(state="closed"))

    def test_the_queue_takes_back_only_what_it_asked_for_or_what_is_held(self):
        inside = pull(in_queue=True, merge_queue=True)
        for e in (reviewing(enqueued=HEAD), entry(stage=NEEDS_LEAD, reason="r", enqueued=HEAD),
                  entry(stage=FIXING, enqueued=HEAD)):
            self.kind(e, "dequeue", pull=inside, agent=Agent("running"))
        # whatever an agent asked for is taken back too: only a lead's decision on a needs-lead entry stays
        for e in (reviewing(), entry(), entry(stage=IMPLEMENTING, agent="h"), entry(stage=FIXING, agent="h")):
            self.kind(e, "dequeue", pull=inside, agent=Agent("running"))
        self.kind(merging(), "dequeue", pull=inside, text="other")
        self.kind(entry(stage=NEEDS_LEAD, reason="r"), "needs-lead", pull=inside)
        self.kind(entry(stage=NEEDS_LEAD, reason="r"), "dequeue", pull=inside, holds=1)
        self.kind(merging(), "wait", "merge queue", pull=inside)

    def test_a_merge_into_another_branch_is_not_done(self):
        stray = pull(state="merged", base="feature")
        a = self.kind(merging(), "needs-lead", "merged into feature, not main", pull=stray)
        self.assertEqual(advance(merging(), a, facts(pull=stray)).stray, "feature")

    def test_the_third_failure_of_an_effect_in_a_row_asks_the_lead(self):
        for kind, e in (("update-branch", merging()), ("disarm", reviewing()), ("dequeue", reviewing()),
                        ("stop", entry(stage=FIXING, agent="h"))):
            for n in (1, 2):
                e = failed(e, kind, facts(pull=pull()))
                self.assertEqual((e.failures, e.stage != NEEDS_LEAD), ({kind: n}, True), kind)
            e = failed(e, kind, facts(pull=pull()))
            self.assertEqual((e.stage, e.reason), (NEEDS_LEAD, f"{kind} failed 3 times in a row"))
            self.assertEqual(due_ping(e)[0], "lead")

    def test_a_failed_stop_keeps_the_handle_pings_and_is_tried_again(self):
        e = failed(entry(stage=FIXING, agent="h"), "stop", facts())
        self.assertEqual((e.agent, due_ping(e)), ("h", ("lead", "an agent could not be stopped")))
        for _ in range(2):
            e = failed(e, "stop", facts())
        a = self.kind(e, "stop-agent", agent=Agent("running"))
        after = advance(e, a, facts())
        self.assertEqual((after.agent, after.failures), ("", {}))

    def test_what_could_not_be_taken_back_is_still_tried_once_the_lead_is_asked(self):
        for kind, state in (("dequeue", dict(in_queue=True)), ("disarm", dict(auto=True))):
            e = reviewing()
            for _ in range(3):
                e = failed(e, kind, facts(pull=pull(**state)))
            e = replace(e, agent="")
            self.kind(e, kind, pull=pull(**state))
            self.assertEqual(advance(e, Action("wait"), facts(pull=pull())).failures, {})

    def test_an_update_that_stays_asked_for_has_a_time_limit(self):
        self.kind(merging(spent=1e6), "needs-lead", "took more than", pull=pull(behind=True))

    def test_who_is_told_of_a_wait_and_when(self):
        for e, kw, who, after in (
                (merging(), dict(holds=None), "owner", 0), (merging(), dict(holds=1), "lead", DAY),
                (merging(), {"pull": pull(objectors=("someone",))}, "lead", 0),
                (merging(ask_before_merge=True), {}, "lead", 0)):
            kw.setdefault("pull", pull())
            f = facts(**kw)
            e = advance(e, self.act(e, **kw), f)
            if after:
                self.assertIsNone(due_ping(e), kw)
                later = facts(now=NOW + after + 1, **kw)
                e = advance(e, self.act(e, now=later.now, **kw), later)
            told = due_ping(e)
            self.assertEqual(told[0], who, kw)
            e = replace(e, pinged=told[1])
            self.assertIsNone(due_ping(e), kw)
        moved = advance(e, Action("enter", to=REVIEWING), facts())
        self.assertEqual((moved.waiting, moved.waited, moved.pinged), ("", 0.0, ""))

    def test_a_request_the_queue_made_is_forgotten_once_github_no_longer_holds_it(self):
        e = advance(merging(), self.act(merging(), pull=pull()), facts(pull=pull()))
        self.assertEqual(e.enqueued, HEAD)
        self.assertEqual(advance(e, Action("wait"), facts(pull=pull(in_queue=None))).enqueued, HEAD)
        self.assertEqual(advance(e, Action("wait"), facts(pull=pull(in_queue=False))).enqueued, "")


class MergeTest(Base):
    def merge(self, e=None, kind="merge", *words, pull_=None, **kw):
        return self.kind(e or merging(), kind, *words, pull=pull_ or pull(), **kw)

    def test_merges_the_reviewed_commit_when_every_condition_holds(self):
        a = self.merge()
        self.assertEqual(a.sha, HEAD)
        self.assertEqual(advance(merging(), a, facts(pull=pull())).merge_sha, HEAD)

    def test_a_new_commit_needs_a_new_review(self):
        for e, p in ((merging(), pull(head=NEW)), (entry(stage=MERGING), pull()),
                     (merging(text="t2"), pull()), (entry(stage=MERGING, verdict=replace(LAND, land=False)), pull())):
            a = self.act(e, pull=p, text=e.text)
            self.assertEqual((a.kind, a.to), ("enter", REVIEWING))
            self.assertIsNone(advance(e, a, facts(pull=p)).verdict)

    def test_no_required_checks_configured_is_never_green(self):
        self.merge(None, "needs-lead", "no required checks", pull_=pull(checks=()))

    def test_checks_not_registered_missing_pending_or_unread_are_waited_for(self):
        for state in ("missing", "pending", "something new"):
            self.merge(None, "wait", "not green", pull_=pull(checks=(Check("a", "green"), Check("b", state))))
        self.merge(None, "wait", "could not be read", pull_=pull(checks=None))

    def test_a_skipped_check_is_not_green_and_a_red_one_goes_to_the_fixer(self):
        self.merge(None, "needs-lead", "skipped", pull_=pull(checks=(Check("b", "skipped"),)))
        # a merge queue runs the check in the merge group; without one, or on a draft, it was never run
        self.merge(None, "merge", pull_=pull(checks=(Check("b", "skipped"),), merge_queue=True))
        self.merge(None, "wait", pull_=pull(checks=(Check("b", "skipped"),), merge_queue=True, draft=True))
        self.merge(None, "wait", "not green",
                   pull_=pull(checks=(Check("a", "skipped"), Check("b", "pending")), merge_queue=True))
        a = self.merge(None, "enter", pull_=pull(checks=(Check("b", "red"),)))
        self.assertEqual(a.to, FIXING)

    def test_conflicts(self):
        self.assertEqual(self.merge(None, "enter", pull_=pull(conflicting=True)).to, FIXING)
        self.merge(None, "wait", pull_=pull(conflicting=None))

    def test_a_person_who_requests_changes_is_waited_for(self):
        self.merge(None, "wait", "someone requested changes", pull_=pull(objectors=("someone",)))
        self.merge(merging(enqueued=HEAD), "dequeue", pull_=pull(objectors=("someone",), in_queue=True))

    def test_approval_is_for_one_commit_and_may_be_asked_per_issue_or_repo(self):
        for e, kw in ((merging(ask_before_merge=True), {}), (merging(), {"ask_repo": True})):
            self.merge(e, "wait", "approval", **kw)
            self.merge(e, "wait", "approval", approved=frozenset({NEW}), **kw)
            self.merge(e, "merge", approved=frozenset({HEAD}), **kw)

    def test_a_hold_or_an_unreadable_holds_file_stops_the_merge(self):
        self.merge(None, "wait", "held", holds=1)
        self.merge(None, "wait", "cannot be read", holds=None)

    def test_a_hold_takes_the_pull_request_out_of_the_merge_queue(self):
        inside = pull(in_queue=True, merge_queue=True)
        self.merge(merging(), "wait", "in the merge queue", pull_=inside)
        for kw in ({"holds": 1}, {"holds": None}, {"ask_repo": True}):
            a = self.merge(merging(merge_sha=HEAD, enqueued=HEAD), "dequeue", pull_=inside, **kw)
            self.assertEqual(advance(merging(merge_sha=HEAD), a, facts(pull=inside)).merge_sha, "")
        self.merge(merging(enqueued=HEAD), "dequeue", "changed", pull_=inside, text="other")

    def test_the_merge_waits_for_blockers(self):
        self.merge(None, "wait", "blocked", blockers=(Blocker("o/r#2", "open"),))

    def test_without_a_merge_queue_a_branch_behind_is_updated_once_per_commit(self):
        a = self.merge(None, "update-branch", pull_=pull(behind=True))
        e = advance(merging(), a, facts(pull=pull()))
        self.merge(e, "wait", "not arrived", pull_=pull(behind=True))
        self.merge(None, "wait", pull_=pull(behind=None))
        self.merge(None, "wait", "merge queue", pull_=pull(merge_queue=None))
        self.merge(None, "wait", "merge queue", pull_=pull(in_queue=None))
        self.merge(None, "merge", pull_=pull(behind=True, merge_queue=True))

    def test_the_second_failed_merge_goes_to_the_lead(self):
        e = merging(merge_sha=HEAD)
        a = self.merge(e, "enter", "did not go through")
        again = advance(e, a, facts(pull=pull()))
        self.assertEqual((again.stage, again.queue_failures, again.merge_sha), (MERGING, 1, ""))
        self.merge(replace(again, merge_sha=HEAD), "needs-lead", "failed 2 times")


class PoolTest(Base):
    def test_the_pool_with_room_that_resets_soonest(self):
        pools = (Pool("late", 0.9, 300.0), Pool("soon", 0.5, 100.0), Pool("spent", 0.5, 1.0, spent=True),
                 Pool("empty", 0.0, 1.0), Pool("silent"))
        self.assertEqual(choose_pool(pools, "", True), ("soon", ""))

    def test_work_stays_in_its_pool_until_that_is_spent(self):
        pools = (Pool("mine", 0.01, 900.0, leads=True), Pool("soon", 0.9, 1.0))
        self.assertEqual(choose_pool(pools, "mine", False)[0], "mine")
        self.assertEqual(choose_pool((replace(pools[0], spent=True), pools[1]), "mine", False)[0], "soon")

    def test_a_low_pool_that_leads_use_takes_no_new_issue(self):
        low = (Pool("low", 0.1, 500.0, leads=True),)
        self.assertEqual(choose_pool(low, "", True)[0], "")
        self.assertIn("500", choose_pool(low, "", True)[1])
        self.assertEqual(choose_pool(low, "", False)[0], "low")
        self.assertEqual(choose_pool((Pool("low", 0.1),), "", True)[0], "low")  # leads do not use it
        self.assertEqual(choose_pool((Pool("silent", leads=True),), "", True)[0], "silent")

    def test_no_pool_or_an_unknown_pool_list_waits(self):
        for pools in (None, (), (Pool("x", spent=True),)):
            self.kind(entry(), "wait", "pool", room=Room(pools=pools))


def run(conclusion, suite, workflow=1):
    return {"__typename": "CheckRun", "name": "b", "status": "COMPLETED" if conclusion else "IN_PROGRESS",
            "conclusion": conclusion,
            "checkSuite": {"databaseId": suite, "app": {"databaseId": 1}, "workflowRun": {"workflow": {"id": workflow}}}}


class WalkTest(unittest.TestCase):
    """Random entries in random worlds. The world is mostly healthy, so entries reach every end."""

    SEEDS = 1200
    STEPS = 60

    def world(self, rng, e, entries, old):
        def pick(good, *bad, p=0.12):
            return rng.choice(bad) if rng.random() < p else good

        head = old.get("head", HEAD)
        if rng.random() < 0.08 or (e.stage == FIXING and e.agent and rng.random() < 0.8):
            head = f"{rng.getrandbits(64):040x}"
        old["head"] = head
        p = None
        if old.get("pr") or (e.agent and rng.random() < 0.8) or rng.random() < 0.05:
            old["pr"] = True
            inside = bool(e.merge_sha) and rng.random() < 0.5 or rng.random() < 0.03
            # up to three suites of one or two jobs of the required check's name, as a rollup lists them after reruns,
            # cancellations and matrices
            runs = []
            for suite in range(1, rng.randint(2, 4)):
                workflow = pick(1, 2, p=0.1)
                runs += [run(pick("SUCCESS", "FAILURE", "CANCELLED", "SKIPPED", None, p=0.25), suite, workflow)
                         for _ in range(pick(1, 2, p=0.25))]
            rng.shuffle(runs)
            checks = check_states([("b", 1)], runs)
            checks = pick(checks, None, (), (Check("b", "missing"),), p=0.06)
            p = pull(head=head, state=pick("open", "merged", "closed", p=0.04), checks=checks, in_queue=pick(inside, None),
                     conflicting=pick(False, True, None), behind=pick(False, True, None, p=0.2),
                     merge_queue=pick(rng.random() < 0.5, None), base=pick("main", "other", p=0.02),
                     draft=pick(False, True, None, p=0.08), auto=rng.random() < 0.02,
                     objectors=("someone",) if rng.random() < 0.05 else ())
            old["runs"] = runs
        verdict = Verdict(pick(e.agent, "stranger"), pick(head, NEW), pick(e.text, "old"), rng.random() < 0.7)
        agent = Agent(pick("done", "running", "failed", "hung", "ask", "unknown", p=0.3), verdict=verdict) \
            if e.agent else None
        by_ref = {f"o/r#{x.numbers[0]}": x for x in entries}
        blockers = tuple(Blocker(ref, "merged" if by_ref[ref].stage == DONE else pick("open", "closed", "unknown", p=0.1))
                         for ref in e.after)
        old["now"] = old.get("now", NOW) + rng.choice((60, 60, 600, -600 if rng.random() < 0.2 else
                                                       20000 if rng.random() < 0.1 else 60))
        old["blind"] = rng.random() < (0.8 if old.get("blind") else 0.03)  # GitHub stays unread for stretches
        return Facts(old["now"], unknown="offline" if old["blind"] else "", open=pick(True, False, p=0.02),
                     text=pick(e.text, "edited", "", p=0.02), blockers=blockers, cycle=rng.random() < 0.005, pull=p,
                     agent=agent, holds=pick(0, 1, None), approved=frozenset(pick([head], [], [NEW], p=0.3)),
                     ask_repo=rng.random() < 0.1, enabled=rng.random() > 0.01)

    def check_merge(self, e, f, a, reviewers, runs):
        p, v = f.pull, e.verdict
        self.assertEqual((f.unknown, f.enabled, f.open, f.holds, e.stage), ("", True, True, 0, MERGING))
        self.assertEqual((p.state, p.in_queue, p.conflicting, p.base, p.draft, p.auto, p.objectors),
                         ("open", False, False, "main", False, False, ()))
        self.assertTrue(p.checks)
        passed = {"SUCCESS", "SKIPPED"} if p.merge_queue else {"SUCCESS"}
        if p.checks[0].state != "missing":  # judged from the runs themselves: the latest of each workflow
            newest: dict = {}
            for r in runs:
                workflow, suite = r["checkSuite"]["workflowRun"]["workflow"]["id"], r["checkSuite"]["databaseId"]
                newest[workflow] = max(newest.get(workflow, 0), suite)
            judged = {r["conclusion"] for r in runs
                      if r["checkSuite"]["databaseId"] == newest[r["checkSuite"]["workflowRun"]["workflow"]["id"]]}
            self.assertLessEqual(judged, passed, runs)
        self.assertTrue(all(c.state.upper() in ("GREEN", "SKIPPED") if p.merge_queue else c.state == "green"
                            for c in p.checks), p.checks)
        self.assertTrue(v.land and v.agent in reviewers)
        self.assertEqual((v.sha, a.sha), (p.head, p.head))
        self.assertEqual((v.text, f.text), (e.text, e.text))
        self.assertTrue(all(b.state == "merged" for b in f.blockers))
        if e.ask_before_merge or f.ask_repo:
            self.assertIn(p.head, f.approved)

    def check_no_silent_stall(self, e, a, f, limits, where):
        """From the wait's data: it needs someone, who is told once, or time alone ends it."""
        saved = advance(e, a, f)
        later = replace(f, now=f.now + 3.6e6)
        if a.on in WAITS:
            aged = advance(saved, a, later)
            told = due_ping(aged)
            self.assertIsNotNone(told, where)
            # an agent that cannot be stopped is said first, to the lead
            self.assertEqual(told[0], "lead" if aged.failures.get("stop") else WAITS[a.on][0], where)
            self.assertIsNone(due_ping(replace(aged, pinged=told[1])), where)
        else:
            self.assertIn(a.on, ("", "GitHub"), where)
            after = decide(saved, later, Room(pools=(Pool("one"),)), limits)
            self.assertTrue(after.kind != "wait" or after.on in WAITS, (*where, after))

    def test_invariants(self):
        seen: dict[str, int] = {}
        for seed in range(self.SEEDS):
            rng = random.Random(seed)
            limits = Limits(per_repo=rng.randint(1, 3), max_agents=rng.randint(1, 4))
            entries = []
            for n in range(1, rng.randint(2, 7)):
                after = (f"o/r#{rng.randrange(1, n)}",) if n > 1 and rng.random() < 0.3 else ()
                entries.append(entry(repo=rng.choice("rs"), numbers=(n,), queued_at=float(n), after=after,
                                     ask_before_merge=rng.random() < 0.1))
            worlds = {e.key: {} for e in entries}
            reviewers, started = set(), {e.key: 0 for e in entries}
            for step in range(self.STEPS):
                # `queue stop` while the agent could not be stopped: the entry keeps its handle
                entries = [replace(e, stage=NEEDS_LEAD, reason="stopped") if e.agent and rng.random() < 0.02 else e
                           for e in entries]
                world = {e.key: self.world(rng, e, entries, worlds[e.key]) for e in entries}
                before = {repo: sum(1 for e in entries if e.repo == repo and e.stage in ACTIVE
                                    and not (world[e.key].pull and world[e.key].pull.in_queue)) for repo in "rs"}
                nxt = []
                for e, a in plan(entries, world, limits, (Pool("one"),)):
                    f = world[e.key]
                    where = (seed, step, e, f, a)
                    seen[a.kind] = seen.get(a.kind, 0) + 1
                    if a.kind in ("wait", "needs-lead"):
                        self.assertTrue(a.reason, where)
                    if a.kind == "wait":
                        self.check_no_silent_stall(e, a, f, limits, where)
                    # a request anyone made stays in GitHub's queue only for a reviewed commit, or once the lead has it
                    if (e.stage not in (NEEDS_LEAD, DONE) and f.enabled and not f.unknown and f.text and f.pull
                            and f.pull.state == "open" and f.pull.in_queue and a.kind not in ("dequeue", "disarm")):
                        self.assertEqual((e.stage, a.kind, e.verdict and e.verdict.sha, e.verdict and e.verdict.text),
                                         (MERGING, "wait", f.pull.head, f.text), where)
                    if a.kind == "dequeue":
                        self.assertTrue(e.stage not in (NEEDS_LEAD, DONE) or e.enqueued or f.holds != 0, where)
                    if a.kind == "done" and e.stage != DONE:
                        self.assertEqual(f.pull.base, "main", where)
                    if a.kind == "start":
                        self.assertFalse(e.agent, where)
                        self.assertEqual((f.unknown, f.text, f.open, f.enabled), ("", e.text, True, True), where)
                        self.assertTrue(all(b.state == "merged" for b in f.blockers), where)
                        if e.stage == QUEUED:
                            before[e.repo] += 1
                            self.assertLessEqual(before[e.repo], limits.per_repo, where)
                        started[e.key] += 1
                        if a.role == "reviewer":
                            reviewers.add(a.handle)
                    if a.kind == "merge":
                        self.check_merge(e, f, a, reviewers, worlds[e.key]["runs"])
                    after = advance(e, a, f)
                    # an effect that raises: nothing else of the action happens
                    effect = "stop" if e.agent and after.agent != e.agent else \
                        a.kind if a.kind in ("update-branch", "dequeue", "disarm") else ""
                    if effect and rng.random() < 0.4:
                        after = failed(e, effect, f)
                        self.assertEqual(after.agent, e.agent, where)
                        seen["failed"] = seen.get("failed", 0) + 1
                        if after.failures[effect] >= 3:
                            self.assertIn(after.stage, (NEEDS_LEAD, DONE), where)
                    self.assertIn(after.stage, STAGES)
                    self.assertLessEqual(started[e.key], MAX_TOTAL_STARTS, where)
                    self.assertLessEqual(max(after.starts.values(), default=0), MAX_STARTS, where)
                    self.assertLessEqual(after.rounds, 2, where)
                    if e.stage in (DONE, NEEDS_LEAD):
                        self.assertEqual(after.stage, e.stage, where)
                    nxt.append(after)
                entries = nxt
                running = [e for e in entries if e.agent]
                self.assertLessEqual(len(running), limits.max_agents, (seed, step))
                for repo in "rs":
                    self.assertLessEqual(sum(e.repo == repo for e in running), limits.per_repo, (seed, step))
            self.settle(entries, {k: self.world(rng, next(e for e in entries if e.key == k), entries, w)
                                  for k, w in worlds.items()}, limits, seed)
        for kind in ("start", "enter", "merge", "needs-lead", "done", "wait", "update-branch", "dequeue", "disarm",
                     "stop-agent", "failed"):
            self.assertGreater(seen.get(kind, 0), 20, kind)

    def settle(self, entries, world, limits, seed):
        """With the world standing still, the queue stops moving: only waits with a reason, needs-lead and done."""
        for _ in range(100):
            actions = plan(entries, world, limits, (Pool("one"),))
            if all(a.kind in ("wait", "needs-lead", "done") and (a.reason or a.kind == "done") for _, a in actions):
                return
            entries = [advance(e, a, world[e.key]) for e, a in actions]
            for e, a in actions:  # what the effect does to the world
                f = world[e.key]
                if a.kind == "dequeue":
                    world[e.key] = replace(f, pull=replace(f.pull, in_queue=False))
                elif a.kind == "disarm":
                    world[e.key] = replace(f, pull=replace(f.pull, auto=False))
        self.fail(f"seed {seed} never settles: {[(e.key, e.stage, a) for e, a in actions]}")


if __name__ == "__main__":
    unittest.main()
