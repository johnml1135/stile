import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from stile.errors import MachineError, UnknownRepo
from stile.machine import load, validate
from tests.fixtures import machine_from_raw, min_raw

ROOT = Path(__file__).resolve().parent.parent


def bad(test, mutate, *, needle=None):
    raw = min_raw()
    mutate(raw)
    with test.assertRaises(MachineError) as ctx:
        validate(raw, source="t")
    if needle:
        test.assertIn(needle, str(ctx.exception))
    return ctx.exception


class DirectRouteTest(unittest.TestCase):
    def test_direct_and_note_parse(self):
        raw = min_raw()
        raw["repos"][0].update(merge="direct", note="commit to main")
        r = validate(raw, source="t").repos[0]
        self.assertEqual((r.merge, r.note), ("direct", "commit to main"))
        self.assertEqual(r.main_source("windows"), "origin")
        self.assertEqual(r.main_source("wsl"), "origin")

    def test_direct_needs_no_listed_merge_placement(self):
        raw = min_raw()
        raw["repos"][0].update(merge="direct", placements=["windows"])
        self.assertEqual(validate(raw, source="t").repos[0].merge, "direct")

    def test_note_defaults_empty_and_is_validated(self):
        self.assertEqual(machine_from_raw(min_raw()).repos[0].note, "")
        bad(self, lambda r: r["repos"][0].update(note=""), needle="note")
        bad(self, lambda r: r["repos"][0].update(note=3), needle="note")
        bad(self, lambda r: r["repos"][0].update(note="a\nb"), needle="note")
        bad(self, lambda r: r["repos"][0].update(note="x" * 301), needle="note")
        bad(self, lambda r: r["repos"][0].update(merge="sideways"), needle='"direct"')

    def test_pr_style_parses_and_validates(self):
        self.assertIsNone(machine_from_raw(min_raw()).repos[0].pr_style)
        for style in ("batch", "single"):
            raw = min_raw()
            raw["repos"][0].update(merge="pr", pr_style=style)
            self.assertEqual(validate(raw, source="t").repos[0].pr_style, style)
        # omitted on a pr repo stays None
        raw = min_raw()
        raw["repos"][0].update(merge="pr")
        self.assertIsNone(validate(raw, source="t").repos[0].pr_style)
        # invalid values/types rejected
        bad(self, lambda r: r["repos"][0].update(merge="pr", pr_style="train"), needle='"batch" or "single"')
        bad(self, lambda r: r["repos"][0].update(merge="pr", pr_style=""), needle='"batch" or "single"')
        bad(self, lambda r: r["repos"][0].update(merge="pr", pr_style=3), needle='"batch" or "single"')
        # non-pr merge routes reject pr_style
        for merge in ("windows", "wsl", "direct"):
            bad(self, lambda r, mg=merge: r["repos"][0].update(merge=mg, pr_style="batch"),
                needle='only applies when merge = "pr"')

    def test_shipped_example_machine_file_loads(self):
        m = load(str(ROOT / "examples" / "machine.example.toml"))
        self.assertEqual(m.machine, "EXAMPLE-PC")
        self.assertEqual(m.repo("example-app").merge, "windows")
        self.assertEqual(m.repo("example-lib").pr_style, "batch")

    def test_example_manifest_parses(self):
        from stile import manifest
        m = load(str(ROOT / "examples" / "machine.example.toml"))
        text = (ROOT / "examples" / "manifest.example.toml").read_text(encoding="utf-8")
        mf = manifest.parse(text, m.repo("example-app"))
        self.assertEqual(mf.tools[0].name, "sccache")

    def test_example_machine_direct_repo(self):
        m = load(str(ROOT / "tests" / "data" / "machine.toml"))
        self.assertEqual(m.repo("example-direct").merge, "direct")
        self.assertIn("run the installer", m.repo("example-direct").note)
        self.assertIn("never merge", m.repo("example-vendor").note)


class LoadTest(unittest.TestCase):
    def test_example_machine_example_loads(self):
        m = load(str(ROOT / "tests" / "data" / "machine.toml"))
        self.assertEqual(len(m.guardrails.rules), 15)
        self.assertEqual([r.id for r in m.guardrails.rules][:3], ["G-PRUNE", "G-WT-ADD", "G-WT-OTHER"])
        self.assertEqual(m.machine, "EXAMPLE-PC")
        self.assertEqual(len(m.repos), 11)
        self.assertEqual(m.repo("example-assistant").worktrees["wsl"], "/home/you/work/assistant.worktrees")
        wsl = m.placements["wsl"]
        self.assertEqual(wsl.disk_gb, 150)
        self.assertEqual([(d.name, d.path) for d in wsl.disks], [("root", "/"), ("work", "/home/you/work")])
        self.assertEqual((wsl.work_vhdx, wsl.work_gb, wsl.work_fstype, wsl.work_mount, wsl.work_label),
                         ("D:\\WSL\\work\\work.vhdx", 550, "btrfs", "/home/you/work", "work"))

    def test_work_volume_keys(self):
        plain = machine_from_raw(min_raw()).placements["wsl"]
        self.assertIsNone(plain.work_vhdx)
        raw = min_raw()
        raw["placements"]["wsl"].update(work_vhdx="D:\\w.vhdx", work_gb=100)
        w = machine_from_raw(raw).placements["wsl"]
        self.assertEqual((w.work_fstype, w.work_mount, w.work_label), ("btrfs", "/home/you/work", "work"))
        bad(self, lambda r: r["placements"]["wsl"].update(work_vhdx="D:\\w.vhdx"), needle="work_gb")
        bad(self, lambda r: r["placements"]["wsl"].update(work_gb=100), needle="work_gb")
        bad(self, lambda r: r["placements"]["wsl"].update(work_vhdx="/mnt/d/w.vhdx", work_gb=100), needle="work_vhdx")
        bad(self, lambda r: r["placements"]["wsl"].update(work_vhdx="D:\\w.vhdx", work_gb=100, work_mount="/mnt/d/x"),
            needle="work_mount")
        bad(self, lambda r: r["placements"]["wsl"].update(work_vhdx="D:\\w.vhdx", work_gb=100, work_mount="/srv/w"),
            needle="work_mount")

    def test_lanes_name_the_jail_variable_and_the_keep_markers(self):
        m = machine_from_raw(min_raw())
        self.assertEqual((m.lanes.env, m.lanes.keep_markers, m.lanes.markers), (None, (), (".stile-keep",)))
        raw = min_raw()
        raw["lanes"] = {"env": "EXAMPLE_LANE_NAME", "keep_markers": [".example-keep", ".stile-keep"]}
        m = machine_from_raw(raw)
        self.assertEqual((m.lanes.env, m.lanes.markers), ("EXAMPLE_LANE_NAME", (".stile-keep", ".example-keep")))
        bad(self, lambda r: r.update(lanes={"env": "not a name"}), needle="lanes.env")
        bad(self, lambda r: r.update(lanes={"keep_markers": ["a/b"]}), needle="keep_markers")
        bad(self, lambda r: r.update(lanes={"keep_markers": [".git"]}), needle=".git")
        bad(self, lambda r: r.update(lanes={"colour": "red"}), needle="lanes.colour")

    def test_lanes_stale_days_with_a_per_repo_override(self):
        m = machine_from_raw(min_raw())
        self.assertEqual((m.lanes.stale_after("example-app"), m.lanes.stale_after(None)), (None, None))
        raw = min_raw()
        name = raw["repos"][0]["name"]
        raw["lanes"] = {"stale_days": 14, "repo_stale_days": {name: 30.5}}
        m = machine_from_raw(raw)
        self.assertEqual((m.lanes.stale_after(name), m.lanes.stale_after("other")), (30.5, 14.0))
        raw["lanes"] = {"stale_days": 14, "repo_stale_days": {name: 0}}
        self.assertIsNone(machine_from_raw(raw).lanes.stale_after(name))  # 0 exempts the repo
        bad(self, lambda r: r.update(lanes={"stale_days": 0}), needle="lanes.stale_days")
        bad(self, lambda r: r.update(lanes={"stale_days": "14"}), needle="lanes.stale_days")
        bad(self, lambda r: r.update(lanes={"repo_stale_days": {"no-such-repo": 3}}), needle="no-such-repo")
        bad(self, lambda r: r.update(lanes={"repo_stale_days": {name: -1}}), needle="repo_stale_days")

    def test_tool_locations_are_optional_machine_keys(self):
        p = machine_from_raw(min_raw()).placements
        self.assertEqual((p["windows"].machine_source, p["wsl"].audit_script), (None, None))
        raw = min_raw()
        raw["placements"]["windows"]["machine_source"] = "D:\\repos\\tools\\machines\\PC.toml"
        raw["placements"]["wsl"]["audit_script"] = "/home/you/tools/audit-deployment.sh"
        p = machine_from_raw(raw).placements
        self.assertEqual(p["windows"].machine_source, "D:\\repos\\tools\\machines\\PC.toml")
        self.assertEqual(p["wsl"].audit_script, "/home/you/tools/audit-deployment.sh")
        bad(self, lambda r: r["placements"]["windows"].update(machine_source="machines/PC.toml"), needle="machine_source")
        bad(self, lambda r: r["placements"]["wsl"].update(audit_script="audit.sh"), needle="audit_script")
        bad(self, lambda r: r["placements"]["wsl"].update(machine_source="D:\\x.toml"), needle="machine_source")

    def test_shared_dirs_key(self):
        self.assertEqual(machine_from_raw(min_raw()).placements["wsl"].shared_dirs, ())
        raw = min_raw()
        raw["placements"]["wsl"]["shared_dirs"] = ["Cache", "tools"]
        self.assertEqual(machine_from_raw(raw).placements["wsl"].shared_dirs, ("Cache", "tools"))
        bad(self, lambda r: r["placements"]["wsl"].update(shared_dirs=["a/b"]), needle="shared_dirs[0]")
        bad(self, lambda r: r["placements"]["wsl"].update(shared_dirs="Cache"), needle="shared_dirs")

    def test_adopt_keep(self):
        m = load(str(ROOT / "tests" / "data" / "machine.toml"))
        self.assertEqual(m.adopt_keep, ())
        self.assertEqual(machine_from_raw(min_raw()).adopt_keep, ())
        raw = min_raw()
        raw["adopt_keep"] = ["/mnt/d/repos/x", "D:/repos/y"]
        self.assertEqual(validate(raw, source="t").adopt_keep, ("/mnt/d/repos/x", "D:/repos/y"))
        bad(self, lambda r: r.update(adopt_keep=["repos/x"]), needle="adopt_keep[0]")
        bad(self, lambda r: r.update(adopt_keep="D:\\x"), needle="adopt_keep")

    def test_digest_is_sha256_of_bytes_and_stable(self):
        path = ROOT / "tests" / "data" / "machine.toml"
        expected = hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
        self.assertEqual(load(str(path)).digest, expected)
        self.assertEqual(load(str(path)).digest, load(str(path)).digest)

    def test_digest_ignores_crlf_line_endings(self):
        raw = (ROOT / "tests" / "data" / "machine.toml").read_bytes().replace(b"\r\n", b"\n")
        with tempfile.TemporaryDirectory() as d:
            lf, crlf = Path(d, "lf.toml"), Path(d, "crlf.toml")
            lf.write_bytes(raw)
            crlf.write_bytes(raw.replace(b"\n", b"\r\n"))
            self.assertEqual(load(str(lf)).digest, load(str(crlf)).digest)
            self.assertEqual(load(str(lf)).digest, hashlib.sha256(raw).hexdigest())

    def test_missing_and_malformed_files_raise_machine_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(MachineError):
                load(os.path.join(tmp, "nope.toml"))
            broken = os.path.join(tmp, "b.toml")
            Path(broken).write_text("schema = = 1\n")
            with self.assertRaises(MachineError):
                load(broken)

    def test_unknown_repo(self):
        with self.assertRaises(UnknownRepo) as ctx:
            machine_from_raw(min_raw()).repo("zzz")
        self.assertEqual(ctx.exception.exit_code, 1)


class SchemaTest(unittest.TestCase):
    def test_minimal_machine_is_valid_with_defaults(self):
        m = machine_from_raw(min_raw())
        self.assertEqual(m.schema, 1)
        self.assertEqual(set(m.placements), {"windows", "wsl"})
        self.assertEqual(m.guardrails.rules, ())

    def test_windows_only_machine(self):
        raw = min_raw()
        del raw["placements"]["wsl"]
        raw["repos"][0]["placements"] = ["windows"]
        m = machine_from_raw(raw)
        self.assertEqual(set(m.placements), {"windows"})

    def test_every_key_default_and_type(self):
        cases = [
            # (path of keys, default read from the Machine, a wrong-typed value)
            (("placements", "windows", "git"), lambda m: m.placements["windows"].git, "C:\\Program Files\\Git\\cmd\\git.exe", 5),
            (("placements", "windows", "gh"), lambda m: m.placements["windows"].gh, "C:\\Program Files\\GitHub CLI\\gh.exe", 5),
            (("placements", "windows", "bridge_port"), lambda m: m.placements["windows"].bridge_port, 9418, "x"),
            (("placements", "windows", "defender_exclusions"), lambda m: m.placements["windows"].defender_exclusions, (), "x"),
            (("placements", "windows", "disks"), lambda m: m.placements["windows"].disks, (), []),
            (("placements", "windows", "build", "max_build_jobs"), lambda m: m.placements["windows"].build.max_build_jobs, 8, "x"),
            (("placements", "windows", "build", "sccache_port"), lambda m: m.placements["windows"].build.sccache_port, 4326, "x"),
            (("placements", "windows", "build", "sccache_dir"), lambda m: m.placements["windows"].build.sccache_dir, None, 5),
            (("placements", "wsl", "build", "sccache_port"), lambda m: m.placements["wsl"].build.sccache_port, 4226, "x"),
            (("placements", "windows", "build", "env"), lambda m: dict(m.placements["windows"].build.env), {}, []),
            (("placements", "windows", "admit", "reserve_mem_gb"), lambda m: m.placements["windows"].admit.reserve_mem_gb, 6.0, "x"),
            (("placements", "windows", "admit", "load_per_core"), lambda m: m.placements["windows"].admit.load_per_core, 2.5, "x"),
            (("placements", "wsl", "python"), lambda m: m.placements["wsl"].python, "/usr/bin/python3", 5),
            (("placements", "wsl", "git"), lambda m: m.placements["wsl"].git, "/usr/bin/git", 5),
            (("placements", "wsl", "gh"), lambda m: m.placements["wsl"].gh, "/usr/bin/gh", 5),
            (("placements", "wsl", "bridge_port"), lambda m: m.placements["wsl"].bridge_port, 9419, "x"),
            (("placements", "wsl", "networking"), lambda m: m.placements["wsl"].networking, "mirrored", 5),
            (("placements", "wsl", "disks"), lambda m: [(d.name, d.path, d.warn_gb, d.block_gb) for d in m.placements["wsl"].disks],
             [("root", "/", 75, 25)], []),
            (("placements", "wsl", "build", "nice"), lambda m: m.placements["wsl"].build.nice, 10, "x"),
            (("placements", "wsl", "build", "ionice_class"), lambda m: m.placements["wsl"].build.ionice_class, 3, "x"),
            (("placements", "wsl", "build", "max_build_jobs"), lambda m: m.placements["wsl"].build.max_build_jobs, 12, "x"),
            (("placements", "wsl", "reclaim", "floor_mb"), lambda m: m.placements["wsl"].reclaim.floor_mb, 6144, "x"),
            (("placements", "wsl", "reclaim", "min_excess_mb"), lambda m: m.placements["wsl"].reclaim.min_excess_mb, 256, "x"),
            (("placements", "wsl", "reclaim", "interval_s"), lambda m: m.placements["wsl"].reclaim.interval_s, 60, "x"),
            (("repos", 0, "main"), lambda m: m.repos[0].main, "main", 5),
            (("repos", 0, "worktrees"), lambda m: dict(m.repos[0].worktrees),
             {"windows": "D:\\repos\\r.worktrees", "wsl": "/home/you/work/r.worktrees"}, []),
            (("guardrails", "agent_env"), lambda m: m.guardrails.agent_env,
             ("CLAUDECODE", "CODEX_THREAD_ID", "CODEX_SANDBOX", "PI_CODING_AGENT", "ANTIGRAVITY_AGENT"), "x"),
        ]
        for keys, read, default, wrong in cases:
            with self.subTest(key=".".join(map(str, keys)), part="default"):
                self.assertEqual(read(machine_from_raw(min_raw())), default)
            with self.subTest(key=".".join(map(str, keys)), part="type"):
                raw = min_raw()
                node = raw
                for k in keys[:-1]:
                    if isinstance(k, str):
                        node = node.setdefault(k, {})
                    else:
                        node = node[k]
                node[keys[-1]] = wrong
                with self.assertRaises(MachineError) as ctx:
                    validate(raw, source="t")
                self.assertIn(str(keys[-1]), str(ctx.exception))

    def test_required_keys(self):
        for keys in [("schema",), ("machine",), ("placements", "windows", "repos_root"), ("placements", "windows", "python"),
                     ("placements", "wsl", "distro"), ("placements", "wsl", "user"), ("placements", "wsl", "repos_root"),
                     ("placements", "wsl", "vhdx"), ("placements", "wsl", "disk_gb"),
                     ("repos", 0, "name"), ("repos", 0, "merge"), ("repos", 0, "placements"), ("repos", 0, "origin")]:
            with self.subTest(key=keys):
                def drop(raw, keys=keys):
                    node = raw
                    for k in keys[:-1]:
                        node = node[k]
                    del node[keys[-1]]
                bad(self, drop, needle=str(keys[-1]))

    def test_unknown_key_refused(self):
        raw = {**min_raw(), "extra": 1}
        with self.assertRaises(MachineError):
            validate(raw, source="t")
        bad(self, lambda r: r["placements"]["windows"].update(bogus=1), needle="bogus")
        bad(self, lambda r: r["repos"][0].update(bogus=1), needle="bogus")

    def test_top_level_validation(self):
        bad(self, lambda r: r.update(schema=2), needle="schema")
        bad(self, lambda r: r.update(machine="has space"), needle="machine")
        bad(self, lambda r: r["placements"].pop("windows"), needle="windows")

    def test_placement_value_validation(self):
        w = lambda r: r["placements"]["windows"]
        l = lambda r: r["placements"]["wsl"]
        for name, mutate in [
            ("windows repos_root relative", lambda r: w(r).update(repos_root="repos")),
            ("windows python not absolute", lambda r: w(r).update(python="python.exe")),
            ("bridge_port low", lambda r: w(r).update(bridge_port=80)),
            ("bridge_port high", lambda r: w(r).update(bridge_port=70000)),
            ("bridge_port bool", lambda r: w(r).update(bridge_port=True)),
            ("wsl distro bad", lambda r: l(r).update(distro="a b")),
            ("wsl repos_root under mnt", lambda r: l(r).update(repos_root="/mnt/d/work")),
            ("wsl repos_root outside home", lambda r: l(r).update(repos_root="/srv/work")),
            ("wsl python under .local", lambda r: l(r).update(python="/home/you/.local/bin/python3")),
            ("wsl git is the shim", lambda r: l(r).update(git="/usr/local/bin/git")),
            ("disk_gb low", lambda r: l(r).update(disk_gb=63)),
            ("disk_gb high", lambda r: l(r).update(disk_gb=4097)),
            ("networking", lambda r: l(r).update(networking="nat")),
            ("vhdx not a windows path", lambda r: l(r).update(vhdx="/mnt/d/ext4.vhdx")),
            ("disk block >= warn", lambda r: w(r).update(disks={"h": {"path": "D:\\", "warn_gb": 10, "block_gb": 10}})),
            ("disk path not a root", lambda r: w(r).update(disks={"h": {"path": "D:\\repos", "warn_gb": 10, "block_gb": 5}})),
            ("nice on windows", lambda r: w(r).update(build={"nice": 5})),
            ("nice range", lambda r: l(r).update(build={"nice": 20})),
            ("ionice range", lambda r: l(r).update(build={"ionice_class": 4})),
            ("max_build_jobs 0", lambda r: l(r).update(build={"max_build_jobs": 0})),
            ("sccache_port low", lambda r: l(r).update(build={"sccache_port": 80})),
            ("sccache_port shared with the other placement", lambda r: w(r).update(build={"sccache_port": 4226})),
            ("sccache_port set through env", lambda r: l(r).update(build={"env": {"SCCACHE_SERVER_PORT": "1"}})),
            ("admit load 0", lambda r: l(r).update(admit={"load_per_core": 0})),
            ("admit reserve negative", lambda r: l(r).update(admit={"reserve_mem_gb": -1})),
            ("reclaim floor", lambda r: l(r).update(reclaim={"floor_mb": 1023})),
            ("reclaim interval low", lambda r: l(r).update(reclaim={"interval_s": 14})),
            ("reclaim interval high", lambda r: l(r).update(reclaim={"interval_s": 3601})),
            ("reclaim on windows", lambda r: w(r).update(reclaim={"floor_mb": 2048})),
        ]:
            with self.subTest(name):
                bad(self, mutate)

    def test_repo_value_validation(self):
        r0 = lambda r: r["repos"][0]
        for name, mutate in [
            ("name", lambda r: r0(r).update(name="a b")),
            ("merge", lambda r: r0(r).update(merge="both")),
            ("placements empty", lambda r: r0(r).update(placements=[])),
            ("placements unknown", lambda r: r0(r).update(placements=["mac"])),
            ("origin", lambda r: r0(r).update(origin="git@github.com:x/y.git")),
            ("main", lambda r: r0(r).update(main="")),
            ("duplicate name", lambda r: r["repos"].append(dict(r0(r)))),
            ("worktrees relative", lambda r: r0(r).update(worktrees={"windows": "wt"})),
            ("worktrees for unlisted placement", lambda r: r0(r).update(placements=["windows"], worktrees={"wsl": "/home/you/x"})),
        ]:
            with self.subTest(name):
                bad(self, mutate)

    def test_guardrail_validation(self):
        rule = lambda: {"id": "G-X", "match": {"argv": ["git", "x"]}, "use": "u", "why": "w"}
        for name, mutate in [
            ("rule id", lambda r: r.update(guardrails={"rules": [{**rule(), "id": "X-1"}]})),
            ("rule missing why", lambda r: r.update(guardrails={"rules": [{k: v for k, v in rule().items() if k != "why"}]})),
            ("rule no match", lambda r: r.update(guardrails={"rules": [{**rule(), "match": {}}]})),
            ("rule unknown match key", lambda r: r.update(guardrails={"rules": [{**rule(), "match": {"zzz": 1}}]})),
            ("rule bad regex", lambda r: r.update(guardrails={"rules": [{**rule(), "match": {"regex": "("}}]})),
            ("rule enforcers", lambda r: r.update(guardrails={"rules": [{**rule(), "enforcers": ["vim"]}]})),
            ("rule placements", lambda r: r.update(guardrails={"rules": [{**rule(), "placements": ["mac"]}]})),
        ]:
            with self.subTest(name):
                bad(self, mutate)

    def test_retired_guardrail_keys_are_accepted_and_ignored(self):
        raw = min_raw()
        raw["guardrails"] = {"warn_hours": 1.0, "idle_gap_s": 300}
        self.assertFalse(hasattr(machine_from_raw(raw).guardrails, "warn_hours"))

    def test_rule_defaults_and_derived_enforcers(self):
        raw = min_raw()
        raw["guardrails"] = {"rules": [
            {"id": "G-A", "match": {"argv": ["git", "worktree", "prune"]}, "use": "u", "why": "w"},
            {"id": "G-B", "match": {"argv": ["pkill", "-f"]}, "use": "u", "why": "w"},
            {"id": "G-C", "match": {"regex": "x"}, "use": "u", "why": "w", "placements": ["wsl"]},
            {"id": "G-D", "match": {"argv": ["git"], "git_head_is_main": True}, "use": "u", "why": "w",
             "enforcers": ["shim"]},
        ]}
        a, b, c, d = machine_from_raw(raw).guardrails.rules
        self.assertEqual(a.placements, ("windows", "wsl"))
        self.assertEqual(a.enforcers, ("shim", "claude", "codex"))
        self.assertEqual(b.enforcers, ("claude", "codex"))
        self.assertEqual(c.enforcers, ("claude",))
        self.assertEqual(c.placements, ("wsl",))
        self.assertEqual(d.enforcers, ("shim",))
        self.assertEqual(a.match.argv, ("git", "worktree", "prune"))
        self.assertFalse(a.match.git_head_is_main)
        self.assertTrue(d.match.git_head_is_main)


class PurityTest(unittest.TestCase):
    def test_retired_keys_are_unknown(self):
        for key, value in (("legacy_url", "http://127.0.0.1:8766"), ("legacy_token_file", "C:\\t\\tok"),
                           ("legacy_cli", ["x"])):
            bad(self, lambda r, key=key, value=value: r["placements"]["windows"].update({key: value}), needle=key)
        bad(self, lambda r: r["placements"]["wsl"].update(legacy_url="http://127.0.0.1:8766"), needle="legacy_url")
        bad(self, lambda r: r["repos"][0].update(legacy=True), needle="legacy")

    def test_validate_takes_no_environment(self):
        with self.assertRaises(TypeError):
            validate(min_raw(), source="t", env={})

    def test_argv_with_argv_any_refused(self):
        bad(self, lambda r: r.update(guardrails={"rules": [{"id": "G-X", "use": "u", "why": "w", "match": {
            "argv": ["git"], "argv_any": [["git", "x"]]}}]}), needle="argv_any")


class CrossKeyTest(unittest.TestCase):
    def test_v1_to_v5(self):
        def v1(r):
            r["placements"]["windows"]["bridge_port"] = 9419
        def v2_mnt(r):
            r["repos"][0]["worktrees"] = {"wsl": "/mnt/d/wt"}
        def v2_unc(r):
            r["repos"][0]["worktrees"] = {"windows": "\\\\wsl.localhost\\Ubuntu\\home\\you\\wt"}
        def v3(r):
            del r["placements"]["wsl"]
            r["repos"][0]["merge"] = "wsl"
            r["repos"][0]["placements"] = ["windows"]
        def v3_unlisted(r):
            r["repos"][0]["merge"] = "wsl"
            r["repos"][0]["placements"] = ["windows"]
        def v4_dup(r):
            rule = {"id": "G-X", "match": {"regex": "x"}, "use": "u", "why": "w"}
            r["guardrails"] = {"rules": [rule, dict(rule)]}
        def v4_argv(r):
            r["guardrails"] = {"rules": [{"id": "G-X", "match": {"argv": []}, "use": "u", "why": "w"}]}
        def v4_argv_any(r):
            r["guardrails"] = {"rules": [{"id": "G-X", "match": {"argv_any": [["git"], []]}, "use": "u", "why": "w"}]}
        def v4_cwd(r):
            r["guardrails"] = {"rules": [{"id": "G-X", "match": {"cwd_under": "relative/dir"}, "use": "u", "why": "w"}]}
        def v5(r):
            del r["placements"]["wsl"]
        for name, mutate in [("V1", v1), ("V2 mnt", v2_mnt), ("V2 unc", v2_unc), ("V3 merge wsl, no wsl", v3),
                             ("V3 merge placement not listed", v3_unlisted), ("V4 duplicate id", v4_dup),
                             ("V4 empty argv", v4_argv), ("V4 empty argv_any prefix", v4_argv_any),
                             ("V4 cwd_under relative", v4_cwd), ("V5", v5)]:
            with self.subTest(name):
                bad(self, mutate)

    def test_v4_cwd_under_other_fs_and_absolute_are_valid(self):
        raw = min_raw()
        raw["guardrails"] = {"rules": [
            {"id": "G-A", "match": {"cwd_under": "{other_fs}"}, "use": "u", "why": "w"},
            {"id": "G-B", "match": {"cwd_under": "/srv"}, "use": "u", "why": "w"},
            {"id": "G-C", "match": {"cwd_under": "D:\\x"}, "use": "u", "why": "w"},
        ]}
        self.assertEqual(len(machine_from_raw(raw).guardrails.rules), 3)

    def test_wsl_repos_root_under_mnt_refused(self):
        bad(self, lambda r: r["placements"]["wsl"].update(repos_root="/mnt/d/repos"), needle="repos_root")

    def test_build_env_refused_keys(self):
        for key in ["PATH", "HOME", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "STILE_X", "Path"]:
            with self.subTest(key):
                bad(self, lambda r, key=key: r["placements"]["windows"].update(build={"env": {key: "1"}}), needle=key)
        bad(self, lambda r: r["placements"]["windows"].update(build={"env": {"1BAD": "1"}}), needle="1BAD")
        bad(self, lambda r: r["placements"]["windows"].update(build={"env": {"OK": 1}}), needle="OK")
        m = machine_from_raw({**min_raw(), "placements": {**min_raw()["placements"],
                                                          "windows": {**min_raw()["placements"]["windows"],
                                                                      "build": {"env": {"DOTNET_NOLOGO": "1"}}}}})
        self.assertEqual(dict(m.placements["windows"].build.env), {"DOTNET_NOLOGO": "1"})


class FactsTest(unittest.TestCase):
    def machine(self):
        raw = min_raw()
        raw["repos"] = [
            {"name": "pr", "merge": "pr", "placements": ["windows", "wsl"], "origin": "https://github.com/x/pr"},
            {"name": "win", "merge": "windows", "placements": ["windows", "wsl"], "origin": "https://github.com/x/win"},
            {"name": "lin", "merge": "wsl", "placements": ["windows", "wsl"], "origin": "https://github.com/x/lin",
             "worktrees": {"wsl": "/home/you/work/l.worktrees"}},
            {"name": "only", "merge": "pr", "placements": ["windows"], "origin": "https://github.com/x/only", "main": "master"},
        ]
        return machine_from_raw(raw)

    def test_main_source_rows(self):
        m = self.machine()
        for p in ("windows", "wsl"):
            self.assertEqual(m.repo("pr").main_source(p), "origin")
        self.assertEqual(m.repo("win").main_source("windows"), "origin")
        self.assertEqual(m.repo("win").main_source("wsl"), "windows")
        self.assertEqual(m.repo("lin").main_source("wsl"), "origin")
        self.assertEqual(m.repo("lin").main_source("windows"), "wsl")

    def test_clone_bridge_and_remote(self):
        m = self.machine()
        self.assertEqual(m.repo("win").clone(m, "windows"), "D:\\repos\\win")
        self.assertEqual(m.repo("win").clone(m, "wsl"), "/home/you/work/win")
        self.assertEqual(m.repo("win").bridge_url(m, "windows"), "git://127.0.0.1:9418/win")
        self.assertEqual(m.repo("win").bridge_url(m, "wsl"), "git://127.0.0.1:9419/win")
        self.assertEqual(m.repo("win").other_remote("windows"), "wsl")
        self.assertEqual(m.repo("win").other_remote("wsl"), "windows")

    def test_repo_at_by_clone_and_worktree_root(self):
        m = self.machine()
        self.assertEqual(m.repo_at("D:\\repos\\win", "windows").name, "win")
        self.assertEqual(m.repo_at("d:/repos/win/src/x", "windows").name, "win")
        self.assertEqual(m.repo_at("D:\\repos\\win.worktrees\\feat", "windows").name, "win")
        self.assertEqual(m.repo_at("/home/you/work/lin/a", "wsl").name, "lin")
        self.assertEqual(m.repo_at("/home/you/work/l.worktrees/feat", "wsl").name, "lin")
        self.assertIsNone(m.repo_at("/home/you/work/winner", "wsl"))
        self.assertIsNone(m.repo_at("D:\\repos\\winner", "windows"))
        self.assertIsNone(m.repo_at("/home/you/work/only", "wsl"))
        self.assertIsNone(m.repo_at("D:\\other", "windows"))

    def test_to_json_roundtrips_through_json(self):
        import json
        m = self.machine()
        text = json.dumps(m.to_json())
        self.assertIn("\"merge\": \"wsl\"", text)


class BackgroundMemoryMaxTest(unittest.TestCase):
    def test_default_off_own_size_and_a_floor_of_1g_per_placement(self):
        def load_(p, value=None):
            raw = min_raw()
            if value is not None:
                raw["placements"][p]["background_memory_max"] = value
            return validate(raw, source="t").placements[p].background_memory_max
        for p in ("windows", "wsl"):
            self.assertEqual(load_(p), 8 * 2 ** 30, p)
            self.assertEqual(load_(p, "1G"), 2 ** 30)
            self.assertEqual(load_(p, "20G"), 20 * 2 ** 30)
            for value in ("off", "OFF", "none", "None"):
                self.assertIsNone(load_(p, value), value)
            for value in ("8g", "8GB", "8192M"):
                self.assertEqual(load_(p, value), 8 * 2 ** 30, value)
            for value in ("8", "120M", "1023M", "0", 8, "infinity"):
                bad(self, lambda raw: raw["placements"][p].update(background_memory_max=value),
                    needle=f"placements.{p}.background_memory_max")


class AgyPruneConfigTest(unittest.TestCase):
    def test_defaults_and_overrides(self):
        from stile.machine import AgyPruneFacts
        self.assertIsNone(machine_from_raw(min_raw()).placements["wsl"].agy_prune)
        raw = min_raw()
        raw["placements"]["wsl"]["agy_prune"] = {}
        self.assertEqual(
            machine_from_raw(raw).placements["wsl"].agy_prune,
            AgyPruneFacts(root="/home/you/.gemini/antigravity-cli", keep_days=7.0, report_only=False),
        )
        raw = min_raw()
        raw["placements"]["wsl"]["agy_prune"] = {"root": "~/custom-agy", "keep_days": 14, "report_only": True}
        self.assertEqual(
            machine_from_raw(raw).placements["wsl"].agy_prune,
            AgyPruneFacts(root="/home/you/custom-agy", keep_days=14.0, report_only=True),
        )

    def test_validation_errors(self):
        bad(self, lambda r: r["placements"]["wsl"].update(agy_prune={"keep_days": 0.5}), needle="at least 1")
        bad(self, lambda r: r["placements"]["wsl"].update(agy_prune={"keep_days": float("nan")}), needle="finite")
        bad(self, lambda r: r["placements"]["wsl"].update(agy_prune={"keep_days": float("inf")}), needle="finite")
        bad(self, lambda r: r["placements"]["wsl"].update(agy_prune={"keep_days": float("-inf")}), needle="finite")
        bad(self, lambda r: r["placements"]["wsl"].update(agy_prune={"keep_days": "7"}), needle="number")
        bad(self, lambda r: r["placements"]["wsl"].update(agy_prune={"root": "relative/path"}), needle="absolute")
        bad(self, lambda r: r["placements"]["wsl"].update(agy_prune={"report_only": "yes"}), needle="true or false")
        bad(self, lambda r: r["placements"]["wsl"].update(agy_prune={"bogus": 1}), needle="unknown key")
        bad(self, lambda r: r["placements"]["windows"].update(agy_prune={}), needle="unknown key")


if __name__ == "__main__":
    unittest.main()
