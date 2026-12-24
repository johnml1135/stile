"""The queue's GitHub reader (stile/queue_github.py), with gh faked. It only reads, and a short answer is an error."""
import json
import re
import unittest

from stile.queue_github import GhReader, ReadFailed, Want, check_states, required_names
from stile.queue_rules import Check

SHA = "a" * 40


def run_(name="build", conclusion="SUCCESS", status="COMPLETED", app=1):
    return {"__typename": "CheckRun", "name": name, "status": status, "conclusion": conclusion,
            "checkSuite": {"app": {"databaseId": app}}}


def status(context="ci", state="SUCCESS"):
    return {"__typename": "StatusContext", "context": context, "state": state}


class ChecksTest(unittest.TestCase):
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

    def test_of_several_runs_the_worst_counts(self):
        self.assertEqual(self.state(run_(), run_(conclusion="SKIPPED")), "skipped")
        self.assertEqual(self.state(run_(), run_(status="QUEUED")), "pending")
        self.assertEqual(self.state(run_(status="QUEUED"), run_(conclusion="FAILURE")), "red")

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
    return {**dict(number=number, state="OPEN", createdAt="2026-01-02T00:00:00Z", headRefName="queue/issue-1",
                   headRefOid=SHA, baseRefName="main", isCrossRepository=False, isInMergeQueue=False,
                   mergeable="MERGEABLE"), **kw}


class Gh:
    """Answers `gh api` by what is asked and records every argv."""

    def __init__(self):
        self.argv: list[list[str]] = []
        self.pulls = [pull_node()]
        self.rollup = {"contexts": nodes(run_())}
        self.required = [{"context": "build"}]
        self.fail = ""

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
        if "mergeQueue(" in query:
            repo["mergeQueue"] = None
        if "object(" in query:
            repo["object"] = {"statusCheckRollup": self.rollup}
        return json.dumps({"data": {"repository": repo}})


class ReaderTest(unittest.TestCase):
    def setUp(self):
        self.gh = Gh()
        self.reader = GhReader("gh", self.gh)

    def pull(self, number=None, since=0.0):
        return self.reader.pulls("o/r", [Want("k", number, "queue/issue-1", since)])["k"]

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
        self.assertIsNone(self.pull(since=4e9))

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
