"""Tests for the saved sleep history. Every sample here is made up."""

# Test names say what each test checks.
# pylint: disable=missing-function-docstring

from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
import zipfile
from datetime import datetime
from pathlib import Path
from unittest import mock

import early_bedtime as bedtime
import import_health
import sleep_store

NOW = datetime(2026, 10, 25, 9, 0, tzinfo=import_health.ZONE)


def record(value: str, start: str, end: str, kind: str = import_health.SLEEP_TYPE) -> str:
    return (
        f'<Record type="{kind}" value="{import_health.VALUE_PREFIX}{value}" '
        f'startDate="{start}" endDate="{end}"><MetadataEntry key="k" value="v"/></Record>'
    )


def export(*records: str) -> bytes:
    body = "".join(records)
    return (
        '<?xml version="1.0"?><!DOCTYPE HealthData [<!ELEMENT HealthData ANY>]>'
        f"<HealthData>{body}</HealthData>"
    ).encode()


def hours(*records: str) -> dict[str, float]:
    stream = io.BytesIO(export(*records))
    return import_health.nightly_hours(import_health.read_samples(stream), NOW)


class ImportTests(unittest.TestCase):
    """Apple Health export to nightly totals."""

    def test_nights_are_keyed_by_the_morning(self):
        found = hours(
            record("AsleepCore", "2026-10-20 23:00:00 -0700", "2026-10-21 03:00:00 -0700"),
            record("AsleepREM", "2026-10-21 03:00:00 -0700", "2026-10-21 06:30:00 -0700"),
            record("InBed", "2026-10-20 22:00:00 -0700", "2026-10-21 08:00:00 -0700"),
            record("AsleepDeep", "2026-10-22 00:30:00 -0700", "2026-10-22 05:30:00 -0700"),
        )
        self.assertEqual(found, {"2026-10-21": 7.5, "2026-10-22": 5.0})

    def test_other_records_and_afternoon_naps_are_ignored(self):
        found = hours(
            record("x", "2026-10-21 01:00:00 -0700", "2026-10-21 02:00:00 -0700", "HeartRate"),
            record("AsleepCore", "2026-10-21 14:00:00 -0700", "2026-10-21 15:00:00 -0700"),
        )
        self.assertEqual(found, {})

    def test_clock_change_night_counts_real_hours(self):
        now = datetime(2026, 11, 3, tzinfo=import_health.ZONE)
        row = record("AsleepCore", "2026-10-31 23:00:00 -0700", "2026-11-01 06:00:00 -0800")
        samples = import_health.read_samples(io.BytesIO(export(row)))
        self.assertEqual(import_health.nightly_hours(samples, now), {"2026-11-01": 8.0})

    def test_night_in_progress_is_left_for_the_noon_check(self):
        row = record("AsleepCore", "2026-10-25 01:00:00 -0700", "2026-10-25 08:00:00 -0700")
        self.assertEqual(hours(row), {})

    def test_reads_the_zip_without_unpacking(self):
        row = record("AsleepCore", "2026-10-21 00:00:00 -0700", "2026-10-21 06:00:00 -0700")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "export.zip"
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("apple_health_export/export.xml", export(row))
            self.assertEqual(import_health.load_export(path, NOW), {"2026-10-21": 6.0})
            self.assertEqual([p.name for p in Path(folder).iterdir()], ["export.zip"])


class CheckHistoryTests(unittest.TestCase):
    """The noon check saves a dated night."""

    def run_check(self, slept, *, dry_run=False, connect=None, holidays=()):
        nights = mock.Mock()
        connect = connect or mock.Mock(return_value=nights)
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(bedtime, "_cabinet"),
            mock.patch.object(bedtime, "load_state", return_value=bedtime.State()),
            mock.patch.object(bedtime, "load_holidays", return_value=holidays),
            mock.patch.object(bedtime, "save_state") as save_state,
            mock.patch.object(bedtime, "_today", return_value="2026-10-21"),
            mock.patch.object(sleep_store, "connect", connect),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = bedtime.cmd_check(slept, dry_run)
        return code, nights, save_state, err.getvalue()

    def test_saves_the_night_under_today(self):
        code, nights, _, _ = self.run_check(7.5)
        self.assertEqual(code, 0)
        query, doc = nights.replace_one.call_args.args
        self.assertEqual(query, {"_id": "2026-10-21"})
        self.assertEqual((doc["hours"], doc["source"]), (7.5, "check"))
        self.assertTrue(nights.replace_one.call_args.kwargs["upsert"])

    def test_no_samples_and_dry_runs_save_nothing(self):
        for slept, dry_run in ((None, False), (7.5, True)):
            _, nights, _, _ = self.run_check(slept, dry_run=dry_run)
            nights.replace_one.assert_not_called()

    def test_unreadable_holidays_still_save_the_night(self):
        _, nights, _, _ = self.run_check(7.5, holidays=None)
        nights.replace_one.assert_called_once()

    def test_mongo_failure_does_not_stop_the_bedtime_check(self):
        down = mock.Mock(side_effect=RuntimeError("down"))
        code, _, save_state, err = self.run_check(7.5, connect=down)
        self.assertEqual(code, 0)
        save_state.assert_called_once()
        self.assertIn("sleep history not saved", err)


if __name__ == "__main__":
    unittest.main()
