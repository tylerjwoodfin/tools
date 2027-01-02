"""Tests for dailystatus Personal Metrics (TJW-316)."""

# pylint: disable=missing-class-docstring,missing-function-docstring

import datetime
import subprocess
import unittest
from unittest import mock

from scorecard import (
    ScorecardRow,
    _issue_level,
    build_scorecard_rows,
    check_borg,
    check_pihole,
    check_spotify,
    check_warnings_summary,
    collect_log_issues,
    parse_borg_archive_name,
    parse_quality_updated_at,
    parse_spotify_last_success,
    prioritize_issues_errors_first,
    rainbow_host_from_borg_path,
    render_issues_html,
    render_scorecard_html,
)


class ParseHelpersTests(unittest.TestCase):
    def test_parse_borg_archive_name(self):
        dt = parse_borg_archive_name("cloud-2026-08-10T03:05:37")
        self.assertEqual(dt, datetime.datetime(2026, 8, 10, 3, 5, 37))
        self.assertIsNone(parse_borg_archive_name("not-an-archive"))

    def test_parse_quality_updated_at(self):
        dt = parse_quality_updated_at("2026-08-10 19:00:02 PDT")
        self.assertEqual(dt, datetime.datetime(2026, 8, 10, 19, 0, 2))
        self.assertIsNone(parse_quality_updated_at(None))
        self.assertIsNone(parse_quality_updated_at("bogus"))

    def test_parse_spotify_last_success(self):
        dt = parse_spotify_last_success("2026-08-10 19:20")
        self.assertEqual(dt, datetime.datetime(2026, 8, 10, 19, 20))
        self.assertIsNone(parse_spotify_last_success("nope"))

    def test_rainbow_host_from_borg_path(self):
        self.assertEqual(
            rainbow_host_from_borg_path(
                "ssh://user@203.0.113.10:22/~/backups/repo"
            ),
            "203.0.113.10",
        )
        self.assertIsNone(rainbow_host_from_borg_path("/local/path"))


class CollectLogIssuesTests(unittest.TestCase):
    def test_prefers_loki_when_configured(self):
        cab = mock.Mock()
        cab.logging_loki_url = "http://loki.example:3100"
        cab.log_query_issues_loki.return_value = ["ERROR line"]
        lines, source = collect_log_issues(cab)
        self.assertEqual(source, "loki")
        self.assertEqual(lines, ["ERROR line"])
        cab.log_query_issues.assert_not_called()

    def test_falls_back_to_local_when_loki_fails(self):
        cab = mock.Mock()
        cab.logging_loki_url = "http://loki.example:3100"
        cab.log_query_issues_loki.side_effect = OSError("down")
        cab.log_query_issues.return_value = ["WARN local"]
        lines, source = collect_log_issues(cab)
        self.assertEqual(source, "local")
        self.assertEqual(lines, ["WARN local"])
        # configured URL + localhost retry
        self.assertGreaterEqual(cab.log_query_issues_loki.call_count, 2)

    def test_unavailable_when_both_fail(self):
        cab = mock.Mock()
        cab.logging_loki_url = ""
        cab.log_query_issues.side_effect = RuntimeError("boom")
        lines, source = collect_log_issues(cab)
        self.assertEqual(source, "unavailable")
        self.assertEqual(lines, [])


class CheckHelpersTests(unittest.TestCase):
    def test_check_spotify_fresh(self):
        now = datetime.datetime(2026, 8, 10, 20, 0)
        cab = mock.Mock()
        cab.get.return_value = {
            "last_success": "2026-08-10 19:20",
            "total_tracks": 6709,
            "average_year": 2009.366515837104,
        }
        row = check_spotify(cab, now)
        self.assertEqual(row.status, "ok")
        self.assertEqual(
            row.detail,
            "Checked 40m ago; 6709 songs; avg year 2009.366515837104.",
        )

    def test_check_spotify_stale(self):
        now = datetime.datetime(2026, 8, 12, 20, 0)
        cab = mock.Mock()
        cab.get.return_value = {
            "last_success": "2026-08-10 19:20",
            "total_tracks": 6709,
            "average_year": 2009.3,
        }
        row = check_spotify(cab, now)
        self.assertEqual(row.status, "error")
        self.assertIn("Checked", row.detail)
        self.assertIn("6709 songs", row.detail)
        self.assertIn("avg year 2009.3", row.detail)

    def test_check_spotify_missing(self):
        cab = mock.Mock()
        cab.get.return_value = {}
        row = check_spotify(cab, datetime.datetime(2026, 8, 10, 20, 0))
        self.assertEqual(row.status, "unknown")
        self.assertIn("song count unknown", row.detail)
        self.assertIn("avg year unknown", row.detail)

    def test_check_pihole_ok(self):
        def run(cmd):
            if cmd[:2] == ["docker", "ps"]:
                return 0, "pihole Up 2 weeks (healthy)", ""
            if "status" in cmd:
                return 0, "  [✓] Pi-hole blocking is enabled", ""
            return 1, "", "nope"

        row = check_pihole(run_command=run)
        self.assertEqual(row.status, "ok")
        self.assertIn("blocking enabled", row.detail)

    def test_check_pihole_docker_missing(self):
        row = check_pihole(run_command=lambda _cmd: (127, "", "missing"))
        self.assertEqual(row.status, "unknown")

    def test_check_pihole_timeout_is_not_called_missing(self):
        with mock.patch(
            "scorecard.subprocess.run", side_effect=subprocess.TimeoutExpired("docker", 60)
        ) as run:
            row = check_pihole()
        self.assertEqual(row.status, "unknown")
        self.assertIn("did not respond in time", row.detail)
        self.assertGreater(run.call_args.kwargs["timeout"], 55)

    def check_borg_with(self, *, recorded, repo_is_here, archives=None):
        cab = mock.Mock()
        cab.get.side_effect = lambda *keys: {
            ("keys", "borg", "repo"): "/backups/repo",
            ("quality", "cloud", "borg_last_archive"): recorded,
        }.get(keys)
        with (
            mock.patch("scorecard.list_borg_archives", return_value=archives),
            mock.patch("scorecard._recent_borg_error_files", return_value=[]),
            mock.patch("scorecard.os.path.isdir", return_value=repo_is_here),
        ):
            return check_borg(cab, datetime.datetime(2027, 1, 1, 19, 30))

    def test_check_borg_uses_archive_recorded_by_cloud(self):
        row = self.check_borg_with(recorded="cloud-2027-01-01T03:05:48", repo_is_here=False)
        self.assertEqual(row.status, "ok")
        self.assertIn("16h ago", row.detail)

    def test_check_borg_flags_old_record(self):
        row = self.check_borg_with(recorded="cloud-2026-12-28T03:05:48", repo_is_here=False)
        self.assertEqual(row.status, "error")

    def test_check_borg_failure_on_repo_host_is_not_hidden(self):
        row = self.check_borg_with(recorded="cloud-2027-01-01T03:05:48", repo_is_here=True)
        self.assertEqual(row.status, "unknown")

    def test_check_borg_without_any_data(self):
        row = self.check_borg_with(recorded=None, repo_is_here=False)
        self.assertEqual(row.status, "unknown")

    def test_warnings_summary(self):
        row = check_warnings_summary(
            ["2026 WARNING foo", "2026 ERROR bar"], "loki"
        )
        self.assertEqual(row.status, "error")
        self.assertIn("1 error", row.detail)
        self.assertIn("(source: loki)", row.detail)

    def test_warnings_summary_ignores_error_substring_in_path(self):
        line = (
            "2026-08-22 03:06:33,304 — WARNING -> bin/cabinet:8@cloud -> "
            "Full Borg transcript: /home/tyler/.cabinet/log/borg-errors/"
            "borg-warning-20260822-030633.log"
        )
        row = check_warnings_summary([line], "loki")
        self.assertEqual(row.status, "warn")
        self.assertIn("0 error", row.detail)
        self.assertIn("1 warning", row.detail)
        self.assertEqual(_issue_level(line), "warning")


class RenderTests(unittest.TestCase):
    def test_render_scorecard_html(self):
        html = render_scorecard_html(
            [ScorecardRow("Borg backups", "ok", "last success today")]
        )
        self.assertIn("Personal Metrics", html)
        self.assertIn("Borg backups", html)
        self.assertIn("OK", html.upper())

    def test_render_issues_html_empty(self):
        html = render_issues_html([], "loki")
        self.assertIn("None detected", html)
        self.assertIn("Errors / Warnings", html)

    def test_render_issues_html_escapes(self):
        html = render_issues_html(["ERROR <script>alert(1)</script>"], "local")
        self.assertIn("&lt;script&gt;", html)
        self.assertNotIn("<script>", html)

    def test_render_issues_links_loki_source(self):
        html = render_issues_html(["WARNING something"], "loki")
        self.assertIn("(source:", html)
        self.assertIn("https://grafana.tyler.cloud/explore", html)
        self.assertIn(">loki</a>", html)

    def test_render_issues_local_source_not_linked(self):
        html = render_issues_html(["WARNING something"], "local")
        self.assertIn("(source: local)", html)
        self.assertNotIn("<a href=", html)

    def test_render_issues_errors_before_warnings(self):
        html = render_issues_html(
            ["WARNING first", "ERROR second", "CRITICAL third", "WARNING fourth"],
            "local",
        )
        error_pos = html.find("ERROR second")
        critical_pos = html.find("CRITICAL third")
        warn_first = html.find("WARNING first")
        warn_fourth = html.find("WARNING fourth")
        self.assertLess(critical_pos, error_pos)
        self.assertLess(error_pos, warn_first)
        self.assertLess(warn_first, warn_fourth)

    def test_prioritize_keeps_latest_errors_when_over_limit(self):
        lines = [f"WARNING w{i}" for i in range(30)] + [
            "ERROR old",
            "ERROR new",
        ]
        shown = prioritize_issues_errors_first(lines, limit=5)
        self.assertEqual(shown[:2], ["ERROR old", "ERROR new"])
        self.assertTrue(all("WARNING" in line for line in shown[2:]))
        self.assertEqual(shown[-1], "WARNING w29")
        self.assertEqual(len(shown), 5)

    def test_render_issues_uses_cabinet_level_not_message(self):
        warning = (
            "2026-08-22 03:06:33,304 — WARNING -> bin/cabinet:8@cloud -> "
            "Full Borg transcript: /home/tyler/.cabinet/log/borg-errors/"
            "borg-warning-20260822-030633.log"
        )
        html = render_issues_html([warning], "local")
        self.assertIn(">warning</td>", html)
        self.assertNotIn(">error</td>", html)


class BuildScorecardTests(unittest.TestCase):
    def test_build_does_not_crash_on_missing_data(self):
        cab = mock.Mock()
        cab.get.side_effect = lambda *args, **kwargs: None
        cab.logging_loki_url = ""
        cab.log_query_issues.return_value = []

        with mock.patch("scorecard.list_borg_archives", return_value=None):
            with mock.patch(
                "scorecard.check_pihole",
                return_value=ScorecardRow(
                    "Pi-hole", "unknown", "unknown / not configured"
                ),
            ):
                with mock.patch("scorecard.ping_host", return_value=False):
                    rows, issues, source = build_scorecard_rows(
                        cab,
                        now=datetime.datetime(2026, 8, 10, 20, 0),
                        quality_data={},
                    )

        self.assertTrue(rows)
        self.assertEqual(source, "local")
        self.assertEqual(issues, [])
        labels = {row.check for row in rows}
        self.assertNotIn("Cloud drift", labels)
        self.assertNotIn("Rainbow drift", labels)
        self.assertNotIn("SSL expiry", labels)
        for row in rows:
            self.assertIn(row.status, {"ok", "warn", "error", "unknown"})
            self.assertIsInstance(row.detail, str)


class CasualWeatherTests(unittest.TestCase):
    def test_format_casual_tomorrow_weather(self):
        # Import from main without running CLI
        import main as dailystatus_main  # pylint: disable=import-outside-toplevel

        line = dailystatus_main.format_casual_tomorrow_weather(
            {
                "tomorrow_high": 73,
                "tomorrow_conditions": "Partly Cloudy",
            }
        )
        self.assertEqual(line, "73° and partly cloudy tomorrow")

    def test_format_casual_missing(self):
        import main as dailystatus_main  # pylint: disable=import-outside-toplevel

        self.assertIsNone(dailystatus_main.format_casual_tomorrow_weather({}))


class AnalyzeLogsTests(unittest.TestCase):
    def test_does_not_treat_borg_errors_path_as_error(self):
        import main as dailystatus_main  # pylint: disable=import-outside-toplevel

        line = (
            "2026-08-22 03:06:33,304 — WARNING -> bin/cabinet:8@cloud -> "
            "Full Borg transcript: /home/tyler/.cabinet/log/borg-errors/"
            "borg-warning-20260822-030633.log"
        )
        _, is_warnings, is_errors, only_food = dailystatus_main.analyze_logs(
            "", issue_lines=[line], issue_source="loki"
        )
        self.assertTrue(is_warnings)
        self.assertFalse(is_errors)
        self.assertFalse(only_food)


if __name__ == "__main__":
    unittest.main()
