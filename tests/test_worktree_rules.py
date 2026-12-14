"""Manifest `[worktree] keep` / `clean` (issue #77, ADR 0009): precedence keep > clean > built-in lists, the data deny-list
beats clean, nested paths match, and a malformed glob fails the manifest loudly. Real fixture repos; git is never mocked."""
import dataclasses
import itertools
import os
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from stile import manifest, worktree_state as ws, worktrees
from stile.errors import MachineError
from tests.fixtures import git, two_clones


def mtext(keep=(), clean=()):
    lines = ["schema = 1", "[worktree]"]
    for k, v in (("keep", keep), ("clean", clean)):
        if v:
            lines.append(f"{k} = [{', '.join(repr(x) for x in v)}]")
    return "\n".join(lines) + "\n"


class RulesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.win, self.wsl, self.m = two_clones(self.tmp.name, self)
        self.n = itertools.count()

    def rules(self, keep=(), clean=()):
        repo = manifest.with_manifest(self.m.repos[0], mtext(keep, clean))
        self.assertEqual(repo.manifest_error, "")
        self.m = dataclasses.replace(self.m, repos=(repo,))

    def wt(self, ignore, files):
        r = worktrees.new_worktree(self.m, "windows", "r", f"lane{next(self.n)}", start=None, path=None, detach=None)
        Path(r.path, ".gitignore").write_text(ignore)
        git("add", ".gitignore", cwd=r.path)
        git("commit", "-q", "-m", "ignore", cwd=r.path)
        for f in files:
            p = Path(r.path, f)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("x")
        return r.path

    def state(self, path):
        return ws.survey(self.m, "windows", path)

    def codes(self, path, **kw):
        return [b.code for b in ws.verdict(self.state(path), **kw).blockers]

    def test_neither_rule_leaves_an_unknown_ignored_file_blocking(self):
        path = self.wt("out/\n", ["out/a.d.ts"])
        self.assertEqual(self.codes(path), ["ignored-files"])

    def test_clean_makes_a_nested_ignored_path_disposable(self):
        path = self.wt("out/\n", ["apps/web/.tsc/src/x.d.ts", "out/y.txt"])
        Path(path, ".gitignore").write_text("out/\n.tsc/\n")
        git("commit", "-qam", "ig", cwd=path)
        self.rules(clean=["**/.tsc/**", "out/"])
        self.assertEqual(self.codes(path), [])
        self.assertEqual(self.state(path).rule_hits, ())

    def test_build_outputs_names_count_only_beside_a_project_file_but_clean_globs_match_any_depth(self):
        # By design (ADR 0009): a declared output name is build output at the root or beside a project file, so a bare
        # `.tsc` two folders down blocks until package.json sits next to it. A clean glob has no such condition.
        path = self.wt(".tsc/\n", ["apps/web/.tsc/src/x.d.ts"])
        repo = manifest.with_manifest(self.m.repos[0], 'schema = 1\n[build]\noutputs = [".tsc"]\n')
        self.m = dataclasses.replace(self.m, repos=(repo,))
        self.assertEqual(self.codes(path), ["ignored-files"])
        Path(path, "apps/web/package.json").write_text("{}")
        git("add", "apps/web/package.json", cwd=path)
        self.assertEqual(self.codes(path), ["dirty"])  # the staged file is work; the .tsc folder is no longer a blocker
        self.assertNotIn("ignored-files", self.codes(path))
        git("commit", "-q", "-m", "pkg", cwd=path)
        self.assertEqual(self.codes(path), [])

    def test_clean_over_builtin_list_and_keep_over_clean(self):
        path = self.wt("out/\nbin/\n", ["out/a.txt", "bin/Debug/keepme.txt", "bin/Debug/x.dll"])
        self.rules(clean=["out/"], keep=["out/a.txt"])
        st = self.state(path)
        self.assertEqual(self.codes(path), ["manifest-keep", "ignored-files"])
        self.assertEqual([(h.path, h.rule, h.pattern) for h in st.rule_hits], [("out/a.txt", "keep", "out/a.txt")])
        self.assertEqual(self.codes(path, force=True), ["manifest-keep", "ignored-files"])  # --force alone never overrides
        self.assertEqual(self.codes(path, force=True, rescue=True), [])  # --rescue --force saves it as usual

    def test_keep_beats_the_builtin_disposable_list(self):
        path = self.wt("bin/\n", ["bin/Debug/keepme.txt"])
        self.rules(keep=["keepme.txt"])
        self.assertIn("manifest-keep", self.codes(path))

    def test_keep_matches_untracked_files_and_clean_frees_them(self):
        path = self.wt("", ["notes/a.tmp", "notes/b.md"])
        self.assertEqual(self.codes(path), ["dirty"])
        self.rules(clean=["*.tmp"], keep=["*.md"])
        st = self.state(path)
        self.assertEqual(st.dirty, 1)
        self.assertEqual(self.codes(path), ["manifest-keep", "dirty"])
        self.rules(clean=["notes/"])
        self.assertEqual(self.codes(path), [])

    def test_clean_never_frees_a_data_named_file(self):
        path = self.wt("out/\n", ["out/project.sqlite", "out/a.txt"])
        self.rules(clean=["out/"])
        st = self.state(path)
        self.assertEqual([(h.path, h.rule, h.pattern, h.effect) for h in st.rule_hits],
                         [("out/project.sqlite", "clean", "out/", "data-name-wins")])
        self.assertIn("ignored-files", self.codes(path))
        doc = ws.state_json(st, ws.verdict(st))
        self.assertEqual(doc["rules"][0]["effect"], "data-name-wins")

    def test_clean_matched_data_file_blocks_removal_with_project_data(self):
        path = self.wt("out/\n", ["out/project.sqlite"])
        self.rules(clean=["**/*.sqlite"])
        with self.assertRaises(ws.RemovalRefused) as cm:
            ws.remove(self.m, "windows", path, rescue=True, force=True)
        self.assertIn("project-data", [b.code for b in cm.exception.verdict.blockers])
        self.assertTrue(os.path.exists(os.path.join(path, "out", "project.sqlite")))

    def test_gitignore_is_never_a_clean_list(self):
        path = self.wt("secret-notes.txt\n", ["secret-notes.txt"])
        self.assertEqual(self.codes(path), ["ignored-files"])

    def test_a_clean_removal_deletes_and_a_kept_one_is_refused(self):
        path = self.wt("out/\n", ["out/a.txt"])
        self.rules(clean=["out/"])
        ws.remove(self.m, "windows", path)
        self.assertFalse(os.path.exists(path))
        path2 = self.wt("out/\n", ["out/a.txt"])
        self.rules(keep=["out/"])
        with self.assertRaises(ws.RemovalRefused):
            ws.remove(self.m, "windows", path2)
        self.assertTrue(os.path.exists(path2))

    def test_keep_rule_inside_a_cachedir_tag_dir_still_blocks(self):
        tag = "Signature: 8a477f597d28d172789f06886806bc55\n"
        for ignore in ("", "aside/\n"):  # untracked, then ignored
            path = self.wt(ignore, ["aside/debug/a.rlib", "aside/keepme/notes.txt"])
            Path(path, "aside", "CACHEDIR.TAG").write_text(tag)
            self.assertEqual(self.codes(path), [])
            self.rules(keep=["aside/keepme/**"])
            self.assertTrue(self.codes(path))
            self.rules()

    def test_an_invalid_manifest_blocks_every_removal_with_a_fix_hint(self):
        repo = manifest.with_manifest(self.m.repos[0], "schema = 1\n[worktree]\nkeep = ['[a]']\n")
        self.assertIn("worktree.keep[0]", repo.manifest_error)
        self.m = dataclasses.replace(self.m, repos=(repo,))
        path = self.wt("", [])
        b = ws.verdict(self.state(path)).blockers
        self.assertEqual([x.code for x in b], ["manifest-error"])
        self.assertIn("manifest refresh", b[0].detail)

    def test_an_unrelated_manifest_error_without_worktree_rules_blocks_nothing_extra(self):
        repo = manifest.with_manifest(self.m.repos[0], "schema = 2\n")
        self.assertTrue(repo.manifest_error)
        self.m = dataclasses.replace(self.m, repos=(repo,))
        self.assertEqual(self.codes(self.wt("", [])), [])

    def test_a_keep_file_five_levels_deep_inside_a_disposable_dir_blocks(self):
        path = self.wt("bin/\n", ["bin/a/b/c/d/e/keepme.txt", "bin/a/other.dll"])
        self.assertEqual(self.codes(path), [])
        self.rules(keep=["keepme.txt"])
        self.assertEqual(self.codes(path), ["manifest-keep", "ignored-files"])
        self.rules(keep=["bin/a/b/c/d/e/keepme.txt"], clean=["bin/"])
        self.assertIn("manifest-keep", self.codes(path))

    def test_a_keep_scan_that_cannot_run_blocks(self):
        path = self.wt("bin/\n", ["bin/a.txt"])
        self.rules(keep=["nothing-here.txt"])
        real = ws._git

        def broken(m, p, cwd, *args, **kw):
            return None if "--" in args and "--others" in args and "--directory" not in args else real(m, p, cwd, *args, **kw)
        with unittest.mock.patch.object(ws, "_git", broken):
            st = self.state(path)
        self.assertIn("manifest-keep", [b.code for b in ws.verdict(st).blockers])

    def test_keep_ignores_case_on_windows_and_clean_does_not(self):
        path = self.wt("out/\n", ["out/a.txt"])
        self.rules(keep=["Out/A.TXT"])
        self.assertIn("manifest-keep", self.codes(path))
        self.rules(clean=["OUT/"])
        self.assertEqual(self.codes(path), ["ignored-files"])

    def test_an_unconfirmed_manifest_with_no_cache_blocks_removal(self):
        repo = dataclasses.replace(self.m.repos[0], manifest=None, manifest_unconfirmed=True)
        self.m = dataclasses.replace(self.m, repos=(repo,))
        b = ws.verdict(self.state(self.wt("", []))).blockers
        self.assertEqual([x.code for x in b], ["manifest-error"])
        self.assertIn("could not be confirmed", b[0].detail)

    def test_globs_that_can_never_match_fail_the_manifest(self):
        repo = self.m.repos[0]
        for bad in ("'./x'", "'a//b'", "'.'", "'a/.'", "' x'", "'x '"):
            with self.assertRaises(MachineError, msg=bad):
                manifest.parse(f"schema = 1\n[worktree]\nkeep = [{bad}]\n", repo)

    def test_malformed_globs_fail_the_manifest(self):
        repo = self.m.repos[0]
        for bad in ("'/abs'", "'!x'", "''", "'a/../b'", "'{a,b}'", "'**'", "5"):
            for key in ("keep", "clean"):
                with self.assertRaises(MachineError, msg=bad) as cm:
                    manifest.parse(f"schema = 1\n[worktree]\n{key} = [{bad}]\n", repo)
                self.assertIn(f"worktree.{key}[0]", str(cm.exception))
        with self.assertRaises(MachineError):
            manifest.parse("schema = 1\n[worktree]\nother = []\n", repo)

    def test_state_json_and_text_show_the_matched_rule(self):
        from stile import cli
        import contextlib, io, json
        from unittest import mock
        path = self.wt("out/\n", ["out/a.txt"])
        self.rules(keep=["out/"])
        for flag in ("--json", None):
            buf = io.StringIO()
            args = ["worktree", "state", path] + ([flag] if flag else [])
            with contextlib.redirect_stdout(buf), mock.patch("stile.cli.detect", return_value="windows"), \
                    mock.patch("stile.cli.load", return_value=self.m):
                self.assertEqual(cli.main(args), 0)
            if flag:
                self.assertEqual(json.loads(buf.getvalue())["worktrees"][0]["rules"],
                                 [{"path": "out", "rule": "keep", "pattern": "out/", "effect": "blocks"}])
            else:
                self.assertIn("out: keep 'out/' (blocks)", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
