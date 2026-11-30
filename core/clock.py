"""The one definition of "today" for tremor.

Rows are dated in China time (UTC+8, no DST): the daily run collects at ~22:30Z =
06:30 China (the schedule fires earlier and sleeps to the fixed sample hour — see
daily.yml), so a row dated D was collected on the morning of D, China time — which
matches how the project reads the calendar.

The value is resolved ONCE per process and reused. The collector and the lagged
fetchers each need to know the collection date, and if they each read the clock
independently, a run that straddles midnight would write a row dated D whose
observation target was computed from D-1 — an off-by-one with no trace in the
record. One resolution per process makes them agree by construction rather than
by luck.

The row date is an IDENTITY, not a second clock. The daily relay decides on one
China-dated row before doing any work (``tools/daily_window.py``), and the
workflow passes that date down as ``TREMOR_ROW_DATE`` to the two steps that read
the row's identity: Collect and the sample-hour notice. A collect decided at
15:57Z (China D) can spend setup, pip and the pre-collect gate past 16:00Z, when
the wall clock names D+1; without the binding the collector would write an early
D+1 row and leave D missing. The override is deliberately absent from the
derive, audit, pending and calendar steps: a pending ``date`` predicate and the
metrics-freshness check are calendar questions, so a late row honestly trips
freshness rather than dragging the calendar with it.

The override is validated against the record's strict ``YYYY-MM-DD`` shape, and
a malformed value raises. It comes from this repository's own helper, so a
corrupt value is a wiring bug, and writing a wrongly dated row is worse than
failing before the row is written.
"""
import os
from datetime import datetime, timedelta, timezone

from core.dates import is_strict_date

CHINA_TZ = timezone(timedelta(hours=8))
ROW_DATE_ENV = "TREMOR_ROW_DATE"

_today = None


def row_date_override():
    """The validated ``TREMOR_ROW_DATE`` value, or ``None`` when absent.

    An empty value is absent: a step that binds the variable to an unset output
    receives ``""`` from GitHub Actions, which must fall back to the wall clock
    rather than fail on a date-shaped empty string.
    """
    raw = os.environ.get(ROW_DATE_ENV, "").strip()
    if not raw:
        return None
    if not is_strict_date(raw):
        raise ValueError(f"{ROW_DATE_ENV}={raw!r} is not a YYYY-MM-DD row date")
    return raw


def _wall_today():
    """Today's China date by the wall clock — the value a bound row date replaces."""
    return datetime.now(CHINA_TZ).strftime("%Y-%m-%d")


def china_today():
    """Today's date in China time as an ISO string, fixed for this process.

    A bound row date (``TREMOR_ROW_DATE``) wins over the wall clock; the module
    docstring says why the override is scoped to the Collect and sample-notice
    steps.
    """
    global _today
    if _today is None:
        _today = row_date_override() or _wall_today()
    return _today


def session_date(day):
    """The trading day a quote describes: a weekend stamp maps back to its Friday.

    Markets that do not trade at the weekend still get quotes re-stamped forward by
    vendors, so a Saturday or Sunday stamp names no session — it is a frozen Friday
    close. A weekday holiday still slips through; that is detected downstream, not here.
    """
    return day - timedelta(days=max(day.weekday() - 4, 0))
