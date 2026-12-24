"""The dispatcher's decisions (stile/queue_rules.py): one test per rule, then a random walk that checks the invariants."""
import random
import unittest
from dataclasses import replace

from stile.queue_rules import (ACTIVE, DONE, FIXING, IMPLEMENTING, MAX_STARTS, MERGING, NEEDS_LEAD, QUEUED, REVIEWING,
                               STAGES, Action, Agent, Blocker, Check, Entry, Facts, Limits, Pool, Pull, Room, Verdict,
                               advance, choose_pool, cycles, decide, handle_for, plan)

NOW = 1_000_000.0
HEAD = "a" * 40
NEW = "b" * 40
TEXT = "text-hash"
ROOM = Room(pools=(Pool("one"),))
LIMITS = Limits()
GREEN = (Check("build", "green"),)


def entry(**kw):
    base = dict(repo="r", numbers=(1,), queued_by="owner", queued_at=1.0, text=TEXT, batch=1, branch="queue/issue-1",
                since=NOW)
    return Entry(**{**base, **kw})


def pull(**kw):
    base = dict(number=5, head=HEAD, state="open", conflicting=False, behind=False, in_queue=False, merge_queue=False,
                checks=GREEN)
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
                         ("implementer", IMPLEMENTING, "one", "stile-queue-r-1-1-implementer-1.scope"))
        e = advance(entry(), a, facts())
        self.assertEqual((e.stage, e.agent, e.starts, e.serial), (IMPLEMENTING, a.handle, {IMPLEMENTING: 1}, 1))
        self.assertNotEqual(handle_for(e, "implementer"), a.handle)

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
        e = entry(stage=FIXING, agent="h", since=NOW - 5)
        for state in ("failed", "hung"):
            a = self.kind(e, "enter", state, agent=Agent(state))
            after = advance(e, a, facts())
            self.assertEqual((after.agent, after.stage, after.since), ("", FIXING, NOW - 5))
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

    def test_each_stage_has_a_time_limit_while_its_agent_runs(self):
        for stage, hours in LIMITS.hours.items():
            e = merging() if stage == MERGING else entry(stage=stage, agent="h")
            e = replace(e, since=NOW - hours * 3600 - 1)
            f = facts(agent=Agent("running"), pull=pull(checks=(Check("build", "pending"),)))
            self.assertEqual(self.act(e, f).kind, "needs-lead", stage)
            self.assertEqual(self.act(replace(e, since=NOW - 60), f).kind, "wait", stage)

    def test_the_clock_does_not_run_while_waiting_for_a_place_a_hold_an_approval_or_a_blocker(self):
        long = NOW - 1e6
        self.kind(entry(stage=REVIEWING, since=long), "start", pull=pull())
        for kw in ({"holds": 1}, {"holds": None}, {"blockers": (Blocker("o/r#2", "open"),)}):
            self.kind(merging(since=long), "wait", pull=pull(), **kw)
        self.kind(merging(since=long, ask_before_merge=True), "wait", "approval", pull=pull())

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

    def test_a_repo_that_is_not_enabled_is_left_alone(self):
        self.kind(entry(), "wait", "not enabled", enabled=False)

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

    def test_a_closed_issue_or_pull_request_goes_to_the_lead(self):
        self.kind(entry(), "needs-lead", "closed", open=False)
        self.kind(merging(), "needs-lead", "closed without a merge", pull=pull(state="closed"))

    def test_only_the_merging_stage_may_be_in_the_merge_queue(self):
        self.kind(reviewing(), "dequeue", pull=pull(in_queue=True))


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
        a = self.merge(None, "enter", pull_=pull(checks=(Check("b", "red"),)))
        self.assertEqual(a.to, FIXING)

    def test_conflicts(self):
        self.assertEqual(self.merge(None, "enter", pull_=pull(conflicting=True)).to, FIXING)
        self.merge(None, "wait", pull_=pull(conflicting=None))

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
            a = self.merge(merging(merge_sha=HEAD), "dequeue", pull_=inside, **kw)
            self.assertEqual(advance(merging(merge_sha=HEAD), a, facts(pull=inside)).merge_sha, "")
        self.merge(merging(), "dequeue", "changed", pull_=inside, text="other")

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


class WalkTest(unittest.TestCase):
    """Random entries in random worlds. The world is mostly healthy, so entries reach every end."""

    SEEDS = 800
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
            inside = bool(e.merge_sha) and rng.random() < 0.5
            checks = pick(GREEN, None, (), *[(Check("b", s),) for s in ("red", "pending", "skipped", "missing")], p=0.2)
            p = pull(head=head, state=pick("open", "merged", "closed", p=0.04), checks=checks, in_queue=pick(inside, None),
                     conflicting=pick(False, True, None), behind=pick(False, True, None, p=0.2),
                     merge_queue=pick(rng.random() < 0.5, None))
        verdict = Verdict(pick(e.agent, "stranger"), pick(head, NEW), pick(e.text, "old"), rng.random() < 0.7)
        agent = Agent(pick("done", "running", "failed", "hung", "ask", "unknown", p=0.3), verdict=verdict) \
            if e.agent else None
        by_ref = {f"o/r#{x.numbers[0]}": x for x in entries}
        blockers = tuple(Blocker(ref, "merged" if by_ref[ref].stage == DONE else pick("open", "closed", "unknown", p=0.1))
                         for ref in e.after)
        old["now"] = old.get("now", NOW) + rng.choice((60, 60, 600, 20000 if rng.random() < 0.1 else 60))
        return Facts(old["now"], unknown=pick("", "offline", p=0.05), open=pick(True, False, p=0.02),
                     text=pick(e.text, "edited", "", p=0.02), blockers=blockers, cycle=rng.random() < 0.005, pull=p,
                     agent=agent, holds=pick(0, 1, None), approved=frozenset(pick([head], [], [NEW], p=0.3)),
                     ask_repo=rng.random() < 0.1, enabled=rng.random() > 0.01)

    def check_merge(self, e, f, a, reviewers):
        p, v = f.pull, e.verdict
        self.assertEqual((f.unknown, f.enabled, f.open, f.holds, e.stage), ("", True, True, 0, MERGING))
        self.assertEqual((p.state, p.in_queue, p.conflicting), ("open", False, False))
        self.assertTrue(p.checks and all(c.state == "green" for c in p.checks), p.checks)
        self.assertTrue(v.land and v.agent in reviewers)
        self.assertEqual((v.sha, a.sha), (p.head, p.head))
        self.assertEqual((v.text, f.text), (e.text, e.text))
        self.assertTrue(all(b.state == "merged" for b in f.blockers))
        if e.ask_before_merge or f.ask_repo:
            self.assertIn(p.head, f.approved)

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
                    if a.kind == "start":
                        self.assertEqual((f.unknown, f.text, f.open, f.enabled), ("", e.text, True, True), where)
                        self.assertTrue(all(b.state == "merged" for b in f.blockers), where)
                        if e.stage == QUEUED:
                            before[e.repo] += 1
                            self.assertLessEqual(before[e.repo], limits.per_repo, where)
                        started[e.key] += 1
                        if a.role == "reviewer":
                            reviewers.add(a.handle)
                    if a.kind == "merge":
                        self.check_merge(e, f, a, reviewers)
                    after = advance(e, a, f)
                    self.assertIn(after.stage, STAGES)
                    self.assertLessEqual(started[e.key], MAX_STARTS * 3, where)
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
        for kind in ("start", "enter", "merge", "needs-lead", "done", "wait", "update-branch", "dequeue", "stop-agent"):
            self.assertGreater(seen.get(kind, 0), 20, kind)

    def settle(self, entries, world, limits, seed):
        """With the world standing still, the queue stops moving: only waits with a reason, needs-lead and done."""
        for _ in range(100):
            actions = plan(entries, world, limits, (Pool("one"),))
            if all(a.kind in ("wait", "needs-lead", "done") and (a.reason or a.kind == "done") for _, a in actions):
                return
            entries = [advance(e, a, world[e.key]) for e, a in actions]
        self.fail(f"seed {seed} never settles: {[(e.key, e.stage, a) for e, a in actions]}")


if __name__ == "__main__":
    unittest.main()
