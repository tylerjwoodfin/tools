"""Tests for foodlog 2.0 helpers and Mongo store (TJW-245)."""

# pylint: disable=missing-class-docstring,missing-function-docstring

import datetime
import json
import unittest
from unittest import mock

import health_api
import main as foodlog
from store import FoodlogStore, day_total_calories, is_submitted_value
from pymongo import MongoClient


class FoodlogHelpersTests(unittest.TestCase):
    def test_day_total_calories_normalizes_nested(self):
        entries = [
            {"food": "apple", "calories": 50},
            {"food": "weird", "calories": {"calories": 100}},
        ]
        self.assertEqual(day_total_calories(entries), 150)

    def test_is_day_submitted_bool_and_dict(self):
        self.assertFalse(is_submitted_value(None))
        self.assertTrue(is_submitted_value(True))
        self.assertTrue(is_submitted_value({"submitted": True}))
        self.assertFalse(is_submitted_value({"submitted": False}))

    def test_build_daily_grafana_event(self):
        event = foodlog.build_daily_grafana_event(
            "2026-07-20",
            [{"food": "huel", "calories": 400}],
            submitted=True,
            hostname="test-host",
        )
        self.assertEqual(event["type"], "daily")
        self.assertEqual(event["date"], "2026-07-20")
        self.assertEqual(event["total_calories"], 400)
        self.assertEqual(event["entry_count"], 1)
        self.assertTrue(event["submitted"])
        self.assertEqual(event["hostname"], "test-host")

    def test_build_loki_push_body_anchors_daily_at_noon_utc(self):
        event = {
            "type": "daily",
            "date": "2026-07-20",
            "total_calories": 100,
            "hostname": "h",
        }
        body = foodlog.build_loki_push_body(event)
        stream = body["streams"][0]
        self.assertEqual(stream["stream"]["job"], "foodlog")
        self.assertEqual(stream["stream"]["type"], "daily")
        ns = int(stream["values"][0][0])
        ts = datetime.datetime.fromtimestamp(ns / 1_000_000_000, tz=datetime.timezone.utc)
        self.assertEqual(ts, datetime.datetime(2026, 7, 20, 12, 0, tzinfo=datetime.timezone.utc))
        payload = json.loads(stream["values"][0][1])
        self.assertEqual(payload["total_calories"], 100)

    def test_day_status_shape(self):
        store = mock.Mock()
        store.get_entries.return_value = [
            {"food": "taco", "calories": 100},
            {"food": "weird", "calories": {"calories": 50}},
        ]
        store.is_day_submitted.return_value = False
        with (
            mock.patch.object(foodlog, "get_store", return_value=store),
            mock.patch.object(foodlog, "_ensure_migrated"),
        ):
            status = foodlog.day_status("2026-09-11")
        self.assertEqual(status["date"], "2026-09-11")
        self.assertEqual(status["total_calories"], 150)
        self.assertEqual(status["entry_count"], 2)
        self.assertFalse(status["submitted"])
        self.assertEqual(status["entries"][0], {"food": "taco", "calories": 100})

    def test_push_event_to_loki_noop_without_url(self):
        with mock.patch.object(foodlog, "_loki_base_url", return_value=None):
            self.assertFalse(
                foodlog.push_event_to_loki({"type": "daily", "date": "2026-07-20"})
            )

    def test_push_event_to_loki_posts(self):
        class FakeResp:
            status = 204

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with mock.patch("urllib.request.urlopen", return_value=FakeResp()) as urlopen:
            ok = foodlog.push_event_to_loki(
                {
                    "type": "daily",
                    "date": "2026-07-20",
                    "total_calories": 10,
                    "hostname": "h",
                },
                loki_url="http://loki.example:3100",
            )
        self.assertTrue(ok)
        req = urlopen.call_args[0][0]
        self.assertEqual(req.full_url, "http://loki.example:3100/loki/api/v1/push")
        self.assertEqual(req.get_method(), "POST")


class LogDayTests(unittest.TestCase):
    FRIDAY = datetime.date(2027, 1, 1)
    SATURDAY = datetime.date(2027, 1, 2)

    def setUp(self):
        self.store = mock.Mock()
        self.store.get_lookup.return_value = {}
        self.store.get_entries.return_value = []
        self.clock = self._patch("_now")
        self._patch("get_store", return_value=self.store)
        self._patch("_ensure_migrated")
        self._patch("display_daily_calories")
        self.input = self._start(mock.patch("builtins.input"))
        self._start(mock.patch("builtins.print"))
        self.stdin = self._start(mock.patch.object(foodlog.sys, "stdin"))
        self.stdout = self._start(mock.patch.object(foodlog.sys, "stdout"))
        self._patch("print_formatted_text")
        self.set_time(1)
        self.set_tty(True)

    def _start(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _patch(self, name, **kwargs):
        return self._start(mock.patch.object(foodlog, name, **kwargs))

    def set_time(self, hour, minute=0):
        self.clock.return_value = datetime.datetime(2027, 1, 2, hour, minute)

    def set_tty(self, value):
        self.stdin.isatty.return_value = value
        self.stdout.isatty.return_value = value

    def run_main(self, *args):
        with mock.patch.object(foodlog.sys, "argv", ["foodlog", *args]):
            foodlog.main()
        return [call.args[0] for call in self.store.append_entry.call_args_list]

    def test_rollover_is_at_4am(self):
        self.set_time(3, 59)
        self.assertEqual(foodlog.default_log_day(), self.FRIDAY)
        self.set_time(4)
        self.assertEqual(foodlog.default_log_day(), self.SATURDAY)

    def test_answers(self):
        for answers, expected in (
            ([""], self.FRIDAY),
            (["1"], self.FRIDAY),
            (["2"], self.SATURDAY),
            (["3", "2"], self.SATURDAY),
        ):
            with self.subTest(answers=answers):
                self.input.side_effect = answers
                self.assertEqual(foodlog.choose_log_day(), expected)

    def test_main_saves_to_chosen_day(self):
        self.input.side_effect = ["2"]
        self.assertEqual(self.run_main("taco", "100"), ["2027-01-02"])

    def test_no_question_from_4am(self):
        self.set_time(4)
        self.assertEqual(self.run_main("taco", "100"), ["2027-01-02"])
        self.input.assert_not_called()

    def test_no_question_without_terminal(self):
        self.set_tty(False)
        self.assertEqual(self.run_main("taco", "100"), ["2027-01-01"])
        self.input.assert_not_called()

    def test_multiple_foods_ask_once(self):
        self.input.side_effect = [""]
        days = self.run_main("taco", "100", "//", "tea", "5")
        self.assertEqual(days, ["2027-01-01", "2027-01-01"])
        self.input.assert_called_once()

    def test_yesterday_flag_skips_question(self):
        yesterday = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
        days = self.run_main("taco", "100", "//", "tea", "5", "--yesterday")
        self.assertEqual(days, [yesterday, yesterday])
        self.input.assert_not_called()

    def test_undo_uses_day_changed_last(self):
        docs = {
            "2027-01-01": {"entries": [{}], "updated_at": 2},
            "2027-01-02": {"entries": [{}], "updated_at": 1},
        }
        self.store.get_day.side_effect = docs.get
        self.store.pop_latest_entry.return_value = {"food": "taco", "calories": 100}
        foodlog.undo_latest_entry()
        self.store.pop_latest_entry.assert_called_with("2027-01-01")
        docs["2027-01-02"]["updated_at"] = 3
        foodlog.undo_latest_entry()
        self.store.pop_latest_entry.assert_called_with("2027-01-02")


class HealthApiTests(unittest.TestCase):
    def test_parse_day_defaults_and_rejects(self):
        yesterday = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
        self.assertEqual(health_api.parse_day(None), yesterday)
        self.assertEqual(health_api.parse_day("  "), yesterday)
        self.assertEqual(health_api.parse_day("2026-09-21"), "2026-09-21")
        with self.assertRaises(ValueError):
            health_api.parse_day("09-21-2026")
        with self.assertRaises(ValueError):
            health_api.parse_day("2026-13-40")

    def test_resolve_day_query_and_path(self):
        yesterday = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
        self.assertEqual(health_api.resolve_day("/calories", "date=2026-01-02"), "2026-01-02")
        self.assertEqual(health_api.resolve_day("/2026-01-02", ""), "2026-01-02")
        self.assertEqual(health_api.resolve_day("/calories", ""), yesterday)

    def test_calorie_total_is_day_sum_only(self):
        with mock.patch.object(
            foodlog,
            "day_status",
            return_value={
                "date": "2026-09-21",
                "entries": [{"food": "taco", "calories": 100}],
                "total_calories": 100,
                "entry_count": 1,
                "submitted": False,
            },
        ):
            payload = health_api.calorie_total("2026-09-21")
        self.assertEqual(
            payload,
            {"date": "2026-09-21", "total_calories": 100, "unit": "kcal"},
        )


class FoodlogStoreMongoTests(unittest.TestCase):
    """Integration tests against local Mongo (skips if unavailable)."""

    @classmethod
    def setUpClass(cls):
        try:
            client = MongoClient("mongodb://localhost:27017/", serverSelectionTimeoutMS=2000)
            client.admin.command("ping")
        except Exception as exc:  # pylint: disable=broad-exception-caught
            raise unittest.SkipTest(f"MongoDB not available: {exc}") from exc
        cls.client = client
        cls.db_name = "foodlog_test_tjw245"

    def setUp(self):
        self.client.drop_database(self.db_name)
        self.store = FoodlogStore(client=self.client, db_name=self.db_name)

    def tearDown(self):
        self.client.drop_database(self.db_name)

    def test_append_submit_and_totals(self):
        self.store.append_entry("2026-07-20", "Huel", 400)
        self.store.append_entry("2026-07-20", "apple", 50)
        doc = self.store.get_day("2026-07-20")
        self.assertEqual(doc["total_calories"], 450)
        self.assertEqual(doc["entry_count"], 2)
        self.assertFalse(doc["submitted"])
        self.store.mark_submitted("2026-07-20")
        self.assertTrue(self.store.is_day_submitted("2026-07-20"))

    def test_import_from_maps(self):
        n = self.store.replace_all_from_maps(
            {"2026-07-19": [{"food": "tea", "calories": 5}]},
            {"tea": {"calories": 5, "type": "healthy"}},
            {"2026-07-19": {"submitted": True, "submitted_at": "x"}},
        )
        self.assertEqual(n, 1)
        self.assertTrue(self.store.is_day_submitted("2026-07-19"))
        self.assertEqual(self.store.get_lookup()["tea"]["type"], "healthy")


if __name__ == "__main__":
    unittest.main()
