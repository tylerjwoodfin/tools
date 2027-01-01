#!/usr/bin/env python3
"""Backfill the sleep history from an Apple Health export.

    python3 import_health.py ~/export.zip --dry-run
    python3 import_health.py ~/export.zip

On the iPhone: Health, profile picture, Export All Health Data. The zip is read
in place and never unpacked. Only sleep records are used, and only a date and an
hour total per night are saved. Keep the export out of this repo.
"""

from __future__ import annotations

import argparse
import sys
import zipfile
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import IO, Iterator
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

import sleep_store
from early_bedtime import Sample, night_window, sleep_hours

ZONE = ZoneInfo("America/Los_Angeles")
SLEEP_TYPE = "HKCategoryTypeIdentifierSleepAnalysis"
VALUE_PREFIX = "HKCategoryValueSleepAnalysis"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S %z"


def read_samples(stream: IO[bytes]) -> Iterator[Sample]:
    """Yield sleep samples. Exports can be gigabytes, so parsed rows are dropped."""
    root = None
    for event, element in ElementTree.iterparse(stream, events=("start", "end")):
        if event == "start":
            root = element if root is None else root
            continue
        if element.tag == "Record" and element.get("type") == SLEEP_TYPE:
            start = datetime.strptime(element.get("startDate", ""), DATE_FORMAT)
            end = datetime.strptime(element.get("endDate", ""), DATE_FORMAT)
            if end > start:
                value = element.get("value", "").removeprefix(VALUE_PREFIX)
                yield Sample(value, start, end)
        if element.tag in ("Record", "Workout", "ActivitySummary", "Correlation"):
            root.clear()


def nightly_hours(samples: Iterator[Sample], now: datetime) -> dict[str, float]:
    """Hours per night, by the date it ended. A night still in progress is left out."""
    by_night: dict[date, list[Sample]] = defaultdict(list)
    for sample in samples:
        day = sample.start.astimezone(ZONE).date()
        last = sample.end.astimezone(ZONE).date() + timedelta(days=1)
        while day <= last:
            by_night[day].append(sample)
            day += timedelta(days=1)
    nights: dict[str, float] = {}
    for day, rows in sorted(by_night.items()):
        noon = datetime(day.year, day.month, day.day, 12, tzinfo=ZONE)
        if night_window(noon)[1] > now:
            continue
        hours = sleep_hours(rows, noon)
        if hours is not None:
            nights[day.isoformat()] = hours
    return nights


def load_export(path: Path, now: datetime) -> dict[str, float]:
    """Nightly hours from ``export.zip`` or ``export.xml``."""
    if not zipfile.is_zipfile(path):
        with path.open("rb") as stream:
            return nightly_hours(read_samples(stream), now)
    with zipfile.ZipFile(path) as archive:
        names = [n for n in archive.namelist() if n.rsplit("/", 1)[-1] == "export.xml"]
        if not names:
            raise ValueError("no export.xml in the zip")
        with archive.open(names[0]) as stream:
            return nightly_hours(read_samples(stream), now)


def main(argv: list[str] | None = None) -> int:
    """CLI entry. Prints a count and date range, not the hours."""
    parser = argparse.ArgumentParser(description="Import sleep from Apple Health")
    parser.add_argument("export", type=Path, help="export.zip or export.xml")
    parser.add_argument("--dry-run", action="store_true", help="Count nights only")
    args = parser.parse_args(argv)
    try:
        nights = load_export(args.export, datetime.now(ZONE))
    except (OSError, ValueError, ElementTree.ParseError, zipfile.BadZipFile) as exc:
        print(f"Could not read the export: {exc}", file=sys.stderr)
        return 1
    if not nights:
        print("No sleep found in the export.")
        return 1
    print(f"{len(nights)} nights, {min(nights)} to {max(nights)}")
    if args.dry_run:
        return 0
    collection = sleep_store.connect()
    for night, hours in nights.items():
        sleep_store.save_night(collection, night, hours, "export")
    print("Saved.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
