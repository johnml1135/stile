"""Project data matches by suffix, and package content is not user data (a built .NET worktree must not refuse)."""
import json
import os
import tempfile
from pathlib import Path
from unittest import mock

from stile import worktree_state as ws
from tests.test_no_loss import NoLossCase

PKG = "bin/.cache/dotnet-cli-home/.nuget/packages/microsoft.data.sqlite.core/10.0.11"
CONTENT = "bin/.cache/dotnet-cli-home/.nuget/packages/some.templates/1.0.0/contentFiles/any/any/Templates"
BUILD = "bin/Debug/net8.0"
REPORT = [
    f"{BUILD}/Microsoft.Data.Sqlite.dll", f"{BUILD}/Microsoft.EntityFrameworkCore.Sqlite.dll",
    f"{PKG}/lib/net8.0/Microsoft.Data.Sqlite.dll", f"{PKG}/lib/net8.0/Microsoft.Data.Sqlite.xml",
    f"{PKG}/lib/netstandard2.0/Microsoft.Data.Sqlite.dll", f"{PKG}/lib/netstandard2.0/Microsoft.Data.Sqlite.xml",
    f"{PKG}/microsoft.data.sqlite.core.nuspec", f"{PKG}/microsoft.data.sqlite.core.10.0.11.nupkg",
    f"{PKG}/microsoft.data.sqlite.core.10.0.11.nupkg.sha512",
    "bin/.cache/dotnet-cli-home/.nuget/packages/microsoft.entityframeworkcore.sqlite/10.0.0/lib/Microsoft.EntityFrameworkCore.Sqlite.dll",
    "bin/.cache/dotnet-cli-home/.nuget/packages/microsoft.entityframeworkcore.sqlite/10.0.0/microsoft.entityframeworkcore.sqlite.nuspec",
    f"{CONTENT}/NewLangProj.fwdata", f"{BUILD}/Templates/NewLangProj.fwdata",
    f"{CONTENT}/../../../../some.templates.nuspec", f"{CONTENT}/Foo.Sqlite.xml", f"{BUILD}/Foo.Sqlite.xml", f"{BUILD}/Foo.Sqlite.pdb",
]
TEMPLATE = b"<template/>"


class SuffixTest(NoLossCase):
    def test_substring_names_are_not_data_but_sidecars_are(self):
        for n in ("Microsoft.Data.Sqlite.dll", "Foo.Sqlite.xml", "x.sqlite.nupkg", "a.fwdata.json", "db", "mydb", "x.sqlite.cs",
                  "Foo.Sqlite.pdb", "m.nuspec", "microsoft.data.sqlite.core.10.0.11.nupkg.sha512"):
            self.assertFalse(ws._is_data(n), n)
        for n in ("x.sqlite-wal", "X.FWDATA.bak", "p.db-journal", "a.SQLITE3", "p.motif.db-shm", "b.fwbackup.zip",
                  "c.sqlite.orig", "d.db.old", "e.fwdata.tmp", "f.mdb", "other-wal", "x.fwbackup.1", "proj.fwdata.2026-12-09",
                  "x.sqlite.1", "x.db.backup", "x.motif.db.1", "x.fwdata~", "x.sqlite.gz", "x.db-20261209", "x.mdb.1", "x.fwbackup.tgz"):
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

    def test_every_kind_of_path_in_the_report_passes(self):
        r = self.built()
        for rel in REPORT:
            self.put(r, rel, TEMPLATE if rel.endswith("NewLangProj.fwdata") else b"x" + rel.encode())
        self.assertNotIn("project-data", self.blockers(r))
        code, out = self.remove(r.path)
        self.assertEqual(code, 0, out)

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
        self.put(r, f"{CONTENT}/NewLangProj.fwdata", TEMPLATE)
        self.put(r, f"{BUILD}/Templates/NewLangProj.fwdata", TEMPLATE + b" edited")
        self.assertIn("project-data", self.blockers(r))
        code, out = self.remove(r.path)
        self.assertRefused(code, out)

    def test_a_copy_equal_to_a_file_in_the_users_cache_passes(self):
        r = self.built()
        with tempfile.TemporaryDirectory() as cache:
            f = Path(cache, "some.templates/1.0.0/contentFiles/Templates/NewLangProj.fwdata")
            f.parent.mkdir(parents=True)
            f.write_bytes(TEMPLATE)
            Path(cache, "some.templates/1.0.0/.nupkg.metadata").write_text("{}")
            self.put(r, f"{BUILD}/Templates/NewLangProj.fwdata", TEMPLATE)
            with mock.patch.dict(os.environ, {"NUGET_PACKAGES": cache}):
                self.assertNotIn("project-data", self.blockers(r))
            self.put(r, f"{BUILD}/Templates/NewLangProj.fwdata", TEMPLATE + b"!")
            with mock.patch.dict(os.environ, {"NUGET_PACKAGES": cache}):
                self.assertIn("project-data", self.blockers(r))

    def test_an_equal_copy_outside_a_build_dir_still_blocks(self):
        r = self.built()
        self.put(r, f"{CONTENT}/NewLangProj.fwdata", TEMPLATE)
        self.put(r, "work/NewLangProj.fwdata", TEMPLATE)
        self.assertIn("project-data", self.blockers(r))

    def test_a_live_database_elsewhere_under_nuget_still_blocks(self):
        for rel in ("bin/.cache/h/.nuget/packages/live.db", "bin/.cache/h/.nuget/packages/pkg/1.0/live.fwdata",
                    "bin/.cache/h/.nuget/other/live.sqlite"):
            r = self.built(tag=f"# {rel}\n")
            self.put(r, rel)
            self.assertIn("project-data", self.blockers(r), rel)

    def test_a_symlink_is_never_a_package_copy(self):
        r = self.built()
        self.put(r, f"{CONTENT}/NewLangProj.fwdata", TEMPLATE)
        self.put(r, f"{CONTENT}/../../../../some.templates.nuspec")
        self.put(r, "real/NewLangProj.fwdata", TEMPLATE)
        link = Path(r.path, BUILD, "Templates", "NewLangProj.fwdata")
        link.parent.mkdir(parents=True)
        link.symlink_to(Path(r.path, "real/NewLangProj.fwdata"))
        self.assertIn("project-data", self.blockers(r))
