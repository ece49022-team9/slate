import logging
import os
import re
import zoneinfo
from dataclasses import dataclass
from datetime import datetime

from slate.device import DETAIL_REPLACEMENTS, screen_detail
from slate.screen.cards import verdict
from slate.time_zone import DEFAULT_ZONE

logger = logging.getLogger("slate.screen.compose")
CARD_TTL_SECONDS = 90
TASK_TTL_SECONDS = 1800
TIMER_MAX_SECONDS = 86_400
TIMER_SOON_SECONDS = 3_600
VALUE_MAX = 10
LIST_MAX = 3
FIELD = re.compile(r"^\s*(value|label|sub|title|source|note)\s*:\s*(.*)$", re.I)
ITEM = re.compile(r"^\s*(?:[-*•]|\d{1,2}[.)])\s+(.*)$")
TIMER_WORDS = re.compile(r"\btimer\b", re.I)
LIMITS = {"label": 24, "sub": 24, "title": 48, "source": 32}
ITEM_LIMITS = (8, 28, 28)


@dataclass
class Shown:
    card: dict | None = None
    detail: str | None = None
    structured: bool = False
    text: str = ""


def plain(text: str) -> str:
    out = []
    for character in text:
        if " " <= character <= "~":
            out.append(character)
        elif character == "°":
            continue
        elif character in "\n\r\t":
            out.append(" ")
        else:
            out.append(DETAIL_REPLACEMENTS.get(character, ""))
    return " ".join("".join(out).split())


def clip(text: str, limit: int) -> str:
    text = plain(text)
    if len(text) <= limit:
        return text
    cut = text[:limit]
    space = cut.rfind(" ")
    if space >= limit // 2:
        cut = cut[:space]
    return cut.rstrip(" ,;:-")


def card(
    turn_id: str, kind: str, data: dict, card_id: str, ttl: int = CARD_TTL_SECONDS
) -> dict | None:
    message = {
        "type": "card",
        "turn_id": turn_id,
        "card_id": card_id,
        "kind": kind,
        "ttl_s": ttl,
        "data": {key: value for key, value in data.items() if value not in ("", None)},
    }
    if verdict(message) != "show":
        logger.error("slate.screen: built a %s card the device would reject", kind)
        return None
    return message


def leads(text: str) -> bool:
    return len(text) <= ITEM_LIMITS[0] and any(c.isdigit() for c in text)


def item(line: str) -> dict | None:
    parts = [plain(part) for part in line.split("|")]
    if len(parts) >= 3:
        lead, title, sub = parts[0], parts[1], " ".join(parts[2:])
    elif len(parts) == 2 and leads(parts[0]):
        lead, title, sub = parts[0], parts[1], ""
    elif len(parts) == 2:
        lead, title, sub = "", parts[0], parts[1]
    else:
        lead, title, sub = "", parts[0], ""
    if not title:
        title, sub = sub, ""
    if not title:
        return None
    if len(lead) > ITEM_LIMITS[0]:
        title, lead = f"{lead} {title}", ""
    title = clip(title, ITEM_LIMITS[1])
    if not title:
        return None
    return {"lead": lead, "title": title, "sub": clip(sub, ITEM_LIMITS[2])}


def parse(block: str) -> tuple[dict[str, str], list[dict], list[str]]:
    fields: dict[str, str] = {}
    items: list[dict] = []
    prose: list[str] = []
    for line in block.splitlines():
        if not line.strip() or set(line.strip()) <= set("-*_="):
            continue
        if match := FIELD.match(line):
            fields.setdefault(match.group(1).lower(), match.group(2).strip())
        elif match := ITEM.match(line):
            if entry := item(match.group(1)):
                items.append(entry)
        else:
            prose.append(line.strip())
    return fields, items, prose


def written(data: dict) -> str:
    if "items" in data:
        rows = [
            " ".join(filter(None, [entry.get("lead"), entry["title"]]))
            + (f", {entry['sub']}" if entry.get("sub") else "")
            for entry in data["items"]
        ]
        return "\n".join(filter(None, [data.get("label"), *rows]))
    head = f"{data['label']}: {data['value']}" if data.get("label") else data["value"]
    tail = [data[key] for key in ("sub", "title") if data.get(key)]
    return ", ".join([head, *tail])


def compose(turn_id: str, block: str) -> Shown:
    fields, items, prose = parse(block)
    if items:
        data = {"label": clip(fields.get("label", ""), LIMITS["label"])}
        data["items"] = [
            {key: value for key, value in entry.items() if value}
            for entry in items[:LIST_MAX]
        ]
        built = card(turn_id, "list", data, "agent-list")
        if built:
            return Shown(card=built, structured=True, text=written(built["data"]))
    value = plain(fields.get("value", ""))
    if value and len(value) <= VALUE_MAX:
        data = {
            name: clip(fields.get(name, ""), limit) for name, limit in LIMITS.items()
        }
        built = card(turn_id, "answer", {**data, "value": value}, "agent-answer")
        if built:
            return Shown(card=built, structured=True, text=written(built["data"]))
    if value:
        label = plain(fields.get("label", ""))
        text = f"{label}: {value}" if label else value
        if fields.get("sub"):
            text = f"{text}, {plain(fields['sub'])}"
        detail = screen_detail(text)
        return Shown(detail=detail, structured=True, text=detail)
    if fields.get("note"):
        detail = screen_detail(fields["note"])
        return Shown(detail=detail, structured=True, text=detail)
    if prose:
        return Shown(detail=screen_detail(" ".join(prose)))
    return Shown()


def zone(name: str | None = None) -> zoneinfo.ZoneInfo:
    try:
        return zoneinfo.ZoneInfo(name or os.getenv("SLATE_TIME_ZONE", DEFAULT_ZONE))
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        logger.error("slate.screen: unknown time zone; using %s", DEFAULT_ZONE)
        return zoneinfo.ZoneInfo(DEFAULT_ZONE)


def clock(at: float, where: str | None = None) -> str:
    return datetime.fromtimestamp(at, zone(where)).strftime("%I:%M %p").lstrip("0")


def day(at: float, now: float, where: str | None = None) -> str:
    when = datetime.fromtimestamp(at, zone(where)).date()
    today = datetime.fromtimestamp(now, zone(where)).date()
    if when == today:
        return "Today"
    if (when - today).days == 1:
        return "Tomorrow"
    shown = datetime.fromtimestamp(at, zone(where)).strftime("%a %b %d")
    return shown.replace(" 0", " ")


def every(seconds: int) -> str:
    if seconds % 86_400 == 0:
        days = seconds // 86_400
        return "Every day" if days == 1 else f"Every {days} days"
    if seconds % 3_600 == 0:
        hours = seconds // 3_600
        return "Every hour" if hours == 1 else f"Every {hours} hours"
    minutes = max(1, seconds // 60)
    return "Every minute" if minutes == 1 else f"Every {minutes} minutes"


def schedule_card(
    turn_id: str,
    title: str,
    at: float,
    now: float,
    every_seconds: int | None,
    where: str | None = None,
) -> dict | None:
    left = round(at - now)
    soon = left <= TIMER_SOON_SECONDS or bool(TIMER_WORDS.search(title))
    if every_seconds is None and 1 <= left <= TIMER_MAX_SECONDS and soon:
        data = {
            "label": clip(title, 20),
            "total_s": left,
            "remaining_s": left,
            "rings_at": clock(at, where),
        }
        return card(turn_id, "timer", data, "schedule-timer")
    data = {
        "label": "Reminder set" if every_seconds is None else "Repeating reminder",
        "value": clock(at, where),
        "sub": every(every_seconds) if every_seconds else day(at, now, where),
        "title": clip(title, LIMITS["title"]),
    }
    return card(turn_id, "answer", data, "schedule-reminder")


def task_card(
    turn_id: str, task_id: str, title: str, since: float, where: str | None = None
) -> dict | None:
    data = {
        "task_id": task_id[-32:],
        "title": clip(title, 32),
        "since": clock(since, where),
    }
    return card(turn_id, "task", data, "task", TASK_TTL_SECONDS)
