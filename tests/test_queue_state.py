"""The queue's two files (stile/queue_state.py)."""
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from stile import queue_state as state
from stile.errors import StileError
from stile.queue_rules import Entry, Verdict
from tests.fixtures import posix_only


def entry(**kw):
    return Entry(**{**dict(repo="r", numbers=(1, 2), queued_by="owner", queued_at=1.5, text="x", batch=1), **kw})


@posix_only
class StateTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.ledger = Path(self.dir, "queue.json")
        self.marks = Path(self.dir, "queue-marks.json")

    def save(self, e):
        ledger = state.Ledger(batches=1)
        ledger.put(e)
        state.save_ledger(self.dir, ledger)

    def test_an_entry_comes_back_as_it_was_and_the_file_is_private(self):
        e = entry(verdict=Verdict("h", "s", "x", True), after=("o/r#3",), starts={"reviewing": 2}, pr=4)
        self.save(e)
        got = state.load_ledger(self.dir)
        self.assertEqual((got.entries, got.batches), ({"r#1": e}, 1))
        self.assertEqual(got.covering("r", 2), e)
        self.assertEqual(stat.S_IMODE(os.stat(self.ledger).st_mode), 0o600)

    def test_unknown_keys_are_kept(self):
        self.save(entry())
        data = json.loads(self.ledger.read_text())
        data["later"] = 1
        data["entries"]["r#1"]["later"] = 2
        self.ledger.write_text(json.dumps(data))
        state.save_ledger(self.dir, state.load_ledger(self.dir))
        data = json.loads(self.ledger.read_text())
        self.assertEqual((data["later"], data["entries"]["r#1"]["later"]), (1, 2))

    def test_a_missing_ledger_is_an_empty_queue_and_a_damaged_one_is_an_error(self):
        self.assertEqual(state.load_ledger(self.dir).entries, {})
        self.save(entry())
        good = json.loads(self.ledger.read_text())
        bad = ["{", "[]", '{"entries": {}}']
        for key, value in (("numbers", []), ("numbers", "1"), ("stage", "merged"), ("rounds", "1"), ("pr", True),
                           ("verdict", {"sha": "x"}), ("starts", {"reviewing": "2"})):
            d = json.loads(json.dumps(good))
            d["entries"]["r#1"][key] = value
            bad.append(json.dumps(d))
        for text in bad:
            self.ledger.write_text(text)
            with self.assertRaises(StileError, msg=text):
                state.load_ledger(self.dir)

    def test_a_marks_file_that_is_missing_or_damaged_cannot_be_read(self):
        for text in (None, "{", "{}", '{"issues": {"r#1": {"approvals": [1]}}}'):
            if text is not None:
                self.marks.write_text(text)
            with self.assertRaises(StileError, msg=text):
                state.load_marks(self.dir)
        self.assertEqual(state.holds_and_approvals(None, entry()), (None, frozenset()))

    def test_marks_are_created_only_while_nothing_is_queued(self):
        self.save(entry())
        state.create_marks(self.dir)
        self.assertFalse(self.marks.exists())  # it was lost: its holds must not read as "none"
        self.ledger.unlink()
        state.create_marks(self.dir)
        self.assertEqual(state.load_marks(self.dir), {"issues": {}})

    def test_one_hold_counts_and_an_approval_needs_every_issue(self):
        marks = {"issues": {"r#2": {"holds": [{"sha": "s"}], "approvals": ["a"]}}}
        self.assertEqual(state.holds_and_approvals(marks, entry()), (1, frozenset()))
        state.approve(marks, entry(), "b")
        self.assertEqual(state.holds_and_approvals(marks, entry())[1], frozenset({"b"}))


if __name__ == "__main__":
    unittest.main()
