import json

from slate.screen.assets import WEATHER

FRAME_LIMIT = 1024
KINDS = ["answer", "weather", "list", "timer", "task", "confirm"]
TONES = ["info", "ok", "warn"]
STEPS = ["done", "active", "todo"]
TEMP = (-99, 199)


class Rejected(ValueError):
    pass


def _text(
    data: dict, key: str, limit: int, required: bool = False, field: str = ""
) -> str:
    name = field or key
    if key not in data or data[key] is None:
        if required:
            raise Rejected(f"{name} is missing")
        return ""
    value = data[key]
    if not isinstance(value, str):
        raise Rejected(f"{name} is not a string")
    if len(value.encode()) > limit:
        raise Rejected(f"{name} is too long")
    if "\0" in value:
        raise Rejected(f"{name} has a NUL")
    if any(not 32 <= ord(ch) <= 126 for ch in value):
        raise Rejected(f"{name} is not printable ASCII")
    return value


def _number(
    data: dict, key: str, low: int, high: int, required: bool, field: str = ""
) -> int:
    name = field or key
    if key not in data or data[key] is None:
        if required:
            raise Rejected(f"{name} is missing")
        return 0
    value = data[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise Rejected(f"{name} is not an integer")
    if not -(2**31) <= value < 2**31:
        raise Rejected(f"{name} is not an integer")
    if not low <= value <= high:
        raise Rejected(f"{name} is out of range")
    return value


def _choice(
    data: dict, key: str, names: list[str], required: bool, field: str = ""
) -> str:
    name = field or key
    if key not in data or data[key] is None:
        if required:
            raise Rejected(f"{name} is missing")
        return names[0]
    value = data[key]
    if not isinstance(value, str):
        raise Rejected(f"{name} is not a string")
    if value not in names:
        raise Rejected(f"{name} is not a known value")
    return value


def _list(data: dict, key: str, limit: int, required: bool) -> list:
    if key not in data or data[key] is None:
        if required:
            raise Rejected(f"{key} is missing")
        return []
    value = data[key]
    if not isinstance(value, list):
        raise Rejected(f"{key} is not a list")
    if len(value) > limit:
        raise Rejected(f"{key} has too many entries")
    if any(not isinstance(entry, dict) for entry in value):
        raise Rejected(f"{key} has an entry that is not an object")
    return value


def check_card(message: dict) -> str:
    kind = _choice(message, "kind", KINDS, True)
    _number(message, "ttl_s", 1, 3600, False)
    data = message.get("data")
    if not isinstance(data, dict):
        raise Rejected("data is not an object")
    if kind == "answer":
        _text(data, "label", 24)
        _text(data, "value", 10, True)
        _text(data, "sub", 24)
        _text(data, "title", 48)
        _text(data, "source", 32)
    elif kind == "weather":
        _text(data, "place", 24, True)
        _number(data, "temp", *TEMP, True)
        _choice(data, "sky", WEATHER, True)
        _text(data, "text", 24)
        _number(data, "high", *TEMP, True)
        _number(data, "low", *TEMP, True)
        for hour in _list(data, "hours", 4, False):
            _text(hour, "at", 4, True, "hours.at")
            _choice(hour, "sky", WEATHER, True, "hours.sky")
            _number(hour, "temp", *TEMP, True, "hours.temp")
    elif kind == "list":
        _text(data, "label", 24)
        items = _list(data, "items", 3, True)
        if not items:
            raise Rejected("items is empty")
        for item in items:
            _text(item, "lead", 8, field="items.lead")
            _text(item, "title", 28, True, "items.title")
            _text(item, "sub", 28, field="items.sub")
            _choice(item, "tone", TONES, False, "items.tone")
    elif kind == "timer":
        if "cancel" in data and data["cancel"] is not None:
            if data["cancel"] is not True:
                raise Rejected("cancel is not true")
            return "cancel"
        _text(data, "label", 20)
        total = _number(data, "total_s", 1, 86400, True)
        remaining = _number(data, "remaining_s", 1, 86400, True)
        if remaining > total:
            raise Rejected("remaining_s is more than total_s")
        _text(data, "rings_at", 8)
    elif kind == "task":
        _text(data, "task_id", 32, True)
        _text(data, "title", 32, True)
        _text(data, "since", 8)
        for step in _list(data, "steps", 3, False):
            _text(step, "text", 28, True, "steps.text")
            _choice(step, "state", STEPS, True, "steps.state")
    else:
        _text(data, "action", 24, True)
        _text(data, "to", 24, True)
        _text(data, "body", 96, True)
        _number(data, "expires_in_s", 1, 120, True)
    return "show"


def check_glance(message: dict) -> None:
    _number(message, "ttl_s", 60, 86400, False)
    _text(message, "tz", 48)
    weather = message.get("weather")
    if weather is not None:
        if not isinstance(weather, dict):
            raise Rejected("weather is not an object")
        _number(weather, "temp", *TEMP, True, "weather.temp")
        _choice(weather, "sky", WEATHER, True, "weather.sky")
        _text(weather, "text", 24, field="weather.text")
    upcoming = message.get("next")
    if upcoming is not None:
        if not isinstance(upcoming, dict):
            raise Rejected("next is not an object")
        _text(upcoming, "at", 8, True, "next.at")
        _text(upcoming, "title", 32, True, "next.title")


def verdict(message: dict) -> str:
    if len(json.dumps(message, separators=(",", ":")).encode()) > FRAME_LIMIT:
        return "reject"
    try:
        if message.get("type") == "glance":
            check_glance(message)
            return "show"
        return check_card(message)
    except Rejected:
        return "reject"
