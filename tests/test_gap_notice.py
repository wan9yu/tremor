"""The gap notice reads committed rows. It does not score or write.

A missing summary row is one finding; a dark fixed-hour snapshot line on a day
that has a row is another, because the day exists while the snapshot pair the
relay protects does not answer. A clean week, a weekend ``closed`` row, a
``dark`` row outside the window and a missing file are not findings. The
window is the seven China dates before today, and the CLI prints one
``<date> <reason>`` line per finding. No network.
"""
import contextlib
import csv
import io
import os
import sys
import tempfile
import unittest
from datetime import date

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import support  # noqa: E402  (ROOT set above)

import collect  # noqa: E402  (ROOT set above)
from core import clock  # noqa: E402  (ROOT set above)
from tools import gap_notice  # noqa: E402  (ROOT set above)

TODAY = date(2026, 11, 27)


def _write_csv(path, fieldnames, rows):
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def _summary(directory, days):
    path = os.path.join(directory, "summary.csv")
    _write_csv(path, ["date"], [{"date": day} for day in days])
    return path


def _line(directory, name, rows):
    _write_csv(os.path.join(directory, name + ".csv"), ["date", "status"],
               rows)


class TestWindow(unittest.TestCase):
    def test_the_window_is_the_seven_dates_before_today(self):
        self.assertEqual(
            gap_notice.window(TODAY),
            ["2026-11-20", "2026-11-21", "2026-11-22", "2026-11-23",
             "2026-11-24", "2026-11-25", "2026-11-26"])

    def test_today_is_excluded_and_the_end_is_yesterday(self):
        days = gap_notice.window(TODAY)
        self.assertNotIn(TODAY.isoformat(), days)
        self.assertEqual(days[-1], "2026-11-26")

    def test_a_short_window_keeps_the_same_end(self):
        self.assertEqual(gap_notice.window(TODAY, days=3),
                         ["2026-11-24", "2026-11-25", "2026-11-26"])

    def test_the_window_crosses_a_month_boundary(self):
        self.assertEqual(
            gap_notice.window(date(2026, 12, 2), days=7),
            ["2026-11-25", "2026-11-26", "2026-11-27", "2026-11-28",
             "2026-11-29", "2026-11-30", "2026-12-01"])


class TestSummaryDates(unittest.TestCase):
    def test_reads_every_committed_date(self):
        with tempfile.TemporaryDirectory() as directory:
            path = _summary(directory, ["2026-11-25", "2026-11-26"])
            self.assertEqual(gap_notice.summary_dates(path),
                             {"2026-11-25", "2026-11-26"})

    def test_a_missing_summary_is_an_empty_set(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "summary.csv")
            self.assertEqual(gap_notice.summary_dates(path), set())


class TestSnapshotDark(unittest.TestCase):
    def test_a_dark_row_on_the_day_is_dark(self):
        with tempfile.TemporaryDirectory() as directory:
            _line(directory, "flights",
                  [{"date": "2026-11-26", "status": "dark"}])
            self.assertTrue(gap_notice.snapshot_dark(
                "flights", "2026-11-26", directory))

    def test_a_scoring_row_is_not_dark(self):
        with tempfile.TemporaryDirectory() as directory:
            _line(directory, "flights",
                  [{"date": "2026-11-26", "status": "scoring"}])
            self.assertFalse(gap_notice.snapshot_dark(
                "flights", "2026-11-26", directory))

    def test_a_weekend_closed_row_is_not_dark(self):
        with tempfile.TemporaryDirectory() as directory:
            _line(directory, "cnh_cny",
                  [{"date": "2026-11-22", "status": "closed"}])
            self.assertFalse(gap_notice.snapshot_dark(
                "cnh_cny", "2026-11-22", directory))

    def test_a_dark_row_on_another_day_does_not_hit(self):
        with tempfile.TemporaryDirectory() as directory:
            _line(directory, "flights",
                  [{"date": "2026-11-24", "status": "dark"}])
            self.assertFalse(gap_notice.snapshot_dark(
                "flights", "2026-11-26", directory))

    def test_a_missing_line_file_is_not_dark(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertFalse(gap_notice.snapshot_dark(
                "flights", "2026-11-26", directory))


class TestMissing(unittest.TestCase):
    def test_names_the_absent_dates_oldest_first(self):
        with tempfile.TemporaryDirectory() as directory:
            path = _summary(directory, [
                "2026-11-20", "2026-11-21", "2026-11-22", "2026-11-23",
                "2026-11-24", "2026-11-25"])
            self.assertEqual(gap_notice.missing(TODAY, path),
                             ["2026-11-26"])

    def test_a_date_outside_the_window_is_not_a_finding(self):
        with tempfile.TemporaryDirectory() as directory:
            path = _summary(directory, gap_notice.window(TODAY))
            self.assertEqual(gap_notice.missing(TODAY, path), [])

    def test_a_missing_summary_names_the_whole_window(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "summary.csv")
            self.assertEqual(gap_notice.missing(TODAY, path),
                             gap_notice.window(TODAY))

    def test_a_short_window_only_names_its_own_dates(self):
        with tempfile.TemporaryDirectory() as directory:
            path = _summary(directory, ["2026-11-20"])
            self.assertEqual(
                gap_notice.missing(TODAY, path, days=3),
                ["2026-11-24", "2026-11-25", "2026-11-26"])


class TestDark(unittest.TestCase):
    def test_a_dark_snapshot_line_names_its_date(self):
        with tempfile.TemporaryDirectory() as directory:
            _line(directory, "cnh_cny",
                  [{"date": "2026-11-26", "status": "dark"}])
            self.assertEqual(gap_notice.dark(TODAY, directory),
                             ["2026-11-26"])

    def test_one_dark_line_of_the_pair_is_enough(self):
        with tempfile.TemporaryDirectory() as directory:
            _line(directory, "flights",
                  [{"date": "2026-11-25", "status": "scoring"}])
            _line(directory, "cnh_cny",
                  [{"date": "2026-11-25", "status": "dark"}])
            self.assertEqual(gap_notice.dark(TODAY, directory),
                             ["2026-11-25"])

    def test_each_listed_snapshot_line_is_scanned(self):
        with tempfile.TemporaryDirectory() as directory:
            _line(directory, "flights",
                  [{"date": "2026-11-24", "status": "dark"}])
            _line(directory, "cnh_cny",
                  [{"date": "2026-11-26", "status": "dark"}])
            self.assertEqual(gap_notice.dark(TODAY, directory),
                             ["2026-11-24", "2026-11-26"])

    def test_a_dark_row_outside_the_window_is_ignored(self):
        with tempfile.TemporaryDirectory() as directory:
            _line(directory, "flights",
                  [{"date": "2026-11-19", "status": "dark"}])
            self.assertEqual(gap_notice.dark(TODAY, directory), [])

    def test_a_clean_pair_is_empty(self):
        with tempfile.TemporaryDirectory() as directory:
            _line(directory, "flights",
                  [{"date": "2026-11-26", "status": "scoring"}])
            _line(directory, "cnh_cny",
                  [{"date": "2026-11-26", "status": "closed"}])
            self.assertEqual(gap_notice.dark(TODAY, directory), [])


class TestFindings(unittest.TestCase):
    def test_missing_wins_over_dark_for_the_same_date(self):
        # A partial write: the line CSV has a dark row, the summary does not.
        with tempfile.TemporaryDirectory() as directory:
            present = [day for day in gap_notice.window(TODAY)
                       if day != "2026-11-26"]
            _summary(directory, present)
            _line(directory, "flights",
                  [{"date": "2026-11-26", "status": "dark"}])
            self.assertEqual(gap_notice.findings(TODAY, directory),
                             [("2026-11-26", "missing")])

    def test_findings_are_oldest_first(self):
        with tempfile.TemporaryDirectory() as directory:
            _summary(directory, ["2026-11-20", "2026-11-21", "2026-11-22",
                                 "2026-11-23", "2026-11-25"])
            _line(directory, "cnh_cny",
                  [{"date": "2026-11-25", "status": "dark"}])
            self.assertEqual(
                gap_notice.findings(TODAY, directory),
                [("2026-11-24", "missing"), ("2026-11-25", "dark"),
                 ("2026-11-26", "missing")])

    def test_a_clean_week_has_no_findings(self):
        with tempfile.TemporaryDirectory() as directory:
            _summary(directory, gap_notice.window(TODAY))
            _line(directory, "flights",
                  [{"date": "2026-11-26", "status": "scoring"}])
            _line(directory, "cnh_cny",
                  [{"date": "2026-11-26", "status": "closed"}])
            self.assertEqual(gap_notice.findings(TODAY, directory), [])


class TestRender(unittest.TestCase):
    def test_one_line_per_finding(self):
        self.assertEqual(
            gap_notice.render([("2026-11-24", "missing"),
                               ("2026-11-26", "dark")]),
            "2026-11-24 missing\n2026-11-26 dark")

    def test_a_clean_week_renders_nothing(self):
        self.assertEqual(gap_notice.render([]), "")


class TestMain(unittest.TestCase):
    def _run(self, directory):
        with support.stub_attr(gap_notice, "DATA", directory), \
                support.stub_attr(clock, "china_today",
                                  lambda: TODAY.isoformat()):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(gap_notice.main(), 0)
            return out.getvalue()

    def test_a_clean_week_prints_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            _summary(directory, gap_notice.window(TODAY))
            self.assertEqual(self._run(directory), "")

    def test_a_finding_prints_its_date_and_reason(self):
        with tempfile.TemporaryDirectory() as directory:
            present = [day for day in gap_notice.window(TODAY)
                       if day != "2026-11-26"]
            _summary(directory, present)
            self.assertEqual(self._run(directory), "2026-11-26 missing\n")


class TestSnapshotLineList(unittest.TestCase):
    def test_the_listed_lines_are_the_fixed_hour_lines(self):
        declared = {mod.LINE for mod in collect.LINES
                    if getattr(mod, "SAMPLE_TARGET_UTC_H", None) is not None}
        self.assertTrue(declared, "no fixed-hour line was discovered to check")
        self.assertEqual(set(gap_notice.SNAPSHOT_LINES), declared,
                         "SNAPSHOT_LINES must name exactly the lines that "
                         "declare SAMPLE_TARGET_UTC_H")


class TestGapWorkflow(unittest.TestCase):
    """gap.yml is a monitor: reads data/, opens issues, writes nothing."""

    PATH = os.path.join(ROOT, ".github", "workflows", "gap.yml")

    def _text(self):
        return support.read_text(self.PATH)

    def test_the_schedule_runs_after_the_china_date_rollover(self):
        self.assertIn('- cron: "30 16 * * *"', self._text())
        self.assertEqual(support.cron_hours(self.PATH), [16])

    def test_it_reads_main_and_holds_issue_permissions(self):
        text = self._text()
        self.assertIn("ref: main", text)
        self.assertIn("contents: read", text)
        self.assertIn("issues: write", text)
        self.assertIn("group: tremor-gap", text)

    def test_it_runs_the_stdlib_tool_on_python3(self):
        steps = support.workflow_run_steps(self.PATH)
        self.assertTrue(any("python3 tools/gap_notice.py" in step
                            for step in steps),
                        "gap.yml must run the notice tool on python3")

    def test_it_opens_or_appends_one_issue_per_date(self):
        text = self._text()
        self.assertIn('TITLE="tremor: daily row $day is $reason"', text)
        self.assertIn("gh issue list", text)
        self.assertIn("gh issue comment", text)
        self.assertIn("gh issue create", text)

    def test_it_never_writes_the_record(self):
        text = self._text()
        for command in ("ci_push.sh", "git add", "git commit", "git push"):
            with self.subTest(command=command):
                self.assertNotIn(command, text)


if __name__ == "__main__":
    unittest.main()
