"""Tests for the step totals and their shortcut. Every number here is made up."""

# Test names say what each test checks.
# pylint: disable=missing-function-docstring

import contextlib
import io
import unittest
from unittest import mock

import shortcut
import steps


class ParseTests(unittest.TestCase):
    """Lists from the phone to daily totals."""

    def test_reads_dates_and_formatted_counts(self):
        text = "DATES\n2030-05-01\n2030-05-02T00:00:00-07:00\nVALUES\n1,234 count\n5000.6\n"
        self.assertEqual(steps.parse(text), {"2030-05-01": 1234, "2030-05-02": 5001})

    def test_input_that_would_be_wrong_is_rejected(self):
        for text in (
            "DATES\n2030-05-01\nVALUES\n",
            "DATES\n2030-05-01\n2030-05-01\nVALUES\n10\n20\n",
            "DATES\n2030-05-01\nVALUES\nmany\n",
            "DATES\nyesterday\nVALUES\n10\n",
        ):
            with self.subTest(text=text), self.assertRaises(ValueError):
                steps.parse(text)

    def test_partial_days_are_left_out(self):
        days = {"2030-05-01": 1, "2030-05-02": 2, "2030-05-03": 3}
        self.assertEqual(steps.complete_days(days, "2030-05-03"), {"2030-05-02": 2})
        self.assertEqual(steps.complete_days({}, "2030-05-03"), {})

    def test_failure_is_shown_on_the_phone(self):
        out = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO("DATES\n2030-05-01\nVALUES\n")):
            with contextlib.redirect_stdout(out):
                self.assertEqual(steps.main(), 0)
        self.assertIn("Steps not saved", out.getvalue())


class ShortcutTests(unittest.TestCase):
    """The generated plist."""

    def test_finds_steps_by_day_and_sends_both_lists(self):
        find, ssh, _ = (
            action["WFWorkflowActionParameters"]
            for action in shortcut.workflow()["WFWorkflowActions"]
        )
        self.assertEqual(find["WFHKSampleFilteringGroupBy"], "Day")
        kind, start = find["WFContentItemFilter"]["Value"]["WFActionParameterFilterTemplates"]
        self.assertEqual(kind["Values"]["Enumeration"]["Value"], "Steps")
        self.assertEqual(start["Values"]["Number"], 15)
        text = ssh["WFSSHScript"]["Value"]
        for where in text["attachmentsByRange"]:
            self.assertEqual(text["string"][int(where[1:].split(",")[0])], "\ufffc")
        self.assertIn("steps/steps.py", text["string"])

    def test_sleep_shortcut_is_not_changed(self):
        shortcut.workflow()
        rows = shortcut.builder._health_filter()  # pylint: disable=protected-access
        kind = rows["Value"]["WFActionParameterFilterTemplates"][0]
        self.assertEqual(kind["Values"]["Enumeration"]["Value"], "Sleep")


if __name__ == "__main__":
    unittest.main()
