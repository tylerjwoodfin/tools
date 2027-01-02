#!/usr/bin/env python3
"""Non-interactive foodlog helper for the OpenClaw food plugin.

Keeps /food and reminder follow-ups off the main Telegram session (which is
often pinned to a local 26B model that cannot compact a large transcript).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import date
from pathlib import Path

FOODLOG_DIR = Path.home() / "git/tools/foodlog"
OPENCLAW_BIN = Path.home() / "git/tools/openclaw/openclaw-gateway"
PENDING_PATH = Path.home() / ".local/share/openclaw-food/pending"
INFER_MODEL = os.environ.get("FOOD_INFER_MODEL", "openai/gpt-5.6-sol")
INFER_TIMEOUT = int(os.environ.get("FOOD_INFER_TIMEOUT", "60"))

SIMPLE = re.compile(
    r"^\s*(?:/food\s+)?(?P<name>.+?)\s+"
    r"(?:(?:should\s+be|is|=)\s+)?"
    r"(?P<cal>\d+)\s*(?:cal(?:ories)?)?\s*$",
    re.IGNORECASE,
)
NOT_FOOD = re.compile(
    r"^\s*(?:thanks|thank you|thx|later|ok|okay|k|no|nah|nope|"
    r"already logged|n/?a|/diary(?:\s|$)|/new(?:\s|$)|/reset(?:\s|$))\s*$",
    re.IGNORECASE,
)


def _load_foodlog():
    sys.path.insert(0, str(FOODLOG_DIR))
    import main as foodlog  # pylint: disable=import-outside-toplevel

    return foodlog


def today_iso() -> str:
    """Today's local date as YYYY-MM-DD."""
    return date.today().isoformat()


def pending_is_today() -> bool:
    """True when today's food nudge is still waiting for a reply."""
    try:
        return PENDING_PATH.read_text(encoding="utf-8").strip() == today_iso()
    except OSError:
        return False


def set_pending() -> None:
    """Record that today's food nudge is waiting for a reply."""
    PENDING_PATH.parent.mkdir(parents=True, exist_ok=True)
    PENDING_PATH.write_text(today_iso() + "\n", encoding="utf-8")


def nudge_path() -> Path:
    """File holding the text of the last nudge."""
    return PENDING_PATH.with_name("nudge")


def save_nudge(message: str) -> None:
    """Save the nudge text so a quoted reply can be recognized."""
    path = nudge_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(message.strip() + "\n", encoding="utf-8")


def _squash(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip().lower()


def quotes_nudge(reply_to: str) -> bool:
    """True when a Telegram reply quotes today's food nudge."""
    try:
        nudge = _squash(nudge_path().read_text(encoding="utf-8"))
    except OSError:
        return False
    return bool(nudge) and nudge in _squash(reply_to)


def clear_pending() -> None:
    """Stop waiting for a reply to the food nudge."""
    try:
        PENDING_PATH.unlink()
    except FileNotFoundError:
        pass


def strip_food_prefix(text: str) -> str:
    """Remove a leading /food command from a message."""
    return re.sub(r"^\s*/food(?:@\S+)?\s*", "", text.strip(), flags=re.IGNORECASE).strip()


def parse_simple(text: str) -> list[dict] | None:
    """Parse a single 'name calories' message, or None if it is not one."""
    cleaned = strip_food_prefix(text)
    if not cleaned:
        return None
    match = SIMPLE.match(cleaned)
    if not match:
        return None
    name = re.sub(r"\s+", " ", match.group("name")).strip(" .,-")
    if not name or name.lower() in {"food", "log"}:
        return None
    return [{"food": name.lower(), "calories": int(match.group("cal"))}]


def looks_like_food(text: str) -> bool:
    """True when a message reads like food to log."""
    cleaned = strip_food_prefix(text)
    if not cleaned or NOT_FOOD.match(cleaned):
        return False
    if parse_simple(cleaned):
        return True
    if cleaned.lower().startswith("/food"):
        return True
    lowered = cleaned.lower()
    return bool(
        re.search(
            r"\b(i had|i ate|for (?:breakfast|lunch|dinner|snack)|calories?|cal\b)\b",
            lowered,
        )
        or re.search(r"\b\d+\s*cal", lowered)
    )


def _extract_infer_text(raw: str) -> str:
    raw = raw.strip()
    if not raw:
        return ""
    candidates: list[str] = []
    if raw.startswith("{"):
        candidates.append(raw)
    else:
        start = raw.find("{")
        if start >= 0:
            candidates.append(raw[start:])
    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict):
            continue
        outputs = data.get("outputs")
        if isinstance(outputs, list) and outputs:
            first = outputs[0]
            if isinstance(first, dict) and isinstance(first.get("text"), str):
                return first["text"].strip()
            if isinstance(first, str):
                return first.strip()
        for key in ("text", "content", "output"):
            if isinstance(data.get(key), str) and data[key].strip():
                return data[key].strip()
    return raw


def _request_auth_watch(error: str) -> None:
    """Ask the auth watch to message Cherry if this failure is an OpenAI sign-in problem."""
    lowered = error.lower()
    if "auth" not in lowered and "subscription" not in lowered:
        return
    script = Path(__file__).resolve().parents[2] / "auth-watch" / "scripts" / "auth_watch.py"
    if not script.is_file():
        return
    try:
        subprocess.run(
            [sys.executable, str(script), "tick"],
            check=False,
            capture_output=True,
            text=True,
            timeout=45,
        )
    except (OSError, subprocess.TimeoutExpired):
        return


def _state_lifecycle_busy(text: str) -> bool:
    return "owns state-lifecycle" in text


def infer_text(prompt: str, model: str | None = None) -> str:
    """Ask the given model (default INFER_MODEL) for text."""
    return _infer_once(prompt, model or INFER_MODEL)


def _infer_once(prompt: str, model: str) -> str:
    binary = str(OPENCLAW_BIN if OPENCLAW_BIN.exists() else "openclaw")
    cmd = [
        binary,
        "infer",
        "model",
        "run",
        "--local",
        "--json",
        "--thinking",
        "off",
        "--model",
        model,
        "--prompt",
        prompt,
    ]
    env = {**os.environ, "FOOD_CLI_INTERNAL": "1", "DIARY_LLM_INTERNAL": "1"}
    deadline = time.monotonic() + INFER_TIMEOUT
    delay = 0.5
    last_error = "openclaw infer failed"
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 1:
            break
        try:
            proc = subprocess.run(
                cmd,
                check=False,
                capture_output=True,
                text=True,
                timeout=remaining,
                env=env,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"openclaw infer timed out after {INFER_TIMEOUT}s") from exc
        if proc.returncode == 0:
            return _extract_infer_text(proc.stdout)
        last_error = proc.stderr.strip() or proc.stdout.strip() or "openclaw infer failed"
        if not _state_lifecycle_busy(last_error):
            raise RuntimeError(last_error)
        if time.monotonic() + delay >= deadline:
            break
        time.sleep(delay)
        delay = min(delay * 2, 5)
    raise RuntimeError(last_error)


def parse_with_llm(text: str) -> list[dict]:
    """Extract food items from free text with a model."""
    prompt = f"""Extract food log entries from this message.
Return ONLY a JSON array of objects: [{{"food": "name", "calories": 123}}]
Rules:
- Split into discrete items. Keep restaurant/brand when given.
- User-provided calorie numbers always win.
- If calories are missing, estimate a reasonable adult portion and round to the nearest 10.
- Food names lowercase.
- If the text is not food to log, return []

Message:
{text}
"""
    raw = infer_text(prompt)
    start = raw.find("[")
    end = raw.rfind("]")
    if start < 0 or end < start:
        raise RuntimeError(f"LLM did not return a JSON array: {raw[:200]}")
    data = json.loads(raw[start : end + 1])
    items = []
    for row in data:
        if not isinstance(row, dict):
            continue
        name = str(row.get("food") or "").strip().lower()
        try:
            calories = int(row.get("calories"))
        except (TypeError, ValueError):
            continue
        if name and calories >= 0:
            items.append({"food": name, "calories": calories})
    return items


def parse_items(text: str) -> list[dict]:
    """Parse food items, using a model only when the simple form fails."""
    simple = parse_simple(text)
    if simple:
        return simple
    cleaned = strip_food_prefix(text)
    if not cleaned:
        return []
    return parse_with_llm(cleaned)


def log_items(items: list[dict]) -> dict:
    """Save items to foodlog and return that day's status."""
    foodlog = _load_foodlog()
    log_day = foodlog.default_log_day()  # yesterday before 4am
    for item in items:
        foodlog.log_food(item["food"], item["calories"], log_day)
        foodlog.update_food_lookup(item["food"], item["calories"])
    status = foodlog.day_status(log_day.isoformat())
    return status


def format_logged(items: list[dict], status: dict) -> str:
    """Build the reply listing saved items and the day's total."""
    lines = [f"Logged {item['food']} ({item['calories']} cal)" for item in items]
    day = status.get("date")
    label = "Today" if day in (None, today_iso()) else day
    lines.append(f"{label}: {status.get('total_calories', 0)} cal")
    return "\n".join(lines)


def cmd_status() -> dict:
    """Return today's food log status."""
    return _load_foodlog().day_status()


def cmd_handle(text: str, *, force: bool = False, reply_to: str = "") -> dict:
    """Handle an incoming message, logging it if it is food."""
    cleaned = strip_food_prefix(text)
    if not cleaned:
        status = cmd_status()
        return {
            "ok": True,
            "action": "status",
            "status": status,
            "message": json.dumps(status, indent=2),
        }
    # A reply to some other message (a word quiz, a diary prompt) is about
    # that message, so the open nudge does not claim it.
    replying_elsewhere = bool((reply_to or "").strip()) and not quotes_nudge(reply_to)
    if NOT_FOOD.match(cleaned) and not force:
        if not replying_elsewhere:
            clear_pending()
        return {"ok": True, "action": "skip", "message": None}
    awaiting_food = pending_is_today() and not replying_elsewhere
    if not force and not looks_like_food(text) and not awaiting_food:
        return {"ok": True, "action": "not_food", "message": None}
    try:
        items = parse_items(text)
    except Exception as exc:  # noqa: BLE001
        _request_auth_watch(str(exc))
        return {"ok": False, "action": "error", "message": f"Could not parse food: {exc}"}
    if not items:
        if force:
            return {
                "ok": False,
                "action": "empty",
                "message": (
                    "I couldn't turn that into a food log. "
                    "Try `tacos 100` or a short meal list."
                ),
            }
        return {"ok": True, "action": "not_food", "message": None}
    status = log_items(items)
    if status.get("total_calories", 0) >= 1000 or status.get("submitted"):
        clear_pending()
    return {
        "ok": True,
        "action": "logged",
        "items": items,
        "status": status,
        "message": format_logged(items, status),
    }


def nudge_models() -> list[str]:
    """Local Gemma writes the 7pm nudge. OpenAI is only a backup."""
    primary = os.environ.get("FOOD_NUDGE_MODEL", "lmstudio/gemma4-26b")
    models = [primary]
    if INFER_MODEL not in models:
        models.append(INFER_MODEL)
    return models


def fallback_nudge(total: int) -> str:
    """Nudge text used when no model is available."""
    if total:
        return (
            f"You've logged {total} calories today. "
            "What else did you eat? Reply with the meal and I'll log it."
        )
    return "What did you eat today? Reply with the meal and I'll log it."


def compose_nudge(prompt: str, total: int, infer_fn=None) -> str:
    """A reminder string. Model failure still returns a nudge so the cron stays enabled."""
    if infer_fn is not None:
        try:
            message = infer_fn(prompt).strip().strip('"')
        except Exception as exc:  # noqa: BLE001
            _request_auth_watch(str(exc))
            message = ""
        if message and message.upper() != "NO_REPLY":
            return message
        return fallback_nudge(total)
    for model in nudge_models():
        try:
            message = infer_text(prompt, model=model).strip().strip('"')
        except Exception as exc:  # noqa: BLE001
            _request_auth_watch(str(exc))
            continue
        if message and message.upper() != "NO_REPLY":
            return message
    return fallback_nudge(total)


def cmd_tick(*, send: bool = True, infer_fn=None, send_fn=None, status: dict | None = None) -> dict:
    """Send the food nudge unless enough is logged or the day is submitted."""
    if status is None:
        status = _load_foodlog().day_status()
    if status.get("total_calories", 0) >= 1000 or status.get("submitted"):
        return {"ok": True, "action": "skip", "message": None}
    set_pending()
    total = int(status.get("total_calories", 0) or 0)
    prompt = f"""Write a short Telegram nudge asking Tyler to log today's food.
Facts: today has {status.get('entry_count', 0)} entries totaling {total} calories.
Rules: one or two sentences, gentle, fresh wording (never a canned phrase), no lecture.
Invite a reply with what he ate; he should not need /food.
If some calories are already logged, mention the current total in passing.
Return only the message text."""
    message = compose_nudge(prompt, total, infer_fn=infer_fn)
    save_nudge(message)
    if send:
        if send_fn is None:
            from cabinet import (  # pylint: disable=import-outside-toplevel
                telegram as cabinet_telegram,
            )

            def send_fn(text: str) -> bool:
                return bool(cabinet_telegram(text, is_quiet=True))

        if not send_fn(message):
            return {
                "ok": False,
                "action": "error",
                "message": None,
                "error": "telegram send failed",
            }
        return {"ok": True, "action": "reminded", "message": None, "sent": message}
    return {"ok": True, "action": "reminded", "message": message, "sent": message}


def _emit(payload: dict, *, as_json: bool) -> int:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False))
    elif payload.get("message"):
        print(payload["message"])
    else:
        print("NO_REPLY")
    return 0 if payload.get("ok", True) else 1


def main(argv: list[str] | None = None) -> int:
    """Run the food-cli command line."""
    parser = argparse.ArgumentParser(prog="food-cli")
    parser.add_argument("--json", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status")
    handle = sub.add_parser("handle")
    handle.add_argument("text", nargs="?", default="")
    handle.add_argument("--force", action="store_true")
    handle.add_argument(
        "--reply-to", default="", help="Text of the Telegram message being replied to"
    )
    tick = sub.add_parser("tick")
    tick.add_argument("--no-send", action="store_true")
    args = parser.parse_args(argv)

    if args.command == "status":
        payload = {"ok": True, "action": "status", "status": cmd_status()}
        if args.json:
            print(json.dumps(payload, ensure_ascii=False))
        else:
            print(json.dumps(payload["status"], indent=2))
        return 0
    if args.command == "handle":
        text = args.text
        if not text and not sys.stdin.isatty():
            text = sys.stdin.read()
        return _emit(cmd_handle(text, force=args.force, reply_to=args.reply_to), as_json=args.json)
    if args.command == "tick":
        payload = cmd_tick(send=not args.no_send)
        return _emit(payload, as_json=args.json)
    parser.error(f"unknown command {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
