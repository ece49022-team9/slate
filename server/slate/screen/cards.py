import base64
import binascii
import json
import re

from slate.screen.assets import MATERIAL, WEATHER

FRAME_LIMIT = 1024
VISUAL_FRAME_LIMIT = 4096
KINDS = [
    "answer",
    "weather",
    "list",
    "timer",
    "task",
    "confirm",
    "chart",
    "stat",
    "score",
    "table",
    "image",
]
VISUAL_KINDS = ["chart", "stat", "score", "table", "image"]
TONES = ["info", "ok", "warn"]
STEPS = ["done", "active", "todo"]
TEMP = (-99, 199)
SCALE = 1000
VIZ_TONES = ["up", "down", "flat", "info", "accent"]
STYLES = ["line", "area", "bar"]
LINE_POINTS = (2, 120)
BAR_POINTS = (1, 24)
SPARK_POINTS = (2, 48)
ROW_SPARK_POINTS = (2, 32)
SERIES = 2
Y_TICKS = 4
X_TICKS = 6
EVENTS = 6
EVENT_KINDS = ["goal", "penalty", "own_goal", "red_card"]
SIDES = ["home", "away"]
COLUMNS = 4
ROWS = 6
ALIGNS = ["left", "right"]
ICONS = list(MATERIAL)
IMAGE_W = 224
IMAGE_H = 184
IMAGE_PIXELS = IMAGE_W * IMAGE_H
IMAGE_BYTES = 32768
IMAGE_FRAMES = 8
IMAGE_FPS = 12
IMAGE_SCALE = 8
IMAGE_LAYOUTS = ["photo", "art"]
BITMAP_ID = re.compile(r"^[A-Za-z0-9_-]{1,16}$")
BITMAP_CHUNK = 4096
BITMAP_CHUNKS = 8
CHUNK_FRAME_LIMIT = 6144
HEX = re.compile(r"^[0-9A-Fa-f]{6}$")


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


def _points(data: dict, key: str, bounds: tuple[int, int], required: bool) -> list:
    if key not in data or data[key] is None:
        if required:
            raise Rejected(f"{key} is missing")
        return []
    value = data[key]
    if not isinstance(value, list):
        raise Rejected(f"{key} is not a list")
    if not bounds[0] <= len(value) <= bounds[1]:
        raise Rejected(f"{key} has the wrong number of points")
    for point in value:
        if isinstance(point, bool) or not isinstance(point, int):
            raise Rejected(f"{key} has a point that is not an integer")
        if not 0 <= point <= SCALE:
            raise Rejected(f"{key} has a point out of range")
    return value


def _color(data: dict, key: str, required: bool, field: str = "") -> str:
    name = field or key
    value = _text(data, key, 6, required, name)
    if value and not HEX.fullmatch(value):
        raise Rejected(f"{name} is not a hex color")
    if required and not value:
        raise Rejected(f"{name} is not a hex color")
    return value


def _ticks(data: dict, key: str, limit: int, text_limit: int) -> None:
    for tick in _list(data, key, limit, False):
        _number(tick, "at", 0, SCALE, True, f"{key}.at")
        _text(tick, "text", text_limit, True, f"{key}.text")


def check_chart(data: dict) -> None:
    _text(data, "label", 24)
    _text(data, "value", 12)
    _text(data, "change", 20)
    _choice(data, "tone", VIZ_TONES, False)
    _choice(data, "icon", ICONS, False)
    style = _choice(data, "style", STYLES, False)
    series = _list(data, "series", SERIES, True)
    if not series:
        raise Rejected("series is empty")
    bounds = BAR_POINTS if style == "bar" else LINE_POINTS
    if style == "bar" and len(series) > 1:
        raise Rejected("series has too many entries")
    for entry in series:
        _points(entry, "points", bounds, True)
        _choice(entry, "tone", VIZ_TONES, False, "series.tone")
    if style == "bar":
        _number(data, "highlight", 0, BAR_POINTS[1] - 1, False)
    _number(data, "base", 0, SCALE, False)
    _ticks(data, "y", Y_TICKS, 8)
    _ticks(data, "x", X_TICKS, 6)
    _text(data, "source", 32)


def check_stat(data: dict) -> None:
    _text(data, "label", 24)
    _text(data, "value", 12, True)
    _text(data, "change", 20)
    _choice(data, "tone", VIZ_TONES, False)
    _choice(data, "icon", ICONS, False)
    _text(data, "sub", 32)
    _points(data, "spark", SPARK_POINTS, False)
    _text(data, "source", 32)


def check_side(data: dict, key: str) -> None:
    side = data.get(key)
    if not isinstance(side, dict):
        raise Rejected(f"{key} is not an object")
    _text(side, "name", 14, True, f"{key}.name")
    _text(side, "abbr", 4, True, f"{key}.abbr")
    _number(side, "score", 0, 999, False, f"{key}.score")
    _color(side, "color", False, f"{key}.color")


def check_score(data: dict) -> None:
    _text(data, "league", 24)
    _choice(data, "icon", ICONS, False)
    _text(data, "status", 12, True)
    live = data.get("live")
    if live is not None and not isinstance(live, bool):
        raise Rejected("live is not a boolean")
    check_side(data, "home")
    check_side(data, "away")
    for event in _list(data, "events", EVENTS, False):
        _choice(event, "side", SIDES, True, "events.side")
        _text(event, "text", 20, True, "events.text")
        _choice(event, "kind", EVENT_KINDS, False, "events.kind")
    _text(data, "note", 32)
    _text(data, "source", 32)


def check_table(data: dict) -> None:
    _text(data, "label", 24)
    _choice(data, "icon", ICONS, False)
    columns = _list(data, "columns", COLUMNS, True)
    if not columns:
        raise Rejected("columns is empty")
    for column in columns:
        _text(column, "text", 10, False, "columns.text")
        _choice(column, "align", ALIGNS, False, "columns.align")
    rows = _list(data, "rows", ROWS, True)
    if not rows:
        raise Rejected("rows is empty")
    for row in rows:
        cells = row.get("cells")
        if not isinstance(cells, list) or len(cells) != len(columns):
            raise Rejected("rows.cells does not match columns")
        for cell in cells:
            _text({"cell": cell}, "cell", 16, True, "rows.cells")
        _choice(row, "tone", VIZ_TONES, False, "rows.tone")
        _color(row, "color", False, "rows.color")
        _points(row, "spark", ROW_SPARK_POINTS, False)
        mark = row.get("mark")
        if mark is not None and not isinstance(mark, bool):
            raise Rejected("rows.mark is not a boolean")
    _text(data, "source", 32)


def check_bitmap(data: dict) -> dict:
    bitmap = data.get("bitmap")
    if not isinstance(bitmap, dict):
        raise Rejected("bitmap is not an object")
    if not isinstance(bitmap.get("id"), str) or not BITMAP_ID.fullmatch(bitmap["id"]):
        raise Rejected("bitmap.id is not a valid id")
    w = _number(bitmap, "w", 1, IMAGE_W, True, "bitmap.w")
    h = _number(bitmap, "h", 1, IMAGE_H, True, "bitmap.h")
    frames = _number(bitmap, "frames", 1, IMAGE_FRAMES, False, "bitmap.frames") or 1
    _number(bitmap, "fps", 1, IMAGE_FPS, False, "bitmap.fps")
    scale = _number(bitmap, "scale", 1, IMAGE_SCALE, False, "bitmap.scale") or 1
    _number(bitmap, "colors", 1, 256, True, "bitmap.colors")
    _number(bitmap, "bytes", 1, IMAGE_BYTES, True, "bitmap.bytes")
    crc = bitmap.get("crc")
    if isinstance(crc, bool) or not isinstance(crc, int) or not 0 <= crc < 2**32:
        raise Rejected("bitmap.crc is not a 32-bit checksum")
    _number(bitmap, "clear", 0, 255, False, "bitmap.clear")
    if w * h * frames > IMAGE_PIXELS:
        raise Rejected("bitmap has too many pixels")
    if w * scale > IMAGE_W or h * scale > IMAGE_H:
        raise Rejected("bitmap.scale makes it too big")
    return bitmap


def check_image(data: dict) -> None:
    _choice(data, "layout", IMAGE_LAYOUTS, False)
    _text(data, "title", 24)
    _text(data, "caption", 48)
    _text(data, "source", 32)
    check_bitmap(data)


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
    elif kind == "chart":
        check_chart(data)
    elif kind == "stat":
        check_stat(data)
    elif kind == "score":
        check_score(data)
    elif kind == "table":
        check_table(data)
    elif kind == "image":
        check_image(data)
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


def check_chunk(message: dict) -> bytes:
    if not isinstance(message.get("id"), str) or not BITMAP_ID.fullmatch(message["id"]):
        raise Rejected("id is not a valid id")
    count = _number(message, "count", 1, BITMAP_CHUNKS, True)
    index = _number(message, "index", 0, BITMAP_CHUNKS - 1, True)
    if index >= count:
        raise Rejected("index is not below count")
    data = message.get("data")
    if not isinstance(data, str) or not data:
        raise Rejected("data is not a string")
    if len(data) > 4 * BITMAP_CHUNK // 3 + 4:
        raise Rejected("data is too long")
    try:
        raw = base64.b64decode(data.encode("ascii"), validate=True)
    except (binascii.Error, UnicodeEncodeError) as error:
        raise Rejected("data is not base64") from error
    if not raw or len(raw) > BITMAP_CHUNK:
        raise Rejected("data is too long")
    return raw


def frame_limit(message: dict) -> int:
    if message.get("type") == "bitmap":
        return CHUNK_FRAME_LIMIT
    if message.get("type") != "glance" and message.get("kind") in VISUAL_KINDS:
        return VISUAL_FRAME_LIMIT
    return FRAME_LIMIT


def verdict(message: dict) -> str:
    if len(json.dumps(message, separators=(",", ":")).encode()) > frame_limit(message):
        return "reject"
    try:
        if message.get("type") == "bitmap":
            check_chunk(message)
            return "show"
        if message.get("type") == "glance":
            check_glance(message)
            return "show"
        return check_card(message)
    except Rejected:
        return "reject"
