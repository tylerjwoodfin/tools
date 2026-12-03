#!/usr/bin/env python3
"""Word-recall quizzes for Cherry.

Reads ~/syncthing/notes/words_to_remember.md, asks for the word that matches
a definition, and moves a word to the completed section after three correct
answers. A tick on the diary cadence sends one quiz; /words starts one now.
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import random
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Los_Angeles")
MIN_DAYS = 3.0
MAX_DAYS = 5.0
ALLOWED_HOURS = {17, 18, 19, 20, 21}
CORRECT_TO_COMPLETE = 3
REVISIT_AFTER_DAYS = 21
COMPLETED_PICK_CHANCE = 0.2
FUZZY_RATIO = 0.86
# Short lists repeat the same card. Below this size, quiz a new word with
# probability (LIST_TARGET - count) * 10% (8 words → 20%).
LIST_TARGET = 10
# Recent quizzes kept so a Telegram reply to an older question is graded
# against that question, not whatever is pending now.
RECENT_QUIZZES = 20

NOTES_PATH = Path.home() / "syncthing/notes/words_to_remember.md"
STATE_PATH = Path.home() / ".local/share/word-recall/state.json"
VOCAB_PATH = Path.home() / "syncthing/network/vocab.json"
OPENCLAW_BIN = Path.home() / "git/tools/openclaw/openclaw-gateway"
INFER_MODEL = os.environ.get("WORDS_INFER_MODEL", "lmstudio/gemma4-26b")
INFER_TIMEOUT = int(os.environ.get("WORDS_INFER_TIMEOUT", "60"))

ITEM_RE = re.compile(
    r"^[-*]\s+\*\*(?P<word>.+?)\*\*\s*(?:—|–|-|:)\s*(?P<definition>.+?)\s*$"
)
SECTION_RE = re.compile(r"^##\s+(active|completed)\s*$", re.IGNORECASE)
COMMAND_RE = re.compile(r"^/(?:words|recall)(?:@\S+)?(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)
OTHER_COMMAND_RE = re.compile(r"^/(?:diary|food|new|reset)\b", re.IGNORECASE)

DEFAULT_PREAMBLE = """# Words to remember

Add a word and a short definition under Active. Cherry will send the definition and ask you to name the word. Three correct recalls move it to Completed.

Example (this line is not quizzed):

- **ephemeral** — lasting for a very short time
"""


@dataclass
class WordItem:
    word: str
    definition: str
    section: str  # active | completed


def now_local() -> datetime:
    return datetime.now(TZ)


def word_key(word: str) -> str:
    return normalize(word)


def normalize(text: str) -> str:
    text = text.lower().strip()
    text = text.replace("’", "'")
    text = re.sub(r"[^a-z0-9' -]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def parse_words(text: str) -> tuple[str, list[WordItem]]:
    preamble: list[str] = []
    section: str | None = None
    items: list[WordItem] = []
    seen: set[str] = set()
    for line in text.splitlines():
        header = SECTION_RE.match(line.strip())
        if header:
            section = header.group(1).lower()
            continue
        if section is None:
            preamble.append(line)
            continue
        match = ITEM_RE.match(line.strip())
        if not match:
            continue
        word = match.group("word").strip()
        definition = match.group("definition").strip()
        key = word_key(word)
        if not key or not definition or key in seen:
            continue
        seen.add(key)
        items.append(WordItem(word=word, definition=definition, section=section))
    return "\n".join(preamble).strip(), items


def render_words(preamble: str, items: list[WordItem]) -> str:
    header = (preamble or DEFAULT_PREAMBLE).strip()
    lines = [header, "", "## Active", ""]
    active = [item for item in items if item.section == "active"]
    completed = [item for item in items if item.section == "completed"]
    if active:
        lines.extend(f"- **{item.word}** — {item.definition}" for item in active)
    else:
        lines.append("_(none yet)_")
    lines.extend(["", "## Completed", ""])
    if completed:
        lines.extend(f"- **{item.word}** — {item.definition}" for item in completed)
    else:
        lines.append("_(none yet)_")
    lines.append("")
    return "\n".join(lines)


def load_notes(path: Path) -> tuple[str, list[WordItem]]:
    if not path.exists():
        return DEFAULT_PREAMBLE.strip(), []
    return parse_words(path.read_text(encoding="utf-8"))


def save_notes(path: Path, preamble: str, items: list[WordItem]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(path, render_words(preamble, items))


def load_state(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    data.setdefault("words", {})
    if not isinstance(data["words"], dict):
        data["words"] = {}
    return data


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(path, json.dumps(state, indent=2, ensure_ascii=False) + "\n")


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def word_stats(state: dict, word: str) -> dict:
    stats = state["words"].get(word_key(word))
    if not isinstance(stats, dict):
        stats = {"correct": 0}
        state["words"][word_key(word)] = stats
    stats.setdefault("correct", 0)
    return stats


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=TZ)
    return parsed.astimezone(TZ)


def is_stale(state: dict, word: str, moment: datetime) -> bool:
    last = parse_iso(word_stats(state, word).get("last_asked"))
    if last is None:
        return True
    return moment - last >= timedelta(days=REVISIT_AFTER_DAYS)


def _oldest(items: list[WordItem], state: dict) -> WordItem:
    def sort_key(item: WordItem) -> tuple:
        last = parse_iso(word_stats(state, item.word).get("last_asked"))
        return (last is not None, last or datetime.min.replace(tzinfo=TZ))

    return sorted(items, key=sort_key)[0]


def generated_pick_chance(word_count: int) -> float:
    shortfall = LIST_TARGET - word_count
    if shortfall <= 0:
        return 0.0
    return shortfall * 0.10


def choose_word(
    items: list[WordItem],
    state: dict,
    *,
    moment: datetime,
    rng: random.Random,
    force: bool,
) -> WordItem | None:
    """Pick a list word. None means the list cannot supply one."""
    active = [item for item in items if item.section == "active"]
    completed = [item for item in items if item.section == "completed"]
    stale_completed = [item for item in completed if is_stale(state, item.word, moment)]

    if active:
        if stale_completed and rng.random() < COMPLETED_PICK_CHANCE:
            return _oldest(stale_completed, state)
        return _oldest(active, state)
    if not completed:
        return None
    if force:
        return _oldest(completed, state)
    if not stale_completed:
        return None
    return _oldest(stale_completed, state)


def is_correct(guess: str, word: str) -> bool:
    expected = normalize(word)
    given = normalize(guess)
    if not expected or not given:
        return False
    if given == expected:
        return True
    if re.search(rf"(?:^| ){re.escape(expected)}(?:$| )", given):
        return True
    return difflib.SequenceMatcher(None, given, expected).ratio() >= FUZZY_RATIO


def quiz_message(item: WordItem) -> str:
    return f"What's the word?\n\n{item.definition}"


def pick_style(rng: random.Random) -> str:
    """definition, letter, or cloze. High rolls stay on the stored definition."""
    roll = rng.random()
    if roll < 1 / 3:
        return "letter"
    if roll < 2 / 3:
        return "cloze"
    return "definition"


def letter_question(word: str, definition: str) -> str:
    gloss = definition.strip().rstrip(".")
    return f"What word starting with {word[:1].upper()} means {gloss}?"


def cloze_blank(word: str) -> str:
    if len(word) <= 1:
        return (word[:1] or "_") + "____"
    return word[0] + ("_" * (len(word) - 1))


def definition_from_model(word: str, infer_fn) -> str:
    """A one-sentence definition that does not contain the word."""
    prompt = (
        f'Write one short definition of the English word "{word}". '
        "Do not include the word or a form of it. "
        "Return only the definition, one sentence, no quotes."
    )
    raw = infer_fn(prompt).strip().strip('"')
    line = next((part.strip() for part in raw.splitlines() if part.strip()), "")
    if word and re.search(rf"\b{re.escape(word)}\b", line, flags=re.IGNORECASE):
        line = re.sub(rf"\b{re.escape(word)}\b", "this", line, flags=re.IGNORECASE).strip()
    if not line:
        raise RuntimeError("empty definition")
    return line


def cloze_from_model(word: str, infer_fn) -> str:
    """A fill-in-the-blank sentence with the word replaced by its first letter."""
    blank = cloze_blank(word)
    prompt = (
        f'Write one short sentence that uses the word "{word}" exactly once '
        "and hints at its meaning. "
        f'Replace that word with "{blank}". '
        'Return only one line starting with "Fill in the blank: ".'
    )
    raw = infer_fn(prompt).strip().strip('"')
    line = next((part.strip() for part in raw.splitlines() if part.strip()), "")
    if word and re.search(rf"\b{re.escape(word)}\b", line, flags=re.IGNORECASE):
        line = re.sub(rf"\b{re.escape(word)}\b", blank, line, count=1, flags=re.IGNORECASE)
    if line and not line.lower().startswith("fill in the blank"):
        line = f"Fill in the blank: {line}"
    if blank not in line:
        raise RuntimeError("cloze missing blank")
    return line


def prompt_for(item: WordItem, style: str, infer_fn) -> tuple[str, str]:
    """Return the question text and the definition to reveal after a miss.

    Letter and cloze prompts are written at ask time. If that call fails, the
    stored definition is used so a quiz still goes out.
    """
    stored = item.definition.strip()
    if style == "definition" and stored:
        return quiz_message(item), stored
    try:
        if style == "cloze":
            message = cloze_from_model(item.word, infer_fn)
            definition = stored or definition_from_model(item.word, infer_fn)
            return message, definition
        definition = definition_from_model(item.word, infer_fn)
        if style == "letter":
            return letter_question(item.word, definition), definition
        return f"What's the word?\n\n{definition}", definition
    except Exception:
        if stored:
            return quiz_message(item), stored
        raise


def pending_is_current(state: dict, moment: datetime) -> bool:
    """An unanswered quiz blocks later ticks only until its next window."""
    pending = state.get("pending")
    if not isinstance(pending, dict) or not pending.get("word"):
        return False
    nxt = parse_iso(state.get("next_proactive_at"))
    if nxt is not None and moment >= nxt:
        return False
    asked = parse_iso(pending.get("asked_at"))
    if nxt is None and asked is not None and moment - asked >= timedelta(days=MAX_DAYS):
        return False
    return True


def pending_message(pending: dict) -> str:
    stored = str(pending.get("prompt") or "").strip()
    if stored:
        return stored
    return quiz_message(
        WordItem(
            str(pending.get("word") or ""),
            str(pending.get("definition") or ""),
            str(pending.get("section") or "active"),
        )
    )


def load_vocab_entries(path: Path | None) -> list[dict]:
    if path is None or not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(data, list):
        return []
    entries = []
    for item in data:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        try:
            asked = int(item.get("times_asked") or 0)
            correct = int(item.get("times_correct") or 0)
        except (TypeError, ValueError):
            asked, correct = 0, 0
        entries.append({"name": name, "times_asked": asked, "times_correct": correct})
    return entries


def save_vocab_entries(path: Path, entries: list[dict]) -> None:
    _atomic_write(path, json.dumps(entries, indent=2, ensure_ascii=False) + "\n")


def bump_vocab(path: Path | None, word: str, *, asked: int = 0, correct: int = 0) -> None:
    """Update times_asked / times_correct when this word is on the vocab list."""
    entries = load_vocab_entries(path)
    if not entries or path is None:
        return
    key = word.casefold()
    for entry in entries:
        if entry["name"].casefold() != key:
            continue
        entry["times_asked"] = max(0, entry["times_asked"] + asked)
        entry["times_correct"] = max(0, entry["times_correct"] + correct)
        save_vocab_entries(path, entries)
        return


def with_vocab_words(items: list[WordItem], vocab_path: Path | None, state: dict) -> list[WordItem]:
    """Add vocab.json words that are not already on the markdown deck."""
    known = {word_key(item.word) for item in items}
    extra: list[WordItem] = []
    for entry in load_vocab_entries(vocab_path):
        key = word_key(entry["name"])
        if not key or key in known:
            continue
        known.add(key)
        stats = state.get("words", {}).get(key) if isinstance(state.get("words"), dict) else None
        correct = int(stats.get("correct") or 0) if isinstance(stats, dict) else 0
        section = "completed" if correct >= CORRECT_TO_COMPLETE else "active"
        extra.append(WordItem(word=entry["name"], definition="", section=section))
    return items + extra


def record_ask(
    state: dict,
    item: WordItem,
    moment: datetime,
    *,
    source: str,
    generated: bool = False,
) -> None:
    # A generated word is not on the list until it is graded, so a skip
    # leaves no stats entry behind.
    if not generated:
        stats = word_stats(state, item.word)
        stats["last_asked"] = moment.isoformat()
    state["pending"] = {
        "word": item.word,
        "definition": item.definition,
        "section": item.section,
        "asked_at": moment.isoformat(),
        "source": "generated" if generated else source,
        "generated": generated,
    }


def schedule_next(state: dict, moment: datetime, rng: random.Random) -> None:
    delay = rng.uniform(MIN_DAYS, MAX_DAYS)
    state["last_proactive_at"] = moment.isoformat()
    state["next_proactive_at"] = (moment + timedelta(days=delay)).isoformat()


def proactive_due(state: dict, moment: datetime) -> bool:
    if pending_is_current(state, moment):
        return False
    if moment.hour not in ALLOWED_HOURS:
        return False
    nxt = parse_iso(state.get("next_proactive_at"))
    if nxt is None:
        return True
    return moment >= nxt


def completed_message(word: str) -> str:
    return (
        f"Yes — **{word}**. That's {CORRECT_TO_COMPLETE} of {CORRECT_TO_COMPLETE}, "
        "so I'm moving it to completed. I'll only bring it back occasionally."
    )


def apply_grade(
    items: list[WordItem],
    state: dict,
    guess: str,
    *,
    moment: datetime,
    vocab_path: Path | None = None,
) -> tuple[list[WordItem], str]:
    pending = state.get("pending") or {}
    word = str(pending.get("word") or "")
    definition = str(pending.get("definition") or "")
    section = str(pending.get("section") or "active")
    generated = bool(pending.get("generated"))
    state["pending"] = None
    if not word:
        return items, "No quiz is waiting."

    on_list = any(word_key(item.word) == word_key(word) for item in items)
    stats = word_stats(state, word)
    correct = is_correct(guess, word)
    if generated and not on_list:
        stats["last_asked"] = str(pending.get("asked_at") or moment.isoformat())
        stats["last_answered"] = moment.isoformat()
        if not correct:
            stats["last_result"] = "wrong"
            stats["correct"] = 0
            items.append(WordItem(word=word, definition=definition, section="active"))
            return items, f"That was **{word}** — {definition}"
        stats["last_result"] = "correct"
        stats["correct"] = CORRECT_TO_COMPLETE
        stats["completed_at"] = moment.isoformat()
        bump_vocab(vocab_path, word, correct=1)
        items.append(WordItem(word=word, definition=definition, section="completed"))
        return items, completed_message(word)

    if not correct:
        stats["last_result"] = "wrong"
        stats["last_answered"] = moment.isoformat()
        return items, f"That was **{word}** — {definition}"

    stats["last_result"] = "correct"
    stats["last_answered"] = moment.isoformat()
    bump_vocab(vocab_path, word, correct=1)
    if section == "completed":
        return items, f"Yes — **{word}**."

    stats["correct"] = int(stats.get("correct") or 0) + 1
    count = stats["correct"]
    if count < CORRECT_TO_COMPLETE:
        return items, f"Yes — **{word}**. That's {count} of {CORRECT_TO_COMPLETE}."

    for item in items:
        if word_key(item.word) == word_key(word):
            item.section = "completed"
            break
    stats["completed_at"] = moment.isoformat()
    return items, completed_message(word)


def add_word(items: list[WordItem], word: str, definition: str) -> tuple[list[WordItem], str]:
    word = word.strip().strip("*")
    definition = definition.strip()
    if not word or not definition:
        return items, "Add a word like `/words add ephemeral — lasting for a very short time`."
    key = word_key(word)
    for item in items:
        if word_key(item.word) == key:
            item.definition = definition
            if item.section != "active":
                item.section = "active"
            return items, f"Updated **{item.word}** and put it back in active."
    items.append(WordItem(word=word, definition=definition, section="active"))
    return items, f"Added **{word}**."


def list_message(items: list[WordItem], state: dict) -> str:
    def line(item: WordItem) -> str:
        correct = int(word_stats(state, item.word).get("correct") or 0)
        if item.section == "active":
            return f"- **{item.word}** ({correct}/{CORRECT_TO_COMPLETE}) — {item.definition}"
        return f"- **{item.word}** — {item.definition}"

    active = [item for item in items if item.section == "active"]
    completed = [item for item in items if item.section == "completed"]
    parts = ["Active:"]
    parts.extend(line(item) for item in active)
    if not active:
        parts.append("- (none)")
    parts.append("")
    parts.append("Completed:")
    parts.extend(line(item) for item in completed)
    if not completed:
        parts.append("- (none)")
    return "\n".join(parts)


def _extract_infer_text(raw: str) -> str:
    raw = raw.strip()
    if not raw:
        return ""
    start = raw.find("{")
    candidate = raw[start:] if start >= 0 else raw
    try:
        data = json.loads(candidate)
    except json.JSONDecodeError:
        return raw
    if not isinstance(data, dict):
        return raw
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


def prompt_models() -> list[str]:
    """Local Gemma first. OpenAI is the fallback when that model is down."""
    models = [INFER_MODEL]
    for extra in ("lmstudio/gemma4-26b", "openai/gpt-5.6-sol"):
        if extra not in models:
            models.append(extra)
    return models


def infer_text(prompt: str) -> str:
    errors: list[str] = []
    for model in prompt_models():
        try:
            return _infer_once(prompt, model)
        except RuntimeError as exc:
            errors.append(str(exc))
            _request_auth_watch(str(exc))
    raise RuntimeError(errors[-1] if errors else "openclaw infer failed")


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
    env = {**os.environ, "WORDS_CLI_INTERNAL": "1", "DIARY_LLM_INTERNAL": "1", "FOOD_CLI_INTERNAL": "1"}
    proc = subprocess.run(
        cmd,
        check=False,
        capture_output=True,
        text=True,
        timeout=INFER_TIMEOUT + 15,
        env=env,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or proc.stdout.strip() or "openclaw infer failed")
    return _extract_infer_text(proc.stdout)


def generate_word(infer_fn=infer_text, avoid: set[str] | None = None) -> WordItem:
    banned = ""
    if avoid:
        banned = "\nDo not pick any of these words: " + ", ".join(sorted(avoid)) + "."
    prompt = f"""Pick one English word that a college-educated adult sometimes uses in everyday speech.
Not slang, not a proper noun, not technical jargon, not an everyday word like "happy" or "because".
Return ONLY JSON: {{"word":"lowercase","definition":"one short sentence that does not contain the word"}}{banned}"""
    raw = infer_fn(prompt)
    start = raw.find("{")
    end = raw.rfind("}")
    if start < 0 or end < start:
        raise RuntimeError(f"LLM did not return JSON: {raw[:200]}")
    data = json.loads(raw[start : end + 1])
    word = str(data.get("word") or "").strip()
    definition = str(data.get("definition") or "").strip()
    if not word or not definition:
        raise RuntimeError("LLM JSON missing word or definition")
    if word_key(word) in word_key(definition):
        definition = re.sub(re.escape(word), "this", definition, flags=re.IGNORECASE).strip()
    return WordItem(word=word, definition=definition, section="active")


def generate_fresh_word(items: list[WordItem], infer_fn=infer_text, attempts: int = 3) -> WordItem:
    known = {word_key(item.word) for item in items}
    item: WordItem | None = None
    for _ in range(attempts):
        item = generate_word(infer_fn, avoid=known)
        if word_key(item.word) not in known:
            return item
    picked = item.word if item is not None else ""
    raise RuntimeError(f"generated word already on the list: {picked}")


def looks_like_answer(text: str) -> bool:
    cleaned = text.strip()
    if not cleaned or cleaned.startswith("/"):
        return False
    if OTHER_COMMAND_RE.match(cleaned):
        return False
    if re.search(r"\d", cleaned):
        return False
    words = cleaned.split()
    return 1 <= len(words) <= 4 and len(cleaned) <= 40


def parse_add(rest: str) -> tuple[str, str] | None:
    match = re.match(r"add\s+(.+?)\s*(?:—|–|-|:)\s*(.+)", rest.strip(), re.IGNORECASE | re.DOTALL)
    if not match:
        return None
    return match.group(1).strip(), match.group(2).strip()


def _send_telegram(message: str) -> bool:
    from cabinet import telegram as cabinet_telegram

    return bool(cabinet_telegram(message, is_quiet=True))


def start_quiz(
    *,
    notes_path: Path,
    state_path: Path,
    moment: datetime,
    rng: random.Random,
    force: bool,
    source: str,
    infer_fn=infer_text,
    vocab_path: Path | None = None,
    style: str | None = None,
) -> dict:
    preamble, items = load_notes(notes_path)
    state = load_state(state_path)
    if state.get("pending") and not force:
        if pending_is_current(state, moment):
            return {
                "ok": True,
                "action": "pending",
                "message": pending_message(state["pending"]),
            }
        state["pending"] = None

    pool = with_vocab_words(items, vocab_path, state)
    chosen_style = style or "definition"
    generated = False
    item: WordItem | None = None
    chance = generated_pick_chance(len(pool))
    if chance > 0 and rng.random() < chance:
        try:
            item = generate_fresh_word(pool, infer_fn)
            generated = True
        except Exception as exc:  # noqa: BLE001
            if not pool:
                return {"ok": False, "action": "error", "message": f"Could not choose a word: {exc}"}
    if item is None:
        item = choose_word(pool, state, moment=moment, rng=rng, force=force)
    if item is None and not any(entry.section == "active" for entry in pool):
        if any(entry.section == "completed" for entry in pool) and not force:
            return {"ok": True, "action": "skip", "message": None}
        try:
            item = generate_fresh_word(pool, infer_fn)
        except Exception as exc:  # noqa: BLE001
            _request_auth_watch(str(exc))
            return {"ok": False, "action": "error", "message": f"Could not choose a word: {exc}"}
        generated = True
    if item is None:
        return {"ok": True, "action": "skip", "message": None}

    try:
        message, definition = prompt_for(item, chosen_style, infer_fn)
    except Exception as exc:  # noqa: BLE001
        _request_auth_watch(str(exc))
        if item.definition.strip():
            message, definition = quiz_message(item), item.definition
        else:
            return {"ok": False, "action": "error", "message": f"Could not write a prompt: {exc}"}

    asked = WordItem(word=item.word, definition=definition, section=item.section)
    if force and state.get("pending"):
        state["pending"] = None
    record_ask(state, asked, moment, source=source, generated=generated)
    state["pending"]["prompt"] = message
    recent = [entry for entry in state.get("recent") or [] if isinstance(entry, dict)]
    recent.append(dict(state["pending"]))
    state["recent"] = recent[-RECENT_QUIZZES:]
    if source == "proactive":
        schedule_next(state, moment, rng)
    elif force:
        nxt = parse_iso(state.get("next_proactive_at"))
        earliest = moment + timedelta(days=MIN_DAYS)
        if nxt is None or nxt < earliest:
            state["next_proactive_at"] = earliest.isoformat()
    bump_vocab(vocab_path, asked.word, asked=1)
    save_notes(notes_path, preamble, items)
    save_state(state_path, state)
    return {
        "ok": True,
        "action": "asked",
        "message": message,
        "word": asked.word,
        "generated": generated,
    }


def _squash(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip().lower()


def quiz_for_reply(reply_to: str, state: dict, items: list[WordItem]) -> dict | None:
    """The quiz a Telegram reply quotes, or None when it quotes something else."""
    quoted = _squash(reply_to)
    if not quoted:
        return None
    candidates = []
    if isinstance(state.get("pending"), dict):
        candidates.append(state["pending"])
    candidates.extend(reversed([entry for entry in state.get("recent") or [] if isinstance(entry, dict)]))
    found = None
    for entry in candidates:
        prompt = _squash(pending_message(entry))
        if entry.get("word") and prompt and prompt in quoted:
            found = dict(entry)
            break
    if found is None and quoted.startswith(_squash(quiz_message(WordItem("", "", "active")))):
        # Quizzes asked before prompts were kept: match the stored definition.
        for item in items:
            definition = _squash(item.definition)
            if definition and definition in quoted:
                found = {"word": item.word, "definition": item.definition, "generated": False}
                break
    if found is None:
        return None
    for item in items:
        if word_key(item.word) == word_key(str(found["word"])):
            found["section"] = item.section
            break
    return found


def _same_quiz(a: dict | None, b: dict | None) -> bool:
    if not isinstance(a, dict) or not isinstance(b, dict):
        return False
    return word_key(str(a.get("word") or "")) == word_key(str(b.get("word") or "")) and a.get(
        "asked_at"
    ) == b.get("asked_at")


def grade_reply(
    text: str,
    reply_to: str,
    *,
    notes_path: Path,
    state_path: Path,
    moment: datetime,
    vocab_path: Path | None = None,
) -> dict:
    """Grade a reply against the quiz it quotes; leave any other open quiz alone."""
    state = load_state(state_path)
    preamble, items = load_notes(notes_path)
    quiz = quiz_for_reply(reply_to, state, items)
    if quiz is None or not looks_like_answer(text):
        return {"ok": True, "action": "skip", "message": None}
    current = state.get("pending")
    state["pending"] = quiz
    items, message = apply_grade(items, state, text, moment=moment, vocab_path=vocab_path)
    if isinstance(current, dict) and not _same_quiz(current, quiz):
        state["pending"] = current
    save_notes(notes_path, preamble, items)
    save_state(state_path, state)
    return {"ok": True, "action": "graded", "message": message}


def cmd_handle(
    text: str,
    *,
    notes_path: Path,
    state_path: Path,
    moment: datetime | None = None,
    rng: random.Random | None = None,
    force: bool = False,
    infer_fn=infer_text,
    vocab_path: Path | None = None,
    reply_to: str = "",
) -> dict:
    moment = moment or now_local()
    rng = rng or random.Random()
    cleaned = (text or "").strip()
    command = COMMAND_RE.match(cleaned)
    if command or force:
        rest = ""
        if command:
            rest = (command.group(1) or "").strip()
        elif force:
            rest = re.sub(r"^/(?:words|recall)(?:@\S+)?\s*", "", cleaned, flags=re.IGNORECASE).strip()
        lowered = rest.lower()
        preamble, items = load_notes(notes_path)
        state = load_state(state_path)
        if lowered in {"", "quiz", "practice"}:
            return start_quiz(
                notes_path=notes_path,
                state_path=state_path,
                moment=moment,
                rng=rng,
                force=True,
                source="manual",
                infer_fn=infer_fn,
                vocab_path=vocab_path,
                style=pick_style(rng),
            )
        if lowered in {"skip", "cancel", "done"}:
            state["pending"] = None
            save_state(state_path, state)
            return {"ok": True, "action": "skipped", "message": "Skipped. Ask again with /words."}
        if lowered in {"list", "status"}:
            return {"ok": True, "action": "list", "message": list_message(items, state)}
        added = parse_add(rest)
        if added or lowered.startswith("add"):
            if not added:
                return {
                    "ok": False,
                    "action": "error",
                    "message": "Add a word like `/words add ephemeral — lasting for a very short time`.",
                }
            items, message = add_word(items, added[0], added[1])
            save_notes(notes_path, preamble, items)
            return {"ok": True, "action": "added", "message": message}
        return {
            "ok": False,
            "action": "error",
            "message": "Try `/words`, `/words add word — definition`, `/words list`, or `/words skip`.",
        }

    if (reply_to or "").strip():
        return grade_reply(
            cleaned,
            reply_to,
            notes_path=notes_path,
            state_path=state_path,
            moment=moment,
            vocab_path=vocab_path,
        )

    state = load_state(state_path)
    if not state.get("pending"):
        return {"ok": True, "action": "skip", "message": None}
    if not looks_like_answer(cleaned):
        return {"ok": True, "action": "skip", "message": None}
    preamble, items = load_notes(notes_path)
    items, message = apply_grade(items, state, cleaned, moment=moment, vocab_path=vocab_path)
    save_notes(notes_path, preamble, items)
    save_state(state_path, state)
    return {"ok": True, "action": "graded", "message": message}


def cmd_tick(
    *,
    notes_path: Path,
    state_path: Path,
    moment: datetime | None = None,
    rng: random.Random | None = None,
    send: bool = True,
    infer_fn=infer_text,
    send_fn=_send_telegram,
    vocab_path: Path | None = None,
) -> dict:
    moment = moment or now_local()
    rng = rng or random.Random()
    state = load_state(state_path)
    if not proactive_due(state, moment):
        return {"ok": True, "action": "skip", "message": None}
    result = start_quiz(
        notes_path=notes_path,
        state_path=state_path,
        moment=moment,
        rng=rng,
        force=False,
        source="proactive",
        infer_fn=infer_fn,
        vocab_path=vocab_path,
        style=pick_style(rng),
    )
    if result.get("action") != "asked":
        return result
    message = result["message"]
    if not send:
        return result
    if not send_fn(message):
        failed = load_state(state_path)
        failed["pending"] = None
        failed.pop("next_proactive_at", None)
        save_state(state_path, failed)
        bump_vocab(vocab_path, str(result.get("word") or ""), asked=-1)
        return {"ok": False, "action": "error", "message": None, "error": "telegram send failed"}
    return {"ok": True, "action": "asked", "message": None, "sent": message}


def _emit(payload: dict, *, as_json: bool) -> int:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False))
    elif payload.get("message"):
        print(payload["message"])
    else:
        print("NO_REPLY")
    return 0 if payload.get("ok", True) else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="words-cli")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--notes", type=Path, default=NOTES_PATH)
    parser.add_argument("--state", type=Path, default=STATE_PATH)
    sub = parser.add_subparsers(dest="command", required=True)
    handle = sub.add_parser("handle")
    handle.add_argument("text", nargs="?", default="")
    handle.add_argument("--force", action="store_true")
    handle.add_argument("--reply-to", default="", help="Text of the Telegram message being replied to")
    tick = sub.add_parser("tick")
    tick.add_argument("--no-send", action="store_true")
    sub.add_parser("list")
    args = parser.parse_args(argv)

    if args.command == "list":
        preamble, items = load_notes(args.notes)
        if not args.notes.exists():
            save_notes(args.notes, preamble, items)
        state = load_state(args.state)
        return _emit({"ok": True, "action": "list", "message": list_message(items, state)}, as_json=args.json)
    if args.command == "handle":
        text = args.text
        if not text and not sys.stdin.isatty():
            text = sys.stdin.read()
        payload = cmd_handle(
            text,
            notes_path=args.notes,
            state_path=args.state,
            force=args.force,
            vocab_path=VOCAB_PATH,
            reply_to=args.reply_to,
        )
        return _emit(payload, as_json=args.json)
    if args.command == "tick":
        payload = cmd_tick(
            notes_path=args.notes,
            state_path=args.state,
            send=not args.no_send,
            vocab_path=VOCAB_PATH,
        )
        return _emit(payload, as_json=args.json)
    parser.error(f"unknown command {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
