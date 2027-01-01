#!/usr/bin/env python3
"""Save daily step totals from Apple Health to MongoDB.

The Daily Steps shortcut sends one row per day on stdin, as a DATES list and a
VALUES list. Totals go to database ``steps``, collection ``days``, on Cabinet's
MongoDB server. Nothing is written to this repo.
"""

from __future__ import annotations

import re
import sys
from datetime import date, datetime, timezone

HEADERS = ("DATES", "VALUES")


def parse(text: str) -> dict[str, int]:
    """Steps by ISO date. Raises ValueError for input that would give wrong totals."""
    lists: dict[str, list[str]] = {header: [] for header in HEADERS}
    current = None
    for line in text.splitlines():
        item = line.strip()
        if item in lists:
            current = item
        elif item and current:
            lists[current].append(item)
    dates, values = (lists[header] for header in HEADERS)
    if len(dates) != len(values):
        raise ValueError(f"got {len(dates)} dates and {len(values)} values")
    days: dict[str, int] = {}
    for raw_date, raw_value in zip(dates, values):
        day = date.fromisoformat(raw_date[:10]).isoformat()
        number = re.match(r"\d+(\.\d+)?", raw_value.replace(",", ""))
        if number is None:
            raise ValueError("a step count is not a number")
        if day in days:
            # Separate phone and Watch samples would count the same steps twice.
            raise ValueError("steps are not grouped by day")
        days[day] = round(float(number.group()))
    return days


def complete_days(days: dict[str, int], today: str) -> dict[str, int]:
    """Leave out today and the oldest day sent, which are only part of a day."""
    if not days:
        return {}
    oldest = min(days)
    return {day: count for day, count in days.items() if oldest < day < today}


def connect():
    """The ``days`` collection on Cabinet's MongoDB server."""
    # pylint: disable=import-outside-toplevel  # lazy: tests skip Cabinet and Mongo
    from cabinet import Cabinet
    from pymongo import MongoClient

    uri = (getattr(Cabinet(), "mongodb_connection_string", None) or "").strip()
    if not uri:
        raise RuntimeError("Cabinet has no mongodb_connection_string")
    return MongoClient(uri, serverSelectionTimeoutMS=5000)["steps"]["days"]


def save(collection, days: dict[str, int]) -> None:
    """Store each day. Sending a day again replaces it."""
    now = datetime.now(timezone.utc)
    for day, count in days.items():
        collection.replace_one(
            {"_id": day}, {"_id": day, "steps": count, "updated_at": now}, upsert=True
        )


def main() -> int:
    """Read stdin and print one line for the phone's notification."""
    if sys.stdin.isatty():
        print("Send DATES and VALUES lists on stdin.", file=sys.stderr)
        return 2
    try:
        days = complete_days(parse(sys.stdin.read()), date.today().isoformat())
        if days:
            save(connect(), days)
    except Exception as exc:  # pylint: disable=broad-exception-caught  # shown on the phone
        # stdout and exit 0, so the notification shows the problem
        print(f"Steps not saved: {exc}")
        return 0
    print(f"Saved {len(days)} days of steps." if days else "No full days of steps found.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
