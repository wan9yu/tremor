"""Name the previous seven China days with no row, or with a dark snapshot.

A missed day has no failing run to report it: the relay simply never wrote the
day, so no alarm inside the daily job can catch it. A dark day DOES have a
row, so existence alone cannot catch it either -- on 2026-11-24..26 the summary
carried a row every day while both fixed-hour snapshot lines were dark
(``dark_count=2``). This tool is the read the gap workflow uses to open one
issue per affected date. It does not score, does not write a row, and does not
call GitHub.

The window is the seven China dates BEFORE today. The gap job runs at 16:30Z
(00:30 China the next day), after the last attempt that can still own
yesterday's row has run, so yesterday is the last date a collect could have
covered. Re-reading a week on every run means a lost check is caught by the
next one.

``missing`` names a window date with no ``data/summary.csv`` row. ``dark``
names a window date whose fixed-hour snapshot line is dark: either the row's
status is ``dark`` or its note carries the sample-hour guard's refusal
sentence, which can land as ``closed`` on a weekend. Both mean the fixed-hour
pair did not answer. A plain ``closed`` row is a weekend market closure, not a
failure.

The module is STDLIB ONLY: the gap workflow calls it without installing a
dependency, so the monitor cannot turn its own missing package into a false
clean run.
"""
import csv
import os
import sys
from datetime import date, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from core import clock  # noqa: E402  (path set above)
from core.normalize import STATUS_DARK  # noqa: E402  (path set above)
from tools.sample_guard_notice import GUARD_PREFIX  # noqa: E402  (path set above)

DATA = os.path.join(ROOT, "data")
# The fixed-hour snapshot lines, i.e. the lines that declare
# SAMPLE_TARGET_UTC_H. Listed here instead of imported from the fetchers so
# this tool stays stdlib-only (the fetchers import requests);
# tests/test_gap_notice.py binds the list to collect.LINES.
SNAPSHOT_LINES = ("flights", "cnh_cny")


def window(today, days=7):
    """The ``days`` China dates before ``today``, oldest first, as ISO strings.

    Today is excluded: the row dated today is not due until that day's 22:30Z
    collection, so the window ends at yesterday, the last date a collect could
    have covered.
    """
    first = today - timedelta(days=days)
    return [(first + timedelta(days=offset)).isoformat()
            for offset in range(days)]


def _rows(path):
    try:
        with open(path, newline="", encoding="utf-8") as handle:
            return list(csv.DictReader(handle))
    except OSError:
        return []


def summary_dates(path):
    """The dates the daily summary carries, as a set of ISO strings."""
    return {(row.get("date") or "").strip() for row in _rows(path)}


def snapshot_dark(line, day, data_dir):
    """Whether ``line``'s row for ``day`` is dark (refused or failed read).

    The sample-hour guard writes ``no reading: sampled ...`` before scoring,
    and a weekend row then lands as ``closed`` rather than ``dark``. The note
    is checked too so that refusal cannot hide behind the weekend label.
    A stale-quote dark (``yuan spread not comparable: legs quoted ...``) is
    deliberately still reported as dark here: the monitor keeps every recorded
    dark visible even though the dashboard names this subclass apart.
    """
    rows = _rows(os.path.join(data_dir, line + ".csv"))
    for row in rows:
        if (row.get("date") or "").strip() != day:
            continue
        if (row.get("status") or "").strip() == STATUS_DARK:
            return True
        if (row.get("source_note") or "").lstrip().startswith(GUARD_PREFIX):
            return True
    return False


def missing(today, summary_path, days=7):
    """Window dates with no summary row, oldest first."""
    present = summary_dates(summary_path)
    return [day for day in window(today, days) if day not in present]


def dark(today, data_dir, days=7, lines=SNAPSHOT_LINES):
    """Window dates with at least one dark snapshot line, oldest first."""
    return [day for day in window(today, days)
            if any(snapshot_dark(line, day, data_dir) for line in lines)]


def findings(today, data_dir, days=7, lines=SNAPSHOT_LINES):
    """One ``(date, 'missing' | 'dark')`` finding per affected window date.

    A date with no summary row is reported as missing and not also as dark: a
    partial write (a line CSV present, the summary absent) is one incomplete
    day, and the relay's own row recheck owns whether that day can be refilled.
    """
    absent = set(missing(today, os.path.join(data_dir, "summary.csv"), days))
    dark_days = set(dark(today, data_dir, days, lines))
    found = []
    for day in window(today, days):
        if day in absent:
            found.append((day, "missing"))
        elif day in dark_days:
            found.append((day, "dark"))
    return found


def statuses(today, data_dir, days=7, lines=SNAPSHOT_LINES):
    """Every window date as ``(date, 'missing' | 'dark' | 'clean')``."""
    found = dict(findings(today, data_dir, days, lines))
    return [(day, found.get(day, "clean")) for day in window(today, days)]


def render(found):
    """One ``<date> <reason>`` line per finding, or ``''`` when clean."""
    return "\n".join(f"{day} {reason}" for day, reason in found)


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if args not in ([], ["--all"]):
        raise SystemExit("usage: gap_notice.py [--all]")
    today = date.fromisoformat(clock.china_today())
    rows = statuses(today, DATA) if args == ["--all"] else findings(
        today, DATA)
    text = render(rows)
    if text:
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
