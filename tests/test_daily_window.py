"""The daily relay's one decision: sleep, collect, or exit.

The decision is pure, but a wrong boundary either collects hours off the fixed
22:30Z sample hour or skips a day, so the boundaries are pinned here. No
network, no committed record (the row-exists test uses a temp summary). Gate
tier: the daily workflow calls this before installing any dependency.
"""
import contextlib
import io
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import support  # noqa: E402  (tests/ is on sys.path under discover)

from tools import daily_window as dw  # noqa: E402

UTC = timezone.utc
TODAY = date(2026, 11, 27)          # target: 2026-11-26 22:30Z


def _at(day, hour, minute=0, second=0):
    return datetime(day.year, day.month, day.day, hour, minute, second,
                    tzinfo=UTC)


class TestTargetFor(unittest.TestCase):
    def test_target_is_the_previous_utc_day_at_2230(self):
        self.assertEqual(dw.target_for(TODAY),
                         _at(date(2026, 11, 26), 22, 30))

    def test_target_rolls_back_across_a_month_boundary(self):
        self.assertEqual(dw.target_for(date(2026, 12, 1)),
                         _at(date(2026, 11, 30), 22, 30))


class TestDecide(unittest.TestCase):
    def test_an_existing_row_exits_whatever_the_hour(self):
        self.assertEqual(dw.decide(_at(date(2026, 11, 26), 18), TODAY, True),
                         ("exit", 0))
        self.assertEqual(dw.decide(_at(date(2026, 11, 27), 3), TODAY, True),
                         ("exit", 0))

    def test_the_full_five_and_a_half_hour_window_sleeps(self):
        self.assertEqual(dw.decide(_at(date(2026, 11, 26), 17), TODAY, False),
                         ("sleep", 19800))

    def test_one_second_over_the_window_exits(self):
        now = _at(date(2026, 11, 26), 16, 59, 59)
        self.assertEqual(dw.decide(now, TODAY, False), ("exit", 0))

    def test_half_an_hour_before_the_target_sleeps_half_an_hour(self):
        self.assertEqual(dw.decide(_at(date(2026, 11, 26), 22), TODAY, False),
                         ("sleep", 1800))

    def test_on_the_target_collects(self):
        self.assertEqual(dw.decide(_at(date(2026, 11, 26), 22, 30), TODAY, False),
                         ("collect", 0))

    def test_past_the_target_collects_late(self):
        self.assertEqual(dw.decide(_at(date(2026, 11, 27), 3), TODAY, False),
                         ("collect", 0))

    def test_more_than_the_window_ahead_exits_for_a_later_attempt(self):
        # 16:00Z is already the next China date; its target is 6.5h away.
        self.assertEqual(dw.decide(_at(date(2026, 11, 26), 16), TODAY, False),
                         ("exit", 0))

    def test_a_missing_row_can_be_filled_late(self):
        # 10:00Z on the row's China date is 11.5h past its 22:30Z target.
        self.assertEqual(dw.decide(_at(date(2026, 11, 27), 10), TODAY, False),
                         ("collect", 0))


class TestRowExists(unittest.TestCase):
    def test_reads_the_summary_date_column(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "summary.csv"
            path.write_text("date,trembling_count\n2026-11-27,0\n",
                            encoding="utf-8")
            self.assertTrue(dw.row_exists("2026-11-27", str(path)))
            self.assertFalse(dw.row_exists("2026-11-28", str(path)))

    def test_a_missing_summary_is_no_row(self):
        self.assertFalse(dw.row_exists("2026-11-27",
                                       "/nonexistent/summary.csv"))


class TestRemaining(unittest.TestCase):
    def test_a_future_target_counts_the_whole_wait(self):
        self.assertEqual(dw.remaining(_at(date(2026, 11, 26), 17), TODAY),
                         19800)

    def test_on_the_target_waits_nothing(self):
        self.assertEqual(
            dw.remaining(_at(date(2026, 11, 26), 22, 30), TODAY), 0)

    def test_past_the_target_waits_nothing(self):
        # Never a negative sleep: the sample-hour guard, not the shell's sleep,
        # is what handles a read that is late.
        self.assertEqual(dw.remaining(_at(date(2026, 11, 27), 3), TODAY), 0)


class TestRemainingMode(unittest.TestCase):
    """``--remaining <row_date>``: the Sleep step's after-gate recompute.

    The Decide step measures the countdown before setup, pip and the gate, so
the Sleep step recomputes the wait at its own start. The row date is an
argument, not a second clock read: the wait targets the row the decision
already owns, and it can only be shorter than the decision's countdown, so
the 5.5h cap checked at the Decide still holds.
    """

    def _remaining(self, now, row_date=TODAY):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), \
                support.stub_attr(dw, "_now", lambda: now):
            dw.main(["--remaining", row_date.isoformat()])
        return out.getvalue().strip()

    def test_before_the_target_prints_the_wait(self):
        self.assertEqual(
            self._remaining(_at(date(2026, 11, 26), 20, 45)), "6300")

    def test_on_the_target_prints_zero(self):
        self.assertEqual(
            self._remaining(_at(date(2026, 11, 26), 22, 30)), "0")

    def test_after_the_target_prints_zero(self):
        # A gate that outlived the target must not sleep a negative wait: the
        # collect starts at once and the sample-hour guard judges the hour.
        self.assertEqual(
            self._remaining(_at(date(2026, 11, 26), 22, 45)), "0")

    def test_the_wait_is_one_integer_token(self):
        printed = self._remaining(_at(date(2026, 11, 26), 20))
        self.assertEqual(printed.split(), [printed])
        self.assertTrue(printed.isdigit())

    def test_the_mode_reads_the_bound_row_date_not_the_wall_clock(self):
        def _refuse():
            raise AssertionError("--remaining must use the bound row date")

        with support.stub_attr(dw.clock, "china_today", _refuse):
            self.assertEqual(
                self._remaining(_at(date(2026, 11, 26), 21, 30)), "3600")

    def test_the_mode_does_not_read_the_row_guard(self):
        # The sleep does not decide whether to collect; the post-sleep recheck
        # is what re-reads the published summary.
        def _refuse(day, path=None):
            raise AssertionError("--remaining must not read data/summary.csv")

        with support.stub_attr(dw, "row_exists", _refuse):
            self.assertEqual(
                self._remaining(_at(date(2026, 11, 26), 22)), "1800")

    def test_a_malformed_row_date_is_refused_loudly(self):
        for value in ("20261127", "2026-02-30", "", "27-11-2026"):
            with self.subTest(value=value):
                with self.assertRaises(SystemExit) as raised:
                    dw.main(["--remaining", value])
                self.assertIn("--remaining", str(raised.exception.code))

    def test_a_missing_row_date_is_refused_loudly(self):
        with self.assertRaises(SystemExit) as raised:
            dw.main(["--remaining"])
        self.assertIn("--remaining", str(raised.exception.code))


class TestRender(unittest.TestCase):
    """The one printed line: ``<decision> <row_date>``.

    The Decide step splits this line on whitespace and exports both tokens, so
    the format is the helper's contract with the workflow.
    """

    def test_a_collect_carries_the_row_date(self):
        self.assertEqual(dw.render("collect", 0, TODAY), "collect 2026-11-27")

    def test_a_sleep_carries_the_seconds_and_the_row_date(self):
        self.assertEqual(dw.render("sleep", 19800, TODAY),
                         "sleep:19800 2026-11-27")

    def test_an_exit_carries_the_row_date(self):
        self.assertEqual(dw.render("exit", 0, TODAY), "exit 2026-11-27")


class TestMainPrintsBothTokens(unittest.TestCase):
    """``main`` reads the clock and the summary guard; both are stubbed here so
    the test binds only the printed shape (gate tier: no committed record)."""

    def test_the_line_is_the_decision_then_the_row_date(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), \
                support.stub_attr(dw, "row_exists", lambda day: True), \
                support.stub_attr(dw.clock, "china_today",
                                  lambda: "2026-11-27"):
            dw.main([])
        self.assertEqual(out.getvalue().split(), ["exit", "2026-11-27"])

    def test_the_row_guard_receives_an_iso_date(self):
        # ``row_exists`` compares the summary's date strings. Passing a date
        # object would compare False for every row and silently disable the
        # relay's guard, so the argument's type is the contract here.
        seen = []

        def guard(day):
            seen.append(day)
            return False

        out = io.StringIO()
        with contextlib.redirect_stdout(out), \
                support.stub_attr(dw, "row_exists", guard), \
                support.stub_attr(dw, "_now",
                                  lambda: _at(date(2026, 11, 27), 3)), \
                support.stub_attr(dw.clock, "china_today",
                                  lambda: "2026-11-27"):
            dw.main([])
        self.assertEqual(seen, ["2026-11-27"])
        self.assertEqual(out.getvalue().split(), ["collect", "2026-11-27"])

    def test_row_exists_defaults_to_the_summary(self):
        self.assertEqual(dw.row_exists.__defaults__, (dw.SUMMARY,))


if __name__ == "__main__":
    unittest.main()
