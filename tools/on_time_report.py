"""Print the sample-hour record for the fixed-hour snapshot lines.

A guard refusal is a LATE SAMPLE, not a silent instrument: the row exists, the
source answered, and ``source_note`` carries the offset from 22:30Z. This tool
reads the committed rows and prints a small markdown table (last 7 and 30 days)
for the gap workflow's job summary, so a late run is reviewable without opening
a chart or changing the record. It writes no data and calls no network.

The table is a log, not a verdict: ``late`` rows are kept in the CSV and the
dashboard hides them from the "no reading" count; ``source dark`` rows are real
failures and stay visible. The CSV remains the durable record.
"""
import csv
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
LINES = ("flights", "cnh_cny")
GUARD_PREFIX = "no reading: sampled "
WINDOWS = (7, 30)
_OFFSET = re.compile(r"no reading: sampled ([+-]\d+\.\d)h")


def _rows(path):
    try:
        with open(path, newline="", encoding="utf-8") as handle:
            return list(csv.DictReader(handle))
    except OSError:
        return []


def classify(row):
    """One row's sample-hour class: on_time, late, source_dark or closed."""
    note = (row.get("source_note") or "").strip()
    status = (row.get("status") or "").strip()
    if note.startswith(GUARD_PREFIX):
        return "late"
    if status == "dark":
        return "source_dark"
    if status == "closed":
        return "closed"
    return "on_time"


def summarize(rows, days):
    """Count each class over the last ``days`` rows."""
    counts = {"on_time": 0, "late": 0, "source_dark": 0, "closed": 0}
    for row in rows[-days:]:
        counts[classify(row)] += 1
    return counts


def late_entries(rows, days):
    """``(date, offset)`` for each guard refusal in the last ``days`` rows."""
    found = []
    for row in rows[-days:]:
        if classify(row) != "late":
            continue
        match = _OFFSET.search(row.get("source_note") or "")
        found.append((row.get("date") or "?", match.group(1) if match else "?"))
    return found


def render(data_dir=DATA, windows=WINDOWS):
    """The markdown table and the last-7-day late list."""
    table = []
    for line in LINES:
        rows = _rows(os.path.join(data_dir, line + ".csv"))
        for days in windows:
            counts = summarize(rows, days)
            table.append(
                f"| {line} | {days} | {counts['on_time']} | {counts['late']} "
                f"| {counts['source_dark']} | {counts['closed']} |")
    late = []
    for line in LINES:
        rows = _rows(os.path.join(data_dir, line + ".csv"))
        late.extend(f"{day} {line} {offset}"
                    for day, offset in late_entries(rows, 7))
    text = ["### Sample-hour record", "",
            "| line | window | on time | late | source dark | closed |",
            "|---|---:|---:|---:|---:|---:|", *table]
    if late:
        text += ["", "Late samples in the last 7 days: " + "; ".join(late)]
    return "\n".join(text)


def main():
    print(render())
    return 0


if __name__ == "__main__":
    sys.exit(main())
