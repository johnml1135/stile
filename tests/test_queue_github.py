"""The queue's GitHub reader (stile/queue_github.py), with gh faked. It only reads, and a short answer is an error."""
import json
import re
import subprocess
import unittest
from dataclasses import replace
from unittest import mock

from stile.errors import StileError
from stile.queue_github import GhReader, ReadFailed, Want, check_states, required_names, run_gh
from stile.queue_rules import Check, Entry, Facts, Limits, Room, Verdict, decide

SHA = "a" * 40


def run_(name="build", conclusion="SUCCESS", status="COMPLETED", app=1, suite=1, workflow=1, event="pull_request"):
    return {"__typename": "CheckRun", "name": name, "status": status, "conclusion": conclusion,
            "checkSuite": {"databaseId": suite, "app": {"databaseId": app},
                           "workflowRun": {"event": event, "workflow": {"id": workflow}}}}



def status(context="ci", state="SUCCESS"):
    return {"__typename": "StatusContext", "context": context, "state": state}


class ChecksTest(unittest.TestCase):
    def test_a_newer_suite_that_has_not_created_the_job_yet_leaves_the_name_pending(self):
        runs = [run_(suite=1), run_(name="other", status="IN_PROGRESS", conclusion=None, suite=2)]
        self.assertEqual(check_states([("build", 1)], runs)[0].state, "pending")
        done = [run_(suite=1), run_(name="other", suite=2)]
        self.assertEqual(check_states([("build", 1)], done)[0].state, "green")

    def state(self, *contexts, app=None):
        return check_states([("build", app)], contexts)[0].state

    def test_only_a_successful_completed_run_is_green(self):
        self.assertEqual(self.state(run_()), "green")
        for conclusion, want in (("SKIPPED", "skipped"), ("NEUTRAL", "skipped"), ("FAILURE", "red"),
                                 ("CANCELLED", "red"), ("TIMED_OUT", "red"), ("STALE", "pending"), (None, "pending")):
            self.assertEqual(self.state(run_(conclusion=conclusion)), want, conclusion)
        self.assertEqual(self.state(run_(status="IN_PROGRESS", conclusion=None)), "pending")

    def test_nothing_registered_and_another_name_or_app_are_missing(self):
        self.assertEqual(self.state(), "missing")
        self.assertEqual(self.state(run_("other")), "missing")
        self.assertEqual(self.state(run_(app=2), app=1), "missing")

    def test_only_the_newest_suite_of_a_workflow_counts(self):
        cancelled = run_(conclusion="CANCELLED")
        self.assertEqual(self.state(cancelled, run_(suite=2)), "green")
        self.assertEqual(self.state(run_(suite=2), cancelled), "green")
        self.assertEqual(self.state(run_(), run_(conclusion="FAILURE", suite=2)), "red")
        self.assertEqual(self.state(run_(), run_(conclusion="SKIPPED", suite=2)), "skipped")
        self.assertEqual(self.state(run_(), run_(status="QUEUED", suite=2)), "pending")

    def test_every_job_of_a_name_in_one_suite_counts(self):
        for runs in ((run_(conclusion="FAILURE"), run_()), (run_(), run_(conclusion="FAILURE"))):
            self.assertEqual(self.state(*runs), "red")

    def test_runs_of_different_workflows_or_events_with_one_name_all_count(self):
        self.assertEqual(self.state(run_(conclusion="FAILURE"), run_(workflow=2, suite=2)), "red")
        self.assertEqual(self.state(run_(conclusion="FAILURE", event="push"), run_(suite=2)), "red")
        self.assertEqual(self.state(run_(conclusion="SKIPPED"), run_(workflow=2, suite=2)), "skipped")

    def test_commit_statuses(self):
        got = check_states([("a", None), ("b", None), ("c", None)],
                           [status("a"), status("b", "PENDING"), status("c", "ERROR")])
        self.assertEqual([c.state for c in got], ["green", "pending", "red"])

    def test_the_required_checks_come_from_protection_and_rulesets(self):
        branch = {"protected": True, "protection": {"required_status_checks": {
            "enforcement_level": "non_admins", "checks": [{"context": "a", "app_id": None}], "contexts": ["a"]}}}
        rules = [{"type": "copilot_code_review"}, {"type": "required_status_checks", "parameters": {
            "required_status_checks": [{"context": "b", "integration_id": 7}]}}]
        self.assertEqual(required_names(branch, rules), (("a", None), ("b", 7)))
        self.assertEqual(required_names({"protected": False}, []), ())
        with self.assertRaises(ReadFailed):
            required_names({"protected": True}, [])


PAGE = {"hasNextPage": False, "endCursor": None}


def nodes(*items):
    return {"pageInfo": PAGE, "nodes": list(items)}


def pull_node(number=7, **kw):
    return {**dict(number=number, state="OPEN", title="T", body="B", baseRefOid="b" * 40, headRefName="queue/issue-1", headRefOid=SHA, baseRefName="main",
                   isCrossRepository=False, isInMergeQueue=False, mergeable="MERGEABLE", isDraft=False,
                   autoMergeRequest=None, latestOpinionatedReviews=nodes()), **kw}


class DeferredChecksTest(unittest.TestCase):
    """A pull request of a repo whose CI cancels superseded runs, defers some required jobs to the merge group and
    merges through a merge queue."""

    def test_it_reads_as_passed_and_enters_the_merge_queue(self):
        gh = Gh()
        gh.merge_queue = {"id": "q"}
        gh.required = [{"context": n} for n in ("lint", "test", "sandbox", "smoke")]
        gh.rollup = {"contexts": nodes(
            run_("lint", "CANCELLED"), run_("lint", suite=2),
            run_("test", "CANCELLED"), run_("test", suite=2),
            run_("sandbox", "SKIPPED"),
            run_("sandbox", "SKIPPED", suite=2),
            run_("smoke", "SKIPPED", suite=2))}
        pull = GhReader("gh", gh).pulls("o/r", [Want("k", 7, "queue/issue-1")])["k"]
        self.assertEqual([c.state for c in pull.checks], ["green", "skipped", "skipped", "green"])
        entry = Entry("r", (1,), "owner", 0.0, "x", 1, stage="merging", verdict=Verdict("h", SHA, "x", True))
        action = decide(entry, Facts(0.0, text="x", pull=pull), Room(), Limits())
        self.assertEqual((action.kind, action.sha), ("merge", SHA))
        without = decide(entry, Facts(0.0, text="x", pull=replace(pull, merge_queue=False, behind=False)), Room(),
                         Limits())
        self.assertEqual(without.kind, "needs-lead")


class Gh:
    """Answers `gh api` by what is asked and records every argv."""

    def __init__(self):
        self.argv: list[list[str]] = []
        self.pulls = [pull_node()]
        self.rollup = {"contexts": nodes(run_())}
        self.required = [{"context": "build"}]
        self.fail = ""
        self.merge_queue = None

    def __call__(self, argv):
        self.argv.append(argv)
        what = argv[2:]
        if self.fail and self.fail in " ".join(what):
            raise ReadFailed("gh api failed")
        if what[0] != "graphql":
            path = what[0]
            if "/rules/" in path:
                return "[]"
            if "/branches/" in path:
                return json.dumps({"protected": True, "protection": {"required_status_checks": {
                    "enforcement_level": "everyone", "checks": self.required}}})
            if "/compare/" in path:
                return '{"behind_by": 2}'
            return '[{"ref": "refs/heads/queue/issue-10"}]'
        query = what[-1]
        repo: dict = {}
        for alias, number in re.findall(r"(i\d+):issue\(number:(\d+)\)", query):
            closers = nodes({"number": 9, "state": "OPEN"})
            repo[alias] = {"number": int(number), "title": "T", "body": "B", "state": "OPEN",
                           "closedByPullRequestsReferences": closers, "blockedBy": nodes(
                               {"number": 3, "state": "CLOSED", "repository": {"nameWithOwner": "o/other"},
                                "closedByPullRequestsReferences": nodes({"number": 4, "state": "MERGED"})})}
        for alias in re.findall(r"(p\d+):pullRequests\(", query):
            repo[alias] = {"nodes": self.pulls}
        for alias in re.findall(r"(p\d+):pullRequest\(", query):
            repo[alias] = self.pulls[0]
        if "{pullRequests(" in query:
            repo["pullRequests"] = {"nodes": self.pulls}
        if "mergeQueue(" in query:
            repo["mergeQueue"] = self.merge_queue
        if "object(" in query:
            repo["object"] = {"statusCheckRollup": self.rollup}
        return json.dumps({"data": {"repository": repo}})


class RefusalTest(unittest.TestCase):
    """What `gh api` printed, as `run_gh` reads it."""

    def run_(self, out, err):
        done = subprocess.CompletedProcess([], 1, out.encode(), err.encode())
        with mock.patch("subprocess.run", return_value=done), self.assertRaises(StileError) as caught:
            run_gh(["gh", "api", "x"])
        return caught.exception.kind, str(caught.exception)

    def test_a_refusal_is_said_with_githubs_message(self):
        rest = json.dumps({"message": "Validation Failed", "errors": [{"message": "No commits between a and b"}],
                           "status": "422"})
        self.assertEqual(self.run_(rest, "gh: Validation Failed (HTTP 422)"),
                         ("refused", "GitHub refused: Validation Failed; No commits between a and b (HTTP 422)"))
        graphql = json.dumps({"data": {"enqueuePullRequest": None},
                              "errors": [{"type": "UNPROCESSABLE", "message": "Head branch was modified"}]})
        self.assertEqual(self.run_(graphql, "gh: Head branch was modified"),
                         ("refused", "GitHub refused: Head branch was modified"))
        self.assertEqual(self.run_("", "gh: Resource not accessible (HTTP 403)")[0], "refused")

    def test_no_answer_and_a_server_error_stay_unreachable(self):
        for out, err in (("", "error connecting to api.github.com"), ('{"message":"Server Error"}', "gh: (HTTP 502)")):
            self.assertEqual(self.run_(out, err)[0], "unreachable", err)


class ReaderTest(unittest.TestCase):
    def setUp(self):
        self.gh = Gh()
        self.reader = GhReader("gh", self.gh)

    def pull(self, number=None, past=0):
        return self.reader.pulls("o/r", [Want("k", number, "queue/issue-1", past)])["k"]

    def test_issues_are_read_in_one_query_with_their_blockers(self):
        got = self.reader.issues("o/r", [1, 2, 1])
        self.assertEqual(len(self.gh.argv), 1)
        one = got[1]
        self.assertEqual((one.title, one.open, one.merged, one.open_pulls), ("T", True, False, (9,)))
        self.assertEqual([(b.ref, b.open, b.merged) for b in one.blockers], [("o/other#3", False, True)])

    def test_a_pull_request_with_its_required_checks(self):
        got = self.pull()
        self.assertEqual((got.number, got.head, got.state, got.conflicting, got.behind, got.in_queue, got.merge_queue),
                         (7, SHA, "open", False, True, False, False))
        self.assertEqual(got.checks, (Check("build", "green"),))
        self.assertEqual((got.title, got.body, got.base_sha), ("T", "B", "b" * 40))
        self.assertEqual(self.pull(number=7).number, 7)

    def test_no_checks_registered_is_missing_and_none_configured_is_empty(self):
        self.gh.rollup = None
        self.assertEqual(self.pull().checks, (Check("build", "missing"),))
        self.gh.required = []
        self.assertEqual(self.pull().checks, ())

    def test_a_fork_or_an_old_closed_pull_request_is_not_the_queues(self):
        self.gh.pulls = [pull_node(isCrossRepository=True)]
        self.assertIsNone(self.pull())
        self.gh.pulls = [pull_node(state="MERGED")]
        self.assertEqual(self.pull().state, "merged")
        self.assertIsNone(self.pull(past=7))  # it was there when the issue was queued
        self.assertEqual(self.reader.last_pull("o/r", "queue/issue-1"), 7)
        self.gh.pulls = []
        self.assertEqual(self.reader.last_pull("o/r", "queue/issue-1"), 0)

    def test_the_base_draft_auto_merge_and_who_requests_changes(self):
        def review(login, kind="User", state="CHANGES_REQUESTED"):
            return {"state": state, "author": {"__typename": kind, "login": login}}

        self.gh.pulls = [pull_node(baseRefName="release", isDraft=True, autoMergeRequest={"enabledAt": "x"},
                                   latestOpinionatedReviews=nodes(review("zed"), review("bot", "Bot"),
                                                                  review("ann", state="APPROVED")))]
        got = self.pull()
        self.assertEqual((got.base, got.draft, got.auto, got.objectors), ("release", True, True, ("zed",)))

    def test_a_failed_or_short_answer_is_an_error(self):
        for fail in ("graphql", "/rules/", "/branches/", "/compare/"):
            self.gh.fail = fail
            with self.assertRaises(ReadFailed, msg=fail):
                self.pull()
        self.gh.fail = ""
        self.gh.rollup = {"contexts": {"pageInfo": {"hasNextPage": True, "endCursor": "c"}, "nodes": []}}
        with self.assertRaises(ReadFailed):
            self.pull()
        for answer in ('{"data":{"repository":null}}', '{"errors":[1]}', "nonsense", '{"data":{"repository":{}}}'):
            with self.assertRaises(ReadFailed, msg=answer):
                GhReader("gh", lambda argv: answer).issues("o/r", [1])

    def test_an_exact_branch_name(self):
        self.assertFalse(self.reader.branch_exists("o/r", "queue/issue-1"))
        self.assertTrue(self.reader.branch_exists("o/r", "queue/issue-10"))

    def test_it_only_reads(self):
        self.reader.issues("o/r", [1])
        self.pull()
        self.reader.branch_exists("o/r", "b")
        for argv in self.gh.argv:
            self.assertEqual(argv[:2], ["gh", "api"])
            if argv[2] == "graphql":
                self.assertEqual(argv[3], "-f")
                self.assertTrue(argv[4].startswith("query=query{"), argv[4])
            else:
                self.assertEqual(len(argv), 3, argv)  # a plain GET


if __name__ == "__main__":
    unittest.main()
