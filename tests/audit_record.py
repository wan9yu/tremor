"""Audits of the COMMITTED record — run after the day is committed, never before.

Everything in this file asserts a property of data already in the repository,
which means an upstream surprise — a source shrinking its panel, a seam left by
a seeder — can fail these at any time through no fault of today's code. The
daily workflow therefore runs them AFTER the commit step: a failure raises the
alarm issue, it never blocks collection. Putting any of these into the
pre-collect gate is the configuration this project forbids: one bad committed
day would then abort every subsequent run before it collected anything, and the
snapshot lines have no archive to recover those days from. That is not
hypothetical — the panel test below failed exactly that way the day PortWatch
first served 27 straits, and only the gate/audit split kept the instrument
collecting.

The filename deliberately does not match test_*.py, so the pre-collect gate
(``python -m unittest discover tests``) skips this file; CI runs it explicitly
with ``python -m unittest discover tests -p "audit_*.py"``.

Replay of the committed record is NOT here: ``tools/replay.py --check`` is that
audit's single owner (the workflow step before this one), and it checks a
superset of what a duplicate test could — per-row drift AND the summary
re-derivation. One owner, one O(n^2) replay per day.
"""
import csv
import datetime
import glob
import math
import os
import re
import statistics
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import support
import test_control  # the astronomy lives with the control line's logic tests

from core import normalize
from fetchers import control_daylength as control
from fetchers import flights

# ONE-OFF short days: {date: {missing components}}. An entry here is a human
# acknowledgement that the shortfall was investigated and found to be the
# source's, not a lost page of ours, and each must have a matching
# annotations.csv row saying what was found.
ACKNOWLEDGED_SHORT = {
    # PortWatch served 27 straits on these two days — no Strait of Hormuz row
    # at all, verified by direct query — after 9/12/11/10 transits on the four
    # days before. It resumed on obs 07-26 at 3 transits, the lowest reading in
    # the strait's 214-day record. So the absence was TWO DAYS, not a panel
    # change: most likely the source emitting no row for near-zero traffic,
    # which is the reading that matters, because under it a FULL closure is
    # invisible to a 28-strait sum by construction. See annotations 2026-08-05.
    "2026-07-24": {"Strait of Hormuz"},
    "2026-07-25": {"Strait of Hormuz"},
}

# A component the source has stopped serving ALTOGETHER, from the first date it
# went missing: {name: since}. Different from a one-off short day — it says the
# panel itself changed, so the audit stops asking about every subsequent day.
#
# EMPTY, and the way it emptied is the mechanism working. Hormuz was entered
# here on 2026-08-04 after three consecutive absences looked permanent; on
# 2026-08-05 the audit failed in the OTHER direction — obs 07-26 was missing
# nothing while this dict still expected a gap — which is precisely how a
# standing acknowledgement is supposed to be revoked. It was two days, and they
# are recorded above as what they were.
ONGOING_ABSENT = {}

# Known provider x region gaps in the ADS-B component record: a provider that
# answers only SOME regions on most days used to pass the provider-level audit
# while a region ran single-source. Each entry is a human acknowledgement
# (matching an annotations.csv method row) and is revoked by a reverse
# assertion when the gap heals. The threshold is half the 14-day lookback
# (MIN_DAYS = 7): `adsb.fi` answered E Asia/Japan 8/14 in the 2026-12-20..
# 2027-01-02 window and can roll to 7/14 as the window moves, so the half-window
# bar accepts that observed volatility while still catching US East's 3/14 and
# any new deep deficit.
ACKNOWLEDGED_PROVIDER_GAP = {
    ("adsb.fi", "US East"):
        "2027-01-02: answered 3/14 component days (12-20..01-02), 11/14 "
        "adsb.lol-only; acknowledged in annotations 2027-01-02",
    # E Asia/Japan is not a gap at the half-window bar today (8/14) but can
    # dip to 7/14 as the rolling window moves; 7 passes, below 7 fails.
}
PROVIDER_LOOKBACK_DAYS = 14
PROVIDER_MIN_DAYS = 7


def _provider_region_gap_report(rows, providers, regions,
                                lookback_days=PROVIDER_LOOKBACK_DAYS,
                                min_days=PROVIDER_MIN_DAYS):
    """Return (gaps, window_days) for one provider/region answered-day count.

    A provider component is ``"<region>/<provider>"`` (region names may
    themselves contain ``/``, e.g. W/C Europe and E Asia/Japan), so use
    rpartition and accept only configured provider names. Rows outside the
    last ``lookback_days`` distinct dates never count.
    """
    dates = sorted({r["date"] for r in rows if r.get("date")})
    recent = set(dates[-lookback_days:])
    provider_set = set(providers)
    region_set = set(regions)
    answered = {}
    for r in rows:
        if r.get("date") not in recent:
            continue
        region, sep, prov = (r.get("component") or "").rpartition("/")
        if sep != "/" or prov not in provider_set or region not in region_set:
            continue
        # A row means the provider answered, including a legitimate 0 count
        # (e.g. historical 2026-08-02 E Asia/Japan/adsb.lol=0).
        answered.setdefault((prov, region), set()).add(r["date"])
    gaps = []
    for prov in providers:
        for region in regions:
            n = len(answered.get((prov, region), ()))
            if n < min_days:
                gaps.append((prov, region, n))
    return gaps, len(recent)


def _unacknowledged_provider_gaps(gaps, acknowledged):
    return [g for g in gaps if (g[0], g[1]) not in acknowledged]


def _healed_provider_acks(gaps, acknowledged):
    present = {(g[0], g[1]) for g in gaps}
    return sorted(key for key in acknowledged if key not in present)


def _expected_missing(date, panel):
    """Which components the record accepts as absent on ``date``."""
    missing = set(ACKNOWLEDGED_SHORT.get(date, set()))
    for name, since in ONGOING_ABSENT.items():
        if name in panel and date >= since:
            missing.add(name)
    return missing


class TestChokepointComponents(unittest.TestCase):
    PATH = os.path.join(ROOT, "data", "components", "chokepoint_breadth.csv")

    def _by_date(self):
        if not os.path.exists(self.PATH):
            self.skipTest("no components recovered yet")
        with open(self.PATH, newline="") as f:
            rows = list(csv.DictReader(f))
        by_date = {}
        for r in rows:
            by_date.setdefault(r["date"], {})[r["component"]] = float(r["value"])
        return by_date

    def test_components_sum_to_something_near_the_scored_total(self):
        """The breakdown must be OF the reading, not of some other quantity."""
        by_date = self._by_date()
        line = os.path.join(ROOT, "data", "chokepoint_breadth.csv")
        with open(line, newline="") as f:
            scored = {r["obs_date"]: float(r["raw_value"])
                      for r in csv.DictReader(f) if r["raw_value"] and r.get("obs_date")}
        checked = 0
        for obs, total in scored.items():
            if obs not in by_date:
                continue
            checked += 1
            self.assertAlmostEqual(
                sum(by_date[obs].values()), total, delta=1.0,
                msg=f"{obs}: components sum to {sum(by_date[obs].values())} "
                    f"but the line recorded {total}")
        self.assertGreater(checked, 100, "too few observations cross-checked")

    def test_every_observation_carries_the_full_panel(self):
        """A short panel and a lost page look identical; both must be loud.

        The panel is the union of every strait ever seen, so a strait the
        source quietly drops keeps being demanded until a human acknowledges
        the absence above with a reason.
        """
        by_date = self._by_date()
        panel = set().union(*(set(v) for v in by_date.values()))
        for date, values in sorted(by_date.items()):
            missing = panel - set(values)
            self.assertEqual(
                missing, _expected_missing(date, panel),
                f"{date}: panel is missing {sorted(missing)} — either the "
                f"source dropped a strait or a page was lost; investigate, "
                f"then fix the capture or acknowledge it in this file")


class TestControlLineRecord(unittest.TestCase):
    """The control line's committed rows, verified against astronomy.

    Moved here from test_control.py: a canary tripping is exactly when
    collection must keep running and the alarm must fire, so these cannot sit
    in the pre-collect gate. The astronomy itself (and the canary's
    sensitivity proofs) stay with the logic tests.
    """

    def _rows(self):
        import collect
        rows = [r for r in collect._read_rows(
                    os.path.join(ROOT, "data", "control_daylength.csv"))
                if r["raw_value"]]
        if not rows:
            self.skipTest("control line has no data yet")
        return rows

    def test_every_row_matches_the_astronomy_for_the_day_it_claims(self):
        """The canary, at a tolerance that can actually catch a one-day slip.

        Rows carrying obs_date are checked to within a minute; rows written
        before obs_date was recorded fall back to the row date at a loose
        tolerance, and are honestly weaker.

        For obs_date rows this also adds a closest-day MARGIN check (see
        ``test_control.closest_day_margin``, the shared helper): the claimed
        day must not be beaten by a neighbouring day's model by more than 5 s,
        UNLESS the neighbours are themselves too close together to resolve
        (guaranteed near a solstice — 2026-12-21/22 differ by ~0.89 s — where
        the coarser absolute-tolerance check above still carries the row).
        This is a margin, not strict argmin equality, on purpose: do not
        tighten it.

        The model is ``test_control.source_day_length_h``, not one fixed
        generation: the source re-defined its published day length on
        observation date 2026-10-21 (see the annotation of 2026-11-01), so
        rows before it are checked against the first generation and rows from
        it on against the second. The dispatch keys on the ROW's obs_date
        because the source recomputed its own past dates as well.
        """
        for r in self._rows():
            if r.get("obs_date"):
                day, tol, which = datetime.date.fromisoformat(r["obs_date"]), 0.017, "obs_date"
            else:
                day, tol, which = datetime.date.fromisoformat(r["date"]), 0.25, "row date (no obs_date)"
            expected = test_control.source_day_length_h(control.LAT, day)
            actual = float(r["raw_value"]) / 3600.0
            self.assertLess(
                abs(actual - expected), tol,
                f"{r['date']}: recorded {actual:.4f}h but its {which} {day} implies "
                f"{expected:.4f}h — the pipeline mishandled a date")
            if r.get("obs_date"):
                skip, resid0, best = test_control.closest_day_margin(control.LAT, day, actual)
                if not skip:
                    self.assertLessEqual(
                        resid0, best + test_control.MARGIN_H,
                        f"{r['date']}: obs_date {day} is beaten by a neighbouring "
                        f"day's model by more than the 5 s margin (resid0="
                        f"{resid0 * 3600:.2f}s, best={best * 3600:.2f}s) — "
                        f"investigate a possible date/label slip")

    def test_the_row_describes_a_day_close_to_when_it_was_collected(self):
        """obs_date must track the collection date; a drift means a stuck fetch."""
        for r in self._rows():
            if not r.get("obs_date"):
                continue
            gap = (datetime.date.fromisoformat(r["date"])
                   - datetime.date.fromisoformat(r["obs_date"])).days
            self.assertIn(gap, (0, 1),
                          f"{r['date']}: describes {r['obs_date']}, {gap} days adrift")

    def test_consecutive_rows_move_by_a_physically_possible_amount(self):
        """Catches a row overwritten by a run from a different day."""
        rows = self._rows()
        for prev, cur in zip(rows, rows[1:]):
            days = (datetime.date.fromisoformat(cur["date"])
                    - datetime.date.fromisoformat(prev["date"])).days
            jump = abs(float(cur["raw_value"]) - float(prev["raw_value"])) / 3600.0
            # This latitude gains/loses at most ~4.5 min a day, even at equinox.
            self.assertLess(jump, 0.1 * max(days, 1) + 0.05,
                            f"{prev['date']} -> {cur['date']}: {jump:.3f}h in {days} day(s)")


# One underlying observation scored on more than one row — the two families
# reach that from OPPOSITE directions (see each below: cnh_cny repeats no
# obs_date, sofr_iorb repeats one), so neither is the general case. These are
# published rows: forward-only keeps them, and the audit acknowledges them by
# name so a NEW double-score fails loudly instead of hiding in the count.
# See annotations 2026-09-02.
ACKNOWLEDGED_DOUBLE_SCORED = {
    # cnh_cny: the vendor re-stamped Friday's frozen legs into the weekend, so
    # obs_date minted a fresh key on every China-Monday collection. Fixed by
    # _session_date (Round 26); these five rows predate the fix.
    ("cnh_cny", "2026-07-27"), ("cnh_cny", "2026-08-03"), ("cnh_cny", "2026-08-10"),
    ("cnh_cny", "2026-08-17"), ("cnh_cny", "2026-08-24"),
    # sofr_iorb_spread: observation 2026-07-01 republished on three consecutive
    # days (the Independence-Day weekend: Sat 07-04, Sun 07-05, and the
    # holiday-lagged Mon 07-06) before obs-dedup shipped. The 07-04 row minted
    # an alarm-direction tremble (z 5.396) from a republication.
    ("sofr_iorb_spread", "2026-07-04"), ("sofr_iorb_spread", "2026-07-05"),
    ("sofr_iorb_spread", "2026-07-06"),
}


# Pre-``_session_date`` Sunday rows that REPEATED the preceding Saturday row's
# frozen legs verbatim, before obs_date existed to name them by observation —
# the same weekend-repeat family as the five ACKNOWLEDGED_DOUBLE_SCORED cnh_cny
# dates above. 07-05/07-12/07-19 published a z off that repeat; 06-28 was still
# ``warming-up``. Held as a closed list, not a derived property: since the
# leg-desync guard shipped, a weekend row carries no legs at all, so a fifth
# member cannot arise unless that guard is removed — and a property would
# silently absorb exactly that regression, where an enumerated list fails loudly.
# Proven by ``test_leg_repeat_exemptions_are_pre_obs_date_sundays``.
# See annotations 2026-09-02.
LEG_REPEAT_EXEMPT = ("2026-06-28", "2026-07-05", "2026-07-12", "2026-07-19")


class TestNoObservationScoredTwice(unittest.TestCase):
    def test_every_line_scores_each_observation_once(self):
        import collect
        offenders = []
        for mod in collect.LINES:
            seen = {}
            for row in collect._read_rows(os.path.join(collect.DATA, mod.LINE + ".csv")):
                obs = row.get("obs_date") or ""
                if not obs or row.get("status") != "scoring":
                    continue
                if obs in seen and (mod.LINE, row["date"]) not in ACKNOWLEDGED_DOUBLE_SCORED:
                    offenders.append(f"{mod.LINE} {row['date']} re-scores obs {obs} "
                                     f"(first scored {seen[obs]})")
                seen.setdefault(obs, row["date"])
        self.assertEqual(offenders, [], "\n".join(offenders))


class TestCnhCnyLegIdentity(unittest.TestCase):
    """A weekday onshore HOLIDAY re-stamp carries a weekday stamp and so slips
    past the session snap. Identical consecutive leg pairs are the only
    signature that catches it; on this line the check has no false positives."""

    def test_no_unacknowledged_identical_leg_pair(self):
        import collect
        rows = collect._read_rows(os.path.join(collect.DATA, "cnh_cny.csv"))
        legs = re.compile(r"USDCNH ([\d.]+) − USDCNY ([\d.]+)")
        offenders, prev = [], None
        for row in rows:
            m = legs.search(row.get("source_note") or "")
            if not m:
                prev = None
                continue
            pair = m.groups()
            if pair == prev and ("cnh_cny", row["date"]) not in ACKNOWLEDGED_DOUBLE_SCORED \
                    and row["date"] not in LEG_REPEAT_EXEMPT:
                offenders.append(f"cnh_cny {row['date']} repeats the previous row's legs {pair}")
            prev = pair
        self.assertEqual(offenders, [], "\n".join(offenders))

    def test_leg_repeat_exemptions_are_pre_obs_date_sundays(self):
        """Every exempted date must really have the property that exempts it.

        An exemption list with no prover is a place a REAL future defect can be
        parked silently. The sibling check does this for ACKNOWLEDGED_DOUBLE_SCORED;
        this does it for LEG_REPEAT_EXEMPT. It also makes a whole class of comment
        error impossible: the justification beside the constant once said "Saturday
        rows" for four Sunday dates, and prose cannot catch that — an assertion can.
        """
        import collect
        rows = {r["date"]: r for r
                in collect._read_rows(os.path.join(collect.DATA, "cnh_cny.csv"))}
        for date in LEG_REPEAT_EXEMPT:
            with self.subTest(date=date):
                row = rows.get(date)
                if row is None:
                    self.fail(f"{date} is exempted but not in the record")
                self.assertEqual(datetime.date.fromisoformat(date).weekday(), 6,
                                 f"{date} is exempted as a Sunday repeat but is not a Sunday")
                self.assertEqual((row.get("obs_date") or "").strip(), "",
                                 f"{date} is exempted as predating obs_date, but carries one")

    def test_no_unacknowledged_weekend_obs_date(self):
        """The direct signature of the pre-fix bug this class is named for.

        ``_session_date`` (Round 26) always snaps a Saturday/Sunday leg stamp
        back to its Friday session, so a SCORED row whose obs_date itself
        falls on a weekend is impossible after the fix — it is exactly what
        the un-snapped vendor re-stamp used to write. Checked directly against
        the real record: this signature names the five acknowledged rows and
        nothing else, so it is what actually makes the acknowledgement above
        provable rather than a documentation-only list.
        """
        import collect
        rows = collect._read_rows(os.path.join(collect.DATA, "cnh_cny.csv"))
        offenders = []
        for row in rows:
            obs = row.get("obs_date") or ""
            if not obs or row.get("status") != "scoring":
                continue
            if datetime.date.fromisoformat(obs).weekday() >= 5 \
                    and ("cnh_cny", row["date"]) not in ACKNOWLEDGED_DOUBLE_SCORED:
                offenders.append(f"cnh_cny {row['date']} scores obs {obs}, a weekend date "
                                 f"— _session_date should have snapped this to Friday")
        self.assertEqual(offenders, [], "\n".join(offenders))


class TestArchivesAreNotSeededOutput(unittest.TestCase):
    """An archive is the OLD series. A file that is a byte-prefix of its live
    line is the seeded output written over the archive it was meant to preserve
    — which is how two v1 archives were lost twelve minutes after creation.

    A *_preseed archive legitimately equals the live file when the seed appended
    nothing, so only *_v1 archives are held to this.
    """

    def test_no_v1_archive_is_a_prefix_of_its_live_line(self):
        import collect
        offenders = []
        for path in glob.glob(os.path.join(collect.DATA, "archive", "*_v1.csv")):
            line = os.path.basename(path)[: -len("_v1.csv")]
            live = os.path.join(collect.DATA, line + ".csv")
            if not os.path.exists(live):
                continue
            with open(path) as f:
                archived = f.read().splitlines()
            with open(live) as f:
                head = f.read().splitlines()[: len(archived)]
            if archived == head:
                offenders.append(f"{os.path.basename(path)} is a byte-prefix of {line}.csv")
        self.assertEqual(offenders, [], "\n".join(offenders))


class TestAdsbProviderHealth(unittest.TestCase):
    """Every configured ADS-B provider must still be answering SOMEONE.

    And (2027-01-02) each provider must answer EACH region on enough days in
    the lookback window: a provider that answers only W/C Europe + US West
    passes a provider-level audit while US East runs `adsb.lol`-only (3/14
    days in 12-20..01-02). Known gaps are acknowledged and heal-fail.

    This is the check `airplanes.live` would have failed early: it returned
    HTTP 403 (an access-policy block) from some point before 2026-08-12
    onward, unnoticed until it was retired from `core/adsb.py` PROVIDERS on
    2026-09-08 (see annotations 2026-09-08). A provider going silently dark
    does not fail collection — `region_airborne` just stops counting it in
    `seen` — so nothing else in the suite would have caught it. Reading
    data/, this is an AUDIT (post-commit), not a pre-collect gate: a real
    provider outage must not block tomorrow's collection.
    """
    LOOKBACK_DAYS = PROVIDER_LOOKBACK_DAYS
    PATH = os.path.join(ROOT, "data", "components", "flights.csv")

    def test_every_configured_provider_answered_within_the_lookback(self):
        import collect
        from core import adsb
        rows = collect._read_rows(self.PATH)
        if not rows:
            self.skipTest("no components recovered yet")
        dates = sorted(set(r["date"] for r in rows))
        recent = set(dates[-self.LOOKBACK_DAYS:])

        missing = []
        for name, _ in adsb.PROVIDERS:
            suffix = "/" + name
            answered = any(r["date"] in recent and r["component"].endswith(suffix)
                           for r in rows)
            if not answered:
                missing.append(name)
        self.assertEqual(
            missing, [],
            f"provider(s) {missing} are configured in core/adsb.py PROVIDERS "
            f"but appear in no flights component over the last "
            f"{len(recent)} component-days ({min(recent)}..{max(recent)}) — "
            f"the silent-death failure mode airplanes.live suffered; "
            f"investigate before it goes unnoticed the way that one did")

    def test_every_configured_provider_answers_each_region(self):
        import collect
        from core import adsb
        rows = collect._read_rows(self.PATH)
        if not rows:
            self.skipTest("no components recovered yet")
        providers = [name for name, _ in adsb.PROVIDERS]
        regions = tuple(name for name, *_ in flights._REGIONS)
        gaps, window_n = _provider_region_gap_report(rows, providers, regions)
        unacked = _unacknowledged_provider_gaps(gaps, ACKNOWLEDGED_PROVIDER_GAP)
        healed = _healed_provider_acks(gaps, ACKNOWLEDGED_PROVIDER_GAP)
        self.assertEqual(
            unacked, [],
            f"provider x region gap(s) {unacked} over {window_n} component "
            f"days: a provider answered a region on fewer than "
            f"{PROVIDER_MIN_DAYS}/{PROVIDER_LOOKBACK_DAYS} days — "
            f"investigate or acknowledge in ACKNOWLEDGED_PROVIDER_GAP + "
            f"annotations.csv")
        self.assertEqual(
            healed, [],
            f"acknowledged provider x region gap(s) {healed} have healed; "
            f"remove them from ACKNOWLEDGED_PROVIDER_GAP and add a method "
            f"annotation recording the recovery")


def _provider_rows(entries):
    """Synthetic component rows: entries is [(date, region, provider)]."""
    return [{"date": d, "component": f"{region}/{prov}", "value": "1"}
            for d, region, prov in entries]


class TestAdsbProviderGapReport(unittest.TestCase):
    """Pure tests for the per-region provider accounting (no data/)."""

    REGIONS = ("W/C Europe", "US East", "US West", "E Asia/Japan")
    PROVIDERS = ("adsb.fi", "adsb.lol")

    def _window(self, n=14, start=1):
        return [f"2027-01-{d:02d}" for d in range(start, start + n)]

    def test_true_region_names_with_slash_are_counted(self):
        dates = self._window()
        entries = [(d, "W/C Europe", "adsb.fi") for d in dates]
        entries += [(d, "E Asia/Japan", "adsb.fi") for d in dates]
        gaps, window_n = _provider_region_gap_report(
            _provider_rows(entries), self.PROVIDERS, self.REGIONS)
        self.assertEqual(window_n, 14)
        self.assertIn(("adsb.fi", "US East", 0), gaps)
        self.assertNotIn(("adsb.fi", "W/C Europe", 14), gaps)
        self.assertNotIn(("adsb.fi", "E Asia/Japan", 14), gaps)

    def test_half_window_threshold_boundary(self):
        dates = self._window()
        rows = []
        for prov in self.PROVIDERS:
            for region in self.REGIONS:
                wanted = 7 if (prov, region) == ("adsb.fi", "US East") else 14
                rows.append(_provider_rows(
                    [(d, region, prov) for d in dates[:wanted]]))
        flat = [r for chunk in rows for r in chunk]
        gaps, _ = _provider_region_gap_report(flat, self.PROVIDERS, self.REGIONS)
        self.assertNotIn(("adsb.fi", "US East"), {(g[0], g[1]) for g in gaps})
        # six days is below the half-window bar and must be reported
        weak = [r for r in flat if not (
            r["component"] == "US East/adsb.fi"
            and r["date"] >= dates[6])]
        gaps, _ = _provider_region_gap_report(weak, self.PROVIDERS, self.REGIONS)
        self.assertIn(("adsb.fi", "US East", 6), gaps)

    def test_rows_outside_the_lookback_window_do_not_count(self):
        dates = self._window(15)  # 15 distinct dates; oldest falls outside
        old = dates[0]
        entries = [(old, "US East", "adsb.lol") for _ in range(1)]
        # Only the old date answered US East for adsb.lol; the recent 14 did not.
        entries += [(d, "US East", "adsb.fi") for d in dates[1:]]
        gaps, window_n = _provider_region_gap_report(
            _provider_rows(entries), self.PROVIDERS, self.REGIONS)
        self.assertEqual(window_n, 14)
        self.assertIn(("adsb.lol", "US East", 0), gaps)

    def test_retired_provider_rows_are_not_ghost_providers(self):
        dates = self._window()
        entries = [(d, "E Asia/Japan", "airplanes.live") for d in dates]
        gaps, _ = _provider_region_gap_report(
            _provider_rows(entries), self.PROVIDERS, self.REGIONS)
        self.assertNotIn("airplanes.live", {g[0] for g in gaps})
        self.assertIn(("adsb.lol", "E Asia/Japan", 0), gaps)

    def test_acknowledged_gap_passes_and_heals_fails(self):
        gaps = [("adsb.fi", "US East", 3)]
        ack = {("adsb.fi", "US East"): "known"}
        self.assertEqual(_unacknowledged_provider_gaps(gaps, ack), [])
        self.assertEqual(_healed_provider_acks(gaps, ack), [])
        healed = []
        self.assertEqual(_unacknowledged_provider_gaps(healed, ack), [])
        self.assertEqual(_healed_provider_acks(healed, ack),
                         [("adsb.fi", "US East")])
        new = [("adsb.fi", "US East", 3), ("adsb.lol", "US West", 2)]
        self.assertEqual(_unacknowledged_provider_gaps(new, ack),
                         [("adsb.lol", "US West", 2)])


# --- flights reach: bind the docs field-of-view copy to the record ----------

# docs/index.html's limitsFlights prose (EN+ZH) states that, at the 22:30Z sample
# hour, only US East and US West carry enough share of the counted total to
# clear the |z|>3 alarm bar on their own — a complete loss of W/C Europe or
# E Asia/Japan alone reaches nowhere near it. That is a claim about the DATA
# (region shares, and the de-cycled Qn scale flights actually scores with),
# not about the source code, so it is bound here (AUDIT, post-commit,
# data-dependent) rather than in tests/lint_public_surface.py, which is
# source-only and never reads data/ (see that module's own docstring).
# Derived from the fetcher's own region list rather than retyped, so a fifth
# region added there can't silently make the "fraction of counted total"
# below a subset of what flights actually counts.
_FLIGHTS_REGIONS = tuple(name for name, *_ in flights._REGIONS)
_FLIGHTS_LINE = os.path.join(ROOT, "data", "flights.csv")
_FLIGHTS_COMPONENTS = os.path.join(ROOT, "data", "components", "flights.csv")


def _flights_reach():
    """``(shares, reach_z, combo_z)`` for the flights line's own scoring path.

    ``shares`` is each region's fraction of the counted total, over the same
    trailing window flights actually scores against. ``reach_z`` is the z a
    COMPLETE loss of that region alone would register — share * the window's
    de-cycled median, divided by the window's de-cycled Qn — i.e. the same
    residual+Qn arithmetic ``core.normalize.robust_z`` uses for this line
    (``weekday_cycle=True``), not a plain standard deviation. ``combo_z`` is
    the same measure for W/C Europe and E Asia/Japan lost together. Returns
    ``None`` if the window is not yet de-cycled deep enough to mean anything
    (mirrors ``normalize.DECYCLE_MIN``, the same gate ``robust_z`` itself
    applies before trusting the de-cycled residuals over the plain window).
    """
    import collect
    rows = collect._read_rows(_FLIGHTS_LINE)
    history = [float(r["raw_value"]) if r["raw_value"] else None for r in rows]
    dates = [r["date"] for r in rows]
    if not history or history[-1] is None:
        return None
    today_val, today_date = history[-1], dates[-1]
    prior_history, prior_dates = history[:-1], dates[:-1]
    paired = [(v, d) for v, d in zip(prior_history, prior_dates) if v is not None
              ][-normalize.WINDOW:]
    values = [v for v, _ in paired]
    window_dates = [d for _, d in paired]
    if len(values) < normalize.DECYCLE_MIN:
        return None
    residuals, _ = normalize._decycled(values, window_dates, today_val, today_date)
    if residuals is None or len(residuals) < normalize.DECYCLE_MIN:
        return None
    qn = normalize._qn(residuals)
    if qn <= 0:
        return None
    median = statistics.median(residuals)

    by_date = {}
    for r in collect._read_rows(_FLIGHTS_COMPONENTS):
        if r["component"] in _FLIGHTS_REGIONS:
            by_date.setdefault(r["date"], {})[r["component"]] = float(r["value"])
    matched = [d for d in window_dates
               if d in by_date and all(x in by_date[d] for x in _FLIGHTS_REGIONS)]
    if not matched:
        return None
    sums = {r: sum(by_date[d][r] for d in matched) for r in _FLIGHTS_REGIONS}
    grand = sum(sums.values())
    if not grand:
        return None
    shares = {r: sums[r] / grand for r in _FLIGHTS_REGIONS}
    reach_z = {r: shares[r] * median / qn for r in _FLIGHTS_REGIONS}
    combo_z = (shares["W/C Europe"] + shares["E Asia/Japan"]) * median / qn
    return shares, reach_z, combo_z, len(residuals)


class TestFlightsReachClaimBindsToTheRecord(unittest.TestCase):
    """docs/index.html's limitsFlights copy (EN+ZH) claims specific region shares
    and full-loss reach-z figures for flights at the 22:30Z sample hour, and
    that only the two US regions clear the alarm bar. Both are numbers
    about the record, so they can silently go stale as the window rolls
    forward; this recomputes them the way flights actually scores and holds
    the copy to a tolerance loose enough to absorb ordinary window-roll
    noise but tight enough to catch a real reshuffle of the region mix.
    """
    SHARE_TOL = 6.0  # percentage points
    Z_TOL = 0.8

    CLAIMED_SHARE_PCT = {"US East": 44.0, "US West": 34.0,
                         "W/C Europe": 13.0, "E Asia/Japan": 9.0}
    CLAIMED_REACH_Z = {"W/C Europe": 1.2, "E Asia/Japan": 0.8}
    CLAIMED_COMBO_Z = 2.0

    def test_docs_reach_numbers_match_the_scoring_path(self):
        computed = _flights_reach()
        if computed is None:
            self.skipTest("flights window not de-cycled deep enough yet to bind")
        shares, reach_z, combo_z, n = computed
        # n < WINDOW still routes through the sliding threshold table (see
        # normalize.threshold_for's own docstring) -- the flat 3.0 THRESHOLD
        # only applies once the window is full, so the real bar is a touch
        # ABOVE 3.0 here (n=76 -> 3.020); using the flat constant would be a
        # hair too lenient on the "clears the bar" side of these assertions.
        bar = normalize.threshold_for(n)

        for region, claim in self.CLAIMED_SHARE_PCT.items():
            actual = shares[region] * 100
            self.assertLess(
                abs(actual - claim), self.SHARE_TOL,
                f"{region}: docs/index.html's limitsFlights claims ~{claim:g}% of "
                f"the flights total but the record now computes {actual:.1f}% "
                f"— revisit the field-of-view copy (EN+ZH) and this claim")

        for region, claim in self.CLAIMED_REACH_Z.items():
            actual = reach_z[region]
            self.assertLess(
                abs(actual - claim), self.Z_TOL,
                f"{region}: docs/index.html's limitsFlights claims a full-loss "
                f"reach of ~{claim:g}z but the record now computes "
                f"{actual:.2f}z — revisit the field-of-view copy (EN+ZH)")

        self.assertLess(
            abs(combo_z - self.CLAIMED_COMBO_Z), self.Z_TOL,
            f"W/C Europe + E Asia/Japan combined: docs/index.html's limitsFlights "
            f"claims ~{self.CLAIMED_COMBO_Z:g}z but the record now computes "
            f"{combo_z:.2f}z")

        # The copy's whole claim is that Europe/Japan stay BELOW the alarm
        # bar while the two US regions clear it ALONE -- if the record ever
        # crosses either way, "cannot alarm on Europe/Japan, only US alarms"
        # is simply false, regardless of tolerance.
        self.assertLess(reach_z["W/C Europe"], bar,
                        "W/C Europe's full-loss reach now clears the alarm "
                        "bar -- the 'cannot alarm on Europe' claim is false")
        self.assertLess(reach_z["E Asia/Japan"], bar,
                        "E Asia/Japan's full-loss reach now clears the alarm "
                        "bar -- the 'cannot alarm on Japan' claim is false")
        self.assertLess(combo_z, bar,
                        "Europe+Japan combined full-loss reach now clears "
                        "the alarm bar -- the 'cannot alarm on either' claim is false")
        self.assertGreater(reach_z["US East"], bar,
                        "US East's full-loss reach no longer clears the "
                        "alarm bar -- the 'only US regions alarm' claim is false")
        self.assertGreater(reach_z["US West"], bar,
                        "US West's full-loss reach no longer clears the "
                        "alarm bar -- the 'only US regions alarm' claim is false")

    def test_docs_still_states_the_claimed_numbers_en_and_zh(self):
        """A copy edit that drops or silently changes the stated figures must
        fail here, not just drift unnoticed until the tolerance check above
        happens to still pass some other number."""
        text = support.read_text(os.path.join(ROOT, "docs", "index.html"))
        # Each of the four claimed shares and each of the three claimed z
        # figures is bound separately, in both languages, so a copy edit that
        # drops or changes any one number fails here.
        for phrase in ("US East about 44%", "US West 34%", "W/C Europe 13%",
                      "Japan/E Asia 9%", "about 1.2z", "about 0.8z", "about 2.0z",
                      "美东约 44%", "美西 34%", "西/中欧 13%", "日本/东亚 9%",
                      "约为 1.2z", "约为 0.8z", "约为 2.0z"):
            self.assertIn(phrase, text,
                          f"docs/index.html: field-of-view copy no longer states {phrase!r}")


class TestRecordHasNoNonFiniteValue(unittest.TestCase):
    """Every stored ``raw_value``/``z_score`` and every component value
    parses to a FINITE float. ``collect.coerce_finite`` darkens a
    non-finite ``raw_value`` at the collection boundary, and
    ``write_components`` drops a non-finite component silently, so this is a
    free backstop for exactly the failure mode those guards exist to
    prevent: a stored ``nan``/``inf`` is invisible to ``replay --check``,
    which only compares strings (``'nan' == 'nan'``) and never asks whether
    either side is a real number. The record is clean today; this holds it
    to that.
    """

    def _assert_all_finite(self, path, fields):
        with open(path, newline="") as f:
            for row in csv.DictReader(f):
                for field in fields:
                    value = row.get(field)
                    if not value:
                        continue
                    parsed = float(value)
                    self.assertTrue(
                        math.isfinite(parsed),
                        f"{path}: {field}={value!r} on date {row.get('date')} "
                        f"is not a finite number")

    def test_every_line_raw_value_and_z_score_are_finite(self):
        paths = sorted(glob.glob(os.path.join(ROOT, "data", "*.csv")))
        self.assertTrue(paths, "no data/*.csv found to audit")
        for path in paths:
            self._assert_all_finite(path, ("raw_value", "z_score"))

    def test_every_component_value_is_finite(self):
        paths = sorted(glob.glob(os.path.join(ROOT, "data", "components", "*.csv")))
        self.assertTrue(paths, "no data/components/*.csv found to audit")
        for path in paths:
            self._assert_all_finite(path, ("value",))


class TestObservationDatesAreWellFormed(unittest.TestCase):
    """Every committed ``obs_date`` is empty or a real ISO calendar day.

    The column states WHICH day a reading belongs to, and two things read it:
    the scorers dedupe and de-cycle on it, and the derive tools parse it with
    ``date.fromisoformat``. A malformed value therefore does not merely look
    wrong, it can crash a derive step — and it did: on 2026-10-22 the first
    comma-separated field of a FRED HTML error page was stored in this column
    on five rows, and ``tools/drift_layer.py`` raised ValueError on the whole
    record because of it (the FRED incident, items 2-4 and 8 of the zero-debt
    close-out). ``collect.obs_date_problem`` now refuses such a value at
    collection time; this holds the committed record to the same rule, so a
    row written by any other path cannot reintroduce it.

    Empty is legal: a snapshot line has no observation date and is stamped
    with its collection date. Anything non-empty must be the strict shape the
    collector demands — ASCII digits, four-two-two — and a day that exists.
    The predicate is spelled here rather than imported so a future loosening
    of the collector's copy cannot loosen the audit with it.

    ``data/archive/`` is deliberately OUT of scope: the pre-repair files are
    required to keep the malformed value as provenance (the 2026-11-01
    annotations row cites them), so the glob stays non-recursive on purpose and
    widening it would turn the audit red on the protocol's own record. Every
    collected line file must also still DECLARE the column; a file that lost
    the header would otherwise be skipped row by row and pass silently.
    """

    _STRICT_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")

    def _is_strict_date(self, value):
        if not self._STRICT_DATE.match(value):
            return False
        try:
            datetime.date(int(value[0:4]), int(value[5:7]), int(value[8:10]))
        except ValueError:
            return False
        return True

    def test_every_line_file_declares_the_obs_date_column(self):
        import collect  # the collected roster; local so this file's import block
                        # stays as it is (it already carries the sys.path idiom)

        for mod in collect.LINES:
            path = os.path.join(collect.DATA, mod.LINE + ".csv")
            with open(path, newline="") as f:
                header = next(csv.reader(f), [])
            self.assertIn("obs_date", header,
                          f"{mod.LINE}.csv no longer declares the obs_date column; "
                          f"the shape audit below would skip the whole file")

    def test_every_obs_date_is_a_strict_date_or_empty(self):
        paths = sorted(glob.glob(os.path.join(ROOT, "data", "*.csv")))
        self.assertTrue(paths, "no data/*.csv found to audit")
        bad = []
        for path in paths:
            with open(path, newline="") as f:
                reader = csv.DictReader(f)
                if "obs_date" not in (reader.fieldnames or []):
                    continue  # summary, levels, drifts, annotations: no such column
                for row in reader:
                    value = row.get("obs_date") or ""
                    if value and not self._is_strict_date(value):
                        bad.append(f"{os.path.basename(path)}: "
                                   f"{row.get('date')} -> {value!r}")
        self.assertEqual(bad, [], "obs_date is not a strict YYYY-MM-DD or empty "
                                  "on these rows:\n  " + "\n  ".join(bad))


class TestDerivedLayersAreCurrent(unittest.TestCase):
    """The level, stuck and lean layers stop where their own input stops.

    A derived layer that stops running is silent: the daily derive step is
    post-commit and its tools are recomputed-from-scratch reporters, so a
    crash (or a never-fail path that leaves a prior file in place) freezes the
    layer while the record keeps advancing, and nothing reds. That is the
    ten-day freeze this file did not notice: on 2026-10-22,
    ``data/levels.csv`` and ``docs/data/stuck.csv`` sat at 2026-10-11 while
    ``data/components/chokepoint_breadth.csv`` had reached 2026-10-17, and
    ``docs/data/leans.csv`` sat ten days behind ``data/summary.csv``.

    One check per layer, each comparing that layer's newest date with the
    newest date ITS OWN INPUT earns:

    * ``data/levels.csv`` vs the component record, replayed through
      ``level_layer.walk`` (its only input);
    * ``docs/data/stuck.csv`` vs ``data/levels.csv``'s open/hold rows (its
      only input);
    * ``docs/data/leans.csv`` vs ``data/summary.csv`` joined with the tier-1
      line files (its only inputs).

    Each expected date is the LAST date the layer's own rule can emit, not the
    newest date of the input. That distinction is what keeps these from
    false-redding on a healthy pipeline: ``level_layer.walk`` writes
    ``open``/``hold`` rows only while a strait's state is OPEN and nothing
    after the final ``clear``, and ``stuck_panel.build_panel`` drops the
    ``clear`` row, so both layers legitimately stop before their input. Gating
    on "a state is still open" is narrower in the wrong direction: when every
    open strait has gone stale-unserved, or the newest input day closes the
    only state, the gate would skip exactly where a freeze could hide. The
    exact last-emitted date has no such blind spot, and a divergence still
    means one thing — the file was not regenerated from the code and record
    now in the tree (a parameter retune without a regeneration reds here too,
    which is the honest signal).

    Every expectation is computed from the layer's INPUT, never from the file
    under test: reading the states out of a frozen ``data/levels.csv`` would
    skip exactly in the case the check exists to catch.

    The lean panel stops the same way: it carries one row per committed day on
    which a tier-1 line trembles in its own alarm direction, so a day with no
    such tremble has no row. Its expected newest day is restated here
    independently of ``lean_panel.build_panel`` — the shared
    ``collect.counts_as_tremble`` predicate and the ``TIER`` rule (absent
    means 1), not the reporter's roster list — so the two are one invariant:
    a deliberate rule change in the reporter must move this check with it, and
    the assertion message names both possible causes.

    ``data/drifts.csv`` is deliberately out of scope: it records drift
    open/clear events and has carried no event since 2023-11-19, so a recency
    check there would skip unconditionally today; and ``tools/drift_layer.py``
    exits non-zero on a crash, so a freeze in that tool reds the derive step
    itself.

    These are RECENCY checks, not re-derivation: content is the daily
    workflow's job (the derive step runs before this tier). They exist so a
    layer that stops advancing turns the alarm issue red instead of leaving a
    stale panel served as current.
    """

    LEVELS = os.path.join(ROOT, "data", "levels.csv")
    COMPONENTS = os.path.join(ROOT, "data", "components", "chokepoint_breadth.csv")
    STUCK = os.path.join(ROOT, "docs", "data", "stuck.csv")
    LEANS = os.path.join(ROOT, "docs", "data", "leans.csv")
    SUMMARY = os.path.join(ROOT, "data", "summary.csv")

    def _rows(self, path):
        self.assertTrue(os.path.exists(path), f"{path} is missing")
        with open(path, newline="") as f:
            return list(csv.DictReader(f))

    def _newest(self, path):
        rows = self._rows(path)
        self.assertTrue(rows, f"{path} carries no dated row")
        return max(r["date"] for r in rows)

    def _level_events(self, components_path):
        """``(date, component, event)`` for every event ``walk`` produces.

        Replays ``level_layer.walk`` over the component record alone — the
        committed ``data/levels.csv`` is deliberately not consulted, because
        it is the file whose recency is being checked.
        """
        from tools import level_layer  # local, following this file's own
                                        # precedent (see the import inside
                                        # test_every_line_file_declares_the_
                                        # obs_date_column)
        by_component = {}
        for r in self._rows(components_path):
            by_component.setdefault(r["component"], []).append(
                (r["date"], float(r["value"])))
        events = []
        for component, series in by_component.items():
            series.sort()
            for date, event, _trail, _reference, _ratio in level_layer.walk(series):
                events.append((date, component, event))
        return sorted(events)

    def test_levels_reach_the_last_date_the_component_record_emits(self):
        events = self._level_events(self.COMPONENTS)
        if not events:
            self.skipTest("the component record produces no level event yet")
        expected = max(date for date, _component, _event in events)
        newest_level = self._newest(self.LEVELS)
        self.assertEqual(
            newest_level, expected,
            f"data/levels.csv stops at {newest_level} but replaying its only "
            f"input data/components/chokepoint_breadth.csv through "
            f"level_layer.walk emits events up to {expected} — the level layer "
            f"did not run")

    def test_the_stuck_panel_reaches_the_newest_open_level_date(self):
        level_rows = self._rows(self.LEVELS)
        self.assertTrue(level_rows, f"{self.LEVELS} carries no dated row")
        served = [r["date"] for r in level_rows if r["event"] != "clear"]
        if not served:
            self.skipTest("data/levels.csv carries no open/hold row for the "
                          "stuck panel to serve")
        expected = max(served)
        newest_stuck = self._newest(self.STUCK)
        self.assertEqual(
            newest_stuck, expected,
            f"docs/data/stuck.csv stops at {newest_stuck} while its only input "
            f"data/levels.csv carries an open/hold row through {expected} — "
            f"the stuck panel did not run")

    def test_the_lean_panel_reaches_the_newest_day_that_earns_a_lean_row(self):
        import collect  # the collected roster; local, like _level_events
        summary_days = sorted({r["date"] for r in self._rows(self.SUMMARY)})
        self.assertTrue(summary_days, f"{self.SUMMARY} carries no committed day")
        tier1 = [mod for mod in collect.LINES if getattr(mod, "TIER", 1) == 1]
        by_line = {
            mod.LINE: {r["date"]: r for r in self._rows(
                os.path.join(collect.DATA, mod.LINE + ".csv"))}
            for mod in tier1
        }
        earned = [day for day in summary_days
                  if any(collect.counts_as_tremble(by_line[mod.LINE][day], mod)
                         for mod in tier1 if day in by_line[mod.LINE])]
        if not earned:
            self.skipTest("no committed day carries a tier-1 alarm-direction "
                          "tremble, so the lean panel legitimately has no row")
        newest_lean = self._newest(self.LEANS)
        self.assertEqual(
            newest_lean, earned[-1],
            f"docs/data/leans.csv stops at {newest_lean} while the committed "
            f"record earns a lean row through {earned[-1]} — either the lean "
            f"panel did not run (or left a prior file in place), or its "
            f"row-selection rule moved and this check was not moved with it")


if __name__ == "__main__":
    unittest.main()
