"""`stile cpu report` (stile/cpureport.py): query construction, the report from a fake store, missing data, the digest files
and the timer units. No network and no live store."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from stile import cpureport as c
from stile import metrics, paths as paths_mod
from stile.errors import StileError
from tests.test_metrics import M

HOME = "/home/you"
LPATHS = paths_mod.paths_for("wsl", {"HOME": HOME})
UNIT = "/user.slice/user-1000.slice/user@1000.service/stile.slice/stile-normal.slice/"
AGENT = "/user.slice/user-1000.slice/user@1000.service/stile.slice/stile-agents.slice/pane-w1-p2.scope"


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


def scalar(v):
    return [({}, v)]


def full_store(span=86400, **kw):
    rules = [
        ("count(count by (cpu)", scalar(20)),
        ("min_over_time(timestamp(node_load1)", scalar(span)),
        ("avg_over_time(sum(rate(node_cpu_seconds_total", scalar(18.0)),
        ("quantile_over_time(0.95, sum(rate(node_cpu", scalar(19.0)),
        ("max_over_time(sum(rate(node_cpu", scalar(19.5)),
        ("avg_over_time(node_load1", scalar(30.0)),
        ("quantile_over_time(0.95, node_load1", scalar(50.0)),
        ("max_over_time(node_load1", scalar(70.0)),
        ("(node_load1 > bool 20)", scalar(0.9)),
        ("(node_load1 > bool 40)", scalar(0.25)),
        ("avg_over_time(rate(node_pressure_cpu_waiting", scalar(0.2)),
        ("max_over_time(rate(node_pressure_cpu_waiting", scalar(0.5)),
        ("avg_over_time(rate(container_pressure_cpu_waiting", [({"id": UNIT.rstrip("/")}, 0.01)]),
        ("max_over_time(rate(container_pressure_cpu_waiting", [({"id": UNIT.rstrip("/")}, 0.05)]),
        ("topk(8, sum by (groupname)(increase(namedprocess", [({"groupname": "rustfmt"}, 7200.0), ({"groupname": "claude"}, 3600.0),
                                                              ({"groupname": "rustc"}, 1800.0)]),
        ("topk(30, sum by (id)", [({"id": UNIT + "stile-run-a.scope"}, 36000.0), ({"id": AGENT}, 20000.0),
                                  ({"id": UNIT + "stile-metrics-vm.service"}, 100.0)]),
        ('{id=~".*/stile-(agents', [({"id": UNIT.rstrip("/")}, 36000.0)]),
        ("sum(increase(node_cpu_seconds_total", scalar(100000.0)),
        ("sum(increase(namedprocess_namegroup_cpu_seconds_total[", scalar(12600.0)),
        ("sum(increase(container_cpu_usage_seconds_total{id=~\".*[.](scope", scalar(56100.0)),
        ("node_memory_MemTotal_bytes - node", scalar(20 * 2 ** 30)), ("node_memory_MemTotal_bytes\"", scalar(0)),
        ("namedprocess_namegroup_write_bytes", [({"groupname": "cargo"}, 5 * 2 ** 30)]),
        ("node_disk_written_bytes_total", [({"device": "sdd"}, 9 * 2 ** 30)]),
        ("stile-(metrics-", [({"id": UNIT + "stile-metrics-vm.service"}, 100.0)]),
        ('groupname="stile"', scalar(50.0)),
        ("count_over_time((node_load1 > 20)", scalar(60.0)),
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
        self.assertIn("> bool 20", qs["over100"])
        self.assertIn("> bool 40", qs["over200"])

    def test_no_query_has_a_backslash_in_a_string(self):
        w = "3600s"
        every = [c.q_cores(), c.q_span(w), c.q_groups(w), c.q_units(w), c.q_classes(w), c.q_runs(w), c.q_background_while_stalled(w),
                 c.q_noop_work(), c.q_refusals(w), *c.q_busy(w).values(), *c.q_load(w, 20).values(), *c.q_psi(w).values(),
                 *c.q_class_psi(w).values(), *c.q_mem(w).values(), *c.q_disk(w).values(), *c.q_overhead(w).values(),
                 *c.q_coverage(w).values(), *c.q_over100_groups(w, 20).values(), *c.q_asked_used(w).values()]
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
        self.r = c.build_report(full_store(), 86400, now=1_800_000_000)
        self.text = c.report_text(self.r)

    def test_utilisation(self):
        u = self.r["utilisation"]
        self.assertEqual(u["busy_cores"], {"mean": 18.0, "p95": 19.0, "max": 19.5})
        self.assertAlmostEqual(u["runnable_pct"]["p95"], 250.0)
        self.assertAlmostEqual(u["time_over_100_pct"], 90.0)
        self.assertAlmostEqual(u["time_over_200_pct"], 25.0)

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
        a = self.r["waste"]["over_100_command_kinds"]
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
        self.assertEqual(self.r["pull_back"]["over_200_pct_of_time"], 25.0)

    def test_text_is_about_a_page(self):
        self.assertLess(len(self.text.splitlines()), 50)

    def test_json_roundtrips(self):
        self.assertEqual(json.loads(json.dumps(self.r)), self.r)

    def test_short_store_shrinks_the_window(self):
        r = c.build_report(full_store(span=600), 86400, now=0)
        self.assertEqual(r["window_s"], 600)
        self.assertIn("holds only 10 min", c.report_text(r))

    def test_stile_series_present_fill_the_sections(self):
        extra = [(c.M_DECLARED + "\"", scalar(1)), ("count(" + c.M_DECLARED, scalar(1)), ("count(" + c.M_USED, scalar(1)),
                 ("avg_over_time(" + c.M_DECLARED, [({"repo": "a", "worktree": "w"}, 4.0), ({"repo": "b", "worktree": "w"}, 4.0)]),
                 ("avg_over_time(" + c.M_USED, [({"repo": "a", "worktree": "w"}, 0.5), ({"repo": "b", "worktree": "w"}, 3.5)]),
                 ("count(" + c.M_CHECK, scalar(1)), (c.M_CHECK + " > 0", [({"repo": "a", "check": "noop"}, 12.0)]),
                 ("count(" + c.M_RUN, scalar(1)),
                 ("sum by (class, repo, kind)", [({"class": "background", "repo": "a", "kind": "rustfmt"}, 3600.0)])]
        r = c.build_report(full_store(extra=extra), 86400)
        rows = {x["name"]: x for x in r["waste"]["asked_vs_used"]["rows"]}
        self.assertTrue(rows["a/w"]["flag"])
        self.assertFalse(rows["b/w"]["flag"])
        self.assertEqual(r["waste"]["noop_did_work"]["rows"], [{"name": "a/noop", "work": 12.0}])
        self.assertEqual(r["piles"]["stile_runs"]["rows"][0]["name"], "background/a/rustfmt")
        text = c.report_text(r)
        self.assertIn("a/w 4 vs 0.5 FLAG", text)
        self.assertNotIn("needs #102", text)


class MissingDataTest(unittest.TestCase):
    def test_an_empty_store_gives_a_report_not_an_error(self):
        r = c.build_report(Fake(), 3600)
        text = c.report_text(r)
        self.assertEqual(r["cores"], 20)
        self.assertEqual(r["utilisation"]["status"], "no-data")
        self.assertIn("no CPU or load samples", text)
        self.assertEqual(r["pull_back"]["rows"], [])
        self.assertIn("nothing to suggest", text)
        json.dumps(r)

    def test_one_failing_query_hides_only_its_section(self):
        r = c.build_report(full_store(fail=("node_memory_MemTotal_bytes - node",)), 3600)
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
        self.assertTrue(self.units["stile-digest.timer"].enabled)

    def test_none_when_the_stack_is_opted_out(self):
        from tests.test_metrics import machine
        off = machine(enabled=False, reason="x")
        self.assertEqual(metrics.digest_units(off, "wsl", LPATHS), [])


if __name__ == "__main__":
    unittest.main()
