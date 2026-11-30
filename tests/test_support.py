"""Dynamic behavior of tests/support.py: workflow-file parsing (cron_hours,
workflow_run_steps) and the stub_attr context manager's restore guarantee.
support.py's stdlib-only REQUIREMENT — the property that keeps it importable
by every gate test before a single row is collected — is a source scan, not
a property of running code, and is checked separately in
tests/lint_support_stdlib.py."""
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import support  # noqa: E402  (ROOT set above)


class TestWorkflowParsing(unittest.TestCase):
    def test_cron_hours_reads_the_daily_relay(self):
        hours = support.cron_hours(os.path.join(ROOT, ".github/workflows/daily.yml"))
        self.assertEqual(hours, [3, 5, 7, 9, 11, 13, 15, 17, 18])

    def test_cron_hours_reads_the_intraday_samples(self):
        hours = support.cron_hours(os.path.join(ROOT, ".github/workflows/intraday.yml"))
        self.assertEqual(hours, [2, 8, 14, 20])

    def test_cron_hours_reads_the_whole_hour_field(self):
        """A comma list yields every hour, in order, not just the first.

        The parser is a regex the pre-collect gate imports, so this pins the
        field it must match: a schedule whose hours were truncated to the first
        one would make the daily relay look like a single attempt.
        """
        text = (
            "on:\n"
            "  schedule:\n"
            "    - cron: \"7 3,5,7,9,11,13,15,17,18 * * *\"\n"
            "    - cron: '0 6 * * 1'\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "workflow.yml")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text)
            self.assertEqual(
                support.cron_hours(path),
                [3, 5, 7, 9, 11, 13, 15, 17, 18, 6])

    def test_run_steps_include_the_sleep_block(self):
        steps = support.workflow_run_steps(os.path.join(ROOT, ".github/workflows/daily.yml"))
        self.assertTrue(any("22:30:00" in s for s in steps))


class _Namespace:
    x = 0


class TestStubAttr(unittest.TestCase):
    def test_restores_the_original_value(self):
        ns = _Namespace()
        ns.x = 1
        with support.stub_attr(ns, "x", 2):
            self.assertEqual(ns.x, 2)
        self.assertEqual(ns.x, 1)

    def test_restores_even_when_the_block_raises(self):
        ns = _Namespace()
        ns.x = 1
        with (self.assertRaises(ValueError),
              support.stub_attr(ns, "x", 2)):
            raise ValueError("boom")
        self.assertEqual(ns.x, 1)


if __name__ == "__main__":
    unittest.main()
