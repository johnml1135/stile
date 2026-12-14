import os
import tempfile
import unittest

from stile import textfile


class TextfileTests(unittest.TestCase):
    def test_escape(self):
        self.assertEqual(textfile.escape('a"b\\c\nd'), 'a\\"b\\\\c\\nd')

    def test_sample_sorts_and_escapes_labels(self):
        self.assertEqual(textfile.sample("x_total", 3, {"b": 'q"', "a": "1"}), 'x_total{a="1",b="q\\""} 3')
        self.assertEqual(textfile.sample("g", 1.5), "g 1.5")

    def test_family_empty_has_no_header(self):
        self.assertEqual(textfile.family("g", "gauge", "h", []), [])
        self.assertEqual(textfile.family("g", "gauge", "h", [(None, 2)]), ["# HELP g h", "# TYPE g gauge", "g 2"])

    def test_write_is_atomic_and_leaves_no_temp(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertTrue(textfile.write_metrics("a", ["x 1"], directory=d))
            self.assertTrue(textfile.write_metrics("a", ["x 2"], directory=d))
            self.assertEqual(sorted(os.listdir(d)), ["a.prom"])
            with open(os.path.join(d, "a.prom")) as f:
                self.assertEqual(f.read(), "x 2\n")

    def test_missing_folder_writes_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            gone = os.path.join(d, "no")
            self.assertFalse(textfile.write_metrics("a", ["x 1"], directory=gone))
            self.assertFalse(os.path.exists(gone))


if __name__ == "__main__":
    unittest.main()
