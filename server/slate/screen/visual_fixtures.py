import math

import numpy as np

from slate.screen.bitmaps import build, pixel_art

CAT = [
    "................",
    "..k..........k..",
    "..kk........kk..",
    "..kok......kok..",
    "..koookkkkooook.",
    "..kooooooooooook",
    ".koowwkooookwwok",
    ".kooggkooookggok",
    ".koooooopooooook",
    ".kooowoooooowook",
    "..koooowwwwooook",
    "...kkoooooooook.",
    "....kooooooook..",
    "....kokookooko..",
    "....kk.kk.kk.kk.",
    "................",
]
CAT_BLINK = [row.replace("gg", "kk") if i == 7 else row for i, row in enumerate(CAT)]
CAT_PALETTE = {
    "k": "#2B2118",
    "o": "#F2A541",
    "w": "#FFF4E0",
    "g": "#3DDC84",
    "p": "#FF7AA2",
}


def cat():
    return pixel_art([CAT, CAT, CAT, CAT_BLINK], CAT_PALETTE, fps=4)


def sunset(w: int = 224, h: int = 184):
    y, x = np.mgrid[0:h, 0:w]
    sky = np.clip(y * 255 // h, 0, 255)
    sun = (x - 150) ** 2 + (y - 80) ** 2 < 30**2
    sea = y > 120 + (np.sin(x / 9.0) * 3).astype(int)
    r = np.where(sun, 255, np.where(sea, 20 + sky // 6, 255 - sky // 3))
    g = np.where(sun, 200, np.where(sea, 40 + sky // 5, 120 - sky // 3))
    b = np.where(sun, 80, np.where(sea, 90 + sky // 3, 90 + sky // 4))
    rgb = np.stack([r, g, b], -1).astype(np.int64)
    q = (rgb[..., 0] >> 4) * 256 + (rgb[..., 1] >> 4) * 16 + (rgb[..., 2] >> 4)
    keys, indices = np.unique(q, return_inverse=True)
    keys = keys[:256]
    palette = [
        int(
            ((k // 256 * 17 >> 3) << 11)
            | ((k // 16 % 16 * 17 >> 2) << 5)
            | (k % 16 * 17 >> 3)
        )
        for k in keys
    ]
    indices = np.minimum(indices.reshape(h, w), len(palette) - 1).astype(np.uint8)
    return build(palette, indices[None], 1, 1, None)


def wave(
    n: int, seed: float, drift: float, low: int = 80, high: int = 920
) -> list[int]:
    values = [
        math.sin(i / (n / 6.0) + seed) * 0.35
        + math.sin(i / 2.3 + seed * 2) * 0.08
        + drift * i / n
        for i in range(n)
    ]
    lo, hi = min(values), max(values)
    return [low + int((v - lo) * (high - low) / (hi - lo)) for v in values]


def image_card(bitmap, **fields) -> dict:
    card = {"kind": "image", "bitmap": bitmap.meta("b1"), "blob": bitmap.blob}
    card.update(fields)
    return card


STOCK_WEEK = {
    "kind": "chart",
    "label": "Apple, past week",
    "icon": "show_chart",
    "value": "$351.14",
    "change": "+2.4%",
    "tone": "up",
    "style": "area",
    "series": [{"points": wave(65, 0.3, 0.5)}],
    "base": 210,
    "y": [
        {"at": 900, "text": "355"},
        {"at": 500, "text": "350"},
        {"at": 100, "text": "345"},
    ],
    "x": [
        {"at": 0, "text": "Wed"},
        {"at": 250, "text": "Thu"},
        {"at": 500, "text": "Fri"},
        {"at": 750, "text": "Mon"},
        {"at": 1000, "text": "Tue"},
    ],
    "source": "Nasdaq, Dec 1 2:22 PM ET",
}
STOCK_DAY = {
    "kind": "chart",
    "label": "S&P 500, today",
    "icon": "insights",
    "value": "6,842.10",
    "change": "-0.6%",
    "tone": "down",
    "style": "line",
    "series": [{"points": wave(78, 2.0, -0.6)}],
    "base": 820,
    "y": [{"at": 850, "text": "6,880"}, {"at": 150, "text": "6,830"}],
    "x": [
        {"at": 0, "text": "9:30"},
        {"at": 470, "text": "12:00"},
        {"at": 1000, "text": "4:00"},
    ],
    "source": "Yahoo Finance, 2:24 PM ET",
}
BARS = {
    "kind": "chart",
    "label": "Arsenal goals, last 8",
    "icon": "bar_chart",
    "value": "19 goals",
    "tone": "info",
    "style": "bar",
    "series": [{"points": [500, 250, 750, 1000, 250, 500, 0, 750]}],
    "highlight": 7,
    "y": [{"at": 1000, "text": "4"}, {"at": 500, "text": "2"}],
    "x": [{"at": 0, "text": "Oct 4"}, {"at": 1000, "text": "Nov 29"}],
    "source": "ESPN",
}
STAT = {
    "kind": "stat",
    "label": "Bitcoin",
    "icon": "currency_bitcoin",
    "value": "$91,204",
    "change": "+3.1% today",
    "tone": "up",
    "sub": "High $91,880, low $88,120",
    "spark": wave(48, 1.1, 0.7),
    "source": "CoinGecko, 2:25 PM ET",
}
SCORE_LIVE = {
    "kind": "score",
    "league": "Premier League",
    "icon": "sports_soccer",
    "status": "72'",
    "live": True,
    "home": {"name": "Arsenal", "abbr": "ARS", "score": 2, "color": "EF0107"},
    "away": {"name": "Chelsea", "abbr": "CHE", "score": 1, "color": "034694"},
    "events": [
        {"side": "home", "text": "Saka 23'", "kind": "goal"},
        {"side": "away", "text": "Palmer 41' (P)", "kind": "penalty"},
        {"side": "home", "text": "Havertz 66'", "kind": "goal"},
        {"side": "away", "text": "Caicedo 70'", "kind": "red_card"},
    ],
    "source": "ESPN, 3:41 PM",
}
SCORE_PRE = {
    "kind": "score",
    "league": "Champions League",
    "icon": "emoji_events",
    "status": "Wed 3:00 PM",
    "home": {"name": "Real Madrid", "abbr": "RMA", "color": "FEBE10"},
    "away": {"name": "Man City", "abbr": "MNC", "color": "6CABDD"},
    "note": "Santiago Bernabeu",
    "source": "ESPN, kickoff in your time",
}
TABLE = {
    "kind": "table",
    "label": "Premier League",
    "icon": "leaderboard",
    "columns": [
        {"text": "TEAM", "align": "left"},
        {"text": "P"},
        {"text": "GD"},
        {"text": "PTS"},
    ],
    "rows": [
        {"cells": ["1  Arsenal", "13", "+19", "30"], "color": "EF0107", "mark": True},
        {"cells": ["2  Man City", "13", "+14", "26"], "color": "6CABDD"},
        {"cells": ["3  Chelsea", "13", "+11", "24"], "color": "034694"},
        {"cells": ["4  Aston Villa", "13", "+6", "24"], "color": "670E36"},
        {"cells": ["5  Liverpool", "13", "+3", "22"], "color": "C8102E"},
        {"cells": ["6  Brighton", "13", "+4", "21"], "color": "0057B8"},
    ],
    "source": "ESPN, Dec 1",
}
WATCHLIST = {
    "kind": "table",
    "label": "Your stocks today",
    "icon": "trending_up",
    "columns": [{"text": "", "align": "left"}, {"text": "PRICE"}, {"text": "DAY"}],
    "rows": [
        {
            "cells": ["AAPL", "351.14", "-0.8%"],
            "tone": "down",
            "spark": wave(24, 0.2, -0.5),
        },
        {
            "cells": ["NVDA", "212.40", "+1.9%"],
            "tone": "up",
            "spark": wave(24, 1.5, 0.8),
        },
        {
            "cells": ["MSFT", "538.02", "+0.4%"],
            "tone": "up",
            "spark": wave(24, 2.5, 0.2),
        },
        {
            "cells": ["TSLA", "402.77", "-2.3%"],
            "tone": "down",
            "spark": wave(24, 0.9, -0.9),
        },
    ],
    "source": "Nasdaq, 2:22 PM ET",
}


def photo_card() -> dict:
    return image_card(
        sunset(),
        layout="photo",
        title="Sunset over Monterey Bay",
        caption="Photo from Wikimedia Commons",
    )


def art_card(elapsed_ms: int = 0) -> dict:
    return image_card(
        cat(),
        layout="art",
        title="Pixel cat",
        caption="16x16, 5 colors, blinks",
        elapsed_ms=elapsed_ms,
    )
