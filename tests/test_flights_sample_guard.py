"""flights sample-hour guard (R25 follow-up, sleep-to-target scheme).

flights is a concurrent SNAPSHOT scored against a baseline built at a fixed hour;
daily.yml's relay sleeps to 22:30Z so the sample lands there, and on the rare
attempt that cannot reach the window this guard refuses the off-hour reading
rather than score a diurnal trough as a flight drop. The guard is a COLLECTION-time decision (never a
scoring attr), frozen into the stored raw as dark. These test the pure helpers and
read no committed record, so they are safe in the pre-collect gate.
"""
import datetime
import os
import re
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import support  # noqa: E402  (ROOT set above)

import collect  # noqa: E402  (ROOT set above)
from fetchers import (  # noqa: E402  (ROOT set above)
    cnh_cny,
    flights,
)
from tools import daily_window  # noqa: E402  (ROOT set above)


def _dt(H, M=0, S=0):
    return datetime.datetime(2026, 9, 1, H, M, S, tzinfo=datetime.timezone.utc)


class TestHoursFromTarget(unittest.TestCase):
    def test_exact_target_is_zero(self):
        self.assertAlmostEqual(collect._hours_from_target(_dt(22, 30), 22.5), 0.0)

    def test_late_snapshot_positive(self):
        self.assertAlmostEqual(collect._hours_from_target(_dt(23, 24), 22.5), 0.9)

    def test_early_side_negative(self):
        self.assertAlmostEqual(collect._hours_from_target(_dt(18, 0), 22.5), -4.5)

    def test_wraps_across_midnight(self):
        # 05:54Z against a 22:30 target is +7.4h (short way round), not -16.6h.
        self.assertAlmostEqual(collect._hours_from_target(_dt(5, 54), 22.5), 7.4, places=2)

    def test_antipode_is_minus_twelve(self):
        self.assertAlmostEqual(collect._hours_from_target(_dt(10, 30), 22.5), -12.0)


class TestApplySampleGuard(unittest.TestCase):
    def _call(self, H, M, raw=1600.0, target=22.5, tol=1.5):
        return collect.apply_sample_guard(
            raw, "ADS-B regions [W/C Europe=200] via adsb.lol", "",
            _dt(H, M), target, tol)

    def test_no_target_is_noop(self):
        # The 22 lines that do not declare a target must never be guarded.
        r = collect.apply_sample_guard(1600.0, "note", "", _dt(5, 54), None, 1.5)
        self.assertEqual(r, (1600.0, "note", ""))

    def test_failed_fetch_is_noop(self):
        # raw already None (a real fetch failure) keeps its own more-specific note.
        r = collect.apply_sample_guard(None, "IODA request failed", "", _dt(5, 54), 22.5, 1.5)
        self.assertEqual(r, (None, "IODA request failed", ""))

    def test_on_target_passes_unchanged(self):
        raw, note, obs = self._call(22, 30)
        self.assertEqual(raw, 1600.0)
        self.assertTrue(note.startswith("ADS-B"))

    def test_near_target_within_tolerance_passes(self):
        # 23:24Z is +0.9h, inside +/-1.5h -> scored (a near-target trough-day read).
        raw, _, _ = self._call(23, 24)
        self.assertEqual(raw, 1600.0)

    def test_off_hour_refused(self):
        raw, note, obs = self._call(5, 54)          # +7.4h
        self.assertIsNone(raw)
        self.assertEqual(obs, "")
        self.assertIn("not scored", note)
        self.assertIn("22:30Z", note)
        self.assertIn("ADS-B regions", note)        # original breakdown preserved

    def test_just_outside_tolerance_refused(self):
        # 00:06Z is +1.6h, just past +/-1.5h -> dark.
        raw, _, _ = self._call(0, 6)
        self.assertIsNone(raw)

    def test_just_inside_tolerance_passes(self):
        # 00:00Z is +1.5h exactly -> passes (strict >).
        raw, _, _ = self._call(0, 0)
        self.assertEqual(raw, 1600.0)


class TestFlightsDeclaration(unittest.TestCase):
    def test_flights_declares_the_target(self):
        self.assertEqual(flights.SAMPLE_TARGET_UTC_H, 22.5)
        self.assertEqual(flights.SAMPLE_TOL_H, 1.5)

    def test_target_is_not_a_scoring_attr(self):
        # It must stay a collection-time input; putting it in scoring_attrs would
        # reach replay/seeders, which have no sample time. STABLE_SINCE depends on this.
        self.assertNotIn("sample_target_utc_h", collect.scoring_attrs(flights))
        self.assertNotIn("SAMPLE_TARGET_UTC_H", collect.scoring_attrs(flights))


class TestScheduleArithmetic(unittest.TestCase):
    """The relay's attempts, sleep cap and target are three numbers that must agree.

    The old single-cron surface (17:00Z + a 19800s shell cap) is gone: the cap
    and the target now live in tools/daily_window.py, and the workflow consumes
    its sleep:<sec> decision. These bind the helper to the fetcher contract and
    to the 6h job limit, so a cap or target edit cannot silently dark the line.
    """

    def setUp(self):
        self.daily = os.path.join(ROOT, ".github/workflows/daily.yml")
        self.blob = "\n".join(support.workflow_run_steps(self.daily))

    def test_the_sleep_cap_leaves_room_under_the_job_limit(self):
        """A GitHub-hosted job is killed at 6h; the DAY must be committed first.

        The cap is the worst case: an attempt created exactly MAX_SLEEP before
        the target sleeps the whole cap. The day is made durable by the "Commit
        the day" step, which runs right after collection and before every
        derive/audit step, so the reserve this guards is sleep-to-commit, not
        sleep-to-finish. Measured: post-sleep work to the end of the run was
        1.1-2.4 min across 63 runs (internal/plans/evidence-2026-11-07/daily-runs.json).
        """
        reserve = datetime.timedelta(hours=6) - daily_window.MAX_SLEEP
        self.assertGreaterEqual(
            reserve, datetime.timedelta(minutes=25),
            f"a {daily_window.MAX_SLEEP} cap leaves only {reserve} of the 6h "
            f"job limit for collection and the commit that makes the day durable")

    def test_the_target_is_the_module_target(self):
        target = daily_window.target_for(datetime.date(2026, 11, 27))
        self.assertEqual(target.hour + target.minute / 60,
                         flights.SAMPLE_TARGET_UTC_H)
        self.assertEqual(target.tzinfo, datetime.timezone.utc)

    def test_the_workflow_consumes_the_helper_decision(self):
        self.assertIn("tools/daily_window.py", self.blob)
        self.assertIn("--remaining", self.blob,
                      "the sleep recomputes its wait through the helper")
        self.assertNotIn("-le 19800", self.blob,
                         "the cap lives in daily_window.MAX_SLEEP, not the shell")

    def test_the_sleep_cap_can_absorb_both_tolerances(self):
        for mod in (flights, cnh_cny):
            self.assertGreater(
                daily_window.MAX_SLEEP,
                datetime.timedelta(hours=mod.SAMPLE_TOL_H),
                f"{mod.LINE}: a cap inside its tolerance cannot absorb a delay")

    def test_the_relay_has_the_intended_attempt_hours(self):
        self.assertEqual(support.cron_hours(self.daily),
                         [3, 5, 7, 9, 11, 13, 15, 17, 18])

    def test_the_sleep_cap_is_five_and_a_half_hours(self):
        self.assertEqual(daily_window.MAX_SLEEP,
                         datetime.timedelta(hours=5, minutes=30))


class TestTheRelayGrid(unittest.TestCase):
    """The relay absorbs 0-19h23m of queue delay and still lands on 22:30Z.

    GitHub creates a scheduled run late by d hours, so the run starts at its
    cron instant (``H:07Z``) plus d. Nine attempts 2h apart (the last two 1h)
    mean that as d grows, an earlier attempt is the one whose start falls in
    [17:00Z, 22:30Z], and it sleeps the rest of the wait to the target.
    19h23m is the grid's end: at that delay the 03:07 attempt, the earliest,
    starts exactly on target. The sweep uses the committed cron so the grid
    tests the schedule that ships, not a copy of it.
    """

    DAILY = os.path.join(ROOT, ".github/workflows/daily.yml")
    ROW_DATE = datetime.date(2026, 11, 28)   # target: 2026-11-27 22:30Z
    _CRON = re.compile(r'cron:\s*["\']?\s*(\d+)\s+([\d,]+)\s+\*\s+\*\s+\*')

    def _cron(self):
        match = self._CRON.search(support.read_text(self.DAILY))
        if match is None:
            self.fail("daily.yml declares no daily cron")
        return int(match.group(1)), [int(h) for h in match.group(2).split(",")]

    def _landings(self, delay):
        """(action, landing instant) for every attempt started ``delay`` late.

        The China row date comes from the attempt's own start (UTC+8, no DST),
        exactly as ``core.clock.china_today`` does: an attempt that starts
        before 16:00Z still owns the previous day's row, whose target has
        already passed, so it collects late instead of sleeping to this one.
        """
        minute, hours = self._cron()
        created_day = self.ROW_DATE - datetime.timedelta(days=1)
        landings = []
        for hour in hours:
            created = datetime.datetime.combine(
                created_day, datetime.time(hour, minute),
                tzinfo=datetime.timezone.utc)
            now = created + delay
            china_date = (now + datetime.timedelta(hours=8)).date()
            action, seconds = daily_window.decide(now, china_date, False)
            if action != "exit":
                landings.append(
                    (action, now + datetime.timedelta(seconds=seconds)))
        return landings

    def test_every_tenth_hour_of_delay_sleeps_one_attempt_to_the_target(self):
        target = daily_window.target_for(self.ROW_DATE)
        for step in range(194):  # 0.0h .. 19.3h, the 0.1h grid
            delay = datetime.timedelta(minutes=6 * step)
            with self.subTest(delay_hours=step / 10):
                self.assertIn(
                    ("sleep", target), self._landings(delay),
                    f"a {step / 10}h queue delay leaves no attempt sleeping "
                    f"to {target}")

    def test_the_13h23m_boundary_sleeps_and_starts_on_target(self):
        target = daily_window.target_for(self.ROW_DATE)
        landings = self._landings(datetime.timedelta(hours=13, minutes=23))
        self.assertIn(("sleep", target), landings)
        self.assertIn(("collect", target), landings,
                      "09:07Z + 13h23m is exactly the target")

    def test_the_19h23m_boundary_is_the_end_of_the_grid(self):
        target = daily_window.target_for(self.ROW_DATE)
        # 03:07Z, the earliest attempt, starts exactly on target at 19h23m.
        self.assertEqual(
            [action for action, landing in
             self._landings(datetime.timedelta(hours=19, minutes=23))
             if landing == target],
            ["collect"])
        # One more minute and no attempt can still land there: late-only.
        self.assertFalse(any(
            landing == target
            for _action, landing in
            self._landings(datetime.timedelta(hours=19, minutes=24))))


class TestCnhCnyDeclaresTheGuard(unittest.TestCase):
    """cnh_cny's tolerance is derived from its own measured hour-means and
    slopes — see the SAMPLE_TOL_H comment in fetchers/cnh_cny.py for the
    numbers — and is tighter than the flights line's."""

    def test_it_declares_the_shared_target(self):
        self.assertEqual(cnh_cny.SAMPLE_TARGET_UTC_H, flights.SAMPLE_TARGET_UTC_H)

    def test_its_tolerance_is_tighter_than_flights(self):
        self.assertEqual(cnh_cny.SAMPLE_TOL_H, 0.5)
        self.assertLess(cnh_cny.SAMPLE_TOL_H, flights.SAMPLE_TOL_H)

    def test_an_on_target_run_is_scored(self):
        raw, note, obs = collect.apply_sample_guard(
            80.0, "Yahoo ...", "2026-08-31", _dt(22, 30),
            cnh_cny.SAMPLE_TARGET_UTC_H, cnh_cny.SAMPLE_TOL_H)
        self.assertEqual(raw, 80.0)

    def test_the_2026_08_31_pre_open_run_is_refused(self):
        # sampled 00:09Z, +1.65h off target: Friday's onshore close paired
        # against a Monday offshore quote.
        raw, note, obs = collect.apply_sample_guard(
            80.0, "Yahoo ...", "2026-08-31", _dt(0, 9),
            cnh_cny.SAMPLE_TARGET_UTC_H, cnh_cny.SAMPLE_TOL_H)
        self.assertIsNone(raw)
        self.assertEqual(obs, "")
        self.assertIn("not scored", note)
        # The refusal note must stay line-agnostic: it is appended verbatim to
        # cnh_cny's own source_note (an append-only, forward-only file), and a
        # wording that names another line's business (flights, "flight change")
        # would misattribute a yuan-spread guard trip to a flight-tracking event.
        self.assertNotIn("flight", note)


if __name__ == "__main__":
    unittest.main()
