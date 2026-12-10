import json
import os
import tempfile
import unittest
from datetime import datetime, timezone

from stile import usage
from tests.fixtures import machine_from_raw, min_raw

NOW = 1_800_000_000.0


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat().replace("+00:00", "Z")


def report(t, limits):
    return {"type": "system", "timestamp": iso(t), "usageReport": {"rate_limits": {"limits": limits}}}


def lim(kind, pct, sev, resets):
    return {"kind": kind, "percent": pct, "severity": sev, "resets_at": iso(resets)}


def hit(t, resets, typ="five_hour"):
    info = {"status": "rejected", "resetsAt": int(resets), "rateLimitType": typ}
    return {"type": "assistant", "timestamp": iso(t), "apiError": "usage_limit_reached",
            "apiErrorParams": {"rate_limit_info": info}}


class UsageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = os.path.join(self.tmp.name, ".acct")
        os.makedirs(os.path.join(self.root, "projects", "p"))

    def write(self, entries, name="s1.jsonl", raw=None):
        with open(os.path.join(self.root, "projects", "p", name), "w") as f:
            for e in entries:
                f.write(json.dumps(e) + "\n")
            f.write(raw or "")

    def read(self):
        return usage.read_account(self.root, NOW)

    def test_warning_severity_and_newest_wins(self):
        self.write([report(NOW - 7200, [lim("weekly_all", 40, "normal", NOW + 9000)]),
                    report(NOW - 600, [lim("weekly_all", 78, "warning", NOW + 9000), lim("session", 10, "normal", NOW + 500)])])
        a = self.read()
        by = {r["kind"]: r for r in a["limits"]}
        self.assertEqual((by["weekly_all"]["percent"], by["weekly_all"]["severity"]), (78, "warning"))
        self.assertEqual(by["weekly_all"]["resets_at"], NOW + 9000)
        self.assertFalse(by["weekly_all"]["stale"] or by["weekly_all"]["reset_passed"])
        self.assertFalse(a["stale"])
        self.assertIn("weekly_all 78% warning", usage.one_line({"account": "acct", **a}, NOW))

    def test_limit_hit_is_reported_while_reset_ahead(self):
        self.write([hit(NOW - 60, NOW + 3000, "seven_day")])
        a = self.read()
        self.assertEqual((a["hit"]["type"], a["hit"]["resets_at"]), ("seven_day", NOW + 3000))
        self.assertIn("LIMIT HIT seven_day", usage.one_line({"account": "acct", **a}, NOW))

    def test_hit_after_reset_is_not_active(self):
        self.write([hit(NOW - 7000, NOW - 100)])
        a = self.read()
        self.assertIsNone(a["hit"])
        self.assertTrue(a["last_hit"]["reset_passed"])
        self.assertIn("reset passed", usage.one_line({"account": "acct", **a}, NOW))

    def test_reading_with_passed_reset_is_marked(self):
        self.write([report(NOW - 300, [lim("session", 90, "warning", NOW - 10)])])
        self.assertTrue(self.read()["limits"][0]["reset_passed"])

    def test_stale_after_an_hour(self):
        self.write([report(NOW - 4000, [lim("session", 20, "normal", NOW + 100)])])
        a = self.read()
        self.assertTrue(a["stale"] and a["limits"][0]["stale"])
        self.assertIn("STALE", usage.one_line({"account": "acct", **a}, NOW))

    def test_missing_fields_stay_null(self):
        self.write([{"timestamp": iso(NOW - 5), "rate_limits": {"limits": [{"kind": "session"}, {"percent": 5}, "x"]}},
                    {"apiError": "usage_limit_reached"}], raw="{not json rate_limit\n")
        a = self.read()
        self.assertEqual(len(a["limits"]), 1)
        r = a["limits"][0]
        self.assertEqual((r["percent"], r["severity"], r["resets_at"]), (None, None, None))
        self.assertIsNone(a["hit"])
        self.assertTrue(usage.one_line({"account": "acct", **a}, NOW))

    def test_no_data_and_missing_dir(self):
        self.write([{"type": "user"}])
        self.assertEqual(self.read()["limits"], [])
        self.assertIn("no rate-limit data", usage.one_line({"account": "a", **self.read()}, NOW))
        a = usage.read_account(os.path.join(self.tmp.name, "none"), NOW)
        self.assertFalse(a["found"])
        self.assertIn("no config dir", usage.one_line({"account": "a", **a}, NOW))

    def test_survey_json_keys_and_accounts(self):
        self.write([report(NOW - 5, [lim("session", 1, "normal", NOW + 5)])])
        m = machine_from_raw(min_raw())
        res = usage.survey(m, config_dirs=[self.root, "/nonexistent-dir"], now=NOW)
        self.assertEqual(sorted(res), ["accounts", "now", "stale_after_s"])
        self.assertEqual([a["account"] for a in res["accounts"]], ["acct", "nonexistent-dir"])
        self.assertEqual(sorted(res["accounts"][0]),
                         ["account", "config_dir", "files_read", "found", "hit", "last_hit", "limits", "newest_observed_at",
                          "stale", "truncated"])
        json.dumps(res)

    def test_only_tail_of_newest_files_is_read(self):
        for i in range(6):
            self.write([report(NOW - 10 - i, [lim(f"k{i}", i, "normal", NOW + 5)])], name=f"s{i}.jsonl")
            os.utime(os.path.join(self.root, "projects", "p", f"s{i}.jsonl"), (1e9 - i, 1e9 - i))
        self.assertEqual(self.read()["files_read"], usage.NEWEST_FILES)


if __name__ == "__main__":
    unittest.main()
