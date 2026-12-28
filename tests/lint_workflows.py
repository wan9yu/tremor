"""Push-CI lint over every GitHub Actions workflow file: a stdlib structural
sanity scan, a shellcheck of every ``run:`` block, and source-vs-source shape
assertions the workflows must hold (concurrency groups distinct where
present, daily.yml's gate-then-commit-then-audit step order, ci.yml's
gate/lint split, which requirements file each schedule installs). Asserts
T7's calibration.yml shape and the P0 ci.yml gate/lint split.

STDLIB ONLY, deliberately no ``import yaml``: ci.yml's lint job (the job
this file itself runs under) installs NOTHING, so a non-stdlib import here
would ImportError before a single check ran. tests/support.py's
``workflow_run_steps`` already established the pattern this file extends —
see its own docstring ("Deliberately a regex and not a YAML parse..."). So
"the YAML parses" below is a pragmatic structural sanity scan (no tabs,
consistent indentation, required top-level keys present via text scan), not
a real parse — strict parse-validation is delegated to GitHub Actions itself
and the dev env.

LINT, not gate: a source scan of .github/workflows (never data/), not a
property of the running instrument, so it runs on push via ``unittest
discover tests -p "lint_*.py"`` (ci.yml's lint job) and is deliberately NOT
part of daily.yml's pre-collect gate — a workflow-file typo here must never
cost an irreplaceable collection day.
"""
import os
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import support  # noqa: E402  (tests/ is on sys.path under discover)

WORKFLOWS_DIR = os.path.join(ROOT, ".github", "workflows")


def _workflow_files():
    """Every workflow file's basename under .github/workflows, sorted."""
    return sorted(f for f in os.listdir(WORKFLOWS_DIR)
                  if f.endswith((".yml", ".yaml")))


def _path(name):
    return os.path.join(WORKFLOWS_DIR, name)


_REQUIRED_TOP_LEVEL_KEYS = ("on:", "jobs:")


def _structural_sanity_errors(text):
    """A pragmatic stdlib structural scan — NOT a real YAML parse (see the
    module docstring). Flags a tab anywhere (YAML forbids tabs for
    indentation), any non-blank/non-comment line whose leading-space count
    is odd (every workflow in this repo is 2-space indented, so an odd
    indent is a strong corruption signal), and a missing required top-level
    ``on:``/``jobs:`` key. Good enough to catch a stray tab or a mis-pasted
    block before it reaches GitHub Actions' own real parser."""
    errors = []
    if "\t" in text:
        errors.append("contains a tab character (YAML forbids tabs for indentation)")
    for i, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent % 2 != 0:
            errors.append(f"line {i}: odd indentation ({indent} spaces): {line.strip()[:40]!r}")
    for key in _REQUIRED_TOP_LEVEL_KEYS:
        if not re.search(rf"(?m)^{re.escape(key)}", text):
            errors.append(f"missing required top-level key {key!r}")
    return errors


_BLOCK_SCALAR_INDICATORS = ("|", "|-", "|+")
_FOLDED_SCALAR_INDICATORS = (">", ">-", ">+")


def _dedent(lines):
    """The text lines with their smallest non-blank indent removed."""
    indents = [len(line) - len(line.lstrip()) for line in lines if line.strip()]
    cut = min(indents) if indents else 0
    return "\n".join(line[cut:] if line.strip() else "" for line in lines)


def _shell_text(step):
    """The shell body of one ``support.workflow_run_steps`` block: the YAML
    block-scalar indicator is stripped and the body is dedented by its
    smallest non-blank indent, which is what YAML itself does before the shell
    sees the script.

    The dedent matters for a here-document: its delimiter must start at the
    first column, and an indented ``EOF`` silently swallows every following
    line (a plain ``sh -n`` does not reliably reject that). A single-line
    ``run: pip install ...`` step has no indicator; its one leading space is
    the dedent. A folded scalar (``>``) is refused loudly rather than checked
    as if it were a literal block: folding changes line breaks to spaces, and
    no workflow uses one.
    """
    lines = step.splitlines()
    indicator = lines[0].strip() if lines else ""
    if indicator in _FOLDED_SCALAR_INDICATORS:
        raise ValueError("folded block scalars are not checked; use `|`")
    if indicator in _BLOCK_SCALAR_INDICATORS:
        lines = lines[1:]
    return _dedent(lines)


def _job_block(text, job_name):
    """The raw text of one job definition inside a workflow's ``jobs:``
    section — from its own 2-space-indented ``<name>:`` line up to (but not
    including) the next sibling job at the same indent, or EOF. A text scan,
    not a real YAML parse (see the module docstring); good enough to tell
    ci.yml's ``gate`` and ``lint`` jobs apart when checking which one
    installs what."""
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines)
                  if re.match(rf"^  {re.escape(job_name)}:\s*$", line)), None)
    if start is None:
        return None
    end = next((j for j in range(start + 1, len(lines))
                if re.match(r"^  \S", lines[j])), len(lines))
    return "\n".join(lines[start:end])


def _uses_step_block(text, action):
    """The raw text of one ``- uses: <action>`` step: its own line plus every
    following line of that step's block, stopping at the next step at the same
    indent (``- ``) or at a dedent out of the block. A text scan, not a real
    YAML parse (see the module docstring), so a step's ``with:`` keys can be
    asserted without adding PyYAML to the stdlib-only lint tier."""
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines)
                  if re.match(rf"^\s*-\s*uses:\s*{re.escape(action)}\s*$", line)),
                 None)
    if start is None:
        return None
    indent = len(lines[start]) - len(lines[start].lstrip())
    end = len(lines)
    for j in range(start + 1, len(lines)):
        line = lines[j]
        if not line.strip():
            continue
        line_indent = len(line) - len(line.lstrip())
        if line_indent < indent or (line_indent == indent
                                    and line.lstrip().startswith("- ")):
            end = j
            break
    return "\n".join(lines[start:end])


def _named_step_blocks(text):
    """Every ``- name:`` step in a workflow, keyed by its name: the step's own
    line plus every following line up to the next step at the same indent or a
    dedent. A text scan, not a real YAML parse (see the module docstring), so a
    step's ``env:`` keys can be asserted without adding PyYAML to the
    stdlib-only lint tier. An unnamed step (a bare ``- uses:``) has no entry."""
    lines = text.splitlines()
    steps, i = {}, 0
    while i < len(lines):
        match = re.match(r"^(\s*)-\s+name:\s*(.+?)\s*$", lines[i])
        if match is None:
            i += 1
            continue
        indent, name = len(match.group(1)), match.group(2)
        end = len(lines)
        for j in range(i + 1, len(lines)):
            line = lines[j]
            if not line.strip():
                continue
            line_indent = len(line) - len(line.lstrip())
            if line_indent < indent or (line_indent == indent
                                        and (line.lstrip().startswith("- ")
                                             or line.lstrip().startswith("#"))):
                end = j
                break
        steps[name] = "\n".join(lines[i:end])
        i = end
    return steps


def _named_step_shell(text, name):
    """The dedented ``run:`` body of one ``- name:`` step, or ``None`` when
    the step or its block-scalar ``run:`` is absent. A text scan, not a YAML
    parse (see the module docstring), so a workflow's own shell block can be
    executed in a temp repository without adding PyYAML to the stdlib-only
    lint tier."""
    block = _named_step_blocks(text).get(name)
    if block is None:
        return None
    match = re.search(r"(?m)^\s+run:\s*\|[-+]?\s*$", block)
    if match is None:
        return None
    lines = block[match.end():].splitlines()[1:]
    return _dedent(lines)


class TestWorkflowsAreDiscovered(unittest.TestCase):
    def test_all_known_workflows_are_found(self):
        # A canary against an over-narrow directory listing silently
        # checking nothing.
        self.assertEqual(_workflow_files(),
                          ["calibration.yml", "ci.yml", "daily.yml", "gap.yml",
                           "intraday.yml"])


class TestWorkflowsPassAStructuralSanityScan(unittest.TestCase):
    """Every workflow passes the pragmatic stdlib scan of
    ``_structural_sanity_errors`` — deliberately not a real YAML parse (see
    the module docstring)."""

    def test_every_workflow_is_structurally_sane(self):
        for name in _workflow_files():
            with self.subTest(workflow=name):
                text = support.read_text(_path(name))
                errors = _structural_sanity_errors(text)
                self.assertEqual(errors, [], f"{name}: {errors}")


class TestNoStaleTwentyTwoZeroDailyRunPhrasing(unittest.TestCase):
    """Guard against the stale "22:00 daily run" comment class: daily.yml's
    relay attempts sleep to the 22:30Z collection target (see daily.yml's own
    "Sleep until the 22:30Z sample target" step) — there has never been a
    22:00 daily run. A comment naming one names a schedule that does not
    exist."""

    def test_no_workflow_names_a_22_00_daily_run(self):
        for name in _workflow_files():
            with self.subTest(workflow=name):
                text = support.read_text(_path(name))
                self.assertNotIn("22:00 daily run", text)


class TestShellTextMatchesWhatActionsRuns(unittest.TestCase):
    """``_shell_text`` returns the dedented script GitHub Actions executes.

    YAML removes a block scalar's indentation before the shell sees the body,
    so a check that keeps the indentation is not checking the same program.
    The heredoc case is why this matters: its delimiter must start at the
    first column, and an indented ``EOF`` silently swallows the lines after
    it even though a plain ``sh -n`` often accepts it."""

    def test_a_block_scalar_is_dedented(self):
        step = " |\n          echo one\n          echo two"
        self.assertEqual(_shell_text(step), "echo one\necho two")

    def test_a_heredoc_delimiter_lands_in_the_first_column(self):
        step = (" |\n"
                "          while read -r a b; do\n"
                "            echo \"$a\"\n"
                "          done <<EOF\n"
                "          $findings\n"
                "          EOF")
        self.assertEqual(_shell_text(step).splitlines()[-1], "EOF")

    def test_a_single_line_step_keeps_its_command(self):
        self.assertEqual(_shell_text(" pip install -r requirements.txt"),
                         "pip install -r requirements.txt")

    def test_relative_indentation_inside_the_block_is_kept(self):
        step = " |\n          if true; then\n            echo hi\n          fi"
        self.assertEqual(_shell_text(step),
                         "if true; then\n  echo hi\nfi")

    def test_blank_lines_are_kept(self):
        step = " |\n          echo one\n\n          echo two"
        self.assertEqual(_shell_text(step), "echo one\n\necho two")

    def test_an_empty_block_is_empty(self):
        self.assertEqual(_shell_text(" |"), "")

    def test_a_folded_block_is_refused_loudly(self):
        with self.assertRaises(ValueError):
            _shell_text(" >\n          echo one")


class TestRunBlocksAreShellClean(unittest.TestCase):
    """Both ``sh -n`` and ``bash -n`` every ``run:`` block
    ``support.workflow_run_steps`` extracts — a syntax-only check; nothing in
    any block actually runs. GitHub runs a step with bash, while the CI
    runner's ``sh`` is dash, so the two catch different classes of breakage."""

    def test_every_run_block_parses_as_shell(self):
        checked = 0
        for name in _workflow_files():
            steps = support.workflow_run_steps(_path(name))
            for i, step in enumerate(steps):
                text = _shell_text(step)
                for shell in ("sh", "bash"):
                    proc = subprocess.run([shell, "-n", "-c", text],
                                          capture_output=True, text=True)
                    checked += 1
                    with self.subTest(workflow=name, step=i, shell=shell):
                        self.assertEqual(
                            proc.returncode, 0,
                            f"{name} run-block {i} failed `{shell} -n`: "
                            f"{proc.stderr}")
        # A canary against workflow_run_steps silently finding nothing to check.
        self.assertGreaterEqual(checked, 40)


class TestConcurrencyGroupsAreDistinctWherePresent(unittest.TestCase):
    """Every workflow that declares a ``concurrency:`` group must not share
    that group's name with another workflow's — a shared group would queue
    two unrelated workflows behind each other. ci.yml legitimately declares
    none (its push and pull_request runs are meant to overlap), so this only
    checks the workflows that DO declare one."""

    def test_groups_are_pairwise_distinct(self):
        groups = {}
        for name in _workflow_files():
            text = support.read_text(_path(name))
            m = re.search(r"^\s*group:\s*(\S+)", text, re.M)
            if m:
                groups[name] = m.group(1)
        # A canary: calibration/daily/gap/intraday must all be found with a group.
        expected = {"calibration.yml", "daily.yml", "gap.yml", "intraday.yml"}
        self.assertEqual(set(groups) & expected, expected)
        names = list(groups.values())
        self.assertEqual(len(names), len(set(names)),
                          f"duplicate concurrency group name(s) across workflows: {groups}")

    def test_ci_yml_declares_no_concurrency_group(self):
        text = support.read_text(_path("ci.yml"))
        self.assertIsNone(re.search(r"^concurrency:", text, re.M),
                           "ci.yml legitimately has no concurrency group — "
                           "its push and pull_request runs are meant to overlap")


class TestDailyCheckoutReadsTheHeadOfMain(unittest.TestCase):
    """daily.yml's checkout must pin ``ref: main``. A scheduled attempt is
    created hours before it runs, so its event SHA is stale by the time it
    starts; the row guard reads data/summary.csv, and a checkout of that SHA
    would miss a row a concurrent attempt had already pushed."""

    def test_daily_checkout_pins_ref_main(self):
        block = _uses_step_block(support.read_text(_path("daily.yml")),
                                  "actions/checkout@v6")
        if block is None:
            self.fail("daily.yml has no actions/checkout@v6 step")
        self.assertRegex(block, r"(?m)^\s+with:\s*$",
                         "the daily checkout declares no `with:` block")
        self.assertRegex(block, r"(?m)^\s+ref:\s*main\s*$",
                         "the daily checkout must pin `ref: main` at execution")


class TestRowDateIsBoundToTheDecision(unittest.TestCase):
    """The row date is an identity, bound once by the Decide step.

    The Decide step reads ``<decision> <row_date>`` from tools/daily_window.py
    and exports both tokens; the Collect step and the sample-hour notice read
    the row identity, so those two bind ``TREMOR_ROW_DATE`` and nothing else
    does. The derive, audit, pending and calendar steps keep the wall-clock
    China date: a pending ``date`` predicate and the metrics-freshness check
    are calendar questions, so a late row honestly trips freshness instead of
    dragging the calendar with it."""

    _COLLECT = "Collect today's readings"
    _NOTICE = "Notice a counted sample-hour refusal"

    def _steps(self):
        return _named_step_blocks(support.read_text(_path("daily.yml")))

    def test_decide_exports_the_decision_and_the_row_date(self):
        block = self._steps()["Decide whether this attempt can reach the target"]
        self.assertIn("tools/daily_window.py", block)
        self.assertIn('echo "decision=$decision" >> "$GITHUB_OUTPUT"', block)
        self.assertIn('echo "row_date=$row_date" >> "$GITHUB_OUTPUT"', block)

    def test_only_the_collect_and_notice_steps_bind_the_row_date(self):
        bound = {name for name, block in self._steps().items()
                 if "TREMOR_ROW_DATE" in block}
        self.assertEqual(
            bound, {self._COLLECT, self._NOTICE},
            "TREMOR_ROW_DATE must stay scoped to row identity: Collect and the "
            "sample-hour notice. Derive, audit, pending and the calendar steps "
            "keep the wall-clock China date")

    def test_the_binding_reads_the_decide_output(self):
        for name in (self._COLLECT, self._NOTICE):
            with self.subTest(step=name):
                self.assertIn(
                    "TREMOR_ROW_DATE: ${{ steps.window.outputs.row_date }}",
                    self._steps()[name])

    def test_the_commit_messages_carry_the_row_date(self):
        steps = self._steps()
        for name, kind in (
                ("Commit the day", "data"),
                ("Derive levels and drifts, render charts, commit", "derived")):
            with self.subTest(step=name):
                block = steps[name]
                self.assertIn("ROW_DATE: ${{ steps.window.outputs.row_date }}",
                              block)
                self.assertIn(f'tools/ci_push.sh "{kind}: $ROW_DATE"', block)
                self.assertNotIn("date +%F", block,
                                 "the commit date is the decision's row date, "
                                 "not a second clock read")


class TestDailySleepRecomputesAtItsOwnStart(unittest.TestCase):
    """The Sleep step recomputes the wait at its own start.

    The Decide step measures the countdown before setup, pip and the gate, so by
    the time the sleep begins the countdown is stale by however long that work
    took. The step asks the helper for the seconds still left for the decision's
    row date and sleeps exactly that, so a slow gate shortens the wait instead
    of pushing the 22:30Z sample late. The row date is the Decide output, passed
    in: the Sleep is not a row-identity step, and it must not re-derive a date
    from the wall clock."""

    _SLEEP = "Sleep until the 22:30Z sample target"
    _GATE = "Check the scoring rules"

    def _steps(self):
        return _named_step_blocks(support.read_text(_path("daily.yml")))

    def test_the_sleep_asks_the_helper_for_the_remaining_seconds(self):
        block = self._steps()[self._SLEEP]
        self.assertIn("tools/daily_window.py --remaining", block)
        self.assertIn('"$ROW_DATE"', block)
        self.assertIn('seconds="$(', block)
        self.assertIn('sleep "$seconds"', block,
                      "the sleep must wait the recomputed seconds, not a "
                      "literal or a second countdown")

    def test_the_sleep_binds_the_decide_row_date(self):
        block = self._steps()[self._SLEEP]
        self.assertIn("ROW_DATE: ${{ steps.window.outputs.row_date }}", block)
        self.assertNotIn("date +%F", block,
                         "the wait targets the decision's row date, not a "
                         "second calendar read")

    def test_the_sleep_does_not_reuse_the_pre_gate_countdown(self):
        block = self._steps()[self._SLEEP]
        self.assertNotIn("${DECISION#sleep:}", block,
                         "the decision's countdown predates the gate; the "
                         "sleep must recompute at its own start")

    def test_the_sleep_runs_after_the_gate_and_before_the_collect(self):
        steps = list(self._steps())
        self.assertLess(steps.index(self._GATE), steps.index(self._SLEEP),
                        "broken rules fail fast before a 5.5h wait")
        self.assertLess(steps.index(self._SLEEP),
                        steps.index("Collect today's readings"),
                        "the sleep must precede the collect it delays")


class TestTheRelayHelpersUsePython3(unittest.TestCase):
    """The Decide and Sleep steps invoke tools/daily_window.py with
    ``python3``.

    The Decide step runs BEFORE actions/setup-python, so the ``python``
    launcher that every later step uses does not exist yet: only the
    versioned interpreter name is guaranteed on the runner image. A bare
    ``python`` there fails before a decision is read, and the attempt exits
    without ever collecting. The Sleep step keeps the same call shape so one
    helper never runs through two names in one job."""

    _HELPER = "tools/daily_window.py"
    _DECIDE = "Decide whether this attempt can reach the target"
    _SLEEP = "Sleep until the 22:30Z sample target"
    _SETUP = "actions/setup-python@v6"

    def _steps(self):
        return _named_step_blocks(support.read_text(_path("daily.yml")))

    def test_both_helper_calls_use_python3(self):
        steps = self._steps()
        for name in (self._DECIDE, self._SLEEP):
            with self.subTest(step=name):
                block = steps[name]
                self.assertRegex(
                    block, r"\bpython3\s+" + re.escape(self._HELPER),
                    f"the {name} step must call the helper with python3")
                self.assertNotRegex(
                    block, r"(?<![\w.])python\s+" + re.escape(self._HELPER),
                    "a bare `python` is the setup-python launcher, which the "
                    "Decide step runs before")

    def test_the_decide_step_runs_before_setup_python(self):
        text = support.read_text(_path("daily.yml"))
        self.assertLess(
            text.index(self._DECIDE), text.index(self._SETUP),
            "the Decide step precedes the interpreter setup; its helper call "
            "must not rely on it")


class TestDailyPostSleepRecheck(unittest.TestCase):
    """After the sleep, the attempt re-reads the row guard from the published
    head of main: a second write is impossible, and a fetch that cannot
    complete does not cost the day.

    The step's own shell is extracted from daily.yml and RUN against a temp
    repository with a real bare remote, so these bind the behaviour — the
    existing-row, absent-row, fetch-failure and fast-forward paths — and not
    just the prose that describes it."""

    _STEP = "Recheck the published row after the sleep"
    _ROW_DATE = "2026-11-27"
    _GATED = (
        "Collect today's readings",
        "Commit the day",
        "Derive levels and drifts, render charts, commit",
        "Audit that today's row replays",
        "Audit the committed record",
        "Audit that the dashboard renders",
        "Notice a counted sample-hour refusal",
    )

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = self._tmp.name

    def _git(self, cwd, *args):
        env = dict(os.environ)
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        proc = subprocess.run(
            ["git", "-c", "user.name=tremor-test",
             "-c", "user.email=test@example.invalid", *args],
            cwd=cwd, env=env, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0,
                         f"git {' '.join(args)} failed: {proc.stderr}")
        return proc

    def _write_summary(self, root, rows):
        path = os.path.join(root, "data", "summary.csv")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("date,trembling_count\n")
            for row in rows:
                fh.write(f"{row},0\n")

    def _seed(self, rows):
        """A bare origin plus a seed clone holding the first commit."""
        origin = os.path.join(self.tmp, "origin.git")
        seed = os.path.join(self.tmp, "seed")
        self._git(self.tmp, "init", "-q", "--bare", "-b", "main", origin)
        self._git(self.tmp, "init", "-q", "-b", "main", seed)
        self._write_summary(seed, rows)
        self._git(seed, "add", ".")
        self._git(seed, "commit", "-q", "-m", "seed")
        self._git(seed, "remote", "add", "origin", origin)
        self._git(seed, "push", "-q", "-u", "origin", "main")
        return origin, seed

    def _clone(self, origin):
        """A depth-1 clone: the shape actions/checkout gives the job."""
        work = os.path.join(self.tmp, "work")
        self._git(self.tmp, "clone", "-q", "--depth=1",
                  "file://" + origin, work)
        return work

    def _advance(self, seed, rows, extra=None):
        """A commit on origin that the clone has not seen yet."""
        self._write_summary(seed, rows)
        if extra:
            path = os.path.join(seed, extra)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("x\n")
        self._git(seed, "add", "-A")
        self._git(seed, "commit", "-q", "-m", "advance")
        self._git(seed, "push", "-q", "origin", "main")

    def _recheck(self, work):
        """Run the step's own shell in ``work``; return (proc, env file)."""
        script = _named_step_shell(support.read_text(_path("daily.yml")),
                                   self._STEP)
        if script is None:
            self.fail(f"daily.yml has no `{self._STEP}` run block")
        env_file = os.path.join(self.tmp, "github_env")
        open(env_file, "w", encoding="utf-8").close()
        env = dict(os.environ)
        env.update({"GITHUB_ENV": env_file, "ROW_DATE": self._ROW_DATE})
        proc = subprocess.run(["bash", "-e", "-c", script], cwd=work,
                              env=env, capture_output=True, text=True)
        with open(env_file, encoding="utf-8") as fh:
            return proc, fh.read()

    def _guard(self, env_text):
        values = re.findall(r"(?m)^ROW_EXISTS=(\d)$", env_text)
        self.assertTrue(values,
                        f"the recheck set no ROW_EXISTS: {env_text!r}")
        return values[-1]

    def test_an_existing_row_skips_the_collect(self):
        origin, seed = self._seed([])
        work = self._clone(origin)
        self._advance(seed, [self._ROW_DATE])
        proc, env_text = self._recheck(work)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._guard(env_text), "1")

    def test_an_absent_row_keeps_the_collect(self):
        origin, seed = self._seed([])
        work = self._clone(origin)
        self._advance(seed, ["2026-11-28"])
        proc, env_text = self._recheck(work)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._guard(env_text), "0")

    def test_a_failed_fetch_is_fail_open(self):
        origin, _ = self._seed([])
        work = self._clone(origin)
        self._git(work, "remote", "set-url", "origin",
                  os.path.join(self.tmp, "gone.git"))
        proc, env_text = self._recheck(work)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._guard(env_text), "0",
                         "a fetch that cannot complete keeps the decision's "
                         "guard instead of losing the day")

    def test_the_worktree_fast_forwards_to_origin(self):
        origin, seed = self._seed([])
        work = self._clone(origin)
        self._advance(seed, [self._ROW_DATE], extra="data/flights.csv")
        proc, _ = self._recheck(work)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            self._git(work, "rev-parse", "HEAD").stdout.strip(),
            self._git(seed, "rev-parse", "main").stdout.strip(),
            "the recheck must fast-forward the worktree onto origin/main")
        self.assertTrue(
            os.path.exists(os.path.join(work, "data", "flights.csv")),
            "the fast-forwarded worktree carries origin's files")

    def test_the_recheck_reads_the_published_summary_and_ff_merges(self):
        block = _named_step_blocks(
            support.read_text(_path("daily.yml")))[self._STEP]
        self.assertRegex(
            block,
            r"(?m)^\s+ROW_DATE: \$\{\{ steps\.window\.outputs\.row_date \}\}"
            r"\s*$")
        self.assertIn("git fetch origin main", block)
        self.assertIn("origin/main:data/summary.csv", block)
        self.assertIn('echo "ROW_EXISTS=1" >> "$GITHUB_ENV"', block)
        self.assertIn("git merge --ff-only origin/main", block)
        self.assertIn("steps.window.outputs.decision != 'exit'", block)

    def test_every_step_that_can_write_or_collect_carries_the_guard(self):
        steps = _named_step_blocks(support.read_text(_path("daily.yml")))
        for name in self._GATED:
            with self.subTest(step=name):
                self.assertIn(name, steps, f"daily.yml has no `{name}` step")
                self.assertIn("env.ROW_EXISTS != '1'", steps[name],
                              "a step that can write or collect must stop "
                              "when the row is already published")


class TestCommittedRecordPaths(unittest.TestCase):
    """The relay and gap monitor read the committed record, not lookalikes.

    These live in the lint tier because they name the record directory: a gate
    test may not assert committed data (see test_side_channel). A wrong root
    makes ``row_exists`` swallow FileNotFoundError and report every day absent,
    so the relay would collect the same day repeatedly; a wrong gap root makes
    every window day read as missing.
    """

    def test_the_summary_is_the_committed_record(self):
        from tools import daily_window
        self.assertEqual(daily_window.SUMMARY,
                         os.path.join(ROOT, "data", "summary.csv"))

    def test_the_gap_notice_reads_the_committed_record(self):
        from tools import gap_notice
        self.assertEqual(gap_notice.DATA, os.path.join(ROOT, "data"))


class TestDailyRelayWiringIsBound(unittest.TestCase):
    """The relay wiring is bound by lint, not only by prose: every
    post-Decide step carries a decision gate, the sleep runs on the sleep
    prefix, the recheck sets and raises ``ROW_EXISTS``, and the failure alarm
    keeps ``failure()``.

    The properties the earlier steps already bound stay in their own classes:
    the checkout's ``ref: main`` in TestDailyCheckoutReadsTheHeadOfMain, the
    Collect's ``TREMOR_ROW_DATE`` and the two commit messages in
    TestRowDateIsBoundToTheDecision. This class covers the rest of the wiring,
    so a step cannot be rewired without a lint failure."""

    _DECIDE = "Decide whether this attempt can reach the target"
    _SLEEP = "Sleep until the 22:30Z sample target"
    _RECHECK = "Recheck the published row after the sleep"
    _ALARM = "Raise the alarm on failure"
    _SUMMARY = "Record the attempt summary"
    _EXIT_GATE = "steps.window.outputs.decision != 'exit'"
    _SLEEP_GATE = "startsWith(steps.window.outputs.decision, 'sleep:')"
    _WRITES = (
        "Collect today's readings",
        "Commit the day",
        "Derive levels and drifts, render charts, commit",
        "Audit that today's row replays",
        "Audit the committed record",
        "Audit that the dashboard renders",
        "Notice a counted sample-hour refusal",
    )

    def _steps(self):
        return _named_step_blocks(support.read_text(_path("daily.yml")))

    def test_every_post_decide_step_carries_a_decision_gate(self):
        steps = self._steps()
        names = list(steps)
        self.assertIn(self._DECIDE, names)
        post_decide = names[names.index(self._DECIDE) + 1:]
        self.assertIn(self._ALARM, post_decide,
                      "daily.yml's failure alarm must follow the Decide step")
        for name in post_decide:
            if name in (self._ALARM, self._SUMMARY):
                continue
            with self.subTest(step=name):
                block = steps[name]
                self.assertTrue(
                    self._EXIT_GATE in block or self._SLEEP_GATE in block,
                    f"`{name}` runs after the Decide step and must carry the "
                    "decision gate, or an exit attempt runs it for nothing")

    def test_every_step_that_can_write_or_collect_carries_the_decision_gate(self):
        steps = self._steps()
        for name in self._WRITES + (self._RECHECK,):
            with self.subTest(step=name):
                self.assertIn(name, steps, f"daily.yml has no `{name}` step")
                self.assertIn(
                    self._EXIT_GATE, steps[name],
                    "a step that can write or collect must run only on an "
                    "attempt that decided to collect")

    def test_the_sleep_uses_the_sleep_prefix(self):
        block = self._steps()[self._SLEEP]
        self.assertRegex(
            block,
            r"(?m)^\s+if:\s*startsWith\(steps\.window\.outputs\.decision, "
            r"'sleep:'\)\s*$",
            "the Sleep must run only on a sleep decision, never on a collect "
            "or an exit")

    def test_the_recheck_carries_row_exists(self):
        block = self._steps()[self._RECHECK]
        self.assertIn('echo "ROW_EXISTS=0" >> "$GITHUB_ENV"', block,
                      "the recheck must default the guard before it decides")
        self.assertIn('echo "ROW_EXISTS=1" >> "$GITHUB_ENV"', block,
                      "a row published during the sleep must raise the guard")
        self.assertNotIn("env.ROW_EXISTS", block,
                         "the recheck is what raises the guard; gating it on "
                         "the guard would skip the step that raises it")

    def test_the_failure_alarm_keeps_failure(self):
        block = self._steps()[self._ALARM]
        self.assertRegex(block, r"(?m)^\s+if:\s*failure\(\)",
                         "the alarm must fire on any failed step")
        self.assertIn(self._EXIT_GATE, block,
                      "an exit attempt installs nothing, so it has no failure "
                      "worth an alarm")

    def test_the_attempt_summary_is_read_only_and_always_runs(self):
        steps = self._steps()
        self.assertIn(self._SUMMARY, steps)
        block = steps[self._SUMMARY]
        self.assertRegex(block, r"(?m)^\s+if:\s*always\(\)\s*$",
                         "the summary must record every attempt, including exits")
        self.assertEqual(block.count('>> "$GITHUB_STEP_SUMMARY"'), 1)
        for needle in ("event=", "decision=", "row=", "recheck=", "committed=",
                       "ROW_EXISTS:-0", "ROW_COMMITTED:-0"):
            with self.subTest(needle=needle):
                self.assertIn(needle, block)
        # Read-only: no git/gh/network calls and no writes outside the summary.
        for banned in ("git ", "gh ", "curl", "python "):
            with self.subTest(banned=banned):
                self.assertNotIn(banned, block)
        self.assertNotIn(">", block.replace('>> "$GITHUB_STEP_SUMMARY"', "", 1))

    def test_it_shows_upcoming_pending_reviews(self):
        steps = self._steps()
        name = "Show upcoming pending reviews"
        self.assertIn(name, steps)
        block = steps[name]
        self.assertIn("python tools/pending.py --upcoming", block)
        self.assertIn("$GITHUB_STEP_SUMMARY", block)
        self.assertIn("always()", block)
        self.assertIn("continue-on-error: true", block)
        names = list(steps)
        self.assertLess(names.index("Audit the committed record"),
                        names.index(name),
                        "the summary follows the committed-record audit")


class TestDailyStepOrderIsGateCommitAudit(unittest.TestCase):
    """daily.yml must run the pre-collect gate, THEN commit the day, THEN
    audit the committed record — verified AFTER committing, never before
    (see daily.yml's own "VERIFY AFTER COMMITTING, NEVER BEFORE" comment): a
    gate failure aborts before any row is written, but an audit failure must
    never be able to cost the day."""

    def test_gate_precedes_commit_precedes_audits(self):
        steps = support.workflow_run_steps(_path("daily.yml"))

        def first(msg, predicate):
            found = next((i for i, s in enumerate(steps) if predicate(s)), None)
            if found is None:
                self.fail(msg)
            return found

        # The pre-collect gate — plain `unittest discover tests`, not the
        # audit_*.py suite that reuses the same "unittest discover tests"
        # words with a `-p` filter appended.
        gate = first("no pre-collect gate step (`unittest discover tests`) found",
                     lambda s: "unittest discover tests" in s and "-p" not in s)
        commit = first("no commit step (`ci_push.sh`) found",
                       lambda s: "ci_push.sh" in s)
        replay = first("no replay --check audit step found",
                       lambda s: "replay.py --check" in s)
        audit = first("no audit_*.py audit step found",
                      lambda s: 'discover tests -p "audit_*.py"' in s)
        render = first("no render-smoke audit step found",
                       lambda s: "render_smoke.js" in s)

        self.assertLess(gate, commit, "the gate must run before the first commit")
        self.assertLess(commit, replay, "the commit must run before the replay audit")
        self.assertLess(commit, audit, "the commit must run before the audit_*.py suite")
        self.assertLess(commit, render, "the commit must run before the render-smoke audit")


class TestFailureAlarmBodyMatchesTheStepOrder(unittest.TestCase):
    """The failure alarm fires from ANY failed step, including the audits that
    run AFTER the day is committed (see daily.yml's own "VERIFY AFTER
    COMMITTING, NEVER BEFORE" comment). So its body may not claim that a failed
    run wrote no row: a run that falls over in a derive tool or an audit has
    already pushed the day. The body must say which failures cost the day and
    which do not, and must keep the schedule-expiry sentence, which is true
    either way. Pinned through ``_named_step_shell`` so the assertion reads the
    shell the workflow actually runs, not a comment beside it."""

    _STEP = "Raise the alarm on failure"

    def _alarm_block(self):
        block = _named_step_shell(support.read_text(_path("daily.yml")),
                                  self._STEP)
        if block is None:
            self.fail(f"daily.yml has no `{self._STEP}` run block")
        return block

    def _alarm_body(self):
        """The alarm block with runs of whitespace collapsed, so a sentence
        wrapped across YAML lines compares as one string."""
        return " ".join(self._alarm_block().split())

    def test_body_says_a_pre_commit_failure_costs_the_day(self):
        self.assertIn(
            "A run that fails before the commit step leaves the day unrecorded.",
            self._alarm_body())

    def test_body_says_a_post_commit_failure_does_not_cost_the_day(self):
        self.assertIn(
            "run that fails after it has already pushed the day has not lost the day",
            self._alarm_body())

    def test_body_keeps_the_schedule_expiry_sentence(self):
        self.assertIn(
            "The schedule itself expires after 60 days without a commit.",
            self._alarm_body())

    def test_body_no_longer_claims_a_failed_run_writes_no_row(self):
        body = self._alarm_body()
        self.assertNotIn("The instrument writes no row for a failed run", body)
        self.assertNotIn("writes no row for a failed run", body)

    def test_body_adds_no_command_substitution_or_backtick(self):
        block = self._alarm_block()
        self.assertNotIn("`", block)
        # The two substitutions the body already had, and no third: an issue
        # body is prose, so anything it interpolates must be able to fail
        # silently inside a shell double-quoted string.
        self.assertIn("$(date -u +%F)", block)
        self.assertEqual(block.count("$("), 2)

    def test_alarm_title_distinguishes_a_post_commit_failure(self):
        block = self._alarm_block()
        self.assertIn('TITLE="tremor: post-commit check is failing"', block)
        self.assertIn('TITLE="tremor: the daily collection is failing"', block)
        self.assertIn('"$ROW_COMMITTED" = "1"', block)
        self.assertNotIn('"$ROW_EXISTS" = "1"', block)

    def test_the_commit_step_sets_the_committed_flag(self):
        block = _named_step_shell(support.read_text(_path("daily.yml")),
                                  "Commit the day")
        if block is None:
            self.fail("daily.yml has no `Commit the day` run block")
        self.assertIn('echo "ROW_COMMITTED=1" >> "$GITHUB_ENV"', block)


class TestCiHasTheGateLintSplit(unittest.TestCase):
    """ci.yml's ``gate`` job reproduces the daily pre-collect gate's
    environment (installs requirements.txt); its ``lint`` job installs
    nothing at all — a coding-convention scan must never depend on whether a
    dependency happens to install on the runner (see ci.yml's own lint-job
    comment)."""

    def _job(self, name):
        """The one job block named `name` in ci.yml; fails loudly when absent."""
        block = _job_block(support.read_text(_path("ci.yml")), name)
        if block is None:
            self.fail(f"ci.yml has no `{name}` job")
        return block

    def test_gate_job_installs_requirements(self):
        self.assertIn("pip install -r requirements.txt", self._job("gate"))

    def test_lint_job_installs_nothing(self):
        self.assertNotIn("pip install", self._job("lint"))


class TestCiHasTheRatchJob(unittest.TestCase):
    """ratch runs in its own pinned job, never in the lint tier or daily gate."""

    def _job(self, name):
        block = _job_block(support.read_text(_path("ci.yml")), name)
        if block is None:
            self.fail(f"ci.yml has no `{name}` job")
        return block

    def test_ratch_job_is_pinned_and_full_history(self):
        block = self._job("ratch")
        self.assertIn('python-version: "3.12"', block)
        self.assertIn("fetch-depth: 0", block)
        self.assertIn("pip install ratch==0.4.1", block)
        self.assertIn("python -m ratch check --compact --require-checks", block)
        self.assertIn("python -m ratch check --rules-from", block)
        self.assertIn("--only gate-integrity --only exemption-growth --require-checks", block)
        self.assertIn("python -m ratch check --rules-from \"$BASE\" --compact", block)

    def test_ratch_is_not_in_the_gate_or_lint_jobs(self):
        for name in ("gate", "lint"):
            with self.subTest(job=name):
                self.assertNotIn("ratch", self._job(name))


class TestRequirementsFileMatchesEachWorkflowsTier(unittest.TestCase):
    """daily.yml and intraday.yml — the schedules that run every day — must
    install only the pinned runtime deps (requirements.txt), never the dev
    extras those never need; calibration.yml is the one workflow that needs
    the dev extras (numpy/scipy) and must install requirements-dev.txt. This
    checks WHICH file gets installed, not that file's contents, so a later
    addition to requirements.txt itself does not affect it."""

    _EXPECTED = {
        "daily.yml": "requirements.txt",
        "intraday.yml": "requirements.txt",
        "calibration.yml": "requirements-dev.txt",
    }

    def test_each_workflow_installs_its_mapped_requirements_file(self):
        for name, req_file in self._EXPECTED.items():
            with self.subTest(workflow=name):
                text = support.read_text(_path(name))
                self.assertIn(f"pip install -r {req_file}", text)
                if req_file == "requirements.txt":
                    # Guard the runtime-only tier: it must not sneak in the
                    # dev extras just because "requirements.txt" is also a
                    # substring-adjacent prefix of "requirements-dev.txt".
                    self.assertNotIn("requirements-dev.txt", text)


_GH_STUB = """#!/bin/sh
# Record the operation the workflow asked for and emulate the list outcomes
# the tests need. Nothing here talks to GitHub.
if [ "$1" = "issue" ] && [ "$2" = "list" ]; then
  echo "list $*" >> "$GH_LOG"
  case "$*" in
    *"tremor: daily row in:title"*)
      if [ "$GH_OPEN_LIST_FAILS" = "1" ]; then exit 1; fi
      printf '%s' "$GH_OPEN_LIST" ;;
    *)
      if [ "$GH_LIST_FAILS" = "1" ]; then exit 1; fi
      printf '%s' "$GH_LIST_OUT" ;;
  esac
elif [ "$1" = "issue" ] && [ "$2" = "create" ]; then
  echo "create $4" >> "$GH_LOG"
elif [ "$1" = "issue" ] && [ "$2" = "comment" ]; then
  echo "comment $3" >> "$GH_LOG"
elif [ "$1" = "issue" ] && [ "$2" = "close" ]; then
  echo "close $3" >> "$GH_LOG"
  if [ "$GH_CLOSE_FAILS" = "1" ]; then exit 1; fi
fi
exit 0
"""


class TestGapNoticeWorkflow(unittest.TestCase):
    """gap.yml is a monitor: it reads data/, opens issues, writes nothing.

    A workflow-file defect in this monitor must not abort a collection day, so
    its shape is bound in the lint tier (the module docstring's gate/lint
    split) rather than in tests/test_gap_notice.py. The scan step's own shell
    is extracted and run against stub ``python3`` and ``gh`` executables, so
    the per-date issue path and the failure path are bound by behaviour, not
    by string assertions alone."""

    PATH = _path("gap.yml")
    STEP = "Scan the previous seven China days"
    TOOL = "python3 tools/gap_notice.py"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = self._tmp.name
        self.bin = os.path.join(self.tmp, "bin")
        os.makedirs(self.bin)
        self.log_path = os.path.join(self.tmp, "gh.log")

    def _text(self):
        return support.read_text(self.PATH)

    def _stub(self, name, body):
        path = os.path.join(self.bin, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(body)
        os.chmod(path, 0o700)

    def _run(self, findings, list_output="", list_fails=False,
             open_list="", open_list_fails=False, statuses="",
             close_fails=False):
        """Run the scan step with stub tools; return (proc, gh operations)."""
        script = _named_step_shell(self._text(), self.STEP)
        if script is None:
            self.fail(f"gap.yml has no `{self.STEP}` run block")
        self._stub("python3", "#!/bin/sh\nif [ \"$2\" = \"--all\" ]; then\n"
                    "  printf '%s' \"$STATUSES\"\nelse\n"
                    "  printf '%s' \"$FINDINGS\"\nfi\n")
        self._stub("gh", _GH_STUB)
        env = dict(os.environ)
        env.update({
            "PATH": self.bin + os.pathsep + env.get("PATH", ""),
            "FINDINGS": findings,
            "STATUSES": statuses,
            "GH_LOG": self.log_path,
            "GH_LIST_OUT": list_output,
            "GH_LIST_FAILS": "1" if list_fails else "",
            "GH_OPEN_LIST": open_list,
            "GH_OPEN_LIST_FAILS": "1" if open_list_fails else "",
            "GH_CLOSE_FAILS": "1" if close_fails else "",
            "GITHUB_SERVER_URL": "https://github.example",
            "GITHUB_REPOSITORY": "owner/repo",
            "GITHUB_RUN_ID": "7",
            "GH_TOKEN": "unused",
        })
        proc = subprocess.run(["bash", "-e", "-c", script], cwd=self.tmp,
                              env=env, capture_output=True, text=True)
        log = []
        if os.path.exists(self.log_path):
            with open(self.log_path, encoding="utf-8") as handle:
                log = handle.read().splitlines()
        return proc, log

    def test_the_schedule_runs_after_the_china_date_rollover(self):
        self.assertIn('- cron: "30 16 * * *"', self._text())
        self.assertEqual(support.cron_hours(self.PATH), [16])

    def test_it_reads_main_and_holds_issue_permissions(self):
        text = self._text()
        self.assertIn("ref: main", text)
        self.assertIn("contents: read", text)
        self.assertIn("issues: write", text)
        self.assertIn("group: tremor-gap", text)

    def test_it_runs_the_stdlib_tool_on_python3(self):
        steps = support.workflow_run_steps(self.PATH)
        self.assertTrue(any(self.TOOL in step for step in steps),
                        "gap.yml must run the notice tool on python3")

    def test_it_never_writes_the_record(self):
        text = self._text()
        for command in ("ci_push.sh", "git add", "git commit", "git push"):
            with self.subTest(command=command):
                self.assertNotIn(command, text)

    def test_it_records_the_sample_hour_report(self):
        steps = _named_step_blocks(self._text())
        self.assertIn("Record the sample-hour report", steps)
        block = steps["Record the sample-hour report"]
        self.assertIn("python3 tools/on_time_report.py", block)
        self.assertIn("$GITHUB_STEP_SUMMARY", block)
        self.assertIn("if: always()", block)
        self.assertIn("continue-on-error: true", block)

    def test_a_clean_week_files_nothing(self):
        proc, log = self._run("")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual([line for line in log if not line.startswith("list ")],
                         [])
        self.assertTrue(any("tremor: daily row in:title" in line
                            for line in log),
                        "the cleanup pass must still list open gap issues")
        self.assertIn("no gap", proc.stdout)

    def test_each_finding_opens_one_date_titled_issue(self):
        proc, log = self._run("2026-11-24 missing\n2026-11-26 dark")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lists = [line for line in log
                 if line.startswith("list ") and "--state all" in line]
        creates = [line for line in log if line.startswith("create ")]
        self.assertEqual(len(lists), 2)
        self.assertEqual(creates, [
            "create tremor: daily row 2026-11-24",
            "create tremor: daily row 2026-11-26",
        ])
        self.assertIn("--search tremor: daily row 2026-11-24 in:title",
                      lists[0])
        self.assertIn("--search tremor: daily row 2026-11-26 in:title",
                      lists[1])

    def test_an_existing_date_issue_is_appended_to(self):
        proc, log = self._run("2026-11-26 dark", list_output="42 OPEN")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lists = [line for line in log
                 if line.startswith("list ") and "--state all" in line]
        comments = [line for line in log if line.startswith("comment ")]
        self.assertEqual(len(lists), 1)
        self.assertIn("--search tremor: daily row 2026-11-26 in:title",
                      lists[0])
        self.assertEqual(comments, ["comment 42"])

    def test_a_closed_date_issue_is_not_reopened_or_commented(self):
        proc, log = self._run("2026-11-26 dark", list_output="42 CLOSED")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual([line for line in log if line.startswith("create ")],
                         [])
        self.assertEqual([line for line in log if line.startswith("comment ")],
                         [])

    def test_a_list_failure_fails_the_step(self):
        proc, log = self._run("2026-11-26 dark", list_fails=True)
        self.assertEqual(proc.returncode, 1)
        self.assertTrue(any(line.startswith("list ") for line in log))
        self.assertNotIn("create", "".join(log))

    def test_cleanup_closes_old_or_clean_issues_only(self):
        statuses = "2026-11-24 dark\n2026-11-25 clean\n"
        open_list = ("9\ttremor: daily row 2026-11-24\n"
                     "10\ttremor: daily row 2026-11-23\n"
                     "11\ttremor: weekly summary 2026-11-23\n")
        proc, log = self._run("", statuses=statuses, open_list=open_list)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        closes = [line for line in log if line.startswith("close ")]
        self.assertEqual(closes, ["close 10"])

    def test_cleanup_keeps_a_current_finding(self):
        statuses = "2026-11-26 dark\n"
        open_list = "42\ttremor: daily row 2026-11-26\n"
        proc, log = self._run("", statuses=statuses, open_list=open_list)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual([line for line in log if line.startswith("close ")],
                         [])

    def test_cleanup_close_failure_is_a_warning(self):
        statuses = "2026-11-26 clean\n"
        open_list = "42\ttremor: daily row 2026-11-26\n"
        proc, log = self._run("", statuses=statuses, open_list=open_list,
                              close_fails=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual([line for line in log if line.startswith("close ")],
                         ["close 42"])
        self.assertIn("could not close issue 42", proc.stdout)

    def test_cleanup_list_failure_fails_the_step(self):
        proc, log = self._run("", open_list_fails=True)
        self.assertEqual(proc.returncode, 1)

    def test_the_loop_is_heredoc_fed_not_piped(self):
        block = _named_step_blocks(self._text())[self.STEP]
        self.assertIn("done <<EOF", block,
                      "a heredoc keeps the loop in the main shell, so a "
                      "failed gh call can still fail the step")
        self.assertNotRegex(block, r"\|\s*while\s+read",
                            "a pipe would run the issue loop in a subshell")


class TestIntradayDispatchesTheDailyRelay(unittest.TestCase):
    """The 20Z intraday tick asks the daily relay for a near-target attempt.

    GitHub's schedule drops or delays runs by hours; the intraday ticks are
    the scheduled samples closest to 22:30Z. The dispatch fires in a
    17:00–23:15Z window when today's row is absent and no daily run is
    already active; a dispatch failure must not fail the side-sample."""

    PATH = _path("intraday.yml")
    STEP = "Ask the daily relay for a near-target attempt"
    ROW_DATE = "2026-12-08"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = self._tmp.name
        self.bin = os.path.join(self.tmp, "bin")
        os.makedirs(self.bin)
        self.log_path = os.path.join(self.tmp, "gh.log")
        os.makedirs(os.path.join(self.tmp, "data"))

    def _text(self):
        return support.read_text(self.PATH)

    def _stub(self, name, body):
        path = os.path.join(self.bin, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(body)
        os.chmod(path, 0o700)

    def _run(self, hhmm, row_present, gh_fails=False):
        script = _named_step_shell(self._text(), self.STEP)
        if script is None:
            self.fail(f"intraday.yml has no `{self.STEP}` run block")
        self._stub("date", "#!/bin/sh\nif [ \"$1\" = \"-u\" ]; then\n"
                    "  printf '%s' \"$STUB_HHMM\"\nelse\n"
                    "  printf '%s' \"$STUB_DATE\"\nfi\n")
        if os.path.exists(self.log_path):
            os.remove(self.log_path)
        self._stub("gh", "#!/bin/sh\necho \"$*\" >> \"$GH_LOG\"\n"
                   "if [ \"$GH_FAILS\" = \"1\" ]; then exit 1; fi\n"
                   "exit 0\n")
        summary = os.path.join(self.tmp, "data", "summary.csv")
        with open(summary, "w", encoding="utf-8") as handle:
            handle.write("date,trembling_count\n")
            if row_present:
                handle.write(f"{self.ROW_DATE},0\n")
        env = dict(os.environ)
        env.update({
            "PATH": self.bin + os.pathsep + env.get("PATH", ""),
            "STUB_HHMM": hhmm,
            "STUB_DATE": self.ROW_DATE,
            "GH_LOG": self.log_path,
            "GH_FAILS": "1" if gh_fails else "",
            "GH_TOKEN": "unused",
            "GH_REPO": "owner/repo",
        })
        proc = subprocess.run(["bash", "-e", "-c", script], cwd=self.tmp,
                              env=env, capture_output=True, text=True)
        log = []
        if os.path.exists(self.log_path):
            with open(self.log_path, encoding="utf-8") as handle:
                log = handle.read().splitlines()
        return proc, log

    def test_intraday_can_dispatch(self):
        self.assertIn("actions: write", self._text())

    def test_the_checkout_reads_main(self):
        block = _uses_step_block(self._text(), "actions/checkout@v6")
        if block is None:
            self.fail("intraday.yml has no actions/checkout@v6 step")
        self.assertRegex(block, r"(?m)^\s+ref:\s*main\s*$")

    def test_the_step_is_before_the_sampler_and_uses_the_shared_guard(self):
        steps = _named_step_blocks(self._text())
        self.assertIn(self.STEP, steps)
        names = list(steps)
        self.assertLess(names.index(self.STEP),
                        names.index("Sample the snapshot lines"))
        block = steps[self.STEP]
        for needle in ("continue-on-error: true", "GH_TOKEN:",
                       "gh workflow run daily.yml --ref main",
                       "date -u +%H%M", "1700", "2315",
                       "TZ=Asia/Shanghai date +%F", "data/summary.csv"):
            with self.subTest(needle=needle):
                self.assertIn(needle, block)

    def test_inside_the_window_it_dispatches_when_the_row_is_absent(self):
        proc, log = self._run("2000", row_present=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(log, ["workflow run daily.yml --ref main"])

    def test_inside_the_window_it_skips_a_published_row(self):
        proc, log = self._run("2000", row_present=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(log, [])

    def test_the_window_edges_dispatch(self):
        for hhmm in ("1700", "2315"):
            with self.subTest(hhmm=hhmm):
                proc, log = self._run(hhmm, row_present=False)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(log, ["workflow run daily.yml --ref main"])

    def test_outside_the_window_it_does_nothing(self):
        for hhmm in ("0800", "1659", "2316"):
            with self.subTest(hhmm=hhmm):
                proc, log = self._run(hhmm, row_present=False)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(log, [])

    def test_a_dispatch_failure_does_not_fail_the_step(self):
        proc, log = self._run("2000", row_present=False, gh_fails=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(log, ["workflow run daily.yml --ref main"])
        self.assertIn("dispatch failed", proc.stdout)


if __name__ == "__main__":
    unittest.main()
