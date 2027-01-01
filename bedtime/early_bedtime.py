#!/usr/bin/env python3
"""Early bedtime when last night's sleep was under 7 hours.

At noon, an iPhone shortcut reads Apple Health and calls ``check``. When the
asleep time from 6pm yesterday through noon is under 7 hours, this sends a
RemindMail named Early Bedtime and arms the evening. Bedtime is 10pm, or 11pm
when tomorrow is a Saturday, Sunday, or in ``cabinet -g holidays``. ``apply``
runs from cron at 8:30pm and 10:30pm: Cherry sends a reminder at 8:30pm, and
the Pi-hole afternoon list blocks an hour before its regular cron (8:30pm
instead of 9:30pm, or 10:30pm instead of 11:30pm before a day off).

No sleep samples means the watch did not report a night, so the protocol stays
off. ``check`` also saves each night to MongoDB (see ``sleep_store.py``).
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from pathlib import Path

THRESHOLD_HOURS = 7.0
WINDOW_HOURS = 18
BLOCK_MODE = "afternoon"
REMIND_TITLE = "Early Bedtime"
WEEKDAY_BEDTIME = 22
DAY_OFF_BEDTIME = 23
# Early block, an hour before the regular downtime cron for that night.
BLOCK_AT = {WEEKDAY_BEDTIME: (20, 30), DAY_OFF_BEDTIME: (22, 30)}
REGULAR_BLOCK_AT = {WEEKDAY_BEDTIME: (21, 30), DAY_OFF_BEDTIME: (23, 30)}
# The cron that allows the afternoon list again (4:02am, or 4:05am on weekends).
MORNING_ALLOW_HOUR = 4
DOWNTIME = Path(__file__).resolve().parent.parent / "pihole" / "downtime.py"

ASLEEP_KEYS = {
    "asleep",
    "asleepunspecified",
    "asleepcore",
    "asleepdeep",
    "asleeprem",
    "core",
    "deep",
    "rem",
}
STAGE_KEYS = {"core", "deep", "rem", "asleepcore", "asleepdeep", "asleeprem"}
LIST_HEADERS = ("VALUES", "STARTS", "ENDS")


@dataclass(frozen=True)
class Sample:
    """One Apple Health sleep row: value and start/end."""

    value: str
    start: datetime
    end: datetime


@dataclass(frozen=True)
class State:
    """Cabinet ``bedtime`` fields. Empty strings mean unset."""

    early_date: str = ""
    reminded: str = ""
    blocked: str = ""
    cherry: str = ""
    sleep_hours: str = ""


@dataclass(frozen=True)
class CheckPlan:
    """What ``check`` should store, and whether to send RemindMail."""

    outcome: str
    state: State
    send_remind: bool
    hours: float | None


@dataclass(frozen=True)
class ApplyPlan:
    """What an ``apply`` run should do now."""

    block: bool
    cherry: bool


def kind(value: str) -> str:
    """Map a Health sleep value onto asleep, inbed, awake, or other."""
    key = re.sub(r"[^a-z]", "", value.casefold())
    if key.startswith("awake"):
        return "awake"
    if "inbed" in key:
        return "inbed"
    if key in ASLEEP_KEYS or key.startswith("asleep"):
        return "asleep"
    return "other"


def parse_dt(raw: str, tz) -> datetime | None:
    """Parse an ISO timestamp. Naive values use ``tz``."""
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=tz)
    return parsed


def parse_samples(text: str, tz) -> list[Sample]:
    """Parse ``value<TAB>start<TAB>end`` lines. Bad lines are skipped."""
    samples: list[Sample] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split("\t")
        if len(parts) != 3:
            continue
        start = parse_dt(parts[1], tz)
        end = parse_dt(parts[2], tz)
        if start is None or end is None or end <= start:
            continue
        samples.append(Sample(parts[0].strip(), start, end))
    return samples


def parse_lists(text: str, tz) -> list[Sample]:
    """Parse the shortcut's three parallel lists of values, starts, and ends.

    Raises ValueError for input that would give a wrong total.
    """
    lists: dict[str, list[str]] = {header: [] for header in LIST_HEADERS}
    current = None
    for line in text.splitlines():
        item = line.strip()
        if item in lists:
            current = item
        elif item and current:
            lists[current].append(item)
    values, starts, ends = (lists[header] for header in LIST_HEADERS)
    if not len(values) == len(starts) == len(ends):
        raise ValueError(
            f"got {len(values)} values, {len(starts)} starts, {len(ends)} ends"
        )
    samples: list[Sample] = []
    for value, raw_start, raw_end in zip(values, starts, ends):
        start, end = parse_dt(raw_start, tz), parse_dt(raw_end, tz)
        if start is None or end is None or "T" not in raw_start or "T" not in raw_end:
            raise ValueError(f"expected a date and time, got {raw_start!r}, {raw_end!r}")
        if end > start:
            samples.append(Sample(value, start, end))
    return samples


def night_window(now: datetime) -> tuple[datetime, datetime]:
    """Yesterday 6pm through today noon, in ``now``'s timezone."""
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    local = now.astimezone(now.tzinfo)
    end = local.replace(hour=12, minute=0, second=0, microsecond=0)
    return end - timedelta(hours=WINDOW_HOURS), end


def _clip(
    start: datetime, end: datetime, window_start: datetime, window_end: datetime
) -> tuple[datetime, datetime] | None:
    clipped_start = max(start, window_start)
    clipped_end = min(end, window_end)
    if clipped_end <= clipped_start:
        return None
    return clipped_start, clipped_end


def _union(intervals: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    if not intervals:
        return []
    ordered = sorted(intervals)
    merged: list[list[datetime]] = [[ordered[0][0], ordered[0][1]]]
    for start, end in ordered[1:]:
        if start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return [(start, end) for start, end in merged]


def _subtract(
    base: list[tuple[datetime, datetime]], cuts: list[tuple[datetime, datetime]]
) -> list[tuple[datetime, datetime]]:
    remaining: list[tuple[datetime, datetime]] = []
    cut_list = _union(cuts)
    for start, end in _union(base):
        cursor = start
        for cut_start, cut_end in cut_list:
            if cut_end <= cursor:
                continue
            if cut_start >= end:
                break
            if cut_start > cursor:
                remaining.append((cursor, min(cut_start, end)))
            cursor = max(cursor, cut_end)
            if cursor >= end:
                break
        if cursor < end:
            remaining.append((cursor, end))
    return remaining


def _hours(intervals: list[tuple[datetime, datetime]]) -> float:
    seconds = sum((end - start).total_seconds() for start, end in intervals)
    return seconds / 3600


def sleep_hours(samples: list[Sample], now: datetime) -> float | None:
    """Hours asleep in the previous-night window.

    Like the Watch's Time Asleep, Core + Deep + REM wins over a plain Asleep
    from another source. Overlaps are unioned so nothing double-counts.
    With no stages, time asleep is in-bed minus awake. None means no samples
    landed in the window.
    """
    window_start, window_end = night_window(now)
    stages: list[tuple[datetime, datetime]] = []
    asleep: list[tuple[datetime, datetime]] = []
    inbed: list[tuple[datetime, datetime]] = []
    awake: list[tuple[datetime, datetime]] = []
    for sample in samples:
        interval = _clip(sample.start, sample.end, window_start, window_end)
        if interval is None:
            continue
        group = kind(sample.value)
        if group == "asleep":
            asleep.append(interval)
            if re.sub(r"[^a-z]", "", sample.value.casefold()) in STAGE_KEYS:
                stages.append(interval)
        elif group == "inbed":
            inbed.append(interval)
        elif group == "awake":
            awake.append(interval)
    if stages:
        return _hours(_union(stages))
    if asleep:
        return _hours(_union(asleep))
    if inbed:
        return _hours(_subtract(inbed, awake))
    if awake:
        return 0.0
    return None


def plan_check(
    state: State,
    today: str,
    hours: float | None,
    holidays: list[str] | None,
) -> CheckPlan:
    """Decide the noon outcome. ``holidays`` None means the list could not be read."""
    if holidays is None:
        return CheckPlan("holiday-unknown", state, False, hours)
    if hours is None:
        return CheckPlan("no-data", state, False, None)

    stored = replace(state, sleep_hours=f"{hours:.2f}")
    if hours < THRESHOLD_HOURS:
        send = state.reminded != today
        armed = replace(stored, early_date=today, reminded=today if send else state.reminded)
        return CheckPlan("early", armed, send, hours)

    disarmed = stored
    if state.early_date == today:
        disarmed = replace(stored, early_date="", blocked="", cherry="")
    return CheckPlan("normal", disarmed, False, hours)


def state_before_remind(previous: State, plan: CheckPlan) -> State:
    """State to store before the email attempt, so a failed send can retry."""
    if plan.send_remind:
        return replace(plan.state, reminded=previous.reminded)
    return plan.state


def plan_apply(
    state: State, today: str, holidays: list[str] | None, due: bool = True
) -> ApplyPlan:
    """Evening actions. ``due`` is False before tonight's block time.

    An unreadable holiday list does nothing.
    """
    if holidays is None or state.early_date != today:
        return ApplyPlan(False, False)
    return ApplyPlan(due and state.blocked != today, state.cherry != today)


def bedtime_hour(today: str, holidays: list[str]) -> int:
    """11pm before a day off (Saturday, Sunday, or a holiday), else 10pm."""
    tomorrow = date.fromisoformat(today) + timedelta(days=1)
    if tomorrow.weekday() >= 5 or tomorrow.isoformat() in holidays:
        return DAY_OFF_BEDTIME
    return WEEKDAY_BEDTIME


def clock(hour: int, minute: int = 0) -> str:
    """``22`` -> ``10pm``; ``(22, 30)`` -> ``10:30pm``."""
    shown = f"{hour - 12}:{minute:02d}" if minute else f"{hour - 12}"
    return f"{shown}pm"


def block_due(hour: int, now: datetime) -> bool:
    """True once ``now`` reaches the early block time for a ``hour`` bedtime."""
    return (now.hour, now.minute) >= BLOCK_AT[hour]


def cherry_message(hour: int) -> str:
    """The 8:30pm Telegram nudge."""
    if BLOCK_AT[hour] <= (20, 30):
        pihole = "Pi-hole is blocking now."
    else:
        pihole = f"Pi-hole blocks at {clock(*BLOCK_AT[hour])}."
    return (
        f"Early bedtime tonight. {pihole} "
        f"Start winding down so you can be in bed by {clock(hour)}."
    )


def format_duration(hours: float) -> str:
    """``6h 12m``. Rounds down, so 6.999 hours never reads as 7h."""
    whole, minutes = divmod(int(hours * 60 + 1e-6), 60)
    return f"{whole}h {minutes}m"


def check_message(plan: CheckPlan, hour: int = WEEKDAY_BEDTIME) -> str:
    """The text the shortcut shows as a notification."""
    if plan.hours is None:
        slept = "No sleep found for last night"
    else:
        slept = f"Slept {format_duration(plan.hours)}"
    result = {
        "early": f"Early bedtime tonight, in bed by {clock(hour)}",
        "normal": "Normal bedtime",
        "holiday-unknown": "Could not read holidays, so nothing changed",
        "no-data": "Nothing changed",
    }[plan.outcome]
    return f"{slept}. {result}."


def status_label(state: State, today: str, holidays: list[str] | None) -> str:
    """``early`` only when today is armed and the holiday list could be read."""
    if holidays is None:
        return "normal"
    if state.early_date == today:
        return "early"
    return "normal"


def distraction_locked(state: State, now: datetime, holidays: list[str] | None) -> bool:
    """True from tonight's early block time until the 4am allow cron.

    ``one-hour-of-distraction`` refuses to run while this holds. An unreadable
    holiday list falls back to the weekday block time, the earlier one.
    """
    today = now.date()
    if state.early_date == today.isoformat():
        hour = bedtime_hour(state.early_date, holidays or [])
        return block_due(hour, now)
    yesterday = (today - timedelta(days=1)).isoformat()
    return state.early_date == yesterday and now.hour < MORNING_ALLOW_HOUR


def distraction_locked_now() -> bool:
    """Read Cabinet and decide whether the distraction hour is off tonight."""
    cab = _cabinet()
    return distraction_locked(load_state(cab), _now(), load_holidays(cab))


def remind_notes(hours: float, hour: int = WEEKDAY_BEDTIME) -> str:
    """Body of the noon Early Bedtime email."""
    shown = f"{hours:.1f}"
    return (
        f"You slept {shown} hours last night, under 7.<br>"
        f"Pi-hole blocks at {clock(*BLOCK_AT[hour])} instead of "
        f"{clock(*REGULAR_BLOCK_AT[hour])}.<br>"
        f"Cherry will remind you at 8:30pm to be in bed by {clock(hour)}."
    )


def run_apply(
    state: State,
    today: str,
    holidays: list[str] | None,
    block,
    cherry,
    due: bool = True,
):
    """Run the evening side effects. ``due`` is whether the block time has come.

    Returns ``(state, label)``. ``label`` is ``skip``, ``applied``, or
    ``cherry-failed``. A Pi-hole error is raised before Cherry is messaged.
    """
    plan = plan_apply(state, today, holidays, due)
    current = state
    if plan.block:
        block()
        current = replace(current, blocked=today)
    if plan.cherry:
        try:
            cherry()
        except Exception:
            return current, "cherry-failed"
        current = replace(current, cherry=today)
    if plan.block or plan.cherry:
        return current, "applied"
    return current, "skip"


def _text_field(raw: dict, key: str) -> str:
    value = raw.get(key)
    if value is None:
        return ""
    return str(value)


def load_state(cab) -> State:
    """Read ``bedtime`` from Cabinet. A missing object is an empty state."""
    raw = cab.get("bedtime") or {}
    if not isinstance(raw, dict):
        raw = {}
    return State(
        early_date=_text_field(raw, "early_date"),
        reminded=_text_field(raw, "reminded"),
        blocked=_text_field(raw, "blocked"),
        cherry=_text_field(raw, "cherry"),
        sleep_hours=_text_field(raw, "sleep_hours"),
    )


def save_state(cab, state: State) -> None:
    """Write each bedtime field. Dates stay strings."""
    for key in ("early_date", "reminded", "blocked", "cherry", "sleep_hours"):
        cab.put("bedtime", key, value=getattr(state, key))


def load_holidays(cab) -> list[str] | None:
    """Return holiday dates, or None when Cabinet does not return a list."""
    try:
        holidays = cab.get("holidays")
    except Exception:
        return None
    if not isinstance(holidays, list):
        return None
    return [str(item) for item in holidays]


def send_early_bedtime_reminder(hours: float, hour: int) -> None:
    """Send the Early Bedtime email now, through RemindMail."""
    notes = remind_notes(hours, hour)
    # The phone's SSH session does not have ~/.local/bin on its PATH.
    local = Path.home() / ".local" / "bin" / "remind"
    remind = shutil.which("remind") or shutil.which(str(local))
    if remind:
        command = [
            remind,
            "--save",
            "--when",
            "now",
            "--title",
            REMIND_TITLE,
            "--notes",
            notes,
        ]
    else:
        command = [
            "pipx",
            "run",
            "--spec",
            "remindmail",
            "python",
            "-m",
            "remind.__main__",
            "--save",
            "--when",
            "now",
            "--title",
            REMIND_TITLE,
            "--notes",
            notes,
        ]
    subprocess.run(command, check=True)


def send_cherry(hour: int) -> None:
    """Send the 8:30pm Telegram nudge on Cherry's chat."""
    from cabinet import telegram  # pylint: disable=import-outside-toplevel  # lazy: tests skip Cabinet

    if not telegram(cherry_message(hour), is_quiet=True):
        raise RuntimeError("Cherry reminder failed")


def block_pihole() -> None:
    """Block the regular downtime list (the 9:30pm and 11:30pm cron list).

    ``--force`` skips downtime's own check, which never blocks before a holiday.
    """
    subprocess.run(
        [sys.executable, str(DOWNTIME), "block", BLOCK_MODE, "--force"],
        check=True,
    )


def _cabinet():
    from cabinet import Cabinet  # pylint: disable=import-outside-toplevel  # lazy: tests skip Cabinet

    return Cabinet()


def _today() -> str:
    return datetime.now().astimezone().date().isoformat()


def _now() -> datetime:
    return datetime.now().astimezone()


def parse_hours_arg(raw: str) -> float:
    """Parse a manual hour count. Values outside 0–24 are rejected."""
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError("hours must be a number") from exc
    if value < 0 or value > 24:
        raise ValueError("hours must be between 0 and 24")
    return value


def hours_from_text(text: str, now: datetime) -> float | None:
    """Sleep hours for sample lines, using ``now`` as the noon reference."""
    if LIST_HEADERS[0] in text.splitlines():
        samples = parse_lists(text, now.tzinfo)
    else:
        samples = parse_samples(text, now.tzinfo)
    return sleep_hours(samples, now)


def save_history(night: str, hours: float) -> None:
    """Keep the night for the habit tracker. A failure never stops the check."""
    try:
        import sleep_store  # pylint: disable=import-outside-toplevel  # only check needs Mongo

        sleep_store.save_night(sleep_store.connect(), night, hours, "check")
    except Exception as exc:  # pylint: disable=broad-exception-caught  # see docstring
        print(f"sleep history not saved: {type(exc).__name__}", file=sys.stderr)


def cmd_check(hours: float | None, dry_run: bool) -> int:
    """Arm early bedtime, or clear it when the night was long enough."""
    cab = _cabinet()
    holidays = load_holidays(cab)
    previous = load_state(cab)
    today = _today()
    plan = plan_check(previous, today, hours, holidays)
    hour = bedtime_hour(today, holidays or [])
    print(check_message(plan, hour), flush=True)
    if dry_run:
        return 0
    save_state(cab, state_before_remind(previous, plan))
    if hours is not None:
        save_history(today, hours)
    if plan.send_remind:
        if plan.hours is None:
            print("reminder skipped: no sleep hours", file=sys.stderr)
            return 1
        try:
            send_early_bedtime_reminder(plan.hours, hour)
        except (OSError, subprocess.CalledProcessError) as exc:
            print(f"reminder failed: {exc}", file=sys.stderr)
            return 1
        save_state(cab, plan.state)
    return 0


def cmd_apply(dry_run: bool) -> int:
    """Block Pi-hole and message Cherry when today is armed."""
    cab = _cabinet()
    holidays = load_holidays(cab)
    previous = load_state(cab)
    today = _today()
    hour = bedtime_hour(today, holidays or [])
    plan = plan_apply(previous, today, holidays, block_due(hour, _now()))
    if dry_run:
        print("block" if plan.block else "no-block")
        print("cherry" if plan.cherry else "no-cherry")
        return 0

    def save_block() -> None:
        nonlocal previous
        previous = replace(previous, blocked=today)
        save_state(cab, previous)

    if plan.block:
        try:
            block_pihole()
        except (OSError, subprocess.CalledProcessError) as exc:
            print(f"pihole failed: {exc}", file=sys.stderr)
            return 1
        save_block()
    if plan.cherry:
        try:
            send_cherry(hour)
        except Exception as exc:  # cabinet/telegram failures are not one type
            print(f"cherry failed: {exc}", file=sys.stderr)
            return 1
        previous = replace(previous, cherry=today)
        save_state(cab, previous)
    print("applied" if plan.block or plan.cherry else "skip")
    return 0


def cmd_status() -> int:
    """Print ``early`` or ``normal`` for the Do Not Disturb shortcut."""
    cab = _cabinet()
    print(status_label(load_state(cab), _today(), load_holidays(cab)))
    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI entry. ``check`` reads sleep samples on stdin unless ``--hours`` is set."""
    parser = argparse.ArgumentParser(description="Early bedtime protocol")
    sub = parser.add_subparsers(dest="command", required=True)

    check = sub.add_parser("check", help="Noon decision from sleep samples or --hours")
    check.add_argument("--hours", help="Skip samples and use this asleep total")
    check.add_argument("--dry-run", action="store_true")

    apply_cmd = sub.add_parser(
        "apply",
        help="Evening Pi-hole block and Cherry reminder (cron 8:30pm and 10:30pm)",
    )
    apply_cmd.add_argument("--dry-run", action="store_true")

    sub.add_parser("status", help="Print early or normal")

    args = parser.parse_args(argv)
    if args.command == "status":
        return cmd_status()
    if args.command == "apply":
        return cmd_apply(args.dry_run)

    hours: float | None
    if args.hours is not None:
        try:
            hours = parse_hours_arg(args.hours)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
    elif sys.stdin.isatty():
        print("Pass --hours or sample lines on stdin.", file=sys.stderr)
        return 2
    else:
        try:
            hours = hours_from_text(sys.stdin.read(), _now())
        except ValueError as exc:
            # stdout and exit 0, so the phone's notification shows the problem
            print(f"Sleep check failed: {exc}. Nothing changed.")
            return 0
    return cmd_check(hours, args.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
