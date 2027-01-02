"""Tests for recording the newest Borg archive (TJW-505)."""

# pylint: disable=missing-class-docstring,missing-function-docstring

import unittest
from unittest import mock

import service_check


class RecordBorgArchiveTests(unittest.TestCase):
    def record(self, archives):
        cab = mock.Mock()
        with mock.patch.object(service_check, "list_borg_archives", return_value=archives):
            service_check.record_last_borg_archive(cab)
        return cab

    def test_newest_archive_is_saved(self):
        cab = self.record(["cloud-2026-12-31T03:05:48", "cloud-2027-01-01T03:05:48"])
        cab.put.assert_called_once_with(
            "quality", "cloud", "borg_last_archive", "cloud-2027-01-01T03:05:48"
        )

    def test_failure_keeps_old_record_and_logs_error(self):
        for archives in (None, []):
            with self.subTest(archives=archives):
                cab = self.record(archives)
                cab.put.assert_not_called()
                self.assertEqual(cab.log.call_args.kwargs["level"], "error")


if __name__ == "__main__":
    unittest.main()
