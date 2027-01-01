#!/usr/bin/env python3
"""Build the Daily Steps shortcut, with the builder the bedtime shortcuts use.

Run it on a Mac to get a signed file that Shortcuts can import. See README.md.
"""

from __future__ import annotations

import copy
import plistlib
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent / "bedtime"))

# pylint: disable=wrong-import-position,protected-access,import-error
import shortcuts as builder  # noqa: E402

PATH = ROOT / "Daily Steps.shortcut"
SCRIPT = '/usr/bin/python3 "$HOME/git/tools/steps/steps.py"'
DAYS_SENT = 15
SSH = "4B1C0A11-4480-4E11-9C10-00000000000D"


def _filter() -> dict:
    """The sleep filter, pointed at steps over the last two weeks."""
    steps = copy.deepcopy(builder._health_filter())
    kind, start = steps["Value"]["WFActionParameterFilterTemplates"]
    kind["Values"]["Enumeration"]["Value"] = "Steps"
    start["Values"]["Number"] = DAYS_SENT
    return steps


def _script() -> dict:
    iso_date = {
        "Type": "WFDateFormatVariableAggrandizement",
        "WFDateFormatStyle": "ISO 8601",
        "WFISO8601IncludeTime": False,
    }
    body = SCRIPT + " <<'DAILY_STEPS_END'\n"
    attachments = {}
    for header, token in (
        ("DATES", builder._property("Start Date", iso_date)),
        ("VALUES", builder._property("Value")),
    ):
        body += header + "\n"
        attachments[f"{{{len(body)}, 1}}"] = token
        body += builder.MARKER + "\n"
    return builder._text(body + "DAILY_STEPS_END\n", attachments)


def workflow() -> dict:
    """Find steps grouped by day, send them to cloud, show the reply."""
    reply = {"OutputUUID": SSH, "OutputName": "Shell Script Result", "Type": "ActionOutput"}
    return builder._workflow(
        "Daily Steps",
        [
            builder._action(
                "is.workflow.actions.filter.health.quantity",
                UUID=builder.FIND,
                WFContentItemFilter=_filter(),
                # Health merges phone and Watch steps only when it groups them.
                WFHKSampleFilteringGroupBy="Day",
                WFHKSampleFilteringUnit="count",
            ),
            builder._ssh(SSH, _script()),
            builder._action(
                "is.workflow.actions.notification",
                WFNotificationActionTitle="Daily Steps",
                WFNotificationActionBody=builder._text(builder.MARKER, {"{0, 1}": reply}),
            ),
        ],
    )


def main() -> None:
    """Write the shortcut, and sign it on a Mac."""
    with PATH.open("wb") as handle:
        plistlib.dump(workflow(), handle)
    print(PATH)
    if sys.platform == "darwin" and shutil.which("shortcuts"):
        builder.sign_file(PATH)
        return
    print("Unsigned, so Shortcuts will not import it. Run this on the Mac.", file=sys.stderr)


if __name__ == "__main__":
    main()
