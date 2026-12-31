"""`stile scorecard` (stile/scorecard.py): log import, day values from a fake store, the rules and the report. No live store
and no live state dir: every database and clone is in a temp dir."""
import argparse
import dataclasses
import json
import os
import sqlite3
import tempfile
import time
import types
import unittest
from pathlib import Path

from stile import machine, metrics
from stile import scorecard as s
from stile.errors import MachineError, StileError, Usage
from tests import fixtures
from tests.test_cpureport import LPATHS

FIELDS = {"ts": "ts", "mode": "mode", "target": "packages", "worktree": "worktree", "head": "head", "tree": "tree",
          "filter": "filter", "wait_s": "slot_s", "build_s": "build_s", "test_s": "test_s", "total_s": "total_s",
          "exit": "exit", "compiled": "units", "written_bytes": "disk.bytes"}
DECL = machine.LogDecl("{cache}/runs.jsonl", FIELDS, everything="all", release_modes=("release",), build_dirs=("target",))
DAY = "2026-03-10"


def ts(day=DAY, clock="12:00:00"):
    """A local wall-clock time as the logs write it: UTC."""
    t = time.mktime(time.strptime(f"{day} {clock}", "%Y-%m-%d %H:%M:%S"))
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def line(n=0, **kw):
    row = {"ts": ts(clock=f"12:{n // 60:02d}:{n % 60:02d}"), "mode": "test", "worktree": "wt", "head": "a" * 40, "exit": 0}
    row.update(kw)
    return json.dumps(row) + "\n"


class Base(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = Path(d.name)
        self.log = self.dir / "runs.jsonl"
        self.db = s.open_db(str(self.dir / "sc.sqlite"))
        self.addCleanup(self.db.close)

    def imp(self, *lines, now=None):
        self.log.write_text("".join(lines))
        return s.import_runs(self.db, "r", str(self.log), DECL, now or s.day_bounds(DAY)[1])

    def rows(self, sql="select * from run order by ts"):
        return [dict(r) for r in self.db.execute(sql)]


class ImportTest(Base):
    def test_importing_again_changes_nothing(self):
        lines = (line(1), line(2), line(2, mode="check"))
        self.assertEqual(self.imp(*lines)["new"], 3)
        self.assertEqual(self.imp(*lines)["new"], 0)
        self.assertEqual(len(self.rows()), 3)

    def test_partial_last_line_waits_and_a_corrupt_line_is_counted(self):
        got = self.imp(line(1), "{not json\n", "[1]\n", line(2).rstrip("\n")[:-5])
        self.assertEqual((got["new"], got["bad"]), (1, 2))
        self.assertEqual(self.imp(line(1), line(2))["new"], 1)

    def test_missing_fields_are_null_never_zero(self):
        self.imp(line(1))
        r = self.rows()[0]
        for k in ("tree", "filter", "wait_s", "build_s", "compiled", "written_mb", "target"):
            self.assertIsNone(r[k], k)

    def test_fields_are_mapped_nested_and_converted(self):
        self.imp(line(1, packages="all", filter="", slot_s=3, units=0, disk={"bytes": 2_500_000}))
        r = self.rows()[0]
        self.assertEqual((r["target"], r["filter"], r["wait_s"], r["compiled"], r["written_mb"]), ("all", "", 3, 0, 2.5))

    def test_a_missing_log_is_no_data(self):
        got = s.import_runs(self.db, "r", str(self.dir / "none"), DECL, 0)
        self.assertEqual(got["new"], 0)
        self.assertIsNone(s.covered_since(self.db, "r"))

    def test_a_trimmed_log_that_lost_lines_moves_the_start_of_coverage(self):
        self.imp(line(1), line(2))
        first = s.covered_since(self.db, "r")
        self.imp(line(2), line(3))
        self.assertEqual(s.covered_since(self.db, "r"), first)  # it still overlaps what was read: nothing lost
        self.imp(line(9), line(10))
        self.assertGreater(s.covered_since(self.db, "r"), first + 5)

    def test_run_rows_are_kept_90_days(self):
        self.imp(line(1), line(2, ts=ts("2025-11-01")))
        self.assertEqual(len(self.rows()), 1)


@unittest.skipUnless(hasattr(time, "tzset"), "needs TZ")
class DayTest(Base):
    def setUp(self):
        super().setUp()
        old = os.environ.get("TZ")

        def restore():
            if old is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old
            time.tzset()
        self.addCleanup(restore)
        os.environ["TZ"] = "EST5EDT,M3.2.0,M11.1.0"
        time.tzset()

    def test_day_is_local_and_dst_days_are_23_and_25_hours(self):
        for day, hours in (("2026-03-08", 23), ("2026-11-01", 25), ("2026-06-01", 24)):
            a, b = s.day_bounds(day)
            self.assertEqual((b - a) / 3600, hours, day)

    def test_a_run_after_midnight_utc_belongs_to_the_local_day(self):
        self.imp(line(1, ts="2026-03-11T03:30:00Z"), line(2, ts="2026-03-11T05:30:00Z"), now=s.day_bounds("2026-03-12")[0])
        a, b = s.day_bounds(DAY)
        self.assertEqual(self.db.execute("select count(*) from run where ts >= ? and ts < ?", (a, b)).fetchone()[0], 1)

    def test_only_complete_days_are_collected(self):
        noon = s.day_bounds(DAY)[0] + 12 * 3600
        self.assertEqual(s.days_to_collect(None, 2, noon), ["2026-03-08", "2026-03-09"])
        with self.assertRaises(Usage):
            s.days_to_collect(DAY, None, noon)


class Store:
    """A fake metrics client: (needles, rows) rules; `at` picks start-of-day or end-of-day answers."""
    def __init__(self, *rules, fail=False):
        self.rules, self.fail, self.asked = list(rules), fail, []

    def __call__(self, promql, at):
        self.asked.append((promql, at))
        if self.fail:
            raise StileError("store down")
        for needles, rows in self.rules:
            if all(n in promql for n in needles):
                return rows
        return []


class CounterTest(unittest.TestCase):
    def test_a_new_series_counts_from_zero_and_an_old_one_by_increase(self):
        old, new = {"repo": "r", "kind": "old"}, {"repo": "r", "kind": "new"}
        store = Store((("count(last_over_time(",), [({}, 1)]),
                      (("last_over_time(m{",), [({"__name__": "m", **old}, 900)]),
                      (("increase_pure(",), [(old, 900), (new, 7)]),  # the old one's whole value: not an increase today
                      (("increase(",), [(old, 5), (new, 0)]))
        self.assertEqual(s.counter(store, "m", '{repo="r"}', 1000, 87400, "repo"), {"r": 12})

    def test_a_metric_that_did_not_exist_before_the_day_is_no_data(self):
        self.assertIsNone(s.counter(Store(), "m", "", 1000, 87400, "repo"))


@fixtures.posix_only
class MachineBase(Base):
    """A machine with one repo `r` whose clone, worktree and log are real files in a temp dir."""
    def setUp(self):
        super().setUp()
        import subprocess
        env = {**os.environ, **fixtures._GIT_ENV}
        self.clone = self.dir / "r"

        def git(*args, cwd=None, **more):
            subprocess.run([fixtures.GIT, *args], cwd=cwd or self.clone, env={**env, **more}, check=True, capture_output=True)
        self.git = git
        git("init", "-q", "-b", "main", str(self.clone), cwd=self.dir)
        noon = {"GIT_COMMITTER_DATE": ts(), "GIT_AUTHOR_DATE": ts()}
        git("commit", "-q", "--allow-empty", "-m", "one", **noon)
        git("commit", "-q", "--allow-empty", "-m", "two", **noon)
        self.wt = self.dir / "r.worktrees" / "old"
        git("worktree", "add", "-q", "-b", "old", str(self.wt))
        (self.wt / "target").mkdir()
        (self.wt / "target" / "x").write_bytes(b"x" * 8192)
        raw = fixtures.min_raw()
        raw["placements"]["wsl"]["disks"] = {"root": {"path": "/", "warn_gb": 40, "block_gb": 15}}
        raw["scorecard"] = {"repos": {"r": {"log": "{cache}/runs.jsonl", "fields": FIELDS, "everything": "all",
                                           "build_dirs": ["target"]}}}
        m = machine.validate(raw, source="test")  # which only accepts a repos_root under /home; the clone is in a temp dir
        wsl = dataclasses.replace(m.placements["wsl"], repos_root=str(self.dir))
        self.m = dataclasses.replace(m, placements={**m.placements, "wsl": wsl})

    def collect(self, store, now=None):
        now = now or s.day_bounds(DAY)[1] + 3600
        return s.collect(self.db, self.m, "wsl", store, [DAY], now, {"XDG_CACHE_HOME": str(self.dir), "HOME": str(self.dir)})


START = s.day_bounds(DAY)[0]


def series(labels, *samples):
    """A range answer: samples as (seconds after the day starts, value)."""
    return (labels, [(START + at, float(v)) for at, v in samples])


def mounted(mount, device, *samples):
    return series({"device": f"/dev/{device}", "mountpoint": mount}, *samples)


def wrote(device, *samples):
    return series({"device": device}, *samples)


def full_store():
    gb = 1e9
    return Store((("count(last_over_time(",), [({}, 1)]),
                 (("increase(stile_cwd_cpu_seconds_total",), [({"repo": "r"}, 7200)]),
                 (("increase(stile_cwd_write_bytes_total",), [({"repo": "r"}, 3 * gb)]),
                 (("increase(stile_cwd_cancelled",), [({"repo": "r"}, gb)]),
                 (("increase(stile_run_total",), [({"repo": "r"}, 10)]),
                 (("last_over_time(stile_",), [({"repo": "r"}, 1)]),
                 (("node_filesystem_avail_bytes{",), [mounted("/", "sdx", (-60, 60 * gb), (60, 50 * gb))]),
                 (("node_disk_written_bytes_total[",), [wrote("sdx", (-60, gb), (60, 5 * gb))]),
                 (("node_cpu_seconds_total",), [({}, 3.5)]),
                 (("node_pressure_cpu",), [({}, 12.0)]),
                 (("node_memory_Swap",), [({}, 2e9)]))


@fixtures.posix_only
class CollectTest(MachineBase):
    def test_day_rows_from_the_log_the_store_and_the_worktrees(self):
        self.log.write_text(line(0, ts=ts("2026-03-09"), tree="t") + line(1, tree="t", slot_s=1800)
                            + line(2, tree="t", exit=1) + line(3, tree="t", exit=1))
        os.utime(self.wt, (0, 0))
        self.collect(full_store())
        d = dict(self.db.execute("select * from day_repo").fetchone())
        self.assertEqual((d["day"], d["repo"], d["cpu_h"], d["written_gb"], d["stile_runs"]), (DAY, "r", 2.0, 2.0, 10))
        self.assertEqual((d["runs"], d["failed"], d["wait_h"], d["merged"]), (3, 2, 0.5, 2))
        self.assertEqual((d["repeats"], d["repeat_failures"], d["whole_suite"], d["recompiled"]), (3, 1, None, None))
        self.assertEqual(d["worktrees"], 1)
        self.assertGreater(d["build_gb"], 0)
        disks = {r["disk"]: dict(r) for r in self.db.execute("select * from day_machine")}
        self.assertEqual((disks["root"]["free_gb"], disks["root"]["written_gb"]), (50.0, 4.0))
        self.assertEqual((disks["all"]["busy_cores"], disks["all"]["cpu_wait_pct"], disks["all"]["swap_gb"]), (3.5, 12.0, 2.0))

    def test_collecting_again_keeps_the_snapshot_taken_the_day_after(self):
        self.log.write_text(line(1))
        self.collect(full_store())
        before = [tuple(r) for r in self.db.execute("select * from day_repo")]
        self.collect(full_store(), now=s.day_bounds(DAY)[1] + 9 * 86400)
        self.assertEqual([tuple(r) for r in self.db.execute("select * from day_repo")], before)

    def test_a_backfilled_day_has_no_worktree_snapshot(self):
        self.collect(full_store(), now=s.day_bounds(DAY)[1] + 9 * 86400)
        d = self.db.execute("select * from day_repo").fetchone()
        self.assertEqual((d["worktrees"], d["build_gb"], d["merged"]), (None, None, 2))

    def test_a_day_the_log_does_not_reach_back_to_has_no_run_counts(self):
        self.log.write_text(line(1))
        self.collect(full_store())
        d = self.db.execute("select * from day_repo").fetchone()
        self.assertEqual((d["runs"], d["failed"], d["repeats"]), (None, None, None))

    def test_a_store_that_fails_keeps_the_rest_and_reports_it(self):
        got = self.collect(Store(fail=True))
        self.assertIn("store down", got["errors"][0])
        self.assertIsNone(self.db.execute("select cpu_h from day_repo").fetchone()[0])
        self.assertEqual(self.db.execute("select merged from day_repo").fetchone()[0], 2)

    def test_an_idle_worktree_stays_idle_even_after_git_gc_rewrote_its_reflog(self):
        """`git gc` rewrites every worktree's logs/HEAD at once (reflog expiry); the entries keep their own times."""
        admin = self.clone / ".git" / "worktrees" / "old"
        (admin / "logs" / "HEAD").write_text("0 1 t <t@example.invalid> 100 +0000\tcheckout\n")
        for path in (self.wt, admin / "HEAD", admin / "index"):
            os.utime(path, (100, 100))
        self.collect(full_store())
        self.collect(full_store())
        self.assertEqual(self.db.execute("select worktrees_idle from day_repo").fetchone()[0], 1)

    def writers(self):
        kinds = [({"repo": "example-app", "kind": "big_kind"}, 120e9), ({"repo": "r", "kind": "small"}, 2e9)]
        folders = [({"repo": name}, gb * 1e9) for name, gb in
                   (("elsewhere", 333), ("r", 250), ("b", 140), ("c", 9), ("d", 8), ("e", 7), ("f", 6))]
        return Store((("count(last_over_time(",), [({}, 1)]),
                     (("increase_pure(stile_run_write",), kinds),
                     (("increase_pure(stile_run_total",), [({"repo": "example-app", "kind": "big_kind"}, 2)]),
                     (("increase_pure(stile_cwd_write",), folders))

    def results(self):
        return {(x["subject"], x["rule"]): x for x in s.evaluate(self.db, DAY, {}, ["r"])}

    def test_a_run_kind_over_50_gb_is_flagged_at_once_whatever_its_label(self):
        self.collect(self.writers())
        x = self.results()["run example-app/big_kind", "run_written_gb"]
        self.assertEqual((x["state"], x["value"], x["limit"], x["detail"]), ("fired", 120, 50, "2 run(s)"))
        self.assertNotIn(("run r/small", "run_written_gb"), self.results())
        self.assertIn(("run example-app/big_kind",), [tuple(r) for r in self.db.execute("select subject from flag")])

    def test_a_writer_outside_the_repos_over_200_gb_is_flagged(self):
        self.collect(self.writers())
        got = self.results()
        self.assertEqual(got["writer elsewhere", "other_written_gb"]["state"], "fired")
        self.assertNotIn(("writer r", "other_written_gb"), got)  # a declared repo has its own rules
        self.assertNotIn(("writer b", "other_written_gb"), got)

    def test_the_five_top_writers_and_run_kinds_are_two_lists(self):
        self.collect(self.writers())
        text = s.render(self.db, DAY, s.evaluate(self.db, DAY, {}, ["r"]), ["r"])
        self.assertIn("top writers by folder: elsewhere 333 GB, r 250 GB, b 140 GB, c 9 GB, d 8 GB\n", text)
        self.assertIn("top run kinds (overlaps folders): example-app/big_kind 120 GB in 2, r/small 2 GB in 0\n", text)

    def test_without_run_counters_the_run_kinds_are_no_data(self):
        self.collect(Store())
        self.assertEqual(self.results()["runs", "run_written_gb"]["state"], "no data")
        self.assertEqual(self.results()["writers", "other_written_gb"]["state"], "no data")


class DiskTest(unittest.TestCase):
    """Device names are given out at boot: `/` can be sda before a restart and sdb after it."""
    DISKS = [types.SimpleNamespace(name="root", path="/"), types.SimpleNamespace(name="data", path="/data")]

    def values(self, mounts, writes):
        store = Store((('node_filesystem_avail_bytes{mountpoint="/"}',), [x for x in mounts if x[0]["mountpoint"] == "/"]),
                      (('node_filesystem_avail_bytes{mountpoint="/data"}',), [x for x in mounts if x[0]["mountpoint"] == "/data"]),
                      (("node_disk_written_bytes_total[",), writes))
        return {r["disk"]: (r["free_gb"], r["written_gb"]) for r in s.machine_values(store, self.DISKS, DAY)
                if r["disk"] != "all"}

    def test_writes_follow_the_mount_point_across_a_restart_that_swaps_the_names(self):
        g = 1e9
        got = self.values(
            [mounted("/", "sda", (-30, 9 * g), (30, 8 * g)), mounted("/data", "sdb", (-30, 90 * g), (30, 80 * g)),
             mounted("/", "sdb", (600, 7 * g), (630, 6 * g)), mounted("/data", "sda", (600, 70 * g), (630, 60 * g))],
            # before the restart / is sda (+2) and /data sdb (+20); after it / is sdb (1 then +3), /data sda (10 then +30)
            [wrote("sda", (-30, 100 * g), (30, 102 * g), (600, 10 * g), (630, 40 * g)),
             wrote("sdb", (-30, 500 * g), (30, 520 * g), (600, g), (630, 4 * g))])
        self.assertEqual(got, {"root": (6.0, 6.0), "data": (60.0, 60.0)})

    def test_a_restart_that_keeps_the_names_counts_from_zero(self):
        got = self.values([mounted("/", "sda", (-30, 1e9), (30, 1e9), (600, 1e9))],
                          [wrote("sda", (-30, 5e9), (30, 6e9), (600, 2e9))])
        self.assertEqual(got["root"][1], 3.0)

    def test_writes_that_cannot_be_given_to_a_mount_point_are_no_data(self):
        writes = [wrote("sda", (-30, 1e9), (30, 2e9), (60, 3e9))]
        self.assertIsNone(self.values([mounted("/", "sda", (-30, 1e9), (60, 1e9))], writes)["root"][1])  # nothing at 30
        self.assertIsNone(self.values([mounted("/", "sda", (30, 1e9), (60, 1e9))],
                                      [wrote("sda", (30, 2e9), (60, 3e9))])["root"][1])  # nothing before the day
        self.assertEqual(self.values([mounted("/", "sda", (-30, 1e9))], [wrote("sda", (-30, 1e9))])["root"], (None, None))


class RunRuleTest(Base):
    def values(self, *lines):
        self.log.write_text(line(0, ts=ts("2026-03-09"), worktree="other") + "".join(lines))
        s.import_runs(self.db, "r", str(self.log), DECL, s.day_bounds(DAY)[1])
        return s.run_values(self.db, "r", DAY, DECL)

    def test_repeats_need_an_earlier_pass_and_say_at_most_without_tree_or_filter(self):
        v = self.values(line(1, exit=1), line(2), line(3))
        self.assertEqual(v["repeats"], 1)
        self.assertTrue(v["detail"]["repeats"]["at_most"])
        self.db.execute("delete from run")
        v = self.values(line(1, tree="t", filter="x"), line(2, tree="t", filter="x"), line(3, tree="t", filter="y"))
        self.assertEqual(v["repeats"], 1)
        self.assertFalse(v["detail"]["repeats"]["at_most"])

    def test_a_different_target_or_tree_is_not_a_repeat(self):
        v = self.values(line(1, tree="t"), line(2, tree="u"), line(3, tree="t", packages="p"))
        self.assertEqual(v["repeats"], 0)

    def test_the_same_failure_again_shows_its_exit_code_and_needs_a_tree(self):
        self.assertIsNone(self.values(line(1, exit=100), line(2, exit=100))["repeat_failures"])
        self.db.execute("delete from run")
        v = self.values(line(1, tree="t", exit=100), line(2, tree="t", exit=40))
        self.assertEqual(v["repeat_failures"], 1)
        self.assertIn("exit 40", v["detail"]["repeat_failures"]["worst"])

    def test_recompiles_compare_one_mode_and_one_target(self):
        self.assertIsNone(self.values(line(1), line(2))["recompiled"])
        self.db.execute("delete from run")
        v = self.values(line(1, mode="check", units=5), line(2, mode="test", units=5), line(3, mode="test", units=0),
                        line(4, mode="test", units=2, packages="p"))
        self.assertEqual(v["recompiled"], 0)
        v = self.values(line(5, mode="test", units=3))
        self.assertEqual(v["recompiled"], 1)

    def test_whole_suite_needs_the_everything_target_and_an_empty_filter(self):
        self.assertIsNone(self.values(line(1, packages="all"))["whole_suite"])
        self.db.execute("delete from run")
        v = self.values(line(1, packages="all", filter=""), line(2, packages="p", filter=""), line(3, packages="all", filter="x"),
                        line(4, packages="all", filter="", mode="release"), line(5, packages="all"))
        self.assertEqual(v["whole_suite"], 1)

    def test_the_largest_single_write_is_named(self):
        v = self.values(line(1, disk={"bytes": 60e9}, worktree="big"), line(2, disk={"bytes": 1e9}))
        self.assertEqual(v["run_written_gb"], 60)
        self.assertIn("big", v["detail"]["run_written_gb"]["worst"])


@fixtures.posix_only
class GoneTest(MachineBase):
    """Source data that is no longer there is "no data", and never replaces what was collected from it."""
    def run_columns(self):
        return tuple(self.db.execute("select runs, failed, repeats from day_repo").fetchone())

    def test_a_log_that_went_missing_or_empty_gives_no_counts_even_after_earlier_imports(self):
        later = line(9, ts=ts("2026-03-11"))
        for text in (None, "", "half a li"):
            self.db.execute("delete from day_repo")
            self.log.write_text(line(0, ts=ts("2026-03-09")) + later)
            s.import_runs(self.db, "r", str(self.log), DECL, s.day_bounds("2026-03-12")[0])
            self.log.unlink() if text is None else self.log.write_text(text)
            self.collect(full_store())
            self.assertEqual(self.run_columns(), (None, None, None), repr(text))

    def test_a_day_with_no_runs_is_zero_only_when_a_later_line_shows_the_log_was_written(self):
        self.log.write_text(line(0, ts=ts("2026-03-09")))
        self.collect(full_store())
        self.assertEqual(self.run_columns(), (None, None, None))  # it may have stopped being written
        self.log.write_text(line(0, ts=ts("2026-03-09")) + line(1, ts=ts("2026-03-11")))
        self.collect(full_store(), now=s.day_bounds("2026-03-12")[0])
        self.assertEqual(self.run_columns(), (0, 0, 0))

    def test_collecting_again_after_the_log_and_the_store_are_gone_keeps_the_values(self):
        self.log.write_text(line(0, ts=ts("2026-03-09"), tree="t") + line(1, tree="t", slot_s=60))
        self.collect(full_store())

        def stored():
            return [[tuple(r) for r in self.db.execute(f"select * from {t}")] for t in ("day_repo", "day_machine")]
        before = stored()
        self.log.unlink()
        self.collect(Store(), now=s.day_bounds(DAY)[1] + 100 * 86400)
        self.assertEqual(stored(), before)

    def test_a_day_whose_run_rows_were_pruned_has_no_counts(self):
        text = line(0, ts=ts("2026-03-09")) + line(1) + line(2, ts=ts("2026-07-01"))
        self.imp(text)
        self.imp(text, now=s.day_bounds("2026-07-02")[0])
        self.assertIsNone(s.run_values(self.db, "r", DAY, DECL)["runs"])

    def test_nothing_is_locked_while_the_store_is_asked(self):
        self.log.write_text(line(1))
        inner, seen = full_store(), []

        def q(promql, at):
            other = sqlite3.connect(str(self.dir / "sc.sqlite"), timeout=0)
            try:
                other.execute("begin immediate")
                other.rollback()
                seen.append(True)
            except sqlite3.OperationalError:
                seen.append(False)
            finally:
                other.close()
            return inner(promql, at)
        s.collect(self.db, self.m, "wsl", q, [s.add_days(DAY, -1), DAY], s.day_bounds(DAY)[1] + 3600,
                  {"XDG_CACHE_HOME": str(self.dir), "HOME": str(self.dir)})
        self.assertTrue(seen)
        self.assertNotIn(False, seen)

    def args(self, **kw):
        return argparse.Namespace(**{"action": None, "day": DAY, "backfill": None, "repo": None,
                                     "db": str(self.dir / "sc.sqlite"), **kw})

    def test_one_repo_report_keeps_the_disk_numbers(self):
        for day, free in ((s.add_days(DAY, -1), 70), (DAY, 68)):
            s.upsert(self.db, "day_machine", {"day": day, "disk": "root", "free_gb": free, "written_gb": 5}, ("day", "disk"))
        self.db.commit()
        got = s.cmd_scorecard(self.m, "wsl", self.args(repo="r"))
        self.assertIn("root: free 68 GB (lost 2 GB), written 5 GB", got["text"])

    def test_a_database_another_collect_holds_is_waited_for_then_named(self):
        self.assertGreaterEqual(self.db.execute("pragma busy_timeout").fetchone()[0], 60_000)
        old = s.LOCK_WAIT_S
        self.addCleanup(setattr, s, "LOCK_WAIT_S", old)
        s.LOCK_WAIT_S = 0.05
        self.db.execute("begin exclusive")
        self.addCleanup(self.db.rollback)
        with self.assertRaisesRegex(StileError, "sc.sqlite.*locked"):
            s.cmd_scorecard(self.m, "wsl", self.args())


class Days(Base):
    REPO_RULES = {"repo_written_gb": "written_gb", "worktrees": "worktrees", "worktrees_idle": "worktrees_idle",
                  "build_gb": "build_gb", "repeats": "repeats", "recompiles": "recompiled",
                  "repeat_failures": "repeat_failures", "wait_h": "wait_h"}

    def put(self, offset, **cols):
        day = s.add_days(DAY, -offset)
        table = "day_machine" if "disk" in cols else "day_repo"
        key = "disk" if "disk" in cols else "repo"
        cols = {"day": day, "repo": "r", **cols} if key == "repo" else {"day": day, **cols}
        s.upsert(self.db, table, cols, ("day", key))


class RuleTest(Days):
    def state(self, rule, subject="r", limits=None):
        got = [x for x in s.evaluate(self.db, DAY, limits or {}, ["r"]) if x["rule"] == rule and x["subject"] == subject]
        self.assertEqual(len(got), 1, got)
        return got[0]["state"]

    def test_each_rule_fires_over_its_limit_two_days_running_and_not_otherwise(self):
        for rule, col in self.REPO_RULES.items():
            self.db.execute("delete from day_repo")
            self.put(1, **{col: 1})
            self.put(0, **{col: 11})
            self.assertEqual(self.state(rule, limits={rule: 10}), "over", rule)  # one day only
            self.put(1, **{col: 11})
            self.assertEqual(self.state(rule, limits={rule: 10}), "fired", rule)
            self.assertEqual(self.state(rule, limits={rule: 20}), "ok", rule)

    def test_no_data_is_never_green(self):
        self.put(0, cpu_h=None)
        for x in s.evaluate(self.db, DAY, {}, ["r"]):
            self.assertEqual(x["state"], "no data", x["rule"])

    def test_median_rule_needs_seven_days(self):
        for i in range(2, 9):
            self.put(i, repeats=10)
        self.put(1, repeats=80)
        self.put(0, repeats=80)
        self.assertEqual(self.state("repeats", limits={"repeats": 1000}), "fired")  # the day before has its own 7 days
        self.assertEqual(self.state("whole_suite"), "no data")
        self.db.execute("delete from day_repo where day < ?", (s.add_days(DAY, -5),))
        self.assertEqual(self.state("repeats", limits={"repeats": 1000}), "ok")

    def test_a_small_number_over_its_median_does_not_flag(self):
        def state(*free):
            self.db.execute("delete from day_machine")
            for i, v in enumerate(reversed(free)):
                self.put(i, disk="root", free_gb=v)
            return self.state("free_lost_gb", "disk root")
        flat = [500 - n for n in range(9)]  # 1 GB a day
        self.assertEqual(state(*flat, 490, 488), "ok")  # 2 GB twice: over 1.5x the median, under the 10 GB floor
        self.assertEqual(state(*flat, 480, 468), "fired")
        self.assertEqual(state(*[500] * 9, 480, 468), "fired")  # a median of 0 does not switch the rule off
        for rule in ("cpu_per_run_s", "disk_written_gb", *self.REPO_RULES, "whole_suite"):
            self.assertIn(rule, s.FLOORS)

    def test_cpu_per_run_and_whole_suite_only_compare_with_their_median(self):
        for i in range(2, 10):
            self.put(i, cpu_h=3, stile_runs=36, whole_suite=4, merged=1)
        self.put(1, cpu_h=6, stile_runs=36, whole_suite=8)
        self.put(0, cpu_h=6, stile_runs=36, whole_suite=8, merged=0)
        self.assertEqual(self.state("cpu_per_run_s"), "fired")
        self.assertEqual(self.state("whole_suite"), "fired")
        self.db.execute("delete from day_repo where day < ?", (s.add_days(DAY, -1),))
        self.assertEqual(self.state("cpu_per_run_s"), "no history")

    def test_disk_rules_written_and_free_space_lost(self):
        for i, free in ((2, 100), (1, 70), (0, 40)):
            self.put(i, disk="root", free_gb=free, written_gb=500)
        self.assertEqual(self.state("free_lost_gb", "disk root", {"free_lost_gb": 20}), "fired")
        self.assertEqual(self.state("free_lost_gb", "disk root", {"free_lost_gb": 50}), "ok")
        self.assertEqual(self.state("disk_written_gb", "disk root", {"disk_written_gb": 200}), "fired")

    def test_one_run_over_50_gb_fires_at_once(self):
        self.put(0, run_written_gb=51, detail=json.dumps({"run_written_gb": {"worst": "test in big"}}))
        self.assertEqual(self.state("run_written_gb"), "fired")


class ReportTest(Days):
    def test_flags_come_first_and_the_report_is_at_most_25_lines(self):
        for i in (0, 1):
            self.put(i, **{c: 1000 for c in self.REPO_RULES.values()}, detail=json.dumps({"repeats": {"worst": "wt-x", "at_most": True}}))
            for d in range(6):
                self.put(i, disk=f"d{d}", free_gb=1, written_gb=1000)
        got = s.evaluate(self.db, DAY, {}, ["r"])
        text = s.render(self.db, DAY, got, ["r"])
        lines = text.rstrip("\n").split("\n")
        self.assertLessEqual(len(lines), 25)
        self.assertTrue(lines[1].startswith("FLAG "), text)
        self.assertIn("at most 1000", text)
        self.assertIn("wt-x", text)
        self.assertIn("top writers by folder", text)

    def test_a_value_over_its_limit_today_only_has_its_own_heading(self):
        self.put(0, repeats=900, wait_h=40)
        text = s.render(self.db, DAY, s.evaluate(self.db, DAY, {}, ["r"]), ["r"])
        lines = text.split("\n")
        at = lines.index("OVER TODAY ONLY (a flag if over again tomorrow):")
        self.assertEqual(lines[at + 1:at + 3], ["  r repeats: 900 (limit 200)", "  r wait_h: 40 (limit 12)"])
        self.assertLess(at, next(i for i, x in enumerate(lines) if x.startswith("r: ")))

    def test_missing_data_prints_no_data(self):
        self.put(0, cpu_h=None)
        text = s.render(self.db, DAY, s.evaluate(self.db, DAY, {}, ["r"]), ["r"])
        self.assertIn("no data", text)
        self.assertNotIn("FLAG", text)


class ConfigTest(unittest.TestCase):
    def declare(self, **fields):
        raw = fixtures.min_raw()
        raw["scorecard"] = {"repos": {"r": {"log": "{git_common}/runs.jsonl", "everything": "all", "fields": fields}}}
        return machine.validate(raw, source="t")

    def test_the_machine_file_declares_a_repos_log(self):
        d = self.declare(ts="ts").scorecard.repos["r"]
        self.assertEqual((d.log, d.everything, dict(d.fields)), ("{git_common}/runs.jsonl", "all", {"ts": "ts"}))

    def test_a_field_stile_does_not_know_or_no_ts_is_refused(self):
        for fields in ({"ts": "ts", "colour": "c"}, {"mode": "m"}):
            with self.assertRaises(MachineError):
                self.declare(**fields)

    def test_limits_in_the_machine_file(self):
        raw = fixtures.min_raw()
        raw["scorecard"] = {"limits": {"repeats": 5}}
        self.assertEqual(dict(machine.validate(raw, source="t").scorecard.limits), {"repeats": 5})
        raw["scorecard"] = {"limits": {"nonsense": 5}}
        with self.assertRaises(MachineError):
            machine.validate(raw, source="t")

    def test_the_daily_digest_unit_collects(self):
        t = {u.name: u for u in metrics.digest_units(__import__("tests.test_metrics").test_metrics.M, "wsl", LPATHS)}
        self.assertIn(f"ExecStart={LPATHS.bin}/stile scorecard collect", t["stile-digest.service"].text)


if __name__ == "__main__":
    unittest.main()
