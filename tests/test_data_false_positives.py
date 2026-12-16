"""Project data matches by suffix, and package content is not user data (a built .NET worktree must not refuse)."""
import base64
import hashlib
import json
import os
import tempfile
import zipfile
from pathlib import Path
from unittest import mock

from stile import worktree_state as ws
from tests.test_no_loss import NoLossCase

CACHE = "bin/.cache/dotnet-cli-home/.nuget/packages"
BUILD = "bin/Debug/net8.0"
TEMPLATE = b"<template/>"
REL = "contentFiles/any/any/Templates/NewLangProj.fwdata"
SQLITE = {
    "lib/net8.0/Microsoft.Data.Sqlite.dll": b"MZ-net8", "lib/net8.0/Microsoft.Data.Sqlite.xml": b"<doc net8/>",
    "lib/netstandard2.0/Microsoft.Data.Sqlite.dll": b"MZ-ns", "lib/netstandard2.0/Microsoft.Data.Sqlite.xml": b"<doc ns/>",
    "microsoft.data.sqlite.core.nuspec": b"<package/>",
}


class SuffixTest(NoLossCase):
    def test_substring_names_are_not_data_but_sidecars_are(self):
        for n in ("Microsoft.Data.Sqlite.dll", "Foo.Sqlite.dll", "x.sqlite.nupkg", "db", "mydb", "x.sqlite.cs",
                  "Foo.Sqlite.pdb", "m.nuspec", "microsoft.data.sqlite.core.10.0.11.nupkg.sha512"):
            self.assertFalse(ws._is_data(n), n)
        for n in ("x.sqlite-wal", "X.FWDATA.bak", "p.db-journal", "a.SQLITE3", "p.motif.db-shm", "b.fwbackup.zip",
                  "c.sqlite.orig", "d.db.old", "e.fwdata.tmp", "f.mdb", "other-wal", "x.fwbackup.1", "proj.fwdata.2026-12-09",
                  "x.sqlite.1", "x.db.backup", "x.motif.db.1", "x.fwdata~", "x.sqlite.gz", "x.db-20261209", "x.mdb.1", "x.fwbackup.tgz", "proj.fwdata.json", "x.db.xml", "x.sqlite.cache", "notes.sqlite.txt", "a.db.md",
                  "x.config.fwdata", "Foo.Sqlite.xml"):
            self.assertTrue(ws._is_data(n), n)
        self.assertTrue(ws._is_data("corpus.zzz", ("*.zzz",)))


class NugetContentTest(NoLossCase):
    def built(self, ignore="bin/\n", tag=""):
        r = self.new()
        self.commit(r.path, ".gitignore", ignore + tag)
        return r

    def put(self, r, rel, data=b"1"):
        f = Path(r.path, rel)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(data)

    def blockers(self, r):
        code, out = self.cli("worktree", "state", r.path, "--json")
        self.assertEqual(code, 0, out)
        w = json.loads(out)["worktrees"][0]
        return [b["code"] for b in w["verdict"]["blockers"]]

    def package(self, root, pkg, ver, files, extract=True, sha=True):
        """A restored NuGet package: the .nupkg zip, and (extract) its files beside it."""
        d = Path(root, pkg, ver)
        d.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(d / f"{pkg}.{ver}.nupkg", "w") as z:
            for rel, data in files.items():
                z.writestr(rel, data)
        (d / ".nupkg.metadata").write_text("{}")
        if sha:
            nupkg = d / f"{pkg}.{ver}.nupkg"
            (d / f"{pkg}.{ver}.nupkg.sha512").write_text(base64.b64encode(hashlib.sha512(nupkg.read_bytes()).digest()).decode())
        for rel, data in files.items():
            if extract:
                f = d / rel
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_bytes(data)

    def test_every_kind_of_path_in_the_report_passes(self):
        r = self.built()
        root = os.path.join(r.path, CACHE)
        self.package(root, "microsoft.data.sqlite.core", "10.0.11", SQLITE)
        self.package(root, "some.templates", "1.0.0", {REL: TEMPLATE})
        for rel, data in (("Microsoft.Data.Sqlite.dll", b"MZ"), ("Microsoft.Data.Sqlite.xml", b"<doc/>"),
                          ("Microsoft.EntityFrameworkCore.Sqlite.dll", b"MZ2"), ("Foo.Sqlite.dll", b"MZ3"),
                          ("Foo.Sqlite.xml", b"<doc/>"), ("Foo.Sqlite.pdb", b"pdb"),
                          ("Templates/NewLangProj.fwdata", TEMPLATE)):
            self.put(r, f"{BUILD}/{rel}", data)
        self.assertNotIn("project-data", self.blockers(r))
        code, out = self.remove(r.path)
        self.assertEqual(code, 0, out)

    def test_a_forged_version_dir_hides_nothing(self):
        r = self.built()
        d = f"{CACHE}/evil/1.0"
        for rel in ("evil.nuspec", "live.fwdata", "live.db", ".nupkg.metadata"):
            self.put(r, f"{d}/{rel}")
        self.assertIn("project-data", self.blockers(r))
        code, out = self.remove(r.path)
        self.assertRefused(code, out)
        self.assertIn("live.fwdata", out["error"]["message"])
        self.assertIn("live.db", out["error"]["message"])

    def test_an_edited_file_in_a_cache_version_dir_blocks(self):
        r = self.built()
        self.package(os.path.join(r.path, CACHE), "some.templates", "1.0.0", {REL: TEMPLATE})
        self.put(r, f"{CACHE}/some.templates/1.0.0/{REL}", TEMPLATE + b" edited")
        self.assertIn("project-data", self.blockers(r))

    def test_exports_and_dumps_are_data(self):
        for rel in ("proj.fwdata.json", "x.db.xml", "x.sqlite.cache", "notes.sqlite.txt", "Foo.Sqlite.xml"):
            r = self.built(tag=f"# {rel}\n")
            self.put(r, f"{BUILD}/{rel}")
            self.assertIn("project-data", self.blockers(r), rel)

    def test_real_data_still_blocks(self):
        for rel in ("my.sqlite", "proj.fwdata", "x.sqlite-wal", "bin/Debug/test.db"):
            r = self.built(tag=f"# {rel}\n")
            self.put(r, rel)
            self.assertIn("project-data", self.blockers(r), rel)
            code, out = self.remove(r.path)
            self.assertRefused(code, out)
            self.assertTrue(os.path.exists(os.path.join(r.path, rel)))

    def test_a_template_in_bin_that_differs_from_the_package_copy_blocks(self):
        r = self.built()
        self.package(os.path.join(r.path, CACHE), "some.templates", "1.0.0", {REL: TEMPLATE})
        self.put(r, f"{BUILD}/Templates/NewLangProj.fwdata", TEMPLATE + b" edited")
        self.assertIn("project-data", self.blockers(r))
        code, out = self.remove(r.path)
        self.assertRefused(code, out)

    def test_a_copy_equal_to_a_file_in_the_users_cache_passes(self):
        r = self.built()
        with tempfile.TemporaryDirectory() as cache:
            self.package(cache, "some.templates", "1.0.0", {REL: TEMPLATE}, extract=False)
            self.put(r, f"{BUILD}/Templates/NewLangProj.fwdata", TEMPLATE)
            with mock.patch.dict(os.environ, {"NUGET_PACKAGES": cache}), mock.patch.object(ws, "_USER_INDEX", []):
                self.assertNotIn("project-data", self.blockers(r))
            self.put(r, f"{BUILD}/Templates/NewLangProj.fwdata", TEMPLATE + b"!")
            with mock.patch.dict(os.environ, {"NUGET_PACKAGES": cache}), mock.patch.object(ws, "_USER_INDEX", []):
                self.assertIn("project-data", self.blockers(r))

    def test_an_equal_copy_outside_a_build_dir_still_blocks(self):
        r = self.built()
        self.package(os.path.join(r.path, CACHE), "some.templates", "1.0.0", {REL: TEMPLATE})
        self.put(r, "work/NewLangProj.fwdata", TEMPLATE)
        self.assertIn("project-data", self.blockers(r))

    def test_a_live_database_elsewhere_under_nuget_still_blocks(self):
        for rel in (f"{CACHE}/live.db", f"{CACHE}/pkg/1.0/live.fwdata", "bin/.cache/h/.nuget/other/live.sqlite"):
            r = self.built(tag=f"# {rel}\n")
            self.put(r, rel)
            self.assertIn("project-data", self.blockers(r), rel)

    def test_a_symlink_is_never_a_package_copy(self):
        r = self.built()
        self.package(os.path.join(r.path, CACHE), "some.templates", "1.0.0", {REL: TEMPLATE})
        self.put(r, "real/NewLangProj.fwdata", TEMPLATE)
        link = Path(r.path, BUILD, "Templates", "NewLangProj.fwdata")
        link.parent.mkdir(parents=True)
        link.symlink_to(Path(r.path, "real/NewLangProj.fwdata"))
        self.assertIn("project-data", self.blockers(r))

    def test_a_local_nupkg_without_a_matching_sha512_is_not_trusted(self):
        for sha, tag in ((False, "none"), (True, "stale")):
            r = self.built(tag=f"# {tag}\n")
            root = os.path.join(r.path, CACHE)
            self.package(root, "some.templates", "1.0.0", {REL: TEMPLATE, "live.db": b"stale"}, sha=sha)
            if sha:
                Path(root, "some.templates/1.0.0/some.templates.1.0.0.nupkg.sha512").write_text("AAAA")
            self.assertIn("project-data", self.blockers(r), tag)
            self.put(r, f"{BUILD}/live.db", b"stale")
            self.assertIn("project-data", self.blockers(r), tag)

    def test_a_corrupt_nupkg_blocks_instead_of_crashing(self):
        r = self.built()
        root = os.path.join(r.path, CACHE)
        self.package(root, "some.templates", "1.0.0", {REL: TEMPLATE * 50})
        nupkg = Path(root, "some.templates/1.0.0/some.templates.1.0.0.nupkg")
        raw = bytearray(nupkg.read_bytes())
        raw[40:60] = b"\xff" * 20  # headers stay intact, the payload does not
        nupkg.write_bytes(bytes(raw))
        Path(nupkg.with_name(nupkg.name + ".sha512")).write_text(base64.b64encode(hashlib.sha512(bytes(raw)).digest()).decode())
        self.put(r, f"{BUILD}/Templates/NewLangProj.fwdata", TEMPLATE * 50)
        self.assertIn("project-data", self.blockers(r))

    def test_a_doc_xml_beside_a_non_pe_dll_is_data(self):
        r = self.built()
        self.put(r, f"{BUILD}/Foo.Sqlite.dll", b"not a dll")
        self.put(r, f"{BUILD}/Foo.Sqlite.xml", b"<doc/>")
        self.assertIn("project-data", self.blockers(r))


class RegenerableTreeTest(NugetContentTest):
    """`.vscode-test/` (issues 92 and 120) is disposable build output, data files and all; only while git ignores it and it holds no tracked file."""
    DBS = ("user-data/User/globalStorage/session.db", "user-data/agent-host.db-journal", "user-data/User/x.fwdata")

    def seeded(self, where="packages/vscode/.vscode-test", tag=""):
        r = self.built(ignore=".vscode-test/\ntest-results/\n", tag=tag)
        self.commit(r.path, "packages/vscode/package.json", "{}\n" + tag)
        for rel in self.DBS:
            self.put(r, f"{where}/{rel}")
        self.put(r, f"{where}/vscode-linux-x64/code", b"bin")
        return r

    def test_data_files_inside_it_do_not_block_and_the_worktree_is_removed(self):
        r = self.seeded()
        self.assertEqual(self.blockers(r), [])
        code, out = self.remove(r.path)
        self.assertEqual(code, 0, out)
        self.assertFalse(os.path.exists(r.path))

    def test_it_counts_at_the_worktree_root_too(self):
        r = self.seeded(".vscode-test")
        self.assertEqual(self.blockers(r), [])

    def test_a_symlink_in_it_is_never_followed_out_of_the_worktree(self):
        r = self.seeded()
        outside = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(outside, ignore_errors=True))
        Path(outside, "precious.db").write_bytes(b"keep me")
        link = Path(r.path, "packages/vscode/.vscode-test/user-data/linked")
        link.symlink_to(outside, target_is_directory=True)
        self.assertEqual(self.blockers(r), [])
        code, out = self.remove(r.path)
        self.assertEqual(code, 0, out)
        self.assertEqual(Path(outside, "precious.db").read_bytes(), b"keep me")

    def test_a_symlink_named_vscode_test_is_not_the_tree(self):
        r = self.built(ignore=".vscode-test\n")
        outside = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(outside, ignore_errors=True))
        Path(outside, "x.db").write_bytes(b"1")
        Path(r.path, ".vscode-test").symlink_to(outside, target_is_directory=True)
        self.assertNotEqual(self.blockers(r), [])

    def test_the_same_files_outside_it_still_block(self):
        for rel in self.DBS:
            r = self.built(ignore=".vscode-test/\nuser-data/\n", tag=f"# {rel}\n")
            self.put(r, rel)
            self.assertIn("project-data", self.blockers(r), rel)
            code, out = self.remove(r.path)
            self.assertRefused(code, out)
            self.assertTrue(os.path.exists(os.path.join(r.path, rel)))

    def test_a_tracked_file_in_it_still_blocks(self):
        r = self.seeded()
        self.commit(r.path, "packages/vscode/.vscode-test/user-data/tracked.db", "committed\n")
        self.assertIn("project-data", self.blockers(r))
        Path(r.path, "packages/vscode/.vscode-test/user-data/tracked.db").write_text("edited\n")
        self.assertNotEqual(self.blockers(r), [])
        code, out = self.remove(r.path)
        self.assertRefused(code, out)

    def test_a_nested_repo_at_any_depth_inside_it_blocks(self):
        for depth in ("user-data/a/clone", "user-data/a/b/c/clone"):
            r = self.seeded(tag=f"# {depth}\n")
            for kind in ("dir", "file"):
                d = Path(r.path, "packages/vscode/.vscode-test", depth)
                d.mkdir(parents=True, exist_ok=True)
                g = d / ".git"
                g.mkdir(exist_ok=True) if kind == "dir" else g.write_text("gitdir: /elsewhere\n")
                self.assertNotEqual(self.blockers(r), [], (depth, kind))
                code, out = self.remove(r.path)
                self.assertRefused(code, out)
                self.assertTrue(d.exists())
                (g.rmdir() if kind == "dir" else g.unlink())

    def test_test_results_still_block(self):
        r = self.seeded()
        self.put(r, "packages/vscode/test-results/integration-timings.txt")
        self.assertIn("ignored-files", self.blockers(r))
