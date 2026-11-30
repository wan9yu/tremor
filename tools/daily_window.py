"""Decide what one scheduled daily attempt should do.

GitHub creates a scheduled run late by hours, and the delay happens before the
run exists, so no step inside the run can recover the hour. The daily workflow
therefore runs a RELAY of attempts through the day: each one asks this module
whether it can still reach the 22:30Z sample target, and only the first attempt
that can owns the day. ``data/summary.csv`` is the row guard: once today's row
exists, every later attempt exits without collecting, so the relay can never
double-write a day.

The decision (``decide``) is pure and unit-tested; ``main`` only reads the clock
and the summary and prints one line for the workflow:

    exit <row_date>          another attempt owns the day, or this one is too early
    sleep:<sec> <row_date>   sleep to 22:30Z, then collect
    collect <row_date>       the target has passed and today's row is absent

The row date is the identity of the row this decision owns, printed with the
decision so the workflow binds it once (``TREMOR_ROW_DATE``) instead of
re-deriving a date in shell. A collect decided at 15:57Z (China D) can spend
setup, pip and the pre-collect gate past 16:00Z, when the wall clock names D+1;
without the binding it would write an early D+1 row, leave D missing and block
D+1. The sample time and the dark verdict still come from the measured clock.

The module is STDLIB ONLY (it imports ``core.clock``, which is stdlib too):
the workflow calls it before installing any dependency, so a no-op attempt
costs seconds rather than a pip install.
"""
import csv
import os
import sys
from datetime import date, datetime, time, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from core import clock  # noqa: E402  (path set above)

SUMMARY = os.path.join(ROOT, "data", "summary.csv")
TARGET = time(22, 30)
MAX_SLEEP = timedelta(hours=5, minutes=30)  # 6h job limit minus the work around it


def target_for(china_date):
    """The 22:30Z sample target for the China-dated row ``china_date``.

    A row dated D is collected at 22:30Z on D-1: 22:30Z + 8h is 06:30 on D.
    """
    return datetime.combine(china_date - timedelta(days=1), TARGET,
                            tzinfo=timezone.utc)


def row_exists(day, path=SUMMARY):
    """Whether the summary already carries a row dated ``day`` (ISO string)."""
    try:
        with open(path, newline="", encoding="utf-8") as fh:
            return any(row.get("date") == day for row in csv.DictReader(fh))
    except FileNotFoundError:
        return False


def remaining(now, china_date):
    """Seconds to wait before collecting ``china_date``, zero once it is due.

    Never negative: the target is a lower bound on the sample time, and the
    sample-hour guard -- not a negative sleep -- is what handles a late read.
    The Sleep step recomputes this at its own start so a long gate cannot leave
    the attempt sleeping past the target.
    """
    return max(0, int((target_for(china_date) - now).total_seconds()))


def decide(now, china_date, today_has_row):
    """One attempt's action as ``(action, seconds)``.

    - today's row already exists: exit -- another attempt owns the day.
    - the target is 0..MAX_SLEEP ahead: sleep that long, then collect on target.
    - the target has passed: collect now; the sample-hour guard darkens the
      snapshot lines when the hour is too far off.
    - the target is more than MAX_SLEEP ahead: exit -- a later attempt can still
      reach it, and this one cannot wait that long inside the 6h job limit.
    """
    if today_has_row:
        return "exit", 0
    wait = remaining(now, china_date)
    if wait == 0:
        return "collect", 0
    if wait <= MAX_SLEEP.total_seconds():
        return "sleep", wait
    return "exit", 0


def render(action, seconds, row_date):
    """The one line ``main`` prints: ``<decision> <row_date>``.

    ``row_date`` is the China-dated row this attempt owns, formatted once here
    (ISO) so the workflow reads a single token and passes it down unchanged.
    """
    decision = f"sleep:{seconds}" if action == "sleep" else action
    return f"{decision} {row_date.isoformat()}"


def main():
    now = datetime.now(timezone.utc)
    today = date.fromisoformat(clock.china_today())
    action, seconds = decide(now, today, row_exists(today.isoformat()))
    print(render(action, seconds, today))


if __name__ == "__main__":
    main()
