"""worktree state --json: the schema golden, the survey's cost on many worktrees, and the build-dir skip."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from stile import cli, gitx, worktree_state as ws, worktrees
from tests.fixtures import git, two_clones

HERE = os.path.dirname(__file__)


class StateJsonTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.win, self.wsl, self.m = two_clones(self.tmp.name, self)

    def cli(self, *argv, p="windows"):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), mock.patch("stile.cli.detect", return_value=p), \
                mock.patch("stile.cli.load", return_value=self.m):
            code = cli.main(list(argv))
        return code, buf.getvalue()

    def new(self, branch):
        return worktrees.new_worktree(self.m, "windows", "r", branch, start=None, path=None, detach=None)

    def scrub(self, doc):
        """The JSON with this run's paths, shas and times replaced by placeholders."""
        text = json.dumps(doc, indent=1, sort_keys=True)
        for real, name in ((os.path.realpath(self.tmp.name), "<TMP>"), (self.tmp.name, "<TMP>")):
            text = text.replace(real, name).replace(real.replace("\\", "\\\\"), name).replace(real.replace("\\", "/"), name)
        doc = json.loads(text)
        for w in doc["worktrees"]:
            w["head"] = "<HEAD>" if w["head"] else w["head"]
            w["last_activity"] = "<TIME>" if w["last_activity"] else None
        for k in ("stile", "placement"):
            doc.pop(k, None)
        return doc

    def test_schema_golden(self):
        self.new("clean")
        dirty = self.new("dirty")
        Path(dirty.path, "u.txt").write_text("u")
        code, out = self.cli("worktree", "state", "--repo", "r", "--json")
        self.assertEqual(code, 0)
        doc = json.loads(out)
        self.assertEqual(doc["schema"], 1)
        doc["worktrees"].sort(key=lambda w: (not w["main_checkout"], w["branch"] or ""))
        if os.environ.get("STILE_WRITE_GOLDEN"):
            with open(os.path.join(HERE, "golden", "worktree-state.json"), "w", encoding="utf-8", newline="\n") as f:
                json.dump(self.scrub(doc), f, indent=1, sort_keys=True)
                f.write("\n")
        with open(os.path.join(HERE, "golden", "worktree-state.json"), encoding="utf-8") as f:
            self.assertEqual(self.scrub(doc), json.load(f))

    def test_exit_codes_and_human_output(self):
        r = self.new("h")
        code, out = self.cli("worktree", "state", r.path)
        self.assertEqual((code, out.split("\t")[1:]), (0, ["may-remove", "\n"]))
        Path(r.path, "u.txt").write_text("u")
        code, out = self.cli("worktree", "state", r.path)
        self.assertEqual((code, out.strip().split("\t")[1:]), (0, ["blocked", "dirty"]))
        self.assertEqual(self.cli("worktree", "state")[0], 2)
        self.assertEqual(self.cli("worktree", "state", r.path, "--all")[0], 2)
        self.assertEqual(self.cli("worktree", "state", "--repo", "nope")[0], 2)
        self.assertEqual(self.cli("worktree", "state", "--all", "--action", "nope")[0], 2)
        code, out = self.cli("worktree", "state", os.path.join(self.tmp.name, "windows", "nothing"), "--json")
        self.assertEqual(json.loads(out)["worktrees"][0]["verdict"]["blockers"][0]["code"], "unregistered")
        with mock.patch.object(worktrees, "registrations", side_effect=ws.GitError(
                gitx.GitResult(("git",), 128, "", "bad", False))):
            self.assertEqual(self.cli("worktree", "state", "--all")[0], 1)

    def test_sixty_worktrees_cost_linear_git_calls_and_one_proc_scan(self):
        n = 60
        for i in range(n):  # plain git: cheap, and no per-worktree hooks
            git("worktree", "add", "-q", "-b", f"b{i}", os.path.join(self.tmp.name, "windows", "r.worktrees", f"w{i}"),
                cwd=self.win)
        git("worktree", "add", "-q", "--detach", os.path.join(self.tmp.name, "windows", "r.worktrees", "det"), cwd=self.win)
        proc = os.path.join(self.tmp.name, "proc")
        for pid in ("1", "2"):
            os.makedirs(os.path.join(proc, pid))
        procs = ws.ProcSnapshot(proc, once=True)
        sv = ws.Survey(self.m, "windows", procs)
        calls = []
        real = gitx.run_git

        def spy(m, p, repo, *args, **kw):
            calls.append(args)
            return real(m, p, repo, *args, **kw)
        with mock.patch.object(gitx, "run_git", spy):
            paths = [path for _, path in sv.all_paths()]
            states = [sv.state(path) for path in paths]
        self.assertEqual(len(states), n + 2)  # main checkout, 60 branches, one detached
        self.assertTrue(all(ws.verdict(s).may_remove or s.main_checkout for s in states))
        self.assertLessEqual(len(calls), 3 * len(states) + 4, calls[:10])
        self.assertEqual(sum(a[:2] == ("worktree", "list") for a in calls), 1)
        self.assertEqual(sum(a[0] == "for-each-ref" for a in calls), 1)
        self.assertEqual(sum(a[0] == "rev-list" for a in calls), 0)  # the detached head is some branch's tip
        self.assertEqual(procs.scans, 1)

    def test_a_detached_head_in_no_ref_still_asks_git(self):
        path = os.path.join(self.tmp.name, "windows", "r.worktrees", "lonely")
        git("worktree", "add", "-q", "--detach", path, cwd=self.win)
        git("commit", "-q", "--allow-empty", "-m", "lonely", cwd=path)
        st = ws.Survey(self.m, "windows").state(path)
        self.assertEqual(st.detached_unique, 1)

    def test_one_proc_snapshot_answers_every_path(self):
        a, b = (os.path.join(self.tmp.name, x) for x in ("a", "b"))
        os.makedirs(os.path.join(self.tmp.name, "proc", "7"))
        try:
            os.symlink(a, os.path.join(self.tmp.name, "proc", "7", "cwd"))
        except OSError:
            self.skipTest("no symlinks")
        snap = ws.ProcSnapshot(os.path.join(self.tmp.name, "proc"), once=True)
        self.assertEqual(snap.holders(a), (ws.Holder("7", "cwd"),))
        self.assertEqual(snap.holders(b), ())
        self.assertEqual(snap.holders(a + "2"), ())  # a prefix of the name is not a prefix of the path
        self.assertEqual(snap.scans, 1)

    def keep(self, rel, root=None):
        root = root or os.path.join(self.tmp.name, "wt")
        os.makedirs(os.path.join(root, rel))
        Path(root, rel, ".keep").write_text("")
        return ws._keep_marker(root, (".stile-keep",))

    def test_keep_markers_in_build_dirs_nested_in_build_dirs_are_found(self):
        self.assertIn("obj", self.keep("bin/obj"))

    def test_keep_markers_under_package_trees_are_not_honoured(self):
        self.assertIsNone(self.keep("node_modules/x/dist"))
        self.assertIsNone(self.keep(".venv/lib/target", os.path.join(self.tmp.name, "wt2")))

    def test_keep_parity_with_the_old_rule_outside_package_trees(self):
        for i, rel in enumerate(("obj", "src/obj", "a/b/c/bin", "dist/bin", "build/obj", "build/foo/bin",
                                 "a/b/c/d/e/obj")):
            with self.subTest(rel=rel):
                self.assertIsNotNone(self.keep(rel, os.path.join(self.tmp.name, f"p{i}")))
        # beyond the depth bound neither rule looks
        self.assertIsNone(self.keep("a/b/c/d/e/f/obj", os.path.join(self.tmp.name, "deep")))
