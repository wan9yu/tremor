"""The one definition of "today": the wall clock, or a decision's row date.

The daily relay decides on a China-dated row before it does any work, and the
workflow hands that date to the Collect and sample-notice steps as
``TREMOR_ROW_DATE``. Without the binding a collect decided before the 16:00Z
rollover would date its row by the wall clock after the gate, write an early
next-day row and leave the decided day missing. Every other step keeps the wall
date, and a malformed override is refused rather than silently ignored.

Pure: the wall clock is a stubbed function, not this machine's clock. No
network, no committed record. Gate tier.
"""
import contextlib
import os
import sys
import unittest
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import support  # noqa: E402  (tests/ is on sys.path under discover)

from core import clock  # noqa: E402

WALL = "2026-11-28"                 # the China date after the 16:00Z rollover
ROW = "2026-11-27"                  # the China date the attempt decided on


class _ClockCase(unittest.TestCase):
    """Each test starts with an unresolved clock and no override in the env.

    Both swaps go through ``support.stub_attr``/an exit stack, so they are
    always restored: a leaked clock would silently date another test's rows.
    """

    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(support.stub_attr(clock, "_today", None))
        saved_env = os.environ.get(clock.ROW_DATE_ENV)
        os.environ.pop(clock.ROW_DATE_ENV, None)

        def restore_env():
            if saved_env is None:
                os.environ.pop(clock.ROW_DATE_ENV, None)
            else:
                os.environ[clock.ROW_DATE_ENV] = saved_env

        stack.callback(restore_env)

    def _resolved(self):
        with support.stub_attr(clock, "_wall_today", lambda: WALL):
            return clock.china_today()

    def _refused(self, value):
        os.environ[clock.ROW_DATE_ENV] = value
        with support.stub_attr(clock, "_wall_today", lambda: WALL), \
                self.assertRaises(ValueError):
            clock.china_today()


class TestWithoutAnOverride(_ClockCase):
    def test_absent_falls_back_to_the_wall_clock(self):
        self.assertEqual(self._resolved(), WALL)

    def test_empty_is_absent(self):
        # A step whose bound output is unset receives "" from GitHub Actions.
        os.environ[clock.ROW_DATE_ENV] = ""
        self.assertEqual(self._resolved(), WALL)

    def test_whitespace_is_absent(self):
        os.environ[clock.ROW_DATE_ENV] = "   "
        self.assertEqual(self._resolved(), WALL)


class TestWithAnOverride(_ClockCase):
    def test_a_valid_row_date_wins_over_the_wall_clock(self):
        os.environ[clock.ROW_DATE_ENV] = ROW
        self.assertEqual(self._resolved(), ROW)

    def test_a_surrounding_space_is_tolerated(self):
        os.environ[clock.ROW_DATE_ENV] = f" {ROW} "
        self.assertEqual(self._resolved(), ROW)

    def test_the_value_is_resolved_once_per_process(self):
        os.environ[clock.ROW_DATE_ENV] = ROW
        with support.stub_attr(clock, "_wall_today", lambda: WALL):
            self.assertEqual(clock.china_today(), ROW)
            os.environ[clock.ROW_DATE_ENV] = WALL
            self.assertEqual(clock.china_today(), ROW)


class TestInvalidOverrideIsRefused(_ClockCase):
    """The override comes from this repository's own helper, so a value that is
    not a ``YYYY-MM-DD`` calendar day is a wiring bug. Refusing it fails the
    step before a wrongly dated row is written."""

    def test_the_basic_form_is_refused(self):
        self._refused("20261127")

    def test_a_wrong_shape_is_refused(self):
        self._refused("27-11-2026")

    def test_a_non_calendar_day_is_refused(self):
        self._refused("2026-02-30")

    def test_a_datetime_stamp_is_refused(self):
        self._refused("2026-11-27T00:00:00")


class TestAcrossTheSixteenHundredRollover(_ClockCase):
    """A collect decided at 15:57Z is still China D; setup, pip and the gate can
    carry the same attempt past 16:00Z, when the wall clock names D+1. The
    decision's row date must win, or the run writes an early D+1 row and leaves
    D missing."""

    DECIDED = datetime(2026, 11, 27, 15, 57, tzinfo=timezone.utc)
    AFTER_THE_GATE = datetime(2026, 11, 27, 16, 1, tzinfo=timezone.utc)

    def _china_day(self, moment):
        return moment.astimezone(clock.CHINA_TZ).strftime("%Y-%m-%d")

    def test_the_two_moments_straddle_the_rollover(self):
        self.assertEqual(self._china_day(self.DECIDED), ROW)
        self.assertEqual(self._china_day(self.AFTER_THE_GATE), WALL)

    def test_the_wall_clock_alone_would_write_the_next_day(self):
        with support.stub_attr(
                clock, "_wall_today",
                lambda: self._china_day(self.AFTER_THE_GATE)):
            self.assertEqual(clock.china_today(), WALL)

    def test_the_bound_row_date_keeps_the_decided_day(self):
        os.environ[clock.ROW_DATE_ENV] = self._china_day(self.DECIDED)
        with support.stub_attr(
                clock, "_wall_today",
                lambda: self._china_day(self.AFTER_THE_GATE)):
            self.assertEqual(clock.china_today(), ROW)


class TestRowDateEnvName(unittest.TestCase):
    def test_the_variable_is_the_workflow_name(self):
        # daily.yml passes this exact name; renaming the constant without the
        # workflow would silently disable the row-date binding.
        self.assertEqual(clock.ROW_DATE_ENV, "TREMOR_ROW_DATE")


if __name__ == "__main__":
    unittest.main()
