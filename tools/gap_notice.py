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
names a window date whose fixed-hour snapshot line carries a ``dark`` status:
those lines are the relay's sample-hour read, so a dark one is a day the
collection happened while the pair the fixed-hour guard protects did not
answer. A ``closed`` row is a weekend market closure, not a failure.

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
    """Whether ``line``'s row for ``day`` is dark (refused or failed read)."""
    rows = _rows(os.path.join(data_dir, line + ".csv"))
    return any((row.get("date") or "").strip() == day
               and (row.get("status") or "").strip() == STATUS_DARK
               for row in rows)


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


def render(found):
    """One ``<date> <reason>`` line per finding, or ``''`` when clean."""
    return "\n".join(f"{day} {reason}" for day, reason in found)


def main():
    today = date.fromisoformat(clock.china_today())
    text = render(findings(today, DATA))
    if text:
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
