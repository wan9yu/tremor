"""Binds three restatements of the line registry to each other so none can
silently drift from what the code (or the append-only log) actually says:

  1. docs/index.html's ``const LINES`` (the dashboard's own per-line
     metadata) must agree with ``collect.LINES`` as SETS — same ids, and per
     id the same declared direction and tier. Ordering is deliberately NOT
     checked: collect.py groups its list by domain-diversity comment blocks
     (see its own module docstring), docs/index.html groups by a different
     reading order, and neither ordering is a contract the other side must
     match.
  2. radar.md's two tier tables (``## Tier 1 — primary`` / ``## Tier 2 —
     collected``) must each name every ``collect.LINES`` line exactly once —
     a line missing from both tables, or named twice, is caught. Neither
     table's header row may carry a generated ``Reliab``/``Respons`` column
     (D6, ``internal/2026-09-02-round26-zero-debt-plan.md``): those cells
     were hand-copied, went stale, and were replaced by generated
     ``radar-metrics.md`` — deferred here by T10, added by T15.
  3. radar.md's ``## Calibration log — round index`` must list exactly the
     rounds ``radar-log*.md`` documents in full, in the same order. Globbed
     rather than hardcoded to ``radar-log.md`` so a future log-roll (see
     T16) is swept in without a change here.

``collect.LINES`` itself is never imported, nor is ``fetchers`` or
``tools/pending`` (which itself imports ``collect``): every fetcher module
imports ``requests`` at module scope, which is not installed in ci.yml's
lint job (that job installs nothing at all) and would ImportError there.
Instead collect.py's ``LINES = [alias, alias, ...]`` list is read back
ast-side, each alias is resolved to its fetcher module FILE via collect.py's
own ``from fetchers import (...)`` (or ``import fetchers.mod as alias``)
statement, and each resolved ``fetchers/<mod>.py`` is itself ast-parsed for
its module-level ``LINE`` (the canonical id — NOT the alias: e.g. alias
``gnss`` resolves to LINE ``gnss_interference``, ``ports`` to
``port_throughput``, ``sofr_iorb`` to ``sofr_iorb_spread``),
``ANOMALY_DIRECTION``, and ``TIER`` (default 1 when absent — the same
default collect.py's fetcher-contract docstring documents and
docs/index.html's own ``L.tier||1`` reads use). Source-vs-source throughout;
``data/`` is never read.

LINT, not gate: a source-and-docs scan, not a property of the running
instrument, so it runs on push via ``unittest discover tests -p
"lint_*.py"`` (ci.yml's lint job) and is deliberately NOT part of daily.yml's
pre-collect gate — a registry drift must never abort a collection day.
"""
import ast
import functools
import glob
import os
import re
import sys
import unittest
from collections import Counter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import support

COLLECT_PATH = os.path.join(ROOT, "collect.py")
DOCS_INDEX = os.path.join(ROOT, "docs", "index.html")
RADAR_MD = os.path.join(ROOT, "radar.md")
FETCHERS_DIR = os.path.join(ROOT, "fetchers")

_TIER1_HEADING = "## Tier 1 — primary"
_TIER2_HEADING = "## Tier 2 — collected"


def _parse(path):
    return ast.parse(support.read_text(path), filename=path)


def _fetcher_alias_map(tree):
    """Map every name collect.py's ``LINES`` list can reference to the
    fetchers/ module FILE it is bound to, read from collect.py's own import
    statements — ``from fetchers import (a, b as c, ...)`` and
    ``import fetchers.mod as alias`` alike."""
    mapping = {}
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == "fetchers":
            for alias in node.names:
                mapping[alias.asname or alias.name] = alias.name
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "fetchers" or alias.name.startswith("fetchers."):
                    if "." in alias.name:
                        modname = alias.name.split(".", 1)[1]
                        mapping[alias.asname or modname] = modname
    return mapping


def _collect_lines_aliases(tree):
    """The ordered list of bound names in collect.py's module-level
    ``LINES = [...]`` assignment, or None if no such assignment exists."""
    for node in tree.body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id == "LINES"):
            if isinstance(node.value, ast.List):
                return [elt.id for elt in node.value.elts if isinstance(elt, ast.Name)]
            return None
    return None


def _module_level_const(tree, name):
    """The value of a module-level ``name = <constant>`` assignment, or None
    if the module declares no such name."""
    for node in tree.body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id == name
                and isinstance(node.value, ast.Constant)):
            return node.value.value
    return None


@functools.lru_cache(maxsize=None)
def _collect_registry():
    """{LINE id: {"declared_dir": ANOMALY_DIRECTION, "tier": TIER}}, built without
    ever importing collect.py or a fetcher module (see the module
    docstring). Memoized — ast-parsing collect.py plus every fetcher module
    it references is pure and no-arg, and every test method below calls
    this afresh."""
    collect_tree = _parse(COLLECT_PATH)
    alias_map = _fetcher_alias_map(collect_tree)
    aliases = _collect_lines_aliases(collect_tree)
    assert aliases, "collect.py: no module-level `LINES = [...]` assignment found"
    registry = {}
    for alias in aliases:
        modname = alias_map.get(alias)
        assert modname, (f"collect.LINES references {alias!r}, which does not resolve "
                          "to a `from fetchers import ...` (or `import fetchers.mod as "
                          "...`) binding in collect.py")
        tree = _parse(os.path.join(FETCHERS_DIR, f"{modname}.py"))
        line_id = _module_level_const(tree, "LINE")
        assert line_id, f"fetchers/{modname}.py declares no module-level LINE"
        tier = _module_level_const(tree, "TIER")
        registry[line_id] = {
            "declared_dir": _module_level_const(tree, "ANOMALY_DIRECTION"),
            "tier": tier if tier is not None else 1,
        }
    return registry, aliases


# --- docs/index.html's `const LINES` (JS side) -----------------------------

def _docs_lines_block():
    """The raw text of docs/index.html's ``const LINES = [ ... ];`` block —
    what a field-shape assertion reads, so a renamed or missing field fails
    loudly instead of silently parsing to zero entries."""
    html = support.read_text(DOCS_INDEX)
    m = re.search(r'const LINES = \[(.*?)\n\];', html, re.S)
    assert m, "docs/index.html: could not locate `const LINES = [ ... ];`"
    return m.group(1)


# One `const LINES` entry's opening line — id/color/declared_dir always appear
# together on it, `tier` only when the line is not the (default) tier 1, the
# same default docs/index.html's own `L.tier||1` reads use throughout.
_JS_LINE_ENTRY = re.compile(
    r'^\s*\{\s*id:"(?P<id>[^"]+)",\s*color:"[^"]+",\s*declared_dir:"(?P<declared_dir>up|down)",'
    r'(?:\s*tier:(?P<tier>\d+),)?\s*$', re.M)


@functools.lru_cache(maxsize=None)
def _docs_registry():
    """{id: {"declared_dir":..., "tier":...}} parsed out of docs/index.html's
    `const LINES = [...]` block, plus the ordered list of raw regex matches
    (so a caller can also check for duplicate ids). Memoized — pure, no-arg,
    and re-invoked by several test methods below."""
    entries = list(_JS_LINE_ENTRY.finditer(_docs_lines_block()))
    registry = {}
    for e in entries:
        registry[e.group("id")] = {
            "declared_dir": e.group("declared_dir"),
            "tier": int(e.group("tier")) if e.group("tier") else 1,
        }
    return registry, entries


def _assert_id_sets_equal(self, want, got, want_label, got_label):
    """Assert two id collections carry the same set of ids, failing on
    sorted missing/extra lists rather than an opaque set diff: an id in
    `want` but absent from `got` is reported as missing from `got_label`;
    an id in `got` but absent from `want` is reported as not declared by
    `want_label`. Shared by both the docs-vs-collect and the
    radar.md-tier-table id-set checks below."""
    want, got = set(want), set(got)
    missing = sorted(want - got)
    self.assertEqual(missing, [],
                      f"{want_label} id(s) missing from {got_label}: {missing}")
    extra = sorted(got - want)
    self.assertEqual(extra, [],
                      f"{got_label} id(s) not declared by {want_label}: {extra}")


class TestDashboardLinesMatchCollectLines(unittest.TestCase):
    def test_docs_lines_block_parses_and_has_no_duplicate_id(self):
        registry, entries = _docs_registry()
        self.assertTrue(registry, "no `const LINES` entries parsed out of docs/index.html")
        self.assertEqual(len(entries), len(registry),
                          "docs/index.html's `const LINES` declares a duplicate id")

    def test_collect_lines_resolves_with_no_duplicate_line_id(self):
        registry, aliases = _collect_registry()
        self.assertTrue(registry, "no lines resolved from collect.LINES")
        self.assertEqual(len(aliases), len(registry),
                          "two collect.LINES aliases resolve to the same fetcher LINE id")

    def test_docs_and_collect_agree_on_the_set_of_ids(self):
        docs_registry, _ = _docs_registry()
        collect_registry, _ = _collect_registry()
        # Caught here, as a count mismatch, rather than downstream as a
        # fabricated id/tier set-mismatch: if a future docs/index.html
        # reformat makes _JS_LINE_ENTRY partially miss, the two registries
        # would otherwise just look like they disagree on which ids exist.
        self.assertEqual(len(docs_registry), len(collect_registry),
                          f"docs/index.html's `const LINES` parsed to {len(docs_registry)} "
                          f"entries but collect.LINES resolves to {len(collect_registry)} "
                          "— the single-line `const LINES` entry regex likely missed one")
        _assert_id_sets_equal(self, collect_registry, docs_registry,
                               "collect.LINES", "docs/index.html's `const LINES`")

    def test_every_docs_line_declares_a_direction_under_the_neutral_field_name(self):
        """The per-line direction is a RECORDED HYPOTHESIS, so the dashboard
        field is `declared_dir` — the comparison direction noted when the
        line was built — not `alarm`. A missing field also drops the entry out
        of `_JS_LINE_ENTRY`, so this names the lines rather than leaving a
        bare count mismatch."""
        block = _docs_lines_block()
        ids = set(re.findall(r'^\s*\{\s*id:"([^"]+)"', block, re.M))
        declared = set(re.findall(
            r'^\s*\{\s*id:"([^"]+)",\s*color:"[^"]+",\s*declared_dir:"(?:up|down)"',
            block, re.M))
        self.assertEqual(sorted(ids - declared), [],
                          "docs/index.html `const LINES` line(s) declare no "
                          f"`declared_dir` field: {sorted(ids - declared)}")

    def test_docs_lines_carry_no_alarm_field(self):
        """`alarm:` must not come back: the field records a direction chosen
        when the line was built, never a verdict on a reading."""
        found = re.findall(r'\balarm\s*:', _docs_lines_block())
        self.assertEqual(found, [],
                          "docs/index.html's `const LINES` still declares an `alarm:` "
                          f"field on {len(found)} line(s); the recorded direction "
                          "belongs under `declared_dir`")

    def test_docs_and_collect_agree_on_declared_direction_and_tier(self):
        docs_registry, _ = _docs_registry()
        collect_registry, _ = _collect_registry()
        mismatches = []
        for line_id in sorted(set(docs_registry) & set(collect_registry)):
            d, c = docs_registry[line_id], collect_registry[line_id]
            if d["declared_dir"] != c["declared_dir"] or d["tier"] != c["tier"]:
                mismatches.append({"id": line_id, "docs": d, "collect": c})
        self.assertEqual(mismatches, [],
                          "docs/index.html vs collect.LINES: declared direction and/or "
                          f"tier disagree: {mismatches}")


# --- radar.md's tier tables --------------------------------------------------

def _section(text, heading):
    """The text strictly between one `## `-level heading and the next — a
    `### ` subheading does not end it, only another `## ` one does."""
    idx = text.find(heading)
    assert idx != -1, f"radar.md: heading {heading!r} not found"
    rest = text[idx + len(heading):]
    nxt = re.search(r'^## ', rest, re.M)
    return rest[:nxt.start()] if nxt else rest


def _tier_table_row_ids(section_text):
    """The first-column id of every real table row in one radar.md tier
    section — the header row and the `|---|` separator are skipped, and a
    context line's leading em-dash marker (`— gdelt`) is stripped so the
    result compares directly against a fetcher's own `LINE` id."""
    ids = []
    for line in section_text.splitlines():
        line = line.strip()
        if not line.startswith("|"):
            continue
        cells = line.split("|")
        if len(cells) < 2:
            continue
        cell = cells[1].strip()
        if not cell or cell == "indicator" or set(cell) <= set("-: "):
            continue  # header row or the markdown table separator
        cell = re.sub(r'^—\s*', '', cell)  # a context line's "— " prefix
        ids.append(cell.strip("*`").strip())
    return ids


class TestRadarMdNamesEveryLineOnceInItsTierSection(unittest.TestCase):
    def test_every_collect_line_appears_exactly_once_across_the_tier_tables(self):
        registry, _ = _collect_registry()
        radar = support.read_text(RADAR_MD)
        tier1_ids = _tier_table_row_ids(_section(radar, _TIER1_HEADING))
        tier2_ids = _tier_table_row_ids(_section(radar, _TIER2_HEADING))
        all_ids = tier1_ids + tier2_ids
        self.assertTrue(all_ids, "no tier-table rows parsed out of radar.md")

        duplicated = sorted(i for i, n in Counter(all_ids).items() if n > 1)
        self.assertEqual(duplicated, [],
                          "line(s) named more than once across radar.md's "
                          f"Tier 1/Tier 2 tables: {duplicated}")

        _assert_id_sets_equal(self, registry, all_ids,
                               "collect.LINES", "radar.md's tier tables")

    def test_neither_tier_table_header_carries_a_generated_column(self):
        """D6 (``internal/2026-09-02-round26-zero-debt-plan.md``): radar.md's
        ``Reliab``/``Respons`` columns were hand-copied metrics that went
        stale and were retired in favour of generated ``radar-metrics.md``
        (``tools/episodes.py --markdown``). Deferred by T10 (its own module
        docstring named this test as the one thing NOT to add yet); T15
        deleted the columns from radar.md and adds the guard here so they
        cannot silently return. Checks the header ROW only — the first
        ``|``-led line of each tier section — since that is where a column
        name lives; row cells are free to use either word in prose."""
        radar = support.read_text(RADAR_MD)
        for heading in (_TIER1_HEADING, _TIER2_HEADING):
            section = _section(radar, heading)
            header = next((line for line in section.splitlines()
                            if line.strip().startswith("|")), None)
            self.assertIsNotNone(
                header, f"radar.md: no table header row found under {heading!r}")
            assert header is not None  # narrows the type; assertIsNotNone already bound it
            for banned in ("Reliab", "Respons"):
                self.assertNotIn(
                    banned, header,
                    f"radar.md's {heading!r} table header still carries a generated "
                    f"{banned!r} column — that data now lives in radar-metrics.md")


# --- round-index parity across radar-log*.md ---------------------------------

# radar.md's "Calibration log — round index" is a `- **Round N** — date ·
# summary` bullet per round; radar-log*.md carries the full write-up under a
# `### Round N — date (title)` header. Both round numbers are plain digits,
# optionally with one `.N` sub-round suffix (e.g. `23.1`).
_ROUND_INDEX_ENTRY = re.compile(r'^-\s+\*\*Round\s+([0-9]+(?:\.[0-9]+)?)\*\*', re.M)
_ROUND_LOG_HEADER = re.compile(r'^###\s+Round\s+([0-9]+(?:\.[0-9]+)?)\b', re.M)

_ARCHIVE_SUFFIX = re.compile(r'radar-log-(\d+)\.md$')


def _log_sort_key(path):
    """Order radar-log*.md so the round headers concatenate oldest-first:
    the numbered archives (radar-log-1.md, radar-log-2.md, ...) in NUMERIC
    order of their suffix, then the live radar-log.md (no numeric suffix) LAST
    — it holds the most recent rounds. Plain ``sorted()`` would place
    radar-log-10.md before radar-log-2.md (lexicographic) and so break parity
    once a second archive exists."""
    m = _ARCHIVE_SUFFIX.search(path)
    return (0, int(m.group(1))) if m else (1, 0)


class TestRoundIndexParityAcrossRadarLog(unittest.TestCase):
    """Globbed against ``radar-log*.md`` (since the R29 roll: radar-log-1.md
    holds rounds 1-19 and radar-log.md holds 20+), so the split file was swept
    in automatically and a further roll's archive will be too — ordered
    oldest-first by ``_log_sort_key`` so the concatenated headers stay in round
    order across all the files."""

    def test_round_index_matches_the_round_log_headers_in_order(self):
        radar = support.read_text(RADAR_MD)
        index_rounds = _ROUND_INDEX_ENTRY.findall(radar)
        self.assertTrue(index_rounds,
                         "no round-index entries found in radar.md's Calibration log")

        log_paths = sorted(glob.glob(os.path.join(ROOT, "radar-log*.md")),
                            key=_log_sort_key)
        self.assertTrue(log_paths, "no radar-log*.md file(s) found")
        log_rounds = []
        for path in log_paths:
            log_rounds += _ROUND_LOG_HEADER.findall(support.read_text(path))

        self.assertEqual(index_rounds, log_rounds,
                          "radar.md's round index and radar-log*.md's `### Round` "
                          f"headers have drifted apart — index: {index_rounds}; "
                          f"log: {log_rounds}")


class TestTier2WatchlistGroupsBindToRadarTierTable(unittest.TestCase):
    """Every tier-2 `const LINES` entry declares its role group, derived from
    radar.md's tier-2 table (`—` separates context/control from watch) so the
    contract auto-updates when a line is added."""

    _ENTRY_START = re.compile(r'\{\s*id:"([^"]+)"')
    _GROUP_RE = re.compile(r'group:"([^"]+)"')

    def _docs_groups(self):
        body = _docs_lines_block()
        starts = list(self._ENTRY_START.finditer(body))
        out = {}
        for i, start in enumerate(starts):
            end = starts[i + 1].start() if i + 1 < len(starts) else len(body)
            m = self._GROUP_RE.search(body[start.start():end])
            if m:
                out[start.group(1)] = m.group(1)
        return out

    def _radar_groups(self):
        section = _section(support.read_text(RADAR_MD), _TIER2_HEADING)
        expected = {}
        for line in section.splitlines():
            line = line.strip()
            if not line.startswith("|"):
                continue
            cells = line.split("|")
            if len(cells) < 2:
                continue
            cell = cells[1].strip()
            if not cell or cell == "indicator" or set(cell) <= set("-: "):
                continue
            marked = cell.startswith("—")
            ident = re.sub(r'^—\s*', '', cell).strip("*`").strip()
            if not marked:
                expected[ident] = "watch"
            elif ident.lower().startswith("control"):
                expected[ident] = "control"
            else:
                expected[ident] = "context"
        return expected

    def test_tier2_groups_match_radar_tier_table(self):
        registry, _ = _docs_registry()
        tier2 = {line_id for line_id, meta in registry.items()
                 if meta.get("tier") == 2}
        docs = self._docs_groups()
        expected = self._radar_groups()
        self.assertEqual(set(expected), tier2,
                         "radar.md tier-2 table and docs/index.html tier-2 "
                         "entries disagree")
        missing = sorted(line_id for line_id in tier2 if line_id not in docs)
        self.assertEqual(missing, [],
                         f"tier-2 line(s) missing a group field: {missing}")
        bad = {line_id: docs[line_id] for line_id in sorted(tier2)
               if docs[line_id] not in ("watch", "context", "control")}
        self.assertEqual(bad, {}, f"tier-2 line(s) with an unknown group: {bad}")
        mismatches = {line_id: (docs[line_id], expected[line_id])
                      for line_id in sorted(tier2)
                      if docs[line_id] != expected[line_id]}
        self.assertEqual(mismatches, {},
                         "tier-2 group(s) disagree with radar.md: "
                         "(docs, radar) " + str(mismatches))


if __name__ == "__main__":
    unittest.main()
