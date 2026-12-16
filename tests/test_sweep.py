"""stile worktree sweep and the hourly cleanup: only a finished, idle worktree goes, through the one remover; no network, fake gh."""
import argparse
import dataclasses
import datetime
import json
import os
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from stile import autoclean, doctor_hosts, install, sweep, trim, worktree_state, worktrees
from stile.errors import Refused, Usage
from stile.machine import DiskFact, FollowMain
from tests.fixtures import GIT, git, machine_from_raw, min_raw, posix_only, two_clones

NOW_SHIFT = 24 * 3600  # "now" is a day on, so everything just written is idle


def iso(t: float) -> str:
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@posix_only
class SweepTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.win, self.wsl, m = two_clones(self.tmp.name, self)
        self.m = self.with_repo(m, merge="pr")
        self.state = os.path.join(self.tmp.name, "state")
        self.proc = os.path.join(self.tmp.name, "proc")
        os.makedirs(self.proc)
        self.now = time.time() + NOW_SHIFT
        self.prs: list[dict] | None = []
        self.gh_calls = 0
        self.head_calls: list[str] = []
        self.listed: list[dict] | None = None  # what the whole-repo call answers; None: all of self.prs
        # a gh call outside the one list the sweep makes is a bug: the removal reuses that list
        guard = mock.patch.object(worktree_state, "_gh_run", side_effect=AssertionError("a second gh call"))
        guard.start()
        self.addCleanup(guard.stop)

    def with_repo(self, m, **kw):
        return dataclasses.replace(m, repos=(dataclasses.replace(m.repos[0], **kw),))

    def set_repo(self, **kw):
        self.m = self.with_repo(self.m, **kw)

    def gh(self, repo, clone, since, head=None):
        self.gh_calls += 1
        if head is not None:
            self.head_calls.append(head)
            return [x for x in self.prs if x["headRefName"] == head and x not in self.listed]
        return self.listed if self.listed is not None else self.prs

    # ---- scenario builders

    def feature(self, name="feat", *, push=True) -> str:
        """A worktree on a new branch holding one commit of its own, pushed. Returns its path."""
        r = worktrees.new_worktree(self.m, "wsl", "r", name, start=None, path=None, detach=None)
        Path(r.path, f"{name.replace('/', '-')}.txt").write_text(name + "\n")
        git("add", ".", cwd=r.path)
        git("commit", "-m", name, cwd=r.path)
        if push:
            git("push", "origin", name, cwd=r.path)
        return r.path

    def head(self, wt: str) -> str:
        return git("rev-parse", "HEAD", cwd=wt)

    def merged_pr(self, wt: str, branch: str, number: int = 7, *, days_ago: float = 1, oid: str | None = None) -> dict:
        row = {"headRefName": branch, "headRefOid": oid or self.head(wt), "mergedAt": iso(self.now - days_ago * 86400),
               "number": number, "baseRefName": "main", "isCrossRepository": False}
        self.prs.append(row)
        return row

    def squash_into_main(self, branch: str):
        git("merge", "--squash", branch, cwd=self.wsl)
        git("commit", "-m", f"squash {branch}", cwd=self.wsl)
        git("push", "origin", "main", cwd=self.wsl)

    def run_sweep(self, *, apply=False, repo=None, **kw):
        kw.setdefault("now", self.now)
        return sweep.sweep(self.m, "wsl", repo=repo, apply=apply, state=self.state, proc_root=self.proc, gh=self.gh, **kw)

    def one(self, out, wt):
        (row,) = [x for x in out["worktrees"] if x["path"] == wt]
        return row

    def branches(self) -> set[str]:
        return set(git("for-each-ref", "--format=%(refname:short)", "refs/heads", cwd=self.wsl).split())

    def fake_proc(self, pid, **links):
        d = os.path.join(self.proc, pid)
        os.makedirs(os.path.join(d, "fd"), exist_ok=True)
        for name, target in links.items():
            os.symlink(target, os.path.join(d, name))

    def assert_kept(self, wt, branch, code=None, why=""):
        out = self.run_sweep(apply=True)
        row = self.one(out, wt)
        self.assertEqual(row["status"], "kept", row)
        if code:
            self.assertTrue(row["code"].startswith(code), row)
        self.assertIn(why, row["reason"])
        self.assertTrue(os.path.isdir(wt))
        self.assertIn(branch, self.branches())
        return row

    # ---- pull request repos: finished

    def test_a_merged_idle_worktree_is_reported_by_a_dry_run_and_removed_with_its_branch_by_apply(self):
        wt = self.feature()
        self.squash_into_main("feat")
        self.merged_pr(wt, "feat")
        dry = self.run_sweep()
        row = self.one(dry, wt)
        self.assertEqual((row["status"], row["pr"], row["branch"]), ("remove", 7, "feat"))
        self.assertTrue(os.path.isdir(wt))
        self.assertIn("feat", self.branches())
        self.assertFalse(os.path.exists(os.path.join(self.state, "worktree", autoclean.LOG_FILE)))  # a dry run records nothing
        out = self.run_sweep(apply=True)
        self.assertEqual(self.one(out, wt)["status"], "removed")
        self.assertFalse(os.path.exists(wt))
        self.assertNotIn("feat", self.branches())
        self.assertEqual(out["errors"], [])

    def test_one_gh_call_per_repo_serves_every_worktree(self):
        a, b = self.feature("a"), self.feature("b")
        self.squash_into_main("a")
        self.squash_into_main("b")
        self.merged_pr(a, "a", 1)
        self.merged_pr(b, "b", 2)
        out = self.run_sweep(apply=True)
        self.assertEqual([x["status"] for x in out["worktrees"]], ["removed", "removed"])
        self.assertEqual(self.gh_calls, 1)

    def test_extra_commits_after_the_merge_keep_the_worktree(self):
        wt = self.feature()
        self.merged_pr(wt, "feat")
        self.squash_into_main("feat")
        Path(wt, "more.txt").write_text("x\n")
        git("add", ".", cwd=wt)
        git("commit", "-m", "more", cwd=wt)
        git("push", "origin", "feat", cwd=wt)
        self.assert_kept(wt, "feat", "not-finished", "extra commits")

    def test_a_branch_name_reused_for_a_new_pull_request_keeps_the_worktree(self):
        old = self.feature("feat")
        self.merged_pr(old, "feat", 7)  # the first PR from `feat` merged at this commit
        git("reset", "--hard", "main", cwd=old)  # the same branch name starts again
        Path(old, "second.txt").write_text("2\n")
        git("add", ".", cwd=old)
        git("commit", "-m", "second", cwd=old)
        git("push", "-f", "origin", "feat", cwd=old)
        self.assert_kept(old, "feat", "not-finished", "branch name was reused")

    def test_a_closed_unmerged_pull_request_never_counts(self):
        wt = self.feature()
        self.prs.append({"headRefName": "feat", "headRefOid": self.head(wt), "mergedAt": None, "number": 9,
                         "baseRefName": "main", "isCrossRepository": False})  # what a closed PR looks like if gh returned it
        self.assert_kept(wt, "feat", "not-finished", "no pull request")

    def test_no_pull_request_at_all_keeps_it(self):
        wt = self.feature()
        self.assert_kept(wt, "feat", "not-finished")

    def test_a_pull_request_merged_before_the_window_keeps_it(self):
        wt = self.feature()
        self.merged_pr(wt, "feat", days_ago=8)
        self.assert_kept(wt, "feat", "not-finished", "last 7 days")

    def test_a_pull_request_from_a_fork_with_the_same_branch_name_does_not_count(self):
        wt = self.feature()
        row = self.merged_pr(wt, "feat")
        row["isCrossRepository"] = True
        self.assert_kept(wt, "feat", "not-finished")

    def test_a_busy_repo_whose_list_was_cut_off_asks_about_the_branch_singly(self):
        wt = self.feature()
        self.squash_into_main("feat")
        row = self.merged_pr(wt, "feat")
        filler = {"headRefName": "other", "headRefOid": "0" * 40, "mergedAt": row["mergedAt"], "number": 1}
        self.prs.append(filler)
        self.listed = [filler]  # the list stopped at the limit before reaching feat
        with mock.patch.object(sweep, "GH_LIMIT", 1):
            out = self.run_sweep(apply=True)
        self.assertEqual(self.one(out, wt)["status"], "removed")
        self.assertEqual(self.head_calls, ["feat"])
        self.assertEqual(self.gh_calls, 2)

    def test_an_uncut_list_never_asks_about_a_branch(self):
        wt = self.feature()
        self.run_sweep()
        self.assertEqual((self.head_calls, self.gh_calls), ([], 1))
        self.assertTrue(os.path.isdir(wt))

    # ---- every other keep rule

    def merged(self, name="feat"):
        wt = self.feature(name)
        self.squash_into_main(name)
        self.merged_pr(wt, name)
        return wt

    def test_a_repo_that_opts_out_is_never_swept(self):
        wt = self.merged()
        self.set_repo(auto_remove=False)
        row = self.assert_kept(wt, "feat", "opted-out", "auto_remove = false")
        self.assertEqual(self.gh_calls, 0)  # not even looked at
        self.assertEqual(row["status"], "kept")

    def test_a_busy_worktree_is_kept(self):
        wt = self.merged()
        self.fake_proc("4242", cwd=wt)
        self.assert_kept(wt, "feat", "busy", "4242")

    def test_an_open_file_keeps_it(self):
        wt = self.merged()
        os.makedirs(os.path.join(self.proc, "4243", "fd"))
        os.symlink(os.path.join(wt, "feat.txt"), os.path.join(self.proc, "4243", "fd", "5"))
        self.assert_kept(wt, "feat", "busy", "open")

    def test_a_dirty_worktree_is_kept(self):
        wt = self.merged()
        Path(wt, "feat.txt").write_text("changed\n")
        self.assert_kept(wt, "feat", "blocked:dirty")

    def test_an_untracked_file_is_kept(self):
        wt = self.merged()
        Path(wt, "notes.txt").write_text("mine\n")
        self.assert_kept(wt, "feat", "blocked:dirty")
        self.assertEqual(Path(wt, "notes.txt").read_text(), "mine\n")

    def test_a_keep_marker_keeps_it(self):
        wt = self.merged()
        Path(wt, ".stile-keep").write_text("")
        self.assert_kept(wt, "feat", "blocked:keep")

    def test_the_seed_worktree_is_kept(self):
        wt = self.merged("seedwt")
        repo = dataclasses.replace(self.m.repos[0], follow_main=FollowMain(worktree="seedwt", command=("x",)))
        self.m = dataclasses.replace(self.m, repos=(repo,))
        self.assert_kept(wt, "seedwt", "blocked:keep", "seed")

    def test_a_locked_worktree_is_kept(self):
        wt = self.merged()
        git("worktree", "lock", "--reason", "mine", wt, cwd=self.wsl)
        self.assert_kept(wt, "feat", "locked")

    def test_a_worktree_not_idle_for_two_hours_is_kept(self):
        wt = self.merged()
        out = sweep.sweep(self.m, "wsl", apply=True, state=self.state, proc_root=self.proc, gh=self.gh, now=time.time() + 3600)
        row = self.one(out, wt)
        self.assertEqual((row["status"], row["code"]), ("kept", "not-idle"))
        self.assertTrue(os.path.isdir(wt))

    def test_the_root_clone_is_never_a_candidate(self):
        out = self.run_sweep(apply=True)
        self.assertEqual(out["worktrees"], [])
        self.assertTrue(os.path.isdir(os.path.join(self.wsl, ".git")))

    def test_the_other_placements_branch_is_kept(self):
        wt = self.merged("windows/thing")
        self.assert_kept(wt, "windows/thing", "other-placement")

    def test_a_detached_worktree_is_kept(self):
        r = worktrees.new_worktree(self.m, "wsl", "r", None, start="main", path=None, detach=None, mode="detached")
        out = self.run_sweep(apply=True)
        self.assertEqual(self.one(out, r.path)["code"], "detached")
        self.assertTrue(os.path.isdir(r.path))

    def test_a_repo_merged_on_the_other_placement_is_not_swept(self):
        self.set_repo(merge="windows")
        wt = self.feature()
        self.assert_kept(wt, "feat", "main-elsewhere")

    def test_gh_failing_keeps_everything_reports_an_error_and_stamps_no_success(self):
        wt = self.merged()
        self.prs = None
        out = self.run_sweep(apply=True)
        self.assertEqual(self.one(out, wt)["code"], "not-looked-at")
        self.assertEqual(len(out["errors"]), 1)
        self.assertTrue(os.path.isdir(wt))
        state = json.loads(Path(self.state, "worktree", autoclean.STATE_FILE).read_text()) if os.path.exists(
            os.path.join(self.state, "worktree", autoclean.STATE_FILE)) else {}
        self.assertNotIn("sweep", state.get("last_success", {}))

    def test_windows_is_refused(self):
        with self.assertRaises(Refused):
            sweep.sweep(self.m, "windows", state=self.state)

    def test_an_unknown_repo_is_a_usage_error(self):
        with self.assertRaises(Usage):
            self.run_sweep(repo="nope")

    # ---- direct and wsl repos

    def test_a_direct_repo_removes_a_worktree_whose_head_reached_origin_main_after_a_fetch(self):
        self.set_repo(merge="direct")
        wt = self.feature(push=False)
        git("push", "origin", "HEAD:main", cwd=wt)  # origin/main moves; the clone's own origin/main is stale until the sweep fetches
        out = self.run_sweep(apply=True)
        row = self.one(out, wt)
        self.assertEqual((row["status"], row["pr"]), ("removed", None), row)
        self.assertEqual(self.gh_calls, 0)
        self.assertFalse(os.path.exists(wt))
        self.assertNotIn("feat", self.branches())

    def test_a_fresh_worktree_at_origin_main_with_no_commits_is_kept(self):
        self.set_repo(merge="direct")
        r = worktrees.new_worktree(self.m, "wsl", "r", "planned", start=None, path=None, detach=None)
        self.assert_kept(r.path, "planned", "no-commits-yet", "no commits yet")

    def test_one_worktree_failing_unexpectedly_is_kept_and_the_run_goes_on(self):
        a, b = self.merged("a"), self.merged("b")
        real = worktree_state.survey

        def flaky(m, p, path, **kw):
            if path == a:
                raise RuntimeError("boom")
            return real(m, p, path, **kw)
        with mock.patch.object(worktree_state, "survey", flaky):
            out = self.run_sweep(apply=True)
        self.assertEqual((self.one(out, a)["status"], self.one(out, b)["status"]), ("kept", "removed"))
        self.assertIn("error RuntimeError: boom", self.one(out, a)["reason"])
        self.assertEqual(len(out["errors"]), 1)

    def test_a_repo_failing_unexpectedly_does_not_stop_the_next(self):
        wt = self.merged()
        with mock.patch.object(sweep, "_sweep_repo", side_effect=RuntimeError("boom")):
            out = self.run_sweep(apply=True)
        self.assertIn("boom", out["errors"][0])
        self.assertTrue(os.path.isdir(wt))

    def test_each_removal_is_logged_before_the_run_ends(self):
        a, b = self.merged("a"), self.merged("b")
        seen = []
        real = autoclean.log_entry

        def spy(state, step, entry, **kw):
            seen.append(Path(state, "worktree", autoclean.LOG_FILE).exists() and len(Path(state, "worktree", autoclean.LOG_FILE).read_text().splitlines()))
            real(state, step, entry, **kw)
        with mock.patch.object(autoclean, "log_entry", spy):
            self.run_sweep(apply=True)
        self.assertEqual(seen, [False, 1])  # the second record is written while the first is already on disk
        self.assertEqual(len(Path(self.state, "worktree", autoclean.LOG_FILE).read_text().splitlines()), 2)

    def test_a_wsl_merge_repo_is_swept_like_a_direct_one(self):
        self.set_repo(merge="wsl")
        wt = self.feature(push=False)
        git("push", "origin", "HEAD:main", cwd=wt)
        self.assertEqual(self.one(self.run_sweep(apply=True), wt)["status"], "removed")

    def test_a_direct_repo_keeps_a_worktree_with_a_commit_not_on_origin_main(self):
        self.set_repo(merge="direct")
        wt = self.feature(push=True)
        self.assert_kept(wt, "feat", "not-finished", "not in origin/main")

    def test_a_direct_repo_keeps_extra_commits_made_after_the_push_to_main(self):
        self.set_repo(merge="direct")
        wt = self.feature(push=False)
        git("push", "origin", "HEAD:main", cwd=wt)
        Path(wt, "late.txt").write_text("x\n")
        git("add", ".", cwd=wt)
        git("commit", "-m", "late", cwd=wt)
        self.assert_kept(wt, "feat", "not-finished")

    def test_a_failed_fetch_is_an_error_and_keeps_everything(self):
        self.set_repo(merge="direct")
        wt = self.feature(push=False)
        git("push", "origin", "HEAD:main", cwd=wt)
        boom = mock.Mock(side_effect=Refused("no network"))
        out = self.run_sweep(apply=True, fetch=boom)
        self.assertEqual(self.one(out, wt)["code"], "not-looked-at")
        self.assertIn("no network", out["errors"][0])
        self.assertTrue(os.path.isdir(wt))

    # ---- what a run leaves behind

    def test_apply_logs_each_removal_counts_it_and_stamps_the_success(self):
        os.makedirs(os.path.join(self.state, "metrics", "textfile"))
        wt = self.merged()
        self.run_sweep(apply=True)
        log = [json.loads(x) for x in Path(self.state, "worktree", autoclean.LOG_FILE).read_text().splitlines()]
        self.assertEqual([(x["step"], x["repo"], x["path"], x["branch"], x["pr"]) for x in log], [("sweep", "r", wt, "feat", 7)])
        self.assertGreater(log[0]["bytes"], 0)
        doc = json.loads(Path(self.state, "worktree", autoclean.STATE_FILE).read_text())
        self.assertEqual((doc["swept"], doc["last_success"]["sweep"]), ({"r": 1}, int(self.now)))
        prom = Path(self.state, "metrics", "textfile", autoclean.METRICS + ".prom").read_text()
        self.assertIn('stile_worktree_swept_total{repo="r"} 1', prom)
        self.assertIn(f'stile_worktree_auto_last_success_timestamp_seconds{{step="sweep"}} {int(self.now)}', prom)

    def test_the_command_prints_a_summary_per_repo_and_names_the_reasons(self):
        a, b = self.merged("a"), self.feature("b")
        out = self.run_sweep()
        lines = sweep.summary(out["worktrees"], False)
        self.assertEqual(lines, ["r: would remove 1 of 2; kept: 1 not-finished"])
        self.assertTrue(os.path.isdir(a) and os.path.isdir(b))

    def test_the_command_exits_non_zero_when_a_repo_could_not_be_looked_at(self):
        self.merged()
        self.prs = None
        args = argparse.Namespace(repo=None, apply=True)
        with mock.patch.object(sweep, "gh_merged", lambda exe, *a, **k: self.gh(*a, **k)), \
                mock.patch.dict(os.environ, {"HOME": self.tmp.name}), mock.patch("stile.sweep.time.time", return_value=self.now):
            payload = sweep.cmd_sweep(self.m, "wsl", args)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["_exit"], Refused.exit_code)
        self.assertIn("error:", payload["text"])


@posix_only
class GhCallTest(unittest.TestCase):
    """The real gh wrapper against a fake `gh` program: the command it runs, and what a failure means."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.bin = os.path.join(self.tmp.name, "bin")
        os.makedirs(self.bin)
        self.log = os.path.join(self.tmp.name, "args")
        patch = mock.patch.dict(os.environ, {"PATH": self.bin + os.pathsep + os.environ["PATH"]})
        patch.start()
        self.addCleanup(patch.stop)
        self.repo = machine_from_raw(min_raw()).repos[0]

    def fake_gh(self, body: str, code: int = 0):
        path = os.path.join(self.bin, "gh")
        Path(path).write_text(f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> '{self.log}'\n{body}\nexit {code}\n")
        os.chmod(path, 0o755)

    def gh(self, *a, **k):
        return sweep.gh_merged(os.path.join(self.bin, "gh"), self.repo, self.tmp.name, *a, **k)

    def test_one_search_for_recent_merged_pull_requests(self):
        self.fake_gh("""echo '[{"headRefName":"x","headRefOid":"abc","mergedAt":"2026-12-15T00:00:00Z","number":3}]'""")
        rows = self.gh(time.mktime((2026, 12, 9, 0, 0, 0, 0, 0, 0)))
        self.assertEqual(rows[0]["number"], 3)
        (call,) = Path(self.log).read_text().splitlines()
        self.assertTrue(call.startswith("pr list -R example/r --state merged --search merged:>=2026-12-0"), call)
        self.assertIn("--limit 100", call)
        self.assertIn("headRefName,headRefOid,mergedAt,number", call)

    def test_a_branch_query_adds_head(self):
        self.fake_gh("echo '[]'")
        self.assertEqual(self.gh(time.time(), head="feat"), [])
        self.assertIn("--head feat", Path(self.log).read_text())

    def test_a_failing_gh_says_its_exit_code_and_first_stderr_line_without_a_token(self):
        self.fake_gh("echo 'HTTP 401: bad token ghp_abcDEF123456 for api' >&2; echo second >&2", code=4)
        with self.assertRaises(Refused) as cm:
            self.gh(time.time())
        msg = str(cm.exception)
        self.assertIn("gh exited 4: HTTP 401", msg)
        self.assertNotIn("ghp_abcDEF123456", msg)
        self.assertNotIn("second", msg)

    def test_a_gh_that_cannot_start_says_so_with_the_path(self):
        with mock.patch.dict(os.environ, {"PATH": "/the/unit/path"}), self.assertRaises(Refused) as cm:
            sweep.gh_merged(os.path.join(self.tmp.name, "no-gh"), self.repo, self.tmp.name, time.time())
        self.assertIn("gh could not be run", str(cm.exception))
        self.assertIn("PATH=/the/unit/path", str(cm.exception))

    def test_a_non_github_origin_is_named(self):
        with self.assertRaises(Refused) as cm:
            sweep.gh_merged("gh", dataclasses.replace(self.repo, origin="/srv/git/r.git"), self.tmp.name, time.time())
        self.assertIn("not a GitHub remote", str(cm.exception))


class GhPresenceDoctorTest(unittest.TestCase):
    """D-M2 warns, naming the machine.toml key, when the configured gh is missing and a repo merges by pull request."""

    def machine(self, merge, gh):
        raw = min_raw()
        raw["repos"][0]["merge"] = merge
        raw["placements"]["wsl"]["gh"] = gh
        return machine_from_raw(raw)

    def run_dm2(self, m):
        from stile import doctor
        return [r for r in doctor.check_dm2(m, "wsl", mock.Mock(which=lambda n: None)) if r.detail.get("tool") == "gh"]

    def test_missing_gh_with_a_pr_repo_warns_and_names_the_key(self):
        (r,) = self.run_dm2(self.machine("pr", "/nonexistent/gh"))
        self.assertEqual(r.status, "warn")
        self.assertIn("placements.wsl.gh", r.summary)
        self.assertIn("/nonexistent/gh", r.summary)

    def test_no_pr_repo_or_a_real_gh_is_silent(self):
        self.assertEqual(self.run_dm2(self.machine("direct", "/nonexistent/gh")), [])
        if os.name == "posix":  # the wsl placement takes only a posix path, and a Windows host has no executable at one
            self.assertEqual(self.run_dm2(self.machine("pr", sys.executable)), [])


class MachineKeyTest(unittest.TestCase):
    def raw(self, **extra):
        raw = min_raw()
        raw["repos"][0].update(extra)
        return raw

    def test_auto_remove_defaults_to_true_and_can_be_turned_off(self):
        self.assertTrue(machine_from_raw(self.raw()).repos[0].auto_remove)
        self.assertFalse(machine_from_raw(self.raw(auto_remove=False)).repos[0].auto_remove)

    def test_auto_remove_must_be_a_boolean(self):
        with self.assertRaises(Exception) as cm:
            machine_from_raw(self.raw(auto_remove="no"))
        self.assertIn("auto_remove", str(cm.exception))


@posix_only
class TrimAutoTest(unittest.TestCase):
    DECLARED = ("rust/target/*/incremental",)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        _win, self.wsl, m = two_clones(self.tmp.name, self)
        repo = dataclasses.replace(m.repos[0], trim=self.DECLARED)
        self.m = dataclasses.replace(m, repos=(repo,))
        self.state = os.path.join(self.tmp.name, "state")
        self.proc = os.path.join(self.tmp.name, "proc")
        os.makedirs(self.proc)
        Path(self.wsl, ".git", "info", "exclude").write_text("*.bin\n")

    def worktree(self):
        r = worktrees.new_worktree(self.m, "wsl", "r", "w", start=None, path=None, detach=None)
        inc = os.path.join(r.path, "rust", "target", "debug", "incremental", "c")
        os.makedirs(inc)
        Path(inc, "big.bin").write_bytes(b"x" * 10)
        return r.path

    def disks(self, free_gb):
        root = self.m.placements["wsl"].repos_root
        placement = dataclasses.replace(self.m.placements["wsl"], disks=(DiskFact("root", root, 75.0, 25.0),))
        self.m = dataclasses.replace(self.m, placements={**self.m.placements, "wsl": placement})
        return lambda path: free_gb

    def test_the_idle_limit_is_48_hours_with_room_and_one_hour_under_the_warn_level(self):
        self.assertEqual(trim.auto_idle_s(self.m, "wsl", self.disks(100.0)), 48 * 3600)
        self.assertEqual(trim.auto_idle_s(self.m, "wsl", self.disks(74.9)), 3600)
        self.assertEqual(trim.auto_idle_s(self.m, "wsl", self.disks(75.0)), 48 * 3600)  # at warn is not under it

    def test_an_unlisted_or_unreadable_disk_is_not_low(self):
        none = dataclasses.replace(self.m.placements["wsl"], disks=())
        bare = dataclasses.replace(self.m, placements={**self.m.placements, "wsl": none})
        self.assertEqual(trim.auto_idle_s(bare, "wsl", lambda path: 1.0), 48 * 3600)  # no [disks] entry holds the repos root
        read = self.disks(1.0)
        self.assertEqual(trim.auto_idle_s(self.m, "wsl", lambda path: None), 48 * 3600)
        self.assertEqual(trim.auto_idle_s(self.m, "wsl", read), 3600)

    def plan_apply(self, idle_s, ago_h):
        now = time.time() + ago_h * 3600
        (row,) = trim.plan(self.m, "wsl", paths=[], repo=None, idle_s=idle_s, proc_root=self.proc, state=self.state, now=now,
                           sizer=lambda p: (10, "apparent"))
        return trim.trim_worktree(self.m, "wsl", row, apply=True, state=self.state, proc_root=self.proc,
                                  admit_dir=os.path.join(self.state, "admit"), now=now)

    def test_a_worktree_idle_for_a_day_is_kept_by_the_48_hour_limit_and_trimmed_by_the_one_hour_limit(self):
        wt = self.worktree()
        row = self.plan_apply(48 * 3600, 24)
        self.assertEqual(row["status"], "skipped")
        self.assertIn("not idle", row["reason"])
        self.assertTrue(os.path.exists(os.path.join(wt, "rust/target/debug/incremental")))
        row = self.plan_apply(3600, 24)
        self.assertEqual(row["bytes_freed"], 10)
        self.assertFalse(os.path.exists(os.path.join(wt, "rust/target/debug/incremental")))

    def test_a_worktree_idle_for_49_hours_is_trimmed_at_the_48_hour_limit(self):
        wt = self.worktree()
        self.assertEqual(self.plan_apply(48 * 3600, 49)["bytes_freed"], 10)
        self.assertFalse(os.path.exists(os.path.join(wt, "rust/target/debug/incremental")))

    def test_the_trim_refusals_still_apply_in_auto_mode(self):
        wt = self.worktree()
        Path(wt, ".stile-keep").write_text("")
        row = self.plan_apply(3600, 24)
        self.assertEqual(row["status"], "skipped")
        self.assertTrue(os.path.exists(os.path.join(wt, "rust/target/debug/incremental")))

    def test_auto_takes_no_paths_and_no_idle_for(self):
        for kw in ({"paths": ["x"]}, {"idle_for": "2h"}):
            args = argparse.Namespace(**{"paths": [], "repo": None, "idle_for": "6h", "apply": False, "auto": True, **kw})
            with self.assertRaises(Usage):
                trim.cmd_trim(self.m, "wsl", args)

    def test_a_trim_run_is_recorded_per_folder_and_a_dry_run_records_nothing(self):
        self.worktree()
        row = self.plan_apply(3600, 24)
        autoclean.record_trim(self.m, "wsl", [row], state=self.state, apply=False, now=5000)
        self.assertFalse(os.path.exists(os.path.join(self.state, "worktree", autoclean.STATE_FILE)))
        autoclean.record_trim(self.m, "wsl", [row], state=self.state, apply=True, now=5000)
        doc = json.loads(Path(self.state, "worktree", autoclean.STATE_FILE).read_text())
        self.assertEqual((doc["trimmed_bytes"], doc["last_success"]), ({"r": 10}, {"trim": 5000}))
        (entry,) = [json.loads(x) for x in Path(self.state, "worktree", autoclean.LOG_FILE).read_text().splitlines()]
        self.assertEqual((entry["step"], entry["repo"], entry["bytes"]), ("trim", "r", 10))
        self.assertTrue(entry["path"].endswith("rust/target/debug/incremental"))


class DoctorAndUnitTest(unittest.TestCase):
    def test_staleness_warns_after_three_hours_or_with_no_record(self):
        now = 1_000_000.0
        fresh = json.dumps({"last_success": {"sweep": now - 600, "trim": now - 1200}})
        self.assertEqual(autoclean.staleness(fresh, now)[0], "ok")
        old = json.dumps({"last_success": {"sweep": now - 4 * 3600, "trim": now - 60}})
        status, text = autoclean.staleness(old, now)
        self.assertEqual(status, "warn")
        self.assertIn("sweep last succeeded 4.0 h ago", text)
        one = json.dumps({"last_success": {"sweep": now - 60}})
        self.assertIn("trim has never succeeded", autoclean.staleness(one, now)[1])
        self.assertEqual(autoclean.staleness(None, now)[0], "warn")
        self.assertEqual(autoclean.staleness("not json", now)[0], "warn")
        edge = json.dumps({"last_success": {"sweep": now - 3 * 3600, "trim": now - 3 * 3600}})
        self.assertEqual(autoclean.staleness(edge, now)[0], "ok")  # exactly 3 h is not over 3 h

    def test_doctor_has_the_check(self):
        self.assertIn(("D-L20", "wsl", doctor_hosts.check_dl20), doctor_hosts.CHECKS)

    def test_the_units_run_both_steps_hourly_in_the_background_slice(self):
        m = machine_from_raw(min_raw())
        with tempfile.TemporaryDirectory() as tmp:
            from tests.test_install import wsl_paths
            units = {u.name: u for u in install.builtin_units(m, "wsl", wsl_paths(tmp))}
        service, timer = units["stile-worktree-cleanup.service"], units["stile-worktree-cleanup.timer"]
        self.assertEqual((service.placement, timer.placement, service.enabled, timer.enabled), ("wsl-user",) * 2 + (False, True))
        self.assertIn("Slice=stile-background.slice", service.text)
        self.assertIn("worktree sweep --apply\n", service.text)
        self.assertIn("worktree trim --auto --apply\n", service.text)
        self.assertNotIn("@@", service.text)
        self.assertIn("OnCalendar=hourly", timer.text)
        self.assertIn("RandomizedDelaySec=", timer.text)
