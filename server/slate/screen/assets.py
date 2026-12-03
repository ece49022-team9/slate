import functools
import math
from dataclasses import dataclass
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[3]
FONTS = ROOT / "firmware/fonts"
HEADER = ROOT / "firmware/main/tft_assets.h"
SOURCE = ROOT / "firmware/main/tft_assets.cpp"
DEGREE = "\x7f"
PRINTABLE = "".join(chr(c) for c in range(32, 127))
UI_CHARS = PRINTABLE + DEGREE
CLOCK_CHARS = "0123456789: -"
SUPERSAMPLE = 8


@dataclass(frozen=True)
class FontSpec:
    role: str
    file: str
    size: int
    bpp: int = 4
    chars: str = UI_CHARS
    tracking: float = 0.0


FONT_SPECS = [
    FontSpec("status", "Inter-Medium.ttf", 13),
    FontSpec("small", "Inter-Medium.ttf", 12),
    FontSpec("label", "Inter-SemiBold.ttf", 11, tracking=0.8),
    FontSpec("body", "Inter-Medium.ttf", 15),
    FontSpec("title", "Inter-SemiBold.ttf", 20),
    FontSpec("big", "Inter-SemiBold.ttf", 44),
    FontSpec("huge", "Inter-SemiBold.ttf", 60, chars=CLOCK_CHARS),
    FontSpec("pixel", "unscii-16.ttf", 16, bpp=1, chars=PRINTABLE),
]


@dataclass
class Glyph:
    mask: np.ndarray
    x: int
    y: int
    advance16: int


@dataclass
class Font:
    role: str
    size: int
    bpp: int
    ascent: int
    glyphs: dict[str, Glyph]

    @property
    def levels(self) -> int:
        return (1 << self.bpp) - 1

    def advance16(self, ch: str) -> int:
        glyph = self.glyphs.get(ch)
        return glyph.advance16 if glyph else 0

    def width(self, text: str) -> int:
        return sum(self.advance16(ch) for ch in text) // 16


def bake_font(spec: FontSpec) -> Font:
    from PIL import Image, ImageDraw, ImageFont

    face = ImageFont.truetype(str(FONTS / spec.file), spec.size)
    ascent, _ = face.getmetrics()
    levels = (1 << spec.bpp) - 1
    glyphs = {}
    for ch in spec.chars:
        drawn = "°" if ch == DEGREE else ch
        pad = spec.size * 2
        image = Image.new("L", (spec.size * 4, spec.size * 4), 0)
        draw = ImageDraw.Draw(image)
        if spec.bpp == 1:
            draw.fontmode = "1"
        draw.text((pad, pad + ascent), drawn, font=face, fill=255, anchor="ls")
        box = image.getbbox()
        advance16 = round((face.getlength(drawn) + spec.tracking) * 16)
        if box is None:
            glyphs[ch] = Glyph(np.zeros((0, 0), np.uint8), 0, 0, advance16)
            continue
        pixels = np.asarray(image.crop(box), dtype=np.uint16)
        mask = ((pixels * levels + 127) // 255).astype(np.uint8)
        glyphs[ch] = Glyph(mask, box[0] - pad, box[1] - pad - ascent, advance16)
    return Font(spec.role, spec.size, spec.bpp, ascent, glyphs)


def coverage(width: int, height: int, draw_fn) -> np.ndarray:
    from PIL import Image, ImageDraw

    s = SUPERSAMPLE
    image = Image.new("L", (width * s, height * s), 0)
    draw_fn(ImageDraw.Draw(image), s)
    small = image.resize((width, height), Image.BOX)
    pixels = np.asarray(small, dtype=np.uint16)
    return ((pixels * 15 + 127) // 255).astype(np.uint8)


@dataclass
class Icon:
    name: str
    width: int
    height: int
    layers: list[tuple[np.ndarray, int]]


def wifi(name: str, size: int) -> Icon:
    w, h = size, int(size * 0.78)
    cx, by = w / 2, h - 1.2
    radii = [h * 0.22, h * 0.55, h * 0.88]

    def arc(n):
        def fn(d, s):
            if n == 0:
                r = radii[0] * 0.55
                d.ellipse(
                    [(cx - r) * s, (by - r) * s, (cx + r) * s, (by + r) * s], fill=255
                )
                return
            r = radii[n] + 0.9
            d.pieslice(
                [(cx - r) * s, (by - r) * s, (cx + r) * s, (by + r) * s],
                225,
                315,
                fill=255,
            )
            r2 = r - 1.9
            d.pieslice(
                [(cx - r2) * s, (by - r2) * s, (cx + r2) * s, (by + r2) * s],
                225,
                315,
                fill=0,
            )

        return coverage(w, h, fn)

    slash = coverage(
        w,
        h,
        lambda d, s: d.line(
            [(1 * s, 0), ((w - 2) * s, (h - 0.5) * s)], fill=255, width=int(1.8 * s)
        ),
    )
    return Icon(name, w, h, [(arc(0), 0), (arc(1), 1), (arc(2), 2), (slash, 9)])


def mic() -> Icon:
    w, h = 12, 15

    def body(d, s):
        d.rounded_rectangle([3.5 * s, 0, 8.5 * s, 9.5 * s], radius=2.5 * s, fill=255)
        d.arc([1 * s, 3 * s, 11 * s, 12 * s], 0, 180, fill=255, width=int(1.4 * s))
        d.line([(6 * s, 11.5 * s), (6 * s, 14.5 * s)], fill=255, width=int(1.4 * s))
        d.line([(3.5 * s, 14.3 * s), (8.5 * s, 14.3 * s)], fill=255, width=int(1.4 * s))

    whole = coverage(w, h, body)
    cut = coverage(
        w,
        h,
        lambda d, s: d.line(
            [(0.5 * s, 0.5 * s), (11.5 * s, 14.5 * s)], fill=255, width=int(3.6 * s)
        ),
    )
    open_body = np.clip(whole.astype(np.int16) - cut, 0, 15).astype(np.uint8)
    slash = coverage(
        w,
        h,
        lambda d, s: d.line(
            [(0.8 * s, 0.8 * s), (11.2 * s, 14.2 * s)], fill=255, width=int(1.5 * s)
        ),
    )
    return Icon("mic", w, h, [(whole, 0), (open_body, 1), (slash, 9)])


def battery() -> Icon:
    w, h = 23, 11

    def shell(d, s):
        d.rounded_rectangle(
            [0.5 * s, 0.5 * s, 20.5 * s, 10.5 * s],
            radius=2.6 * s,
            outline=255,
            width=int(1.2 * s),
        )
        d.rounded_rectangle(
            [21.2 * s, 3.5 * s, 22.8 * s, 7.5 * s], radius=0.8 * s, fill=255
        )

    bolt = coverage(
        w,
        h,
        lambda d, s: d.polygon(
            [
                (12 * s, 0.5 * s),
                (6.5 * s, 6 * s),
                (10 * s, 6 * s),
                (8.5 * s, 10.5 * s),
                (14.5 * s, 4.6 * s),
                (11 * s, 4.6 * s),
            ],
            fill=255,
        ),
    )
    return Icon("battery", w, h, [(coverage(w, h, shell), 0), (bolt, 7)])


def bluetooth() -> Icon:
    size = 18
    w, h = int(size * 0.62), size

    def fn(d, s):
        points = [
            (1.2, 0.27),
            (w - 1.6, 0.72),
            (w / 2, 0.97),
            (w / 2, 0.03),
            (w - 1.6, 0.27),
        ]
        points.append((1.2, 0.72))
        p = [(x * s, y * h * s) for x, y in points]
        p[2] = (w / 2 * s, (h - 1) * s)
        p[3] = (w / 2 * s, 1 * s)
        d.line(p, fill=255, width=int(1.6 * s), joint="curve")

    return Icon("bluetooth", w, h, [(coverage(w, h, fn), 0)])


def symbol(kind: str, size: int) -> np.ndarray:
    s0 = size

    def dot(d, s, px, py, r):
        d.ellipse([(px - r) * s, (py - r) * s, (px + r) * s, (py + r) * s], fill=255)

    def fn(d, s):
        t = s0 * 0.13
        if kind == "check":
            points = [(0.18, 0.53), (0.42, 0.76), (0.84, 0.26)]
            d.line(
                [(x * s0 * s, y * s0 * s) for x, y in points],
                fill=255,
                width=int(t * s),
                joint="curve",
            )
            for px, py in (points[0], points[2]):
                dot(d, s, px * s0, py * s0, t / 2)
        elif kind == "x":
            for a, b in [((0.24, 0.24), (0.76, 0.76)), ((0.76, 0.24), (0.24, 0.76))]:
                d.line(
                    [(a[0] * s0 * s, a[1] * s0 * s), (b[0] * s0 * s, b[1] * s0 * s)],
                    fill=255,
                    width=int(t * s),
                )
                for px, py in (a, b):
                    dot(d, s, px * s0, py * s0, t / 2)
        elif kind == "bang":
            d.rounded_rectangle(
                [
                    (0.5 * s0 - t / 2) * s,
                    0.16 * s0 * s,
                    (0.5 * s0 + t / 2) * s,
                    0.62 * s0 * s,
                ],
                radius=t / 2 * s,
                fill=255,
            )
            dot(d, s, 0.5 * s0, 0.8 * s0, t * 0.62)

    return coverage(size, size, fn)


def symbol_icon(kind: str, size: int) -> Icon:
    if kind == "wifi":
        return wifi(f"wifi_off_{size}", size)
    return Icon(f"{kind}_{size}", size, size, [(symbol(kind, size), 0)])


WEATHER = ["clear", "partly_cloudy", "cloudy", "rain", "snow", "storm", "fog", "night"]
WEATHER_ROLES = {
    "sun": 0,
    "cloud": 1,
    "rain": 2,
    "snow": 3,
    "bolt": 4,
    "fog": 5,
    "moon": 6,
    "cut": 7,
}
WEATHER_COLORS = {
    0: "#FFC13B",
    1: "#D7DCE4",
    2: "#4FA3FF",
    3: "#E9EDF3",
    4: "#FFC13B",
    5: "#A3ACBA",
    6: "#F4E3A1",
}


def weather(kind: str, size: int) -> Icon:
    k = size / 32

    def sun(cx, cy, r, rays):
        def fn(d, s):
            q = k * s
            d.ellipse(
                [(cx - r) * q, (cy - r) * q, (cx + r) * q, (cy + r) * q], fill=255
            )
            if not rays:
                return
            for i in range(8):
                a = math.pi * i / 4
                inner, outer = r + 2.6, r + 5.2
                x0, y0 = cx + inner * math.cos(a), cy + inner * math.sin(a)
                x1, y1 = cx + outer * math.cos(a), cy + outer * math.sin(a)
                width = 2.0 * q
                d.line([(x0 * q, y0 * q), (x1 * q, y1 * q)], fill=255, width=int(width))
                for px, py in ((x0, y0), (x1, y1)):
                    rr = 1.0
                    d.ellipse(
                        [(px - rr) * q, (py - rr) * q, (px + rr) * q, (py + rr) * q],
                        fill=255,
                    )

        return fn

    def cloud(dx, dy, grow=0.0):
        def fn(d, s):
            q = k * s
            g = grow
            d.rounded_rectangle(
                [
                    (5 + dx - g) * q,
                    (16 + dy - g) * q,
                    (28 + dx + g) * q,
                    (25 + dy + g) * q,
                ],
                radius=(4.5 + g) * q,
                fill=255,
            )
            for cx, cy, r in ((12.5, 17, 6), (19.5, 14, 8)):
                rr = r + g
                d.ellipse(
                    [
                        (cx + dx - rr) * q,
                        (cy + dy - rr) * q,
                        (cx + dx + rr) * q,
                        (cy + dy + rr) * q,
                    ],
                    fill=255,
                )

        return fn

    def drops(fn_kind, dy):
        def fn(d, s):
            q = k * s
            for x in (11, 17, 23):
                if fn_kind == "rain":
                    d.line(
                        [
                            ((x + 1.2) * q, (24 + dy) * q),
                            ((x - 1.2) * q, (29.5 + dy) * q),
                        ],
                        fill=255,
                        width=int(2.0 * q),
                    )
                else:
                    r = 1.5
                    cy = 27 + dy + (1.5 if x == 17 else 0)
                    d.ellipse(
                        [(x - r) * q, (cy - r) * q, (x + r) * q, (cy + r) * q], fill=255
                    )

        return fn

    def bolt(d, s):
        q = k * s
        points = [
            (18, 19),
            (13, 26),
            (16.5, 26),
            (14.5, 31.5),
            (21, 23.5),
            (17.5, 23.5),
            (19.5, 19),
        ]
        d.polygon([(x * q, y * q) for x, y in points], fill=255)

    def fog(d, s):
        q = k * s
        for y, x0, x1 in ((11, 6, 26), (16.5, 4, 24), (22, 8, 28)):
            d.rounded_rectangle(
                [x0 * q, (y - 1.2) * q, x1 * q, (y + 1.2) * q], radius=1.2 * q, fill=255
            )

    def moon(d, s):
        q = k * s
        d.ellipse([7 * q, 6 * q, 27 * q, 26 * q], fill=255)
        d.ellipse([13 * q, 2 * q, 31 * q, 20 * q], fill=0)

    def mask(fn):
        return coverage(size, size, fn)

    if kind == "clear":
        layers = [(mask(sun(16, 16, 6.5, True)), WEATHER_ROLES["sun"])]
    elif kind == "partly_cloudy":
        layers = [
            (mask(sun(11.5, 11.5, 5.0, True)), WEATHER_ROLES["sun"]),
            (mask(cloud(1.5, 2, 1.6)), WEATHER_ROLES["cut"]),
            (mask(cloud(1.5, 2)), WEATHER_ROLES["cloud"]),
        ]
    elif kind == "cloudy":
        layers = [(mask(cloud(-0.5, 0)), WEATHER_ROLES["cloud"])]
    elif kind in ("rain", "snow"):
        layers = [
            (mask(cloud(-0.5, -4)), WEATHER_ROLES["cloud"]),
            (mask(drops(kind, 0)), WEATHER_ROLES[kind]),
        ]
    elif kind == "storm":
        layers = [
            (mask(cloud(-0.5, -5)), WEATHER_ROLES["cloud"]),
            (mask(bolt), WEATHER_ROLES["bolt"]),
        ]
    elif kind == "fog":
        layers = [(mask(fog), WEATHER_ROLES["fog"])]
    else:
        layers = [(mask(moon), WEATHER_ROLES["moon"])]
    return Icon(f"weather_{kind}_{size}", size, size, layers)


MATERIAL = {
    "trending_up": 0xE8E5,
    "trending_down": 0xE8E3,
    "trending_flat": 0xE8E4,
    "show_chart": 0xE6E1,
    "bar_chart": 0xE26B,
    "leaderboard": 0xF20C,
    "insights": 0xF092,
    "savings": 0xE2EB,
    "attach_money": 0xE227,
    "currency_bitcoin": 0xEBC5,
    "account_balance": 0xE84F,
    "sports_soccer": 0xEA2F,
    "sports_basketball": 0xEA26,
    "sports_football": 0xEA29,
    "sports_baseball": 0xEA51,
    "sports_hockey": 0xEA2B,
    "sports_tennis": 0xEA32,
    "sports_cricket": 0xEA27,
    "sports_golf": 0xEA2A,
    "sports_motorsports": 0xEA2D,
    "emoji_events": 0xEA23,
    "stadium": 0xEB90,
    "schedule": 0xE8B5,
    "calendar_today": 0xE935,
    "place": 0xE55F,
    "map": 0xE55B,
    "public": 0xE80B,
    "flag": 0xE153,
    "image": 0xE3F4,
    "photo_camera": 0xE412,
    "palette": 0xE40A,
    "brush": 0xE3AE,
    "music_note": 0xE405,
    "album": 0xE019,
    "star": 0xE838,
    "favorite": 0xE87D,
    "local_fire_department": 0xEF55,
    "bolt": 0xEA0B,
    "thermostat": 0xF076,
    "water_drop": 0xE798,
    "directions_car": 0xE531,
    "flight": 0xE539,
    "home": 0xE88A,
    "restaurant": 0xE56C,
    "shopping_cart": 0xE8CC,
    "pets": 0xE91D,
    "newspaper": 0xEB81,
    "timer": 0xE425,
}
MATERIAL_FILE = "MaterialIcons-Regular.ttf"
MATERIAL_SIZES = (16, 32)


def material(name: str, size: int) -> Icon:
    from PIL import ImageFont

    face = ImageFont.truetype(str(FONTS / MATERIAL_FILE), size * SUPERSAMPLE)
    glyph = chr(MATERIAL[name])

    def draw(canvas, s):
        canvas.text(
            (size * s // 2, size * s // 2), glyph, font=face, fill=255, anchor="mm"
        )

    return Icon(f"mi_{name}_{size}", size, size, [(coverage(size, size, draw), 0)])


ICON_NAMES = (
    ["wifi_16", "wifi_14", "mic", "battery", "bluetooth"]
    + [f"{kind}_{size}" for size in (24, 40) for kind in ("check", "x", "bang")]
    + ["wifi_off_24", "wifi_off_40", "check_14"]
    + [f"weather_{kind}_{size}" for size in (48, 32) for kind in WEATHER]
    + [f"mi_{name}_{size}" for size in MATERIAL_SIZES for name in MATERIAL]
)


@functools.cache
def fonts() -> dict[str, Font]:
    return {spec.role: bake_font(spec) for spec in FONT_SPECS}


@functools.cache
def icons() -> dict[str, Icon]:
    found = {
        "wifi_16": wifi("wifi_16", 16),
        "wifi_14": wifi("wifi_14", 14),
        "mic": mic(),
        "battery": battery(),
        "bluetooth": bluetooth(),
        "check_14": Icon("check_14", 14, 14, [(symbol("check", 14), 0)]),
    }
    for size in (24, 40):
        for kind in ("check", "x", "bang"):
            found[f"{kind}_{size}"] = symbol_icon(kind, size)
        found[f"wifi_off_{size}"] = symbol_icon("wifi", size)
    for size in (48, 32):
        for kind in WEATHER:
            found[f"weather_{kind}_{size}"] = weather(kind, size)
    for size in MATERIAL_SIZES:
        for name in MATERIAL:
            found[f"mi_{name}_{size}"] = material(name, size)
    return {name: found[name] for name in ICON_NAMES}


def pack(mask: np.ndarray, bpp: int) -> bytes:
    flat = mask.reshape(-1).astype(np.uint8)
    if bpp == 4:
        if len(flat) % 2:
            flat = np.append(flat, 0)
        return bytes(((flat[0::2] << 4) | flat[1::2]).tolist())
    bits = np.packbits(flat.astype(bool))
    return bytes(bits.tolist())


def unpack(data: bytes, width: int, height: int, bpp: int) -> np.ndarray:
    raw = np.frombuffer(data, np.uint8)
    count = width * height
    if bpp == 4:
        flat = np.empty(len(raw) * 2, np.uint8)
        flat[0::2] = raw >> 4
        flat[1::2] = raw & 15
    else:
        flat = np.unpackbits(raw)
    return flat[:count].reshape(height, width)


def c_bytes(name: str, data: bytes) -> list[str]:
    lines = [f"static const uint8_t {name}[] = {{"]
    for start in range(0, len(data), 24):
        chunk = data[start : start + 24]
        lines.append("    " + ", ".join(f"0x{b:02x}" for b in chunk) + ",")
    if not data:
        lines.append("    0,")
    lines.append("};")
    return lines


def c_name(name: str) -> str:
    return name.upper()


def render_header() -> str:
    lines = [
        "#pragma once",
        "#include <stdint.h>",
        "",
        "struct TftGlyph {",
        "  uint32_t offset;",
        "  uint8_t width;",
        "  uint8_t height;",
        "  int8_t x;",
        "  int8_t y;",
        "  uint16_t advance16;",
        "};",
        "",
        "struct TftFont {",
        "  const TftGlyph* glyphs;",
        "  const uint8_t* bits;",
        "  uint8_t bpp;",
        "  uint8_t ascent;",
        "  uint8_t size;",
        "};",
        "",
        "struct TftMask {",
        "  uint8_t width;",
        "  uint8_t height;",
        "  const uint8_t* bits;",
        "};",
        "",
        "struct TftLayer {",
        "  TftMask mask;",
        "  uint8_t role;",
        "};",
        "",
        "struct TftIcon {",
        "  uint8_t width;",
        "  uint8_t height;",
        "  uint8_t count;",
        "  const TftLayer* layers;",
        "};",
        "",
        "constexpr char TFT_DEGREE = 0x7f;",
        "constexpr uint8_t TFT_FIRST_CHAR = 32;",
        "constexpr uint8_t TFT_CHAR_COUNT = 96;",
        "",
    ]
    for spec in FONT_SPECS:
        lines.append(f"extern const TftFont TFT_FONT_{c_name(spec.role)};")
    lines.append("")
    for name in ICON_NAMES:
        lines.append(f"extern const TftIcon TFT_ICON_{c_name(name)};")
    lines.append(f"extern const TftIcon* const TFT_WEATHER_48[{len(WEATHER)}];")
    lines.append(f"extern const TftIcon* const TFT_WEATHER_32[{len(WEATHER)}];")
    lines.append(f"constexpr uint8_t TFT_WEATHER_KINDS = {len(WEATHER)};")
    lines.append(f"constexpr uint8_t TFT_WEATHER_CUT_ROLE = {WEATHER_ROLES['cut']};")
    lines.append(f"constexpr uint8_t TFT_MATERIAL_COUNT = {len(MATERIAL)};")
    lines.append(f"extern const char* const TFT_MATERIAL_NAMES[{len(MATERIAL)}];")
    for size in MATERIAL_SIZES:
        lines.append(
            f"extern const TftIcon* const TFT_MATERIAL_{size}[{len(MATERIAL)}];"
        )
    lines.append("extern const uint16_t TFT_ATAN16[257];")
    lines.append("extern const float TFT_BREATH[120];")
    lines += eyes_header()
    return "\n".join(lines) + "\n"


def eyes_header() -> list[str]:
    from slate.screen import eyes

    lines = [
        "",
        "struct TftEye {",
        "  int16_t x;",
        "  int16_t y;",
        "  int16_t half;",
        "  int16_t rad;",
        "  int16_t tilt;",
        "};",
        "",
        "struct TftExpression {",
        "  TftEye left;",
        "  TftEye right;",
        "  bool blink;",
        "  int8_t drift_x;",
        "  int8_t drift_y;",
        "};",
        "",
        f"constexpr uint8_t TFT_EXPRESSION_COUNT = {len(eyes.EXPRESSIONS)};",
    ]
    for index, name in enumerate(eyes.EXPRESSIONS):
        lines.append(f"constexpr uint8_t TFT_EYES_{name.upper()} = {index};")
    for name in (
        "CYCLE",
        "TWEEN",
        "BLINK_AT",
        "SLEEP_AFTER",
        "CLOSED",
        "SAMPLES",
        "CLOSER",
    ):
        lines.append(f"constexpr int TFT_EYES_{name}_VALUE = {getattr(eyes, name)};")
    lines += [
        f"constexpr unsigned TFT_EYES_BLINK_FRAMES = {len(eyes.BLINK)};",
        "extern const TftExpression TFT_EXPRESSIONS[TFT_EXPRESSION_COUNT];",
        "extern const char* const TFT_EXPRESSION_NAMES[TFT_EXPRESSION_COUNT];",
        "extern const int16_t TFT_EYES_SINE[120];",
        "extern const int16_t TFT_EYES_SIN[360];",
        f"extern const int16_t TFT_EYES_EASE[{len(eyes.EASE)}];",
        f"extern const int16_t TFT_EYES_BLINK[{len(eyes.BLINK)}];",
    ]
    return lines


def eyes_source() -> list[str]:
    from slate.screen import eyes

    def values(name: str, items: list[int]) -> list[str]:
        out = [f"const int16_t {name}[{len(items)}] = {{"]
        for start in range(0, len(items), 16):
            out.append(
                "    " + ", ".join(str(v) for v in items[start : start + 16]) + ","
            )
        out.append("};")
        return out

    def eye(e) -> str:
        return f"{{{e.x}, {e.y}, {e.half}, {e.rad}, {e.tilt}}}"

    lines = ["const TftExpression TFT_EXPRESSIONS[TFT_EXPRESSION_COUNT] = {"]
    for name, face in eyes.EXPRESSIONS.items():
        dx, dy = eyes.DRIFTS.get(name, (0, 0))
        blink = "true" if name in eyes.BLINKS else "false"
        lines.append(
            f"    {{{eye(face.left)}, {eye(face.right)}, {blink}, {dx}, {dy}}},"
        )
    lines.append("};")
    names = ", ".join(f'"{name}"' for name in eyes.EXPRESSIONS)
    lines.append(
        f"const char* const TFT_EXPRESSION_NAMES[TFT_EXPRESSION_COUNT] = {{{names}}};"
    )
    lines += values("TFT_EYES_SINE", eyes.SINE)
    lines += values("TFT_EYES_SIN", eyes.SIN)
    lines += values("TFT_EYES_EASE", eyes.EASE)
    lines += values("TFT_EYES_BLINK", eyes.BLINK)
    return lines


@functools.cache
def breath_table() -> list[float]:
    tau = np.float32(6.283185307179586)
    steps = np.arange(120, dtype=np.float32)
    return [float(v) for v in np.sin(tau * steps / np.float32(120.0), dtype=np.float32)]


def atan_table() -> list[int]:
    return [round(math.degrees(math.atan(i / 256)) * 16) for i in range(257)]


def render_source() -> str:
    lines = ['#include "tft_assets.h"', ""]
    for spec in FONT_SPECS:
        font = fonts()[spec.role]
        name = c_name(spec.role)
        data = bytearray()
        entries = []
        for code in range(32, 128):
            ch = chr(code)
            glyph = font.glyphs.get(ch)
            if glyph is None:
                entries.append("{0, 0, 0, 0, 0, 0}")
                continue
            h, w = glyph.mask.shape
            entries.append(
                f"{{{len(data)}, {w}, {h}, {glyph.x}, {glyph.y}, {glyph.advance16}}}"
            )
            data += pack(glyph.mask, spec.bpp)
        lines += c_bytes(f"{name}_BITS", bytes(data))
        lines.append(f"static const TftGlyph {name}_GLYPHS[] = {{")
        lines += [f"    {entry}," for entry in entries]
        lines.append("};")
        lines.append(
            f"const TftFont TFT_FONT_{name} = "
            f"{{{name}_GLYPHS, {name}_BITS, {spec.bpp}, "
            f"{font.ascent}, {spec.size}}};"
        )
        lines.append("")
    for name in ICON_NAMES:
        icon = icons()[name]
        cname = c_name(name)
        layer_entries = []
        for index, (mask, role) in enumerate(icon.layers):
            h, w = mask.shape
            lines += c_bytes(f"{cname}_{index}", pack(mask, 4))
            layer_entries.append(f"{{{{{w}, {h}, {cname}_{index}}}, {role}}}")
        lines.append(f"static const TftLayer {cname}_LAYERS[] = {{")
        lines += [f"    {entry}," for entry in layer_entries]
        lines.append("};")
        lines.append(
            f"const TftIcon TFT_ICON_{cname} = {{{icon.width}, {icon.height}, "
            f"{len(icon.layers)}, {cname}_LAYERS}};"
        )
        lines.append("")
    for size in (48, 32):
        items = ", ".join(
            f"&TFT_ICON_WEATHER_{kind.upper()}_{size}" for kind in WEATHER
        )
        lines.append(
            f"const TftIcon* const TFT_WEATHER_{size}[{len(WEATHER)}] = {{{items}}};"
        )
    names = ", ".join(f'"{name}"' for name in MATERIAL)
    lines.append(
        f"const char* const TFT_MATERIAL_NAMES[{len(MATERIAL)}] = {{{names}}};"
    )
    for size in MATERIAL_SIZES:
        items = ", ".join(f"&TFT_ICON_MI_{name.upper()}_{size}" for name in MATERIAL)
        lines.append(
            f"const TftIcon* const TFT_MATERIAL_{size}[{len(MATERIAL)}] = {{{items}}};"
        )
    breath = [f"{value.hex()}f" for value in breath_table()]
    lines.append("const float TFT_BREATH[120] = {")
    for start in range(0, len(breath), 4):
        lines.append("    " + ", ".join(breath[start : start + 4]) + ",")
    lines.append("};")
    table = atan_table()
    lines.append("const uint16_t TFT_ATAN16[257] = {")
    for start in range(0, len(table), 16):
        lines.append(
            "    " + ", ".join(str(v) for v in table[start : start + 16]) + ","
        )
    lines.append("};")
    lines += eyes_source()
    return "\n".join(lines) + "\n"


def flash_bytes() -> dict[str, int]:
    sizes = {}
    for spec in FONT_SPECS:
        font = fonts()[spec.role]
        bitmap = sum(
            len(pack(g.mask, spec.bpp)) for g in font.glyphs.values() if g.mask.size
        )
        sizes[f"font {spec.role}"] = bitmap + 10 * 96
    sizes["icons"] = sum(
        len(pack(mask, 4)) + 12 for icon in icons().values() for mask, _ in icon.layers
    )
    sizes["atan table"] = 2 * 257
    return sizes


def write() -> None:
    HEADER.write_text(render_header())
    SOURCE.write_text(render_source())
