"""`stile cpu report` (stile/cpureport.py): query construction, the report from a fake store, missing data, the digest files
and the timer units. No network and no live store."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from stile import cpureport as c
from stile import metrics, metrics_manifest, paths as paths_mod
from stile.errors import StileError
from tests.test_metrics import M

HOME = "/home/you"
LPATHS = paths_mod.paths_for("wsl", {"HOME": HOME})
UNIT = "/user.slice/user-1000.slice/user@1000.service/stile.slice/stile-normal.slice/"
AGENT = "/user.slice/user-1000.slice/user@1000.service/stile.slice/stile-agents.slice/pane-w1-p2.scope"


class PaneOfTest(unittest.TestCase):
    def test_sibling_and_guard_scopes_map_to_the_pane(self):
        for unit in ("pane-w4-p3.scope", "pane-w4-p3-1.scope", "pane-w4-p3-1234.scope"):
            self.assertEqual(c.pane_of("/x/stile-agents.slice/" + unit), "w4:p3", unit)
        self.assertIsNone(c.pane_of("/x/stile-agents.slice/herdr-server.scope"))

    def test_letter_ids_map_too(self):
        for pane in ("w1:p2", "w1:pJZ", "w3:p7P", "w3:p7W", "w4:p3", "w1:pK2", "w1:pKD"):
            base = "pane-" + pane.replace(":", "-")
            for suffix in ("", "-1", "-23456"):
                self.assertEqual(c.pane_of(f"/x/stile-agents.slice/{base}{suffix}.scope"), pane, base + suffix)


class Fake:
    """A store: (substring of the query, rows) in order; the first match answers, anything else is empty."""
    def __init__(self, *rules, fail=()):
        self.rules, self.fail, self.asked = list(rules), fail, []

    def __call__(self, promql):
        self.asked.append(promql)
        for needle in self.fail:
            if needle in promql:
                raise StileError(f"boom on {needle}")
        for needle, rows in self.rules:
            if needle in promql:
                return [({k: v for k, v in lab.items()}, val) for lab, val in rows]
        return []


def fake_owner(id_):
    return {"state": "live", "where": "repo/wt", "cmd": "run-tests"}


def build(q, since_s, **kw):
    return c.build_report(q, since_s, owner=kw.pop("owner", fake_owner), **kw)


def scalar(v):
    return [({}, v)]


def full_store(span=86400, **kw):
    rules = [
        ("container_fs_writes_bytes_total", kw.pop("fs_writes", [])),  # empty on WSL: the io controller is not delegated
        ("count(count by (cpu)", scalar(20)),
        ("min_over_time(timestamp(node_load1)", scalar(span)),
        ("avg_over_time(sum(rate(node_cpu_seconds_total", scalar(18.0)),
        ("quantile_over_time(0.95, sum(rate(node_cpu", scalar(19.0)),
        ("max_over_time(sum(rate(node_cpu", scalar(19.5)),
        ("avg_over_time(node_load1", scalar(30.0)),
        ("quantile_over_time(0.95, node_load1", scalar(50.0)),
        ("max_over_time(node_load1", scalar(70.0)),
        ("(node_load1 > bool 20)", scalar(1.0)),
        ("(node_load1 > bool 40)", scalar(0.25)),
        ("> bool 0.1)", scalar(0.9)),
        ("> bool 0.5)", scalar(0.3)),
        ("avg_over_time(rate(node_pressure_cpu_waiting", scalar(0.2)),
        ("max_over_time(rate(node_pressure_cpu_waiting", scalar(0.5)),
        ("avg_over_time(rate(container_pressure_cpu_waiting", [({"id": UNIT.rstrip("/")}, 0.01)]),
        ("max_over_time(rate(container_pressure_cpu_waiting", [({"id": UNIT.rstrip("/")}, 0.05)]),
        ("topk(8, sum by (groupname)(increase(namedprocess", [({"groupname": "rustfmt"}, 7200.0), ({"groupname": "claude"}, 3600.0),
                                                              ({"groupname": "rustc"}, 1800.0)]),
        ('{id=~".*[.](scope|service)"}', [({"id": UNIT + "stile-run-a.scope"}, 36000.0), ({"id": AGENT}, 20000.0),
                                  ({"id": UNIT + "stile-metrics-vm.service"}, 100.0)]),
        ('{id=~".*/stile-(agents', [({"id": UNIT.rstrip("/")}, 36000.0)]),
        ("sum(increase(node_cpu_seconds_total", scalar(100000.0)),
        ("sum(increase(namedprocess_namegroup_cpu_seconds_total[", scalar(12600.0)),
        ("sum(increase(container_cpu_usage_seconds_total{id=~\".*[.](scope", scalar(56100.0)),
        ("node_memory_MemTotal_bytes - node", scalar(20 * 2 ** 30)), ("node_memory_MemTotal_bytes\"", scalar(0)),
        ("namedprocess_namegroup_write_bytes", [({"groupname": "cargo"}, 5 * 2 ** 30)]),
        ("stile_run_write_bytes_total", [({"class": "normal", "repo": "r", "kind": "cargo"}, 3 * 2 ** 30)]),
        ("stile_run_io_estimated_total", scalar(2.0)), ("sum(increase(stile_run_total", scalar(4.0)),
        ("node_disk_written_bytes_total", [({"device": "sdd"}, 9 * 2 ** 30)]),
        ("stile-(metrics-", [({"id": UNIT + "stile-metrics-vm.service"}, 100.0)]),
        ('groupname="stile"', scalar(50.0)),
        ("count_over_time((rate(node_pressure_cpu", scalar(60.0)),
        ("sum by (groupname)(sum_over_time", [({"groupname": "rustfmt"}, 18000.0), ({"groupname": "rustc"}, 60.0)]),
    ]
    rules += list(kw.pop("extra", ()))
    return Fake(*rules, **kw)


class QueryTest(unittest.TestCase):
    def test_window_is_seconds_with_a_floor(self):
        self.assertEqual(c.window(3600), "3600s")
        self.assertEqual(c.window(5), "60s")

    def test_subqueries_step_by_a_minute_over_the_window(self):
        self.assertIn("[86400s:1m]", c.q_busy("86400s")["p95"])
        self.assertIn("quantile_over_time(0.95", c.q_busy("1s")["p95"])

    def test_load_thresholds_use_the_core_count(self):
        qs = c.q_load("3600s", 20)
        self.assertIn("> bool 20", qs["over1x"])
        self.assertIn("> bool 40", qs["over2x"])

    def test_admit_refusals_list_cpu_pressure(self):
        f = Fake(("stile_admit_decisions_total", [({"reason": "cpu_pressure"}, 7.0), ({"reason": "memory"}, 2.0)]))
        out = c.det_refusals(f, "3600s")
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["rows"][0], {"name": "cpu_pressure", "count": 7.0})

    def test_disk_section_leads_with_cgroups_and_labels_group_writes_as_including_children(self):
        text = c.report_text(build(full_store(), 86400))
        self.assertIn("disk writes by cgroup: not available here", text)
        self.assertIn("INCLUDES REAPED CHILDREN", text)
        self.assertIn("normal/r/cargo 3.0 GiB", text)
        self.assertIn("2 of 4 runs are getrusage estimates", text)
        self.assertLess(text.index("disk writes by cgroup"), text.index("disk writes by process group"))

    def test_disk_section_shows_per_cgroup_writes_when_the_series_exists(self):
        store = full_store(fs_writes=[({"id": UNIT + "stile-run-a.scope"}, 2 ** 30)])
        d = build(store, 86400)["disk"]
        self.assertEqual(d["cgroups"][0]["bytes"], 2 ** 30)
        self.assertIn("stile-run-a.scope 1.0 GiB", c.report_text(build(store, 86400)))

    def test_admit_waits_report_count_median_and_max_by_reason(self):
        f = Fake(("stile_admit_wait_seconds_count", scalar(4.0)), ("histogram_quantile", scalar(12.0)), ("max_over_time", scalar(788.0)),
                 ("stile_admit_decisions_total", [({"reason": "cpu_pressure"}, 3.0), ({"reason": "build_jobs"}, 1.0)]))
        out = c.det_refusals(f, "3600s")
        self.assertEqual(out["waits"], {"count": 4.0, "median_s": 12.0, "max_s": 788.0})
        r = build(f, 3600)
        text = c.report_text(r)
        self.assertIn("(e) 4 asks waited (median 12 s, max 788 s) by reason: cpu_pressure 3, build_jobs 1", text)

    def test_no_query_has_a_backslash_in_a_string(self):
        w = "3600s"
        every = [c.q_cores(), c.q_span(w), c.q_groups(w), c.q_units(w), c.q_classes(w), c.q_runs(w), c.q_background_while_stalled(w),
                 c.q_noop_work(), c.q_refusals(w), *c.q_waits(w).values(), *c.q_busy(w).values(), *c.q_load(w, 20).values(), *c.q_psi(w).values(),
                 *c.q_class_psi(w).values(), *c.q_mem(w).values(), *c.q_disk(w).values(), *c.q_overhead(w).values(),
                 *c.q_coverage(w).values(), *c.q_over_groups(w).values(), *c.q_psi_over(w).values(), *c.q_asked_used(w).values()]
        for q in every:
            self.assertNotIn("\\", q)
            self.assertEqual(q.count("("), q.count(")"), q)
            self.assertEqual(q.count("{"), q.count("}"), q)

    def test_unit_piles_take_leaf_cgroups_only(self):
        self.assertIn("[.](scope|service)", c.q_units("60s"))
        self.assertNotIn("slice", c.q_units("60s").replace("[.](scope|service)", ""))

    def test_the_stile_series_names_are_the_ones_101_and_102_write(self):
        self.assertIn("stile_run_cpu_seconds_total", c.q_runs("60s"))
        self.assertIn("stile_lease_declared_jobs", c.q_asked_used("60s")["asked"])
        self.assertIn("stile_lease_used_cpu_cores", c.q_asked_used("60s")["used"])


class ReportTest(unittest.TestCase):
    def setUp(self):
        self.r = build(full_store(), 86400, now=1_800_000_000)
        self.text = c.report_text(self.r)

    def test_utilisation(self):
        u = self.r["utilisation"]
        self.assertEqual(u["busy_cores"], {"mean": 18.0, "p95": 19.0, "max": 19.5})
        self.assertAlmostEqual(u["load1_pct_of_cores"]["p95"], 250.0)
        self.assertAlmostEqual(u["load1_over_1x_cores_pct"], 100.0)
        self.assertAlmostEqual(u["load1_over_2x_cores_pct"], 25.0)
        self.assertEqual(u["cpu_stall_time_pct"], {"over10": 90.0, "over50": 30.0})

    def test_psi_is_the_primary_oversubscription_line_and_load_says_what_it_counts(self):
        lines = self.text.splitlines()
        i = next(n for n, x in enumerate(lines) if x.startswith("UTILISATION"))
        self.assertIn("busy cores", lines[i + 1])
        self.assertIn("cpu PSI some", lines[i + 2])
        self.assertIn("above 10% for 90%", lines[i + 2])
        self.assertIn("load1 (also counts IO wait, lags)", lines[i + 3])
        self.assertNotIn("over 200%", self.text)

    def test_piles_have_a_share_of_the_machine_and_the_lower_bound_mark(self):
        rows = self.r["piles"]["process_groups"]["rows"]
        self.assertEqual(rows[0]["name"], "rustfmt")
        self.assertAlmostEqual(rows[0]["core_hours"], 2.0)
        self.assertAlmostEqual(rows[0]["share_pct"], 100 * 7200 / (20 * 86400))
        self.assertTrue(self.r["piles"]["process_groups"]["lower_bound"])
        self.assertIn("LOWER BOUND", self.text)
        self.assertEqual(self.r["piles"]["coverage"]["process_groups_pct"], 12.6)

    def test_units_carry_their_class(self):
        names = [u["name"] for u in self.r["piles"]["units"]["rows"]]
        self.assertIn("stile-run-a.scope [normal]", names)
        self.assertEqual(self.r["piles"]["classes"]["rows"][0]["name"], "normal")

    def test_psi_by_class(self):
        self.assertEqual(self.r["psi"]["classes"]["normal"], {"mean": 0.01, "max": 0.05})
        self.assertAlmostEqual(self.r["psi"]["host"]["cpu_mean"], 0.2)

    def test_detector_a_flags_a_kind_with_a_large_share_while_over_100(self):
        a = self.r["waste"]["over_subscribed_command_kinds"]
        self.assertEqual([x["name"] for x in a["flagged"]], ["rustfmt"])
        self.assertAlmostEqual(a["flagged"][0]["share_pct"], 100 * 18000 / (20 * 60 * 60))
        self.assertIn("rustfmt", self.text)

    def test_stile_series_missing_says_no_data_yet(self):
        self.assertEqual(self.r["waste"]["asked_vs_used"]["status"], "pending")
        self.assertIn("no data yet (needs #101)", self.text)
        self.assertIn("no data yet (needs #102)", self.text)
        self.assertEqual(len(self.r["waste"]["pending"]), 3)

    def test_pull_back_skips_interactive_work_and_stiles_own_units(self):
        names = [x["name"] for x in self.r["pull_back"]["rows"]]
        self.assertEqual(names[0], "stile-run-a.scope [normal]")
        self.assertFalse(any("pane-" in n or "metrics" in n for n in names))
        self.assertIn("rustfmt", " ".join(names))  # topped up from process groups (lower bound)
        self.assertEqual(self.r["pull_back"]["cpu_stall_over_50_pct_of_time"], 30.0)
        self.assertEqual(self.r["pull_back"]["load1_over_2x_pct_of_time"], 25.0)

    def test_text_is_about_a_page(self):
        self.assertLess(len(self.text.splitlines()), 50)

    def test_json_roundtrips(self):
        self.assertEqual(json.loads(json.dumps(self.r)), self.r)

    def test_short_store_shrinks_the_window(self):
        r = build(full_store(span=600), 86400, now=0)
        self.assertEqual(r["window_s"], 600)
        self.assertIn("holds only 10 min", c.report_text(r))

    def test_stile_series_present_fill_the_sections(self):
        extra = [(c.M_DECLARED + "\"", scalar(1)), ("count(" + c.M_DECLARED, scalar(1)), ("count(" + c.M_USED, scalar(1)),
                 ("avg_over_time(" + c.M_DECLARED, [({"repo": "a", "worktree": "w"}, 4.0), ({"repo": "b", "worktree": "w"}, 4.0)]),
                 ("avg_over_time(" + c.M_USED, [({"repo": "a", "worktree": "w"}, 0.5), ({"repo": "b", "worktree": "w"}, 3.5)]),
                 ("count(" + c.M_CHECK, scalar(1)), (c.M_CHECK + " > 0", [({"repo": "a", "check": "noop"}, 12.0)]),
                 ("count(" + c.M_RUN, scalar(1)),
                 ("sum by (class, repo, kind)", [({"class": "background", "repo": "a", "kind": "rustfmt"}, 3600.0)])]
        r = build(full_store(extra=extra), 86400)
        rows = {x["name"]: x for x in r["waste"]["asked_vs_used"]["rows"]}
        self.assertTrue(rows["a/w"]["flag"])
        self.assertFalse(rows["b/w"]["flag"])
        self.assertEqual(r["waste"]["noop_did_work"]["rows"], [{"name": "a/noop", "work": 12.0}])
        self.assertEqual(r["piles"]["stile_runs"]["rows"][0]["name"], "background/a/rustfmt")
        text = c.report_text(r)
        self.assertIn("a/w 4 vs 0.5 FLAG", text)
        self.assertNotIn("needs #102", text)


class ParentGuardTest(unittest.TestCase):
    def test_a_cgroup_that_holds_another_is_dropped(self):
        rows = [({"id": "/a/b.service"}, 10.0), ({"id": "/a/b.service/c.scope"}, 4.0), ({"id": "/a/d.scope"}, 5.0),
                ({"id": "/a/b.servicex"}, 1.0)]
        self.assertEqual([l["id"] for l, _ in c.drop_parents(rows)], ["/a/b.service/c.scope", "/a/d.scope", "/a/b.servicex"])

    def test_the_unit_pile_never_counts_a_parent_with_its_child(self):
        parent = UNIT + "p.service"
        store = full_store(extra=[('{id=~".*[.](scope|service)"}', [({"id": parent}, 1000.0), ({"id": parent + "/k.scope"}, 400.0)])])
        # the extra rule is after the stock one, so put it first
        store.rules.insert(0, store.rules.pop())
        r = build(store, 86400)
        self.assertEqual([u["name"] for u in r["piles"]["units"]["rows"]], ["k.scope [normal]"])


class OwnerTest(unittest.TestCase):
    def test_work_name(self):
        self.assertEqual(c.work_name("/home/johnm/work/stile.worktrees/cpu-report-103/stile", "/home/johnm/work"),
                         "stile/cpu-report-103")
        self.assertEqual(c.work_name("/home/johnm/work/motif", "/home/johnm/work"), "motif")
        self.assertEqual(c.work_name("/tmp/x", "/home/johnm/work"), "/tmp/x")

    def test_live_unit_gets_description_cwd_and_command(self):
        with tempfile.TemporaryDirectory() as d:
            id_ = "/user.slice/user-1000.slice/user@1000.service/app.slice/run-p1-i2.scope"
            cg = Path(d, "cg" + id_)
            cg.mkdir(parents=True)
            (cg / "cgroup.procs").write_text("4242\n")
            pr = Path(d, "proc", "4242")
            pr.mkdir(parents=True)
            os.symlink("/home/johnm/work/stile.worktrees/w1/sub", pr / "cwd")
            (pr / "cmdline").write_bytes(b"/bin/bash\0chain.sh\0")
            calls = []

            def run(argv, **kw):
                calls.append(argv)
                return SimpleNamespace(stdout="Description=run chain\nMainPID=0\n")
            o = c.resolve_owner(id_, run=run, cgroot=str(Path(d, "cg")), proc=str(Path(d, "proc")))
        self.assertEqual(calls[0][:3], ["systemctl", "--user", "show"])
        self.assertEqual((o["state"], o["where"], o["cmd"], o["description"]), ("live", "stile/w1", "/bin/bash chain.sh", "run chain"))
        self.assertEqual(c.owner_text(o), "in stile/w1: /bin/bash chain.sh")

    def test_a_gone_unit_is_ended_and_never_a_pull_back_candidate(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(c.resolve_owner(UNIT + "x.scope", cgroot=d), {"state": "ended"})
        gone = lambda id_: {"state": "ended"} if id_.endswith("stile-run-a.scope") else fake_owner(id_)  # noqa: E731
        r = build(full_store(), 86400, owner=gone)
        names = [x["name"] for x in r["pull_back"]["rows"]]
        self.assertNotIn("stile-run-a.scope [normal]", names)
        self.assertIn("ended", c.report_text(r))

    def test_an_unreadable_unit_is_unknown_not_an_error(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "cg" + UNIT + "x.scope").mkdir(parents=True)

            def run(*a, **k):
                raise OSError("no systemctl")
            o = c.resolve_owner(UNIT + "x.scope", run=run, cgroot=str(Path(d, "cg")), proc=d)
        self.assertEqual(o["state"], "unknown")


class SplitAndLabelsTest(unittest.TestCase):
    def test_the_unattributed_cpu_is_split_by_top_level_cgroup(self):
        extra = [('{id=~"/non-systemd|/system.slice"}', [({"id": "/non-systemd"}, 50000.0), ({"id": "/system.slice"}, 1000.0)])]
        r = build(full_store(extra=extra), 86400)
        parts = {x["name"]: x["pct"] for x in r["piles"]["cgroup_split"]}
        self.assertAlmostEqual(parts["/non-systemd"], 50.0)
        self.assertAlmostEqual(parts["/system.slice"], 1.0)
        self.assertIn("/non-systemd 50%", c.report_text(r))

    def aged_store(self, ages):
        """A store whose whole-window figures differ from its 1 h figures, as a young cgroup makes them."""
        extra = [('{id=~"/non-systemd|/system.slice"}', [({"id": "/non-systemd"}, 90000.0), ({"id": "/system.slice"}, 2000.0)]),
                 ("min_over_time(timestamp(container_cpu", [({"id": k}, v) for k, v in ages.items()])]
        store = full_store(extra=extra)
        store.rules[0:0] = [  # the 1 h figures win over the whole-window ones
            ('mode!="idle"}[3600s]', scalar(80000.0)),
            ('[.](scope|service)"}[3600s]', [({"id": UNIT + "stile-run-a.scope"}, 20000.0)]),
            ('{id=~"/non-systemd|/system.slice"}[3600s]', [({"id": "/non-systemd"}, 50000.0), ({"id": "/system.slice"}, 1000.0)])]
        return store

    def test_a_series_younger_than_the_window_is_divided_by_its_own_age(self):
        r = build(self.aged_store({"/non-systemd": 3600.0, UNIT + "stile-run-a.scope": 3600.0}), 86400)
        unit = [x for x in r["piles"]["units"]["rows"] if x["name"].startswith("stile-run-a")][0]
        self.assertAlmostEqual(unit["share_pct"], 100 * 36000 / (20 * 3600))  # not 36000 / (20 * 86400)
        self.assertEqual(unit["since_s"], 3600)

    def test_the_cgroup_split_uses_one_common_span_and_sums_to_100(self):
        r = build(self.aged_store({"/non-systemd": 3600.0, "/system.slice": 7200.0}), 86400)
        parts = {x["name"]: x["pct"] for x in r["piles"]["cgroup_split"]}
        self.assertAlmostEqual(sum(parts.values()), 100.0, delta=2)
        self.assertAlmostEqual(parts["/non-systemd"], 62.5)  # of the busy CPU in the youngest series' span
        self.assertEqual(r["piles"]["cgroup_split_span_s"], 3600)
        self.assertIn("(over the last 1 h, where every part exists)", c.report_text(r))

    def test_the_age_query_is_first_to_last_sample_so_an_ended_series_is_not_diluted_to_now(self):
        q = c.q_ages("6h")["id"]
        self.assertIn("max_over_time(timestamp(", q)
        self.assertIn("min_over_time(timestamp(", q)
        self.assertNotIn("time() -", q)

    def test_a_full_window_series_has_no_since_mark(self):
        r = build(full_store(extra=[("min_over_time(timestamp(container_cpu", [({"id": "/non-systemd"}, 86300.0)])]), 86400)
        self.assertNotIn("since_s", json.dumps(r["piles"]))

    def test_a_top_cgroup_cadvisor_does_not_expose_yet_says_so(self):
        text = c.report_text(build(full_store(), 86400))
        self.assertIn("/non-systemd n/a, not exposed yet", text)

    def test_a_missing_class_stat_is_na_not_zero(self):
        extra = [("avg_over_time(rate(container_pressure_cpu_waiting", [])]
        text = c.report_text(build(full_store(extra=extra), 86400))
        self.assertIn("normal mean 1.0% max 5.0%", text)
        r = build(full_store(), 86400)
        r["psi"]["classes"]["normal"].pop("mean")
        self.assertIn("normal mean n/a", c.report_text(r))

    def test_memory_and_io_full_are_printed(self):
        extra = [("avg_over_time(rate(node_pressure_memory_stalled", scalar(0.02)), ("avg_over_time(rate(node_pressure_io_stalled", scalar(0.03))]
        self.assertIn("host full (stalled) mean: memory 2.0%, io 3.0%", c.report_text(build(full_store(extra=extra), 86400)))

    def test_long_group_names_are_truncated(self):
        extra = [("namedprocess_namegroup_write_bytes", [({"groupname": "pwsh:" + "x" * 80}, 2 ** 30)])]
        text = c.report_text(build(full_store(extra=[extra[0]]), 86400))
        self.assertNotIn("x" * 40, text)

    def test_importing_metrics_first_does_not_hit_a_circular_import(self):
        import subprocess
        import sys
        got = subprocess.run([sys.executable, "-c", "import stile.metrics"], capture_output=True, text=True,
                             cwd=str(Path(__file__).resolve().parent.parent))
        self.assertEqual(got.returncode, 0, got.stderr)


class MissingDataTest(unittest.TestCase):
    def test_an_empty_store_gives_a_report_not_an_error(self):
        r = build(Fake(), 3600)
        text = c.report_text(r)
        self.assertEqual(r["cores"], 20)
        self.assertEqual(r["utilisation"]["status"], "no-data")
        self.assertIn("no CPU or load samples", text)
        self.assertEqual(r["pull_back"]["rows"], [])
        self.assertIn("nothing to suggest", text)
        json.dumps(r)

    def test_one_failing_query_hides_only_its_section(self):
        r = build(full_store(fail=("node_memory_MemTotal_bytes - node",)), 3600)
        self.assertEqual(r["memory"]["status"], "error")
        self.assertEqual(r["utilisation"]["status"], "ok")
        self.assertIn("unavailable (boom on", c.report_text(r))

    def test_a_dead_store_is_an_error_for_the_command(self):
        def get(url):
            raise StileError("cannot query VictoriaMetrics")
        args = SimpleNamespace(since="1h", write=False)
        with self.assertRaises(StileError):
            c.cmd_report(M, "wsl", args, get)


class DigestFilesTest(unittest.TestCase):
    def test_writes_dated_txt_and_json_and_keeps_30_days(self):
        with tempfile.TemporaryDirectory() as d:
            for day in ("2026-10-01", "2026-11-13", "2026-11-14", "2026-12-13"):
                for ext in ("txt", "json"):
                    open(os.path.join(d, f"cpu-digest-{day}.{ext}"), "w").close()
            open(os.path.join(d, "notes.txt"), "w").close()
            open(os.path.join(d, "cpu-digest-2020-01-01.bak"), "w").close()
            got = c.write_digest(d, {"a": 1}, "text\n", today="2026-12-14")
            self.assertEqual([os.path.basename(x) for x in got], ["cpu-digest-2026-12-14.txt", "cpu-digest-2026-12-14.json"])
            self.assertEqual(sorted(os.listdir(d)), sorted([
                "cpu-digest-2026-11-14.txt", "cpu-digest-2026-11-14.json", "cpu-digest-2026-12-13.txt",
                "cpu-digest-2026-12-13.json", "cpu-digest-2026-12-14.txt", "cpu-digest-2026-12-14.json", "notes.txt",
                "cpu-digest-2020-01-01.bak"]))
            self.assertEqual(json.loads(Path(d, "cpu-digest-2026-12-14.json").read_text()), {"a": 1})

    def test_rewriting_a_day_replaces_it(self):
        with tempfile.TemporaryDirectory() as d:
            c.write_digest(d, {"a": 1}, "one\n", today="2026-12-14")
            c.write_digest(d, {"a": 2}, "two\n", today="2026-12-14")
            self.assertEqual(Path(d, "cpu-digest-2026-12-14.txt").read_text(), "two\n")
            self.assertEqual(len(os.listdir(d)), 2)


class TimerUnitsTest(unittest.TestCase):
    def setUp(self):
        self.units = {u.name: u for u in metrics.digest_units(M, "wsl", LPATHS)}

    def test_digest_units_are_declared_with_the_metrics_stack(self):
        self.assertIn("stile-digest.timer", self.units)
        self.assertIn("stile-digest.service", self.units)
        self.assertEqual(self.units["stile-digest.timer"].placement, "wsl-user")

    def test_service_is_idle_class_and_in_the_background_slice(self):
        t = self.units["stile-digest.service"].text
        for line in ("Nice=19", "IOSchedulingClass=idle", "Slice=stile-background.slice", "Type=oneshot"):
            self.assertIn(line, t)
        self.assertIn(f"ExecStart={LPATHS.bin}/stile cpu report --since 24h --write", t)
        self.assertNotIn("@@", t)
        self.assertFalse(self.units["stile-digest.service"].enabled)

    def test_timer_is_daily_and_persistent(self):
        t = self.units["stile-digest.timer"].text
        self.assertIn("OnCalendar=*-*-* 06:30:00", t)
        self.assertIn("Persistent=true", t)

    def test_without_the_store_binary_the_timer_is_written_but_never_enabled(self):
        """The install-smoke case (STILE_SKIP_ONLINE=1: no binaries placed)."""
        timer = self.units["stile-digest.timer"]
        self.assertFalse(timer.enabled)
        self.assertEqual((timer.how, self.units["stile-digest.service"].how), ("present", "present"))

    def test_with_the_store_binary_the_timer_is_enabled(self):
        with tempfile.TemporaryDirectory() as home:
            paths = paths_mod.paths_for("wsl", {"HOME": home})
            exe = metrics.layout(paths).exe(metrics_manifest.by_name("victoria-metrics"))
            os.makedirs(os.path.dirname(exe))
            Path(exe).write_text("#!/bin/sh\n")
            os.chmod(exe, 0o755)
            got = {u.name: u for u in metrics.digest_units(M, "wsl", paths)}
            self.assertTrue(got["stile-digest.timer"].enabled)
            self.assertEqual(got["stile-digest.timer"].how, "active")
            metrics.write_held(metrics.layout(paths), {"victoria-metrics"})
            held = {u.name: u for u in metrics.digest_units(M, "wsl", paths)}
            self.assertFalse(held["stile-digest.timer"].enabled)

    def test_install_step_never_enables_the_timer_when_the_store_is_not_placed(self):
        from stile import install
        with tempfile.TemporaryDirectory() as home:
            paths = paths_mod.paths_for("wsl", {"HOME": home})
            calls = []

            def run(argv, **kw):
                calls.append(argv)
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            install.step_units_user(M, "wsl", False, paths, run)
            self.assertTrue(os.path.exists(os.path.join(home, ".config", "systemd", "user", "stile-digest.timer")))
        self.assertFalse([c_ for c_ in calls if "enable" in c_ and "stile-digest.timer" in c_], calls)

    def test_none_when_the_stack_is_opted_out(self):
        from tests.test_metrics import machine
        off = machine(enabled=False, reason="x")
        self.assertEqual(metrics.digest_units(off, "wsl", LPATHS), [])


if __name__ == "__main__":
    unittest.main()
