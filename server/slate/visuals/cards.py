import logging
import math
import os
import unicodedata
import zoneinfo
from datetime import datetime

from slate.screen.cards import (
    BAR_POINTS,
    LINE_POINTS,
    ROW_SPARK_POINTS,
    ROWS,
    SCALE,
    SPARK_POINTS,
    verdict,
)
from slate.time_zone import DEFAULT_ZONE
from slate.visuals.market import Series
from slate.visuals.sports import Match, Standings

logger = logging.getLogger("slate.visuals.cards")
CARD_TTL_SECONDS = 120
PAD = 0.08
SPAN_WORDS = {
    "day": "today",
    "week": "past week",
    "month": "past month",
    "year": "past year",
    "five_years": "past 5 years",
}
CURRENCY = {"USD": "$", "EUR": "E", "GBP": "L", "JPY": "Y"}
FLAT_PERCENT = 0.05


def zone() -> zoneinfo.ZoneInfo:
    try:
        return zoneinfo.ZoneInfo(os.getenv("SLATE_TIME_ZONE", DEFAULT_ZONE))
    except zoneinfo.ZoneInfoNotFoundError:
        logger.error("slate.visuals.cards: unknown SLATE_TIME_ZONE, using UTC")
        return zoneinfo.ZoneInfo("UTC")


def ascii_only(text: str) -> str:
    folded = unicodedata.normalize("NFKD", text)
    kept = []
    for ch in folded:
        if unicodedata.combining(ch):
            continue
        kept.append(ch if 32 <= ord(ch) <= 126 else " ")
    return "".join(kept)


def clip(text: str, limit: int) -> str:
    text = ascii_only(text)
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    return text[:limit].rstrip(" ,.-")


def clock(moment: datetime) -> str:
    hour = moment.hour % 12 or 12
    return f"{hour}:{moment.minute:02d} {'AM' if moment.hour < 12 else 'PM'}"


def stamp(epoch: int, now: float | None = None) -> str:
    local = datetime.fromtimestamp(epoch, zone())
    today = datetime.fromtimestamp(now or datetime.now().timestamp(), zone()).date()
    name = local.tzname() or ""
    text = clock(local)
    if local.date() != today:
        text = f"{local.strftime('%b')} {local.day}, {text}"
    return f"{text} {name}".strip()


def tone_of(change_percent: float) -> str:
    if abs(change_percent) < FLAT_PERCENT:
        return "flat"
    return "up" if change_percent > 0 else "down"


def thin(values: list, limit: int) -> list:
    if len(values) <= limit:
        return list(values)
    picks = [round(i * (len(values) - 1) / (limit - 1)) for i in range(limit)]
    return [values[i] for i in picks]


def bounds(values: list[float]) -> tuple[float, float]:
    lo, hi = min(values), max(values)
    if hi - lo < 1e-9:
        spread = abs(hi) * 0.01 or 1.0
        return lo - spread, hi + spread
    margin = (hi - lo) * PAD
    return lo - margin, hi + margin


def scaled(values: list[float], lo: float, hi: float) -> list[int]:
    return [
        min(SCALE, max(0, round((value - lo) * SCALE / (hi - lo)))) for value in values
    ]


def nice_step(span: float, count: int) -> float:
    raw = span / max(count, 1)
    power = 10 ** math.floor(math.log10(raw))
    for factor in (1, 2, 2.5, 5, 10):
        if raw <= factor * power:
            return factor * power
    return 10 * power


def number(value: float, decimals: int) -> str:
    if abs(value) >= 100_000:
        return f"{value / 1000:,.0f}K"
    return f"{value:,.{decimals}f}"


def ticks(lo: float, hi: float, count: int = 3) -> list[dict]:
    step = nice_step(hi - lo, count + 1)
    decimals = max(0, -math.floor(math.log10(step))) if step < 1 else 0
    first = math.ceil(lo / step) * step
    found = []
    value = first
    while value <= hi + 1e-9 and len(found) < 4:
        at = round((value - lo) * SCALE / (hi - lo))
        if 60 <= at <= 960:
            found.append({"at": at, "text": number(value, decimals)[:8]})
        value += step
    if len(found) > count:
        found = found[:: math.ceil(len(found) / count)]
    return found


def price(value: float, currency: str, kind: str) -> str:
    sign = "" if kind == "index" else CURRENCY.get(currency, "")
    if abs(value) >= 10_000:
        text = f"{value:,.0f}"
    elif abs(value) >= 1:
        text = f"{value:,.2f}"
    else:
        text = f"{value:.4g}"
    return clip(f"{sign}{text}", 12)


def percent(value: float) -> str:
    return f"{'+' if value >= 0 else '-'}{abs(value):.1f}%"


def short_name(series: Series) -> str:
    if series.kind in ("stock", "etf", "fund"):
        return series.symbol
    return series.name


def time_ticks(series: Series, times: list[int]) -> list[dict]:
    local = [datetime.fromtimestamp(t, zone()) for t in times]
    n = len(local)
    if n < 2:
        return []
    found = []
    previous = None
    for i, moment in enumerate(local):
        if series.span == "day":
            key = moment.hour if moment.hour % 2 == 0 else None
            text = f"{moment.hour % 12 or 12}{'a' if moment.hour < 12 else 'p'}"
        elif series.span == "week":
            key = moment.date()
            text = moment.strftime("%a")
        elif series.span == "month":
            key = moment.isocalendar()[1]
            text = f"{moment.strftime('%b')} {moment.day}"
        elif series.span == "year":
            key = moment.month if moment.month % 3 == 1 else None
            text = moment.strftime("%b")
        else:
            key = moment.year
            text = str(moment.year)
        if key is None or key == previous:
            continue
        if previous is not None or series.span in ("week", "five_years"):
            found.append({"at": round(i * SCALE / (n - 1)), "text": text[:6]})
        previous = key
    return found[:6]


def stock_chart(series: Series) -> dict:
    points = thin(series.points, LINE_POINTS[1])
    if len(points) < 2:
        raise ValueError("a chart needs at least two prices")
    times = [t for t, _ in points]
    values = [v for _, v in points]
    day = series.span == "day"
    reference = [series.reference] if day and series.reference else []
    if reference:
        spread = max(values) - min(values)
        wider = max(values + reference) - min(values + reference)
        if spread > 0 and wider > 2 * spread:
            reference = []
    lo, hi = bounds(values + reference)
    data = {
        "label": clip(f"{short_name(series)}, {SPAN_WORDS[series.span]}", 24),
        "icon": "currency_bitcoin" if series.kind == "crypto" else "show_chart",
        "value": price(series.last, series.currency, series.kind),
        "change": percent(series.change_percent),
        "tone": tone_of(series.change_percent),
        "style": "line" if day else "area",
        "series": [{"points": scaled(values, lo, hi)}],
        "y": ticks(lo, hi),
        "x": time_ticks(series, times),
        "source": clip(f"{series.source}, {stamp(series.as_of)}", 32),
    }
    if reference:
        data["base"] = scaled(reference, lo, hi)[0]
    return card("chart", data)


def stock_stat(series: Series) -> dict:
    values = [v for _, v in thin(series.points, SPARK_POINTS[1])]
    lo, hi = bounds(values)
    data = {
        "label": clip(series.name, 24),
        "icon": "currency_bitcoin" if series.kind == "crypto" else "show_chart",
        "value": price(series.last, series.currency, series.kind),
        "change": clip(
            f"{percent(series.change_percent)} {SPAN_WORDS[series.span]}", 20
        ),
        "tone": tone_of(series.change_percent),
        "sub": clip(
            f"High {price(max(values), series.currency, series.kind)}, "
            f"low {price(min(values), series.currency, series.kind)}",
            32,
        ),
        "source": clip(f"{series.source}, {stamp(series.as_of)}", 32),
    }
    if len(values) >= 2:
        data["spark"] = scaled(values, lo, hi)
    return card("stat", data)


def watchlist(all_series: list[Series], label: str = "") -> dict:
    rows = []
    for series in all_series[:ROWS]:
        values = [v for _, v in thin(series.points, ROW_SPARK_POINTS[1])]
        row = {
            "cells": [
                clip(short_name(series), 16),
                price(series.last, series.currency, series.kind).lstrip("$"),
                percent(series.change_percent),
            ],
            "tone": tone_of(series.change_percent),
        }
        if len(values) >= 2:
            lo, hi = bounds(values)
            row["spark"] = scaled(values, lo, hi)
        rows.append(row)
    span = all_series[0].span if all_series else "day"
    newest = max((s.as_of for s in all_series), default=0)
    sources = sorted({s.source for s in all_series})
    data = {
        "label": clip(label or f"Stocks, {SPAN_WORDS[span]}", 24),
        "icon": "trending_up",
        "columns": [
            {"text": "", "align": "left"},
            {"text": "PRICE"},
            {"text": "DAY" if span == "day" else "CHANGE"},
        ],
        "rows": rows,
        "source": clip(f"{' and '.join(sources)}, {stamp(newest)}", 32),
    }
    return card("table", data)


def plain_chart(
    title: str,
    values: list[float],
    labels: list[str],
    style: str,
    source: str,
    unit: str = "",
    value: str = "",
    highlight: int | None = None,
) -> dict:
    limit = BAR_POINTS[1] if style == "bar" else LINE_POINTS[1]
    picked = list(zip(values, labels or [""] * len(values), strict=False))
    if style != "bar":
        picked = thin(picked, limit)
    elif len(picked) > limit:
        raise ValueError(f"a bar chart shows at most {limit} bars")
    numbers = [v for v, _ in picked]
    names = [name for _, name in picked]
    if style == "bar":
        lo, hi = min(0.0, min(numbers)), max(numbers) or 1.0
    else:
        lo, hi = bounds(numbers)
    data = {
        "label": clip(title, 24),
        "icon": "bar_chart" if style == "bar" else "show_chart",
        "style": style,
        "series": [{"points": scaled(numbers, lo, hi)}],
        "tone": "info",
        "y": [dict(t, text=clip(t["text"] + unit, 8)) for t in ticks(lo, hi)],
        "source": clip(source, 32),
    }
    if value:
        data["value"] = clip(value, 12)
    if names and any(names):
        n = len(names)
        marks = sorted({0, n - 1} | ({n // 2} if n > 4 else set()))
        if n <= 7:
            marks = list(range(n))
        data["x"] = [
            {"at": round(i * SCALE / max(n - 1, 1)), "text": clip(names[i], 6)}
            for i in marks
            if names[i]
        ][:6]
    if style == "bar" and highlight is not None and 0 <= highlight < len(numbers):
        data["highlight"] = highlight
    return card("chart", data)


def card(kind: str, data: dict) -> dict:
    message = {"type": "card", "turn_id": "check", "kind": kind, "data": data}
    message["ttl_s"] = CARD_TTL_SECONDS
    if verdict(message) != "show":
        logger.error(
            "slate.visuals.cards: built a %s card the board would refuse", kind
        )
        raise ValueError(f"the {kind} card does not fit the screen")
    return {"kind": kind, "ttl_s": CARD_TTL_SECONDS, "data": data}


SPORT_ICONS = {
    "soccer": "sports_soccer",
    "basketball": "sports_basketball",
    "football": "sports_football",
    "baseball": "sports_baseball",
    "hockey": "sports_hockey",
}
EVENT_MARKS = {"penalty": " (P)", "own_goal": " (OG)"}


def kickoff(at: int, now: float | None = None) -> str:
    local = datetime.fromtimestamp(at, zone())
    today = datetime.fromtimestamp(now or datetime.now().timestamp(), zone()).date()
    if local.date() == today:
        return clock(local)
    return clip(f"{local.strftime('%a')} {clock(local)}", 12)


def surname(player: str) -> str:
    parts = player.split()
    return parts[-1] if len(parts) > 1 else player


def score_status(match: Match, now: float | None = None) -> str:
    if match.state == "pre" and not match.detail.lower().startswith(("postp", "canc")):
        return kickoff(match.kickoff, now)
    if match.state == "in" and match.sport == "soccer" and match.clock:
        return clip(match.clock, 12)
    return clip(match.detail, 12)


def score_card(match: Match, now: float | None = None) -> dict:
    sides = {}
    for key, side in (("home", match.home), ("away", match.away)):
        entry = {
            "name": clip(side.short or side.name, 14),
            "abbr": clip(side.abbreviation or side.short[:3].upper(), 4),
        }
        if match.state != "pre" and side.score is not None:
            entry["score"] = max(0, min(999, side.score))
        if side.color:
            entry["color"] = side.color.upper()
        sides[key] = entry
    events = []
    for event in match.events:
        text = (
            f"{surname(event.player)} {event.minute}{EVENT_MARKS.get(event.kind, '')}"
        )
        events.append({"side": event.side, "text": clip(text, 20), "kind": event.kind})
    data = {
        "league": clip(match.league_name, 24),
        "icon": SPORT_ICONS.get(match.sport, "emoji_events"),
        "status": score_status(match, now),
        "live": match.state == "in",
        "home": sides["home"],
        "away": sides["away"],
        "events": events[:6],
        "note": clip(match.venue, 32),
        "source": clip(f"{match.source}, {stamp(match.fetched_at, now)}", 32),
    }
    return card("score", data)


def scores_table(matches: list[Match], now: float | None = None) -> dict:
    order = {"in": 0, "pre": 2, "post": 1}
    picked = sorted(matches, key=lambda m: (order.get(m.state, 3), m.kickoff))[:ROWS]
    picked.sort(key=lambda m: m.kickoff)
    rows = []
    for match in picked:
        if match.state == "pre":
            score = kickoff(match.kickoff, now)
            status = ""
        else:
            score = f"{match.home.score}-{match.away.score}"
            status = score_status(match, now)
        teams = f"{match.home.abbreviation} v {match.away.abbreviation}"
        row = {"cells": [clip(teams, 16), clip(score, 16), clip(status, 16)]}
        if match.state == "in":
            row["mark"] = True
            row["tone"] = "down"
        rows.append(row)
    first = matches[0]
    data = {
        "label": clip(first.league_name, 24),
        "icon": SPORT_ICONS.get(first.sport, "emoji_events"),
        "columns": [
            {"text": "MATCH", "align": "left"},
            {"text": "SCORE"},
            {"text": ""},
        ],
        "rows": rows,
        "source": clip(f"{first.source}, {stamp(first.fetched_at, now)}", 32),
    }
    return card("table", data)


def signed(value: int | None) -> str:
    if value is None:
        return ""
    return f"+{value}" if value > 0 else str(value)


def standings_table(
    standings: Standings, team: str = "", now: float | None = None
) -> dict:
    rows = standings.rows
    wanted = team.lower()
    focus = next(
        (
            i
            for i, row in enumerate(rows)
            if wanted
            and (wanted in row.team.lower() or wanted == row.abbreviation.lower())
        ),
        None,
    )
    start = 0 if focus is None else max(0, min(focus - 2, len(rows) - ROWS))
    window = rows[start : start + ROWS]
    soccer = any(row.points is not None for row in window)
    table_rows = []
    for i, row in enumerate(window, start):
        if soccer:
            cells = [
                f"{row.rank}  {row.team}",
                str(row.played),
                signed(row.goal_difference),
                str(row.points if row.points is not None else ""),
            ]
        else:
            cells = [f"{row.rank}  {row.team}", str(row.wins), str(row.losses)]
        entry = {"cells": [clip(cell, 16) for cell in cells]}
        if row.color:
            entry["color"] = row.color.upper()
        if focus is not None and i == focus:
            entry["mark"] = True
        table_rows.append(entry)
    columns = (
        [
            {"text": "TEAM", "align": "left"},
            {"text": "P"},
            {"text": "GD"},
            {"text": "PTS"},
        ]
        if soccer
        else [{"text": "TEAM", "align": "left"}, {"text": "W"}, {"text": "L"}]
    )
    data = {
        "label": clip(standings.league_name, 24),
        "icon": "leaderboard",
        "columns": columns,
        "rows": table_rows,
        "source": clip(
            f"{standings.source}, {stamp(int(now or datetime.now().timestamp()), now)}",
            32,
        ),
    }
    return card("table", data)
