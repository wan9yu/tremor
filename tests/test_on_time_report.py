"""The sample-hour report reads committed rows. It does not score or write.

A guard refusal is a late sample, not a source failure; the report counts
on-time, late, source-dark and closed rows separately so a late night can be
reviewed without touching the record. No network, no committed record in the
test (every case uses a temp CSV).
"""
import csv
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tools import on_time_report as report  # noqa: E402


def _write(directory, line, rows):
    path = os.path.join(directory, line + ".csv")
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle, fieldnames=["date", "status", "source_note"])
        writer.writeheader()
        writer.writerows(rows)


class TestClassify(unittest.TestCase):
    def test_a_guard_refusal_is_late(self):
        row = {"status": "dark",
               "source_note": "no reading: sampled +5.3h from the 22:30Z target"}
        self.assertEqual(report.classify(row), "late")

    def test_a_weekend_guard_refusal_is_still_late(self):
        row = {"status": "closed",
               "source_note": "no reading: sampled +0.7h from the 22:30Z target"}
        self.assertEqual(report.classify(row), "late")

    def test_a_source_failure_is_source_dark(self):
        row = {"status": "dark", "source_note": "fetcher returned a nan"}
        self.assertEqual(report.classify(row), "source_dark")

    def test_an_ordinary_weekend_is_closed(self):
        row = {"status": "closed", "source_note": "FX weekend, both legs frozen"}
        self.assertEqual(report.classify(row), "closed")

    def test_a_scoring_row_is_on_time(self):
        row = {"status": "scoring", "source_note": "ADS-B regions"}
        self.assertEqual(report.classify(row), "on_time")


class TestSummarize(unittest.TestCase):
    def test_counts_only_the_requested_tail(self):
        rows = [
            {"date": "2026-12-01", "status": "scoring", "source_note": ""},
            {"date": "2026-12-02", "status": "dark",
             "source_note": "no reading: sampled +5.3h"},
            {"date": "2026-12-03", "status": "dark",
             "source_note": "fetcher returned a nan"},
            {"date": "2026-12-04", "status": "closed",
             "source_note": "FX weekend"},
        ]
        self.assertEqual(
            report.summarize(rows, 2),
            {"on_time": 0, "late": 0, "source_dark": 1, "closed": 1})
        self.assertEqual(
            report.summarize(rows, 4),
            {"on_time": 1, "late": 1, "source_dark": 1, "closed": 1})

    def test_an_empty_history_is_all_zero(self):
        self.assertEqual(
            report.summarize([], 7),
            {"on_time": 0, "late": 0, "source_dark": 0, "closed": 0})

    def test_counts_by_calendar_window_not_row_count(self):
        rows = [
            {"date": "2026-12-01", "status": "dark",
             "source_note": "no reading: sampled +5.3h"},
            {"date": "2026-12-08", "status": "scoring", "source_note": ""},
        ]
        self.assertEqual(
            report.summarize(rows, 7),
            {"on_time": 1, "late": 0, "source_dark": 0, "closed": 0})


class TestLateEntries(unittest.TestCase):
    def test_extracts_the_date_and_offset(self):
        rows = [
            {"date": "2026-12-01", "status": "dark",
             "source_note": "no reading: sampled +5.3h from the 22:30Z target"},
            {"date": "2026-12-02", "status": "dark",
             "source_note": "no reading: sampled -0.6h from the 22:30Z target"},
            {"date": "2026-12-03", "status": "scoring", "source_note": ""},
        ]
        self.assertEqual(
            report.late_entries(rows, 7),
            [("2026-12-01", "+5.3"), ("2026-12-02", "-0.6")])


class TestSharedVocabulary(unittest.TestCase):
    def test_the_lines_are_the_gap_monitor_lines(self):
        from tools import gap_notice
        self.assertIs(report.LINES, gap_notice.SNAPSHOT_LINES)


class TestRender(unittest.TestCase):
    def test_renders_the_table_and_the_late_list(self):
        with tempfile.TemporaryDirectory() as directory:
            _write(directory, "flights", [
                {"date": "2026-12-01", "status": "scoring", "source_note": ""},
                {"date": "2026-12-02", "status": "dark",
                 "source_note": "no reading: sampled +5.3h"},
            ])
            _write(directory, "cnh_cny", [
                {"date": "2026-12-01", "status": "dark",
                 "source_note": "fetcher returned a nan"},
                {"date": "2026-12-02", "status": "closed",
                 "source_note": "FX weekend"},
            ])
            text = report.render(directory, windows=(7,))
        self.assertIn("| flights | 7 | 1 | 1 | 0 | 0 |", text)
        self.assertIn("| cnh_cny | 7 | 0 | 0 | 1 | 1 |", text)
        self.assertIn("2026-12-02 flights +5.3", text)

    def test_missing_files_render_zero_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            text = report.render(directory, windows=(7,))
        self.assertIn("| flights | 7 | 0 | 0 | 0 | 0 |", text)
        self.assertIn("| cnh_cny | 7 | 0 | 0 | 0 | 0 |", text)


if __name__ == "__main__":
    unittest.main()
