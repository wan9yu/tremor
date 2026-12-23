"""Recompute the whole record under today's rules and report where it diverges.

tremor never rewrites history: a methodology change applies forward only, so a
row keeps whatever verdict the code of its day produced. That is the right rule —
it is what stops the record from being quietly improved after the fact — but it
has a consequence that bit once already. ``data/summary.csv`` is not a time
series of one measurement; it is an append-only log of what several successive
algorithms said on the day each ran. Any statistic of the form "over N days, X
happened M times" therefore mixes methodologies and is not a statement about the
world.

The fix is not to rewrite. It is to make the record RE-DERIVABLE, so both
questions can be answered separately and honestly:

  * what the record said at the time? -> the committed CSVs, untouched
  * what the rules would say now? -> this tool

Run it and it replays every line through ``normalize.judge`` exactly as
``collect.score_row`` does, using only the rows that preceded each row, and
prints every date where today's rules disagree with what was published.

    python tools/replay.py            # summary of divergences
    python tools/replay.py --verbose  # every diverging row
    python tools/replay.py --check    # exit 1 if divergence exceeds the bound

The ``--check`` bound is deliberately loose: divergence is EXPECTED after a
forward-only change and is not a failure. It exists to catch the other thing —
a replay that diverges on rows written since the last methodology change, which
would mean the collector and the scorer have drifted apart.
"""
import csv
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import collect
from core import normalize

# Rows written on or after this date should replay exactly: it is the date of the
# most recent change to scoring semantics. Bump it when normalize.py's verdicts
# change — and also when a line changes TIER or gains a WEEKLY_CYCLE/QUANTUM
# attribute, because both alter what the scorer produces and the summary audit
# reconstructs the headline counts with each line's CURRENT tier. Say so in
# annotations.csv either way.
#
# 2026-08-04 — the calibration round: a per-window-size tremble threshold
# (normalize._C_N), a scale floor for counted lines (QUANTUM), weekday
# de-cycling replacing same-weekday baselining above DECYCLE_MIN, plus
# port_throughput gaining the weekly flag and gdelt_tone losing it. Dated to the
# first collection the new rules govern; everything before it is the older
# instrument's voice and diverges by design.
# (2026-07-23 was the previous mark: Qn + the no-RMS-fallback rule.)
#
# 2026-08-17 — round 18: `dark` splits, and `closed` arrives as its first
# piece. A line that declares WEEKEND_MARKET now scores a Saturday/Sunday
# with no reading as `closed`, not `dark` — decided deterministically from
# the calendar, so replay reproduces it with no signal from the long-gone
# fetch — and it counts toward neither the dark nor the blind tally.
# Grandfathers the two existing weekend dark rows (2026-08-09, 2026-08-16);
# every non-opting line scores byte-identical. Dated to the first collection
# the new status governs.
#
# 2026-09-08 — round 28: net_outages is DEMOTED tier-1 -> tier-2 (condition (c) of
# the R27 reach standard tripped — the 8 largest readings adjudicated under the R23
# playbook, none a cited real world event). A TIER change alters the summary
# re-derivation, which counts tier-1 lines only (see main() below), so the headline
# reconstruction must be pinned from this date. net_outages did not tremble on
# 2026-09-08 (raw 4, z=0.938) and scored neither dark nor blind that day, so the
# 2026-09-08 summary row (0/0/0) re-derives byte-exact with net_outages dropped from
# the tier-1 set — --check stays 0-divergence. Dated to the first collection the new
# tiering governs.
#
# 2026-09-09 — round 30: fed_srf_takeup is PROMOTED tier-2 -> tier-1, filling the
# OPEN primary slot net_outages vacated at R28 (roster back to 4/4, with a
# financial-plumbing line, not a comms one — see radar-log.md R30), its two standing
# gates cleared. A TIER change
# alters the summary re-derivation, which counts tier-1 lines only (see main()
# below), so the headline reconstruction must be pinned from this date. fed_srf did
# not tremble/dark/blind on 2026-09-09: its row is `stale` (obs_date 2026-09-04
# already recorded), which counts toward neither the trembling, dark nor blind
# tally, so the 2026-09-09 summary row (0/0/0) re-derives byte-exact with fed_srf
# added to the tier-1 set — --check stays 0-divergence. Dated to the first
# collection the new tiering governs.
STABLE_SINCE = "2026-09-09"


def replay_line(mod, since=None):
    """[(date, published_row, replayed_row)] for one line, oldest first.

    ``since`` replays only rows dated on or after it — each still judged
    against every prior row. That is all ``--check`` needs, and it keeps the
    daily audit a tail check instead of an O(n^2) full-record pass now that
    seeded lines run to thousands of rows.
    """
    path = os.path.join(collect.DATA, mod.LINE + ".csv")
    rows = collect._read_rows(path)
    out = []
    for i, published in enumerate(rows):
        if since and published["date"] < since:
            continue
        raw = published.get("raw_value")
        replayed = collect.score_row(
            published["date"],
            float(raw) if raw not in (None, "") else None,
            "",                      # the note is not part of the verdict
            published.get("obs_date") or "",
            rows[:i],
            **collect.scoring_attrs(mod),
        )
        out.append((published["date"], published, replayed))
    return out


def _differs(published, replayed):
    """Only verdict fields count; source_note is prose and is not replayed."""
    for field in ("z_score", "trembling", "direction", "status"):
        if (published.get(field) or "") != (replayed.get(field) or ""):
            return True
    return False


def summary_mismatches(summary_rows, counts_now, unusual_now, tier1_status):
    """[(date, stored, derived)] for every summary row since STABLE_SINCE that
    does not re-derive from the replayed rows.

    ``unusual_count`` / ``count_method`` are the dashboard's displayed count,
    added forward-only. A date before ``collect.UNUSUAL_SINCE`` may leave both
    cells empty (the row predates the rule); a date at or after it must carry
    them and agree with the replay. Missing cells after the cutover are
    reported against their derived value, so a collector that stops writing
    them is red instead of silently tolerated.
    """
    bad = []
    for row in summary_rows:
        date = row["date"]
        if date < STABLE_SINCE:
            continue
        statuses = tier1_status.get(date, [])
        derived = {
            "trembling_count": len(counts_now.get(date, [])),
            "dark_count": sum(s == normalize.STATUS_DARK for s in statuses),
            "blind_count": sum(s in normalize.BLIND_STATUSES for s in statuses),
        }
        stored = {k: int(row.get(k) or 0) for k in derived}
        if stored != derived:
            bad.append((date, stored, derived))
        unusual = len(unusual_now.get(date, []))
        cell = (row.get("unusual_count") or "").strip()
        if not cell:
            if date >= collect.UNUSUAL_SINCE:
                bad.append((date, {"unusual_count": cell},
                            {"unusual_count": unusual}))
        else:
            try:
                stored_unusual = int(cell)
            except ValueError:
                bad.append((date, {"unusual_count": cell},
                            {"unusual_count": unusual}))
            else:
                if stored_unusual != unusual:
                    bad.append((date, {"unusual_count": cell},
                                {"unusual_count": unusual}))
        method = row.get("count_method")
        if date >= collect.UNUSUAL_SINCE and method != collect.COUNT_METHOD:
            bad.append((date, {"count_method": method},
                        {"count_method": collect.COUNT_METHOD}))
    return bad


def main(argv):
    verbose = "--verbose" in argv
    check = "--check" in argv

    total = diverged = recent_diverged = 0
    per_line = []
    counts_now = {}
    unusual_now = {}  # date -> [tier-1 line id outside its recent range, either direction]
    tier1_status = {}  # date -> [replayed status of each tier-1 row that day]

    for mod in collect.LINES:
        # --check needs only the rows its failure condition inspects; the full
        # replay (and the all-time headline comparison below) is the
        # informational report of the no-flag run.
        rows = replay_line(mod, since=STABLE_SINCE if check else None)
        if not rows:
            continue
        bad = [(d, p, r) for d, p, r in rows if _differs(p, r)]
        recent = [d for d, _, _ in bad if d >= STABLE_SINCE]
        total += len(rows)
        diverged += len(bad)
        recent_diverged += len(recent)
        per_line.append((mod.LINE, len(rows), len(bad), len(recent)))
        for date, _, replayed in rows:
            if getattr(mod, "TIER", 1) != 1:
                continue
            tier1_status.setdefault(date, []).append(replayed["status"])
            if collect.counts_as_tremble(replayed, mod):
                counts_now.setdefault(date, []).append(mod.LINE)
            if replayed["trembling"] == "1":
                unusual_now.setdefault(date, []).append(mod.LINE)
        if verbose:
            for date, p, r in bad:
                print(f"  {mod.LINE:22} {date}  published z={p['z_score'] or '—':>7} "
                      f"t={p['trembling']} {p.get('status') or '—':<11}"
                      f"  ->  now z={r['z_score'] or '—':>7} t={r['trembling']} {r['status']}")

    print(f"{'line':22} {'rows':>6} {'diverge':>8} {'since ' + STABLE_SINCE:>18}")
    for line, n, bad, recent in per_line:
        flag = "  <-- DRIFT" if recent else ""
        print(f"{line:22} {n:>6} {bad:>8} {recent:>18}{flag}")
    print(f"{'TOTAL':22} {total:>6} {diverged:>8} {recent_diverged:>18}")

    summary_rows = collect._read_rows(os.path.join(collect.DATA, "summary.csv"))

    # The all-time headline comparison only means something when all time was
    # replayed; in --check mode the replay starts at STABLE_SINCE and the strict
    # audit below covers those days three-counts-deep.
    if not check:
        published = {r["date"]: int(r["trembling_count"] or 0)
                     for r in summary_rows}
        disagree = [d for d in sorted(published)
                    if published[d] != len(counts_now.get(d, []))]
        print(f"\nheadline: published reported a tremble on "
              f"{sorted(d for d in published if published[d] > 0)}")
        print(f"          today's rules give {sorted(counts_now)}")
        if disagree:
            print(f"          they disagree on {len(disagree)} of {len(published)} days: {disagree}")
            for d in disagree:
                print(f"            {d}: published {published[d]}, "
                      f"now {len(counts_now.get(d, []))} {counts_now.get(d, [])}")

    # The summary is a derived record too, and until now nothing ever re-derived
    # it: per-row verdicts replayed while the headline counts — the one number
    # the dashboard leads with — were taken on faith. Reconstruct the counts
    # from the replayed tier-1 rows and hold the summary to them, on the same
    # since-STABLE_SINCE terms as the rows themselves.
    summary_bad = summary_mismatches(summary_rows, counts_now, unusual_now,
                                     tier1_status)
    if summary_bad:
        print(f"\nsummary does not re-derive on {len(summary_bad)} day(s) since {STABLE_SINCE}:")
        for date, stored, derived in summary_bad:
            print(f"  {date}: published {stored} but replay gives {derived}")

    print(f"\nDivergence before {STABLE_SINCE} is EXPECTED — it is the forward-only rule "
          f"showing its seams,\nnot an error. Divergence AFTER it means the collector and "
          f"the scorer have drifted apart.")

    if check and (recent_diverged or summary_bad):
        print(f"\nFAIL: {recent_diverged} rows and {len(summary_bad)} summary days "
              f"since {STABLE_SINCE} do not replay.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
