import argparse
import asyncio
import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from check_cloud_link import command, provision, receive
from slate.board import ROOT
from slate.breadboard import Breadboard, breadboard, build_image
from slate.device import (
    DeviceSDK,
    FirmwareDevice,
    OrbRequest,
    TextRequest,
    screen_detail,
)
from slate.st7789 import HEIGHT, WIDTH, Faults, St7789, png, rgb888
from slate.voice.device import CLOUD
from slate.voice.firmware import speak_turn, stereo_pcm
from websockets.asyncio.server import serve

ENVIRONMENT = "sim-tft"
LIBS = ROOT / f"firmware/.pio/libdeps/{ENVIRONMENT}"
FONT = LIBS / "Adafruit GFX Library@1.12.6/glcdfont.c"
STATES = ["idle", "listen", "mute", "transcribe", "respond", "error"]
CLOCKS = [26_666_666, 16_000_000, 8_000_000, 40_000_000]
CENTER_X, CENTER_Y, TEXT_CENTER_Y, ORB_HALF, TEXT_ORB_HALF = 159, 119, 108, 80, 69
BAND_ROWS, BAND_TOPS, BAND_GLYPH = 40, (4, 22), 2
SCREEN_CENTER = ((WIDTH - 1) / 2, (HEIGHT - 1) / 2)
TEXT_GAP = 8
TEXT_TOP, TEXT_ROWS, TEXT_BOTTOM, TEXT_COLUMNS, TEXT_LINES, GLYPH = 184, 56, 4, 26, 3, 2
STATE_COLORS = [0xFFFF, 0x07E0, 0x0000, 0x001F, 0xFFE0, 0xF81F]
LINKS = {"online": 0, "no_wifi": 1, "no_cloud": 2}
OUTCOMES = {
    None: 0,
    "completed": 1,
    "unsuccessful": 2,
    "unable_to_continue": 3,
    "interrupted": 4,
}
LINK_LABELS = {
    "no_wifi": ("Wi-Fi offline", 0xF800),
    "no_cloud": ("Cloud offline", 0xF800),
}
OUTCOME_LABELS = {
    "completed": ("Completed", 0x07E0),
    "unsuccessful": ("Unsuccessful", 0xF800),
    "unable_to_continue": ("Unable to continue", 0xFD20),
    "interrupted": ("Interrupted", 0xFD20),
}
STATE_LABELS = {
    1: ("Listening", 0x07E0),
    3: ("Processing", 0x5D1F),
    4: ("Responding", 0xFFE0),
    5: ("Error", 0xF81F),
}
RESTING_RADIUS = 27.0
FRAME_NS = 30_000_000
FRAME_COMMAND_BYTES = 11
SPI_EFFICIENCY = (0.7, 1.0)
VOICE_REQUEST = "Please show the note buy milk on the screen, and make the orb red."
F = np.float32
SCOPE = [
    "The firmware is the S3 image's TFT code, tft.cpp, display.cpp and the Adafruit "
    "ST7789 library, built for the simulator's ESP32 with 4 MB of emulated PSRAM. "
    "It is not the S3 binary and does not run on the S3's SPI controller.",
    "The panel link is modeled at the byte level: QEMU hands the model whole bytes "
    "together with the D/C and CS levels. Wrong SCLK or MOSI routing, clock "
    "polarity, setup and hold timing, and signal quality on the jumpers are not "
    "covered. The panel's real wiring is not covered either.",
    "Frame rates and SPI data rates are emulated time: QEMU charges 4 ns per "
    "instruction and holds VSPI busy for the bits at the programmed clock. "
    "33.3 frames per second here is not a measurement of the S3's throughput.",
    "Pixels are checked two ways at the breathing phase that emulated time "
    "predicts: bit for bit against display.cpp compiled on the Mac, and bit for bit "
    "against an independent Python layout of the same design.",
    "The ST7789 model follows the Sitronix ST7789VW datasheet for the commands the "
    "Adafruit library sends. It does not model refresh timing, tearing, gamma, "
    "power registers, partial mode, scrolling or the backlight.",
]
RED, GREEN, BLUE, WHITE = 0xF800, 0x07E0, 0x001F, 0xFFFF
YELLOW, CYAN, BLACK = 0xFFE0, 0x07FF, 0x0000
INIT = [
    (0x01, []),
    (0x11, []),
    (0x3A, [0x55]),
    (0x36, [0x08]),
    (0x2A, [0, 0, 0, 240]),
    (0x2B, [0, 0, 1, 64]),
    (0x21, []),
    (0x13, []),
    (0x29, []),
    (0x36, [0xC0]),
    (0x36, [0xA0]),
]
HARNESS = r"""
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include "display.h"
int main(int argc, char** argv) {
  SlateState state = SlateState(atoi(argv[1]));
  display_set_state(state);
  if (atoi(argv[2])) display_set_orb(strtoul(argv[3], nullptr, 16), atof(argv[4]));
  char text[65] = {};
  for (size_t i = 0; argv[5][i] && argv[5][i + 1] && i / 2 < 64; i += 2) {
    char pair[3] = {argv[5][i], argv[5][i + 1], 0};
    text[i / 2] = char(strtoul(pair, nullptr, 16));
  }
  display_set_text(text);
  display_set_link(LinkStatus(atoi(argv[6])));
  display_set_outcome(TurnOutcome(atoi(argv[7])));
  display_set_mic_live(atoi(argv[8]) != 0);
  static uint16_t pixels[DISPLAY_PIXELS];
  DisplayRect changed[DISPLAY_RECTS];
  for (unsigned frame = 0; frame < 120; ++frame) {
    display_render(state, frame, pixels, true, changed);
    fwrite(pixels, sizeof(uint16_t), DISPLAY_PIXELS, stdout);
  }
  return 0;
}
"""
FREERTOS = """
#pragma once
typedef int portMUX_TYPE;
#define portMUX_INITIALIZER_UNLOCKED 0
#define portENTER_CRITICAL(lock) (void)(lock)
#define portEXIT_CRITICAL(lock) (void)(lock)
"""


@dataclass
class Report:
    out: Path
    gallery: list[tuple[str, str]] = field(default_factory=list)
    results: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)

    def save(self, name: str, view: np.ndarray | None, caption: str) -> None:
        if view is None:
            self.check(False, f"no frame to save for {name}: {caption}")
            return
        path = self.out / f"{name}.png"
        path.write_bytes(png(rgb888(view)))
        self.gallery.append((path.name, caption))

    def note(self, message: str) -> None:
        print(f"slate.tft: {message}", flush=True)
        self.results.append(message)

    def check(self, ok: bool, message: str) -> bool:
        if ok:
            self.note(f"ok: {message}")
        else:
            print(f"slate.tft: FAIL: {message}", flush=True)
            self.failures.append(message)
        return ok

    def write(self) -> None:
        lines = ["# TFT simulator run", "", "## What this run proves", ""]
        lines += [f"- {item}" for item in SCOPE]
        lines += ["", "## Results", ""]
        lines += [f"- {item}" for item in self.results]
        lines += ["", "## Failures", ""]
        lines += [f"- {item}" for item in self.failures] or ["- none"]
        lines += ["", "## Frames", ""]
        lines += [f"- {name}: {caption}" for name, caption in self.gallery]
        (self.out / "report.md").write_text("\n".join(lines) + "\n")


class Reference:
    def __init__(self, directory: Path):
        stubs = directory / "freertos"
        stubs.mkdir(parents=True)
        (stubs / "FreeRTOS.h").write_text(FREERTOS)
        source = directory / "harness.cpp"
        source.write_text(HARNESS)
        self.binary = directory / "render"
        subprocess.run(
            [
                "clang++",
                "-std=c++17",
                "-O2",
                "-DSLATE_TFT",
                f"-I{directory}",
                f"-I{ROOT / 'firmware/main'}",
                f"-I{FONT.parent}",
                str(ROOT / "firmware/main/display.cpp"),
                str(source),
                "-o",
                str(self.binary),
            ],
            check=True,
        )
        self.cache: dict[tuple, np.ndarray] = {}
        self.font = np.array(
            [
                int(value, 16)
                for value in re.findall(r"0x([0-9A-Fa-f]{2})", FONT.read_text())
            ],
            np.uint8,
        )

    def orb(
        self,
        state: int,
        text: str = "",
        color: int | None = None,
        radius: float = 0,
        link: str = "no_wifi",
        outcome: str | None = None,
        mic: bool = False,
    ) -> np.ndarray:
        key = (state, text, color, radius, link, outcome, mic)
        if key not in self.cache:
            output = subprocess.run(
                [
                    str(self.binary),
                    str(state),
                    "1" if color is not None else "0",
                    f"{color or 0:06x}",
                    str(radius),
                    text.encode().hex(),
                    str(LINKS[link]),
                    str(OUTCOMES[outcome]),
                    "1" if mic else "0",
                ],
                check=True,
                capture_output=True,
            ).stdout
            self.cache[key] = np.frombuffer(output, "<u2").reshape(120, HEIGHT, WIDTH)
        return self.cache[key]

    def pattern(self, clock: int) -> np.ndarray:
        canvas = np.zeros((HEIGHT, WIDTH), np.uint16)

        def fill(x: int, y: int, w: int, h: int, color: int) -> None:
            x0, y0 = max(x, 0), max(y, 0)
            x1, y1 = min(x + w, WIDTH), min(y + h, HEIGHT)
            if x1 > x0 and y1 > y0:
                canvas[y0:y1, x0:x1] = color

        def text(x: int, y: int, words: str, color: int, back: int, size: int) -> None:
            for character in words:
                if x + size * 6 > WIDTH:
                    x, y = 0, y + size * 8
                if x < WIDTH and y < HEIGHT:
                    code = ord(character)
                    for column in range(5):
                        bits = int(self.font[code * 5 + column])
                        for row in range(8):
                            ink = color if bits & (1 << row) else back
                            if bits & (1 << row) or back != color:
                                fill(x + column * size, y + row * size, size, size, ink)
                    if back != color:
                        fill(x + 5 * size, y, size, 8 * size, back)
                x += size * 6

        colors = [RED, GREEN, BLUE, WHITE]
        inks = [WHITE, BLACK, WHITE, BLACK]
        names = ["RED", "GREEN", "BLUE", "WHITE"]
        bar = (WIDTH - 16) // 4
        for i in range(4):
            left = 8 + i * bar
            fill(left, 26, bar, 112, colors[i])
            width = len(names[i]) * 12 - 2
            text(left + (bar - width) // 2, 75, names[i], inks[i], colors[i], 2)
        fill(0, 0, WIDTH, 1, WHITE)
        fill(0, HEIGHT - 1, WIDTH, 1, WHITE)
        fill(0, 0, 1, HEIGHT, WHITE)
        fill(WIDTH - 1, 0, 1, HEIGHT, WHITE)
        text(4, 4, "TL", WHITE, BLACK, 2)
        text(WIDTH - 26, 4, "TR", WHITE, BLACK, 2)
        text(4, HEIGHT - 18, "BL", WHITE, BLACK, 2)
        text(WIDTH - 26, HEIGHT - 18, "BR", WHITE, BLACK, 2)
        title = f"ST7789 {WIDTH}x{HEIGHT}"
        text((WIDTH - (len(title) * 12 - 2)) // 2, 148, title, YELLOW, BLACK, 2)
        speed = f"SPI {np.float32(clock) / np.float32(1e6):.2f} MHZ ROT 1"
        text((WIDTH - (len(speed) * 12 - 2)) // 2, 172, speed, CYAN, BLACK, 2)
        hint = "b: back to the orb   k: next SPI clock"
        text((WIDTH - (len(hint) * 6 - 1)) // 2, 204, hint, WHITE, BLACK, 1)
        return canvas


class Layout:
    def __init__(self, font: np.ndarray):
        self.font = font
        self.cache: dict[tuple, np.ndarray] = {}

    @staticmethod
    def radius(phase: int, base: float) -> np.float32:
        tau = F(6.283185307179586)
        wave = np.sin(tau * F(phase % 120) / F(120.0), dtype=F)
        return F(F(base) + F(5.0) * wave) + F(11.0) * F(0.0)

    @staticmethod
    def needed(radius: np.float32, text: str = "") -> int:
        limit = TEXT_ORB_HALF if text else ORB_HALF
        return min(limit, int(np.ceil(F(F(radius + F(12.0)) * F(1.3)))) + 1)

    def half(self, phase: int, base: float, text: str = "") -> int:
        return self.needed(self.radius(phase, base), text)

    @staticmethod
    def status(
        state: int, link: str, outcome: str | None, mic: bool
    ) -> tuple[tuple[str, int], tuple[str, int]]:
        if link in LINK_LABELS:
            top = LINK_LABELS[link]
        else:
            top = ("Mic live", 0x07FF) if mic else ("", 0)
        if state == 2:
            label = ("Mic muted", WHITE)
        elif outcome:
            label = OUTCOME_LABELS[outcome]
        elif state in STATE_LABELS:
            label = STATE_LABELS[state]
        elif state == 0 and link == "online":
            label = ("Ready", 0x8410)
        else:
            label = ("", 0)
        return top, label

    def band(
        self, canvas: np.ndarray, state: int, link: str, outcome: str | None, mic: bool
    ) -> None:
        canvas[:BAND_ROWS] = 0
        for top, (words, color) in zip(
            BAND_TOPS, self.status(state, link, outcome, mic), strict=True
        ):
            left = (WIDTH - (len(words) * 6 * BAND_GLYPH - BAND_GLYPH)) // 2
            for index, character in enumerate(words):
                x = left + index * 6 * BAND_GLYPH
                for column in range(5):
                    bits = int(self.font[ord(character) * 5 + column])
                    for row in range(8):
                        if bits & (1 << row):
                            canvas[
                                top + row * BAND_GLYPH : top + (row + 1) * BAND_GLYPH,
                                x + column * BAND_GLYPH : x + (column + 1) * BAND_GLYPH,
                            ] = color

    @staticmethod
    def center(state: int, text: str) -> int:
        return TEXT_CENTER_Y if text and state != 2 else CENTER_Y

    @staticmethod
    def wrap(text: str) -> list[str]:
        lines: list[str] = []
        i = 0
        while True:
            while i < len(text) and text[i] == " ":
                i += 1
            if i == len(text):
                return lines
            if len(lines) == TEXT_LINES:
                break
            end = min(len(text), i + TEXT_COLUMNS)
            if end < len(text) and text[end] != " ":
                space = text.rfind(" ", i + 1, end + 1)
                if space > i:
                    end = space
            lines.append(text[i:end].rstrip(" "))
            i = end
        return [
            text[start : start + TEXT_COLUMNS]
            for start in range(0, len(text), TEXT_COLUMNS)
        ][:TEXT_LINES]

    def text(self, canvas: np.ndarray, text: str) -> None:
        lines = self.wrap(text)
        cell = 8 * GLYPH
        top = TEXT_TOP + (TEXT_ROWS - TEXT_BOTTOM - len(lines) * cell) // 2
        for number, line in enumerate(lines):
            left = (WIDTH - (len(line) * 6 * GLYPH - GLYPH)) // 2 if line else 1
            for index, character in enumerate(line):
                x = left + index * 6 * GLYPH
                y = top + number * cell
                for column in range(5):
                    bits = int(self.font[ord(character) * 5 + column])
                    for row in range(8):
                        if bits & (1 << row):
                            canvas[
                                y + row * GLYPH : y + (row + 1) * GLYPH,
                                x + column * GLYPH : x + (column + 1) * GLYPH,
                            ] = WHITE

    def image(
        self,
        state: int,
        phase: int,
        text: str = "",
        color: int | None = None,
        base: float = RESTING_RADIUS,
        link: str = "no_wifi",
        outcome: str | None = None,
        mic: bool = False,
    ) -> np.ndarray:
        key = (state, phase % 120, text, color, base, link, outcome, mic)
        if key in self.cache:
            return self.cache[key]
        canvas = np.zeros((HEIGHT, WIDTH), np.uint16)
        if state != 2:
            radius = self.radius(phase, base)
            tint = STATE_COLORS[state]
            if color is not None:
                tint = (
                    ((color >> 19) << 11)
                    | (((color >> 10) & 63) << 5)
                    | ((color >> 3) & 31)
                )
            half = self.needed(radius, text)
            center_y = self.center(state, text)
            ys = np.arange(center_y + 1 - half, center_y + half + 1)
            xs = np.arange(CENTER_X + 1 - half, CENTER_X + half + 1)
            dy = ys.astype(F)[:, None] - F(0.5) * F(2 * center_y + 1)
            dx = xs.astype(F)[None, :] - F(0.5) * F(2 * CENTER_X + 1)
            squared = dx * dx + dy * dy
            core_radius = F(radius * F(1.3))
            halo_radius = F(F(radius + F(12.0)) * F(1.3))
            core = np.maximum(
                F(0), F(1) - squared * (F(1) / F(core_radius * core_radius))
            )
            edge = np.minimum(F(1), core * F(4))
            halo = np.maximum(
                F(0), F(1) - squared * (F(1) / F(halo_radius * halo_radius))
            )
            intensity = np.minimum(
                F(1),
                edge * edge * (F(3) - F(2) * edge) * (F(0.55) + F(0.45) * core)
                + F(0.18) * halo * halo,
            )
            red = (F(tint >> 11) * intensity + F(0.5)).astype(np.uint16)
            green = (F((tint >> 5) & 63) * intensity + F(0.5)).astype(np.uint16)
            blue = (F(tint & 31) * intensity + F(0.5)).astype(np.uint16)
            canvas[ys[0] : ys[-1] + 1, xs[0] : xs[-1] + 1] = (
                (red << 11) | (green << 5) | blue
            )
            if text:
                self.text(canvas, text)
        self.band(canvas, state, link, outcome, mic)
        self.cache[key] = canvas
        return canvas


def channel_gap(first: np.ndarray, second: np.ndarray) -> int:
    a, b = first.astype(np.int32), second.astype(np.int32)
    return int(
        max(
            np.abs((a >> 11) - (b >> 11)).max(),
            np.abs(((a >> 5) & 63) - ((b >> 5) & 63)).max(),
            np.abs((a & 31) - (b & 31)).max(),
        )
    )


def best(view: np.ndarray, candidates: np.ndarray) -> tuple[int, int]:
    differences = (candidates != view).sum(axis=(1, 2))
    index = int(differences.argmin())
    return index, int(differences[index])


def bgr(view: np.ndarray) -> np.ndarray:
    return ((view & 0x1F) << 11) | (view & 0x07E0) | (view >> 11)


def diagnose(view: np.ndarray, reference: np.ndarray) -> str:
    looks = {
        "upright and correct": reference,
        "mirrored left to right": reference[:, ::-1],
        "flipped top to bottom": reference[::-1, :],
        "turned 180 degrees": reference[::-1, ::-1],
        "red and blue swapped": bgr(reference),
        "colors inverted": ~reference,
    }
    for name, look in looks.items():
        if np.array_equal(view, look):
            return name
    if not view.any():
        return "black"
    return "not a transform of the color bars"


def corner_glyphs(view: np.ndarray) -> dict[str, tuple[int, int]]:
    found = {}
    regions = {
        "TL": (slice(4, 20), slice(4, 28)),
        "TR": (slice(4, 20), slice(WIDTH - 26, WIDTH - 2)),
        "BL": (slice(HEIGHT - 18, HEIGHT - 2), slice(4, 28)),
        "BR": (slice(HEIGHT - 18, HEIGHT - 2), slice(WIDTH - 26, WIDTH - 2)),
    }
    for name, (rows, columns) in regions.items():
        block = view[rows, columns]
        found[name] = (int((block == WHITE).sum()), int((block == BLACK).sum()))
    return found


def bearings(font: np.ndarray, line: str, size: int) -> tuple[int, int]:
    first = font[ord(line[0]) * 5 : ord(line[0]) * 5 + 5]
    last = font[ord(line[-1]) * 5 : ord(line[-1]) * 5 + 5]
    left = next((i for i, bits in enumerate(first) if bits), 5)
    right = next((i for i, bits in enumerate(last[::-1]) if bits), 5)
    return left * size, right * size


def cell_margins(
    view: np.ndarray, rows: slice, ink: int, font: np.ndarray, line: str, size: int
) -> tuple[int, int] | None:
    ys, xs = np.nonzero(view[rows, 1 : WIDTH - 1] == ink)
    if not len(xs):
        return None
    left, right = bearings(font, line, size)
    return int(xs.min()) + 1 - left, WIDTH - 2 - int(xs.max()) - right


def check_bars_layout(
    report: Report, view: np.ndarray, font: np.ndarray, clock: int
) -> None:
    corners = {
        "TL": (slice(1, 25), slice(1, 41)),
        "TR": (slice(1, 25), slice(WIDTH - 41, WIDTH - 1)),
        "BL": (slice(HEIGHT - 25, HEIGHT - 1), slice(1, 41)),
        "BR": (slice(HEIGHT - 25, HEIGHT - 1), slice(WIDTH - 41, WIDTH - 1)),
    }
    margins = {}
    for name, (rows, columns) in corners.items():
        ys, xs = np.nonzero(view[rows, columns] == WHITE)
        if not len(ys):
            margins[name] = None
            continue
        top, bottom = rows.start + ys.min(), rows.start + ys.max()
        left, right = columns.start + xs.min(), columns.start + xs.max()
        vertical = top if name[0] == "T" else HEIGHT - 1 - bottom
        horizontal = left if name[1] == "L" else WIDTH - 1 - right
        margins[name] = (int(vertical), int(horizontal))
    report.check(
        set(margins.values()) == {(4, 4)},
        f"color bars: every corner label sits 4 px from both edges {margins}",
    )
    lines = {}
    speed = f"SPI {np.float32(clock) / np.float32(1e6):.2f} MHZ ROT 1"
    for words, rows, ink, size in (
        (f"ST7789 {WIDTH}x{HEIGHT}", slice(140, 170), YELLOW, 2),
        (speed, slice(170, 195), CYAN, 2),
        ("b: back to the orb   k: next SPI clock", slice(200, 215), WHITE, 1),
    ):
        lines[words] = cell_margins(view, rows, ink, font, words, size)
    report.check(
        all(pair and abs(pair[0] - pair[1]) <= 1 for pair in lines.values()),
        "color bars: each text line's glyph cells are centered within 1 px, so "
        f"within half a pixel when the line is an even width, (left, right) {lines}",
    )
    offsets = []
    for i, ink in enumerate([WHITE, BLACK, WHITE, BLACK]):
        left = 8 + i * ((WIDTH - 16) // 4)
        right = left + (WIDTH - 16) // 4 - 1
        ys, xs = np.nonzero(view[26:138, left : right + 1] == ink)
        if not len(xs):
            offsets.append(None)
            continue
        x = left + (xs.min() + xs.max()) / 2 - (left + right) / 2
        y = 26 + (ys.min() + ys.max()) / 2 - (26 + 137) / 2
        offsets.append((float(x), float(y)))
    report.check(
        all(pair and abs(pair[0]) <= 0.5 and abs(pair[1]) <= 0.5 for pair in offsets),
        f"color bars: each bar's name is centered in its bar, offsets {offsets}",
    )


def orb_rect(rect: tuple[int, int, int, int]) -> bool:
    x, y, w, h = rect
    half = w // 2
    return (
        w == h
        and w % 2 == 0
        and x == CENTER_X + 1 - half
        and y in (CENTER_Y + 1 - half, TEXT_CENTER_Y + 1 - half)
    )


def text_rect(rect: tuple[int, int, int, int]) -> bool:
    return rect == (0, TEXT_TOP, WIDTH, TEXT_ROWS)


def band_rect(rect: tuple[int, int, int, int]) -> bool:
    return rect == (0, 0, WIDTH, BAND_ROWS)


def orb_box(half: int, center_y: int) -> tuple[int, int, int, int]:
    return (CENTER_X + 1 - half, center_y + 1 - half, 2 * half, 2 * half)


def ink_box(view: np.ndarray, rows: slice) -> tuple[int, int, int, int] | None:
    ys, xs = np.nonzero(view[rows])
    if not len(ys):
        return None
    top = rows.start or 0
    return int(xs.min()), top + int(ys.min()), int(xs.max()), top + int(ys.max())


def orb_ink(view: np.ndarray, text: str) -> tuple[int, int, int, int] | None:
    return ink_box(
        view, slice(BAND_ROWS, TEXT_TOP) if text else slice(BAND_ROWS, HEIGHT)
    )


def middle(box: tuple[int, int, int, int]) -> tuple[float, float]:
    return (box[0] + box[2]) / 2, (box[1] + box[3]) / 2


def describe(box: tuple[int, int, int, int]) -> str:
    left, top, right, bottom = box
    return (
        f"rows {top}..{bottom}, columns {left}..{right}: {top} px above, "
        f"{HEIGHT - 1 - bottom} below, {left} left, {WIDTH - 1 - right} right"
    )


@dataclass
class Look:
    state: int
    text: str = ""
    color: int | None = None
    base: float = RESTING_RADIUS
    link: str = "no_wifi"
    outcome: str | None = None
    mic: bool = False

    @property
    def band(self) -> tuple[str, str | None, bool]:
        return self.link, self.outcome, self.mic

    @property
    def shown(self) -> str:
        return self.text if self.state != 2 else ""


def verify_frames(
    report: Report,
    reference: Reference,
    layout: Layout,
    model: St7789,
    since: int,
    look: Look,
    label: str,
) -> np.ndarray | None:
    writes = [w for w in model.writes if w.ns >= since]
    orbs = [w for w in writes if orb_rect(w.rect)]
    strays = [
        w.rect
        for w in writes
        if not orb_rect(w.rect) and not text_rect(w.rect) and not band_rect(w.rect)
    ]
    report.check(
        not strays, f"{label}: no push outside the orb box, text strip and status band"
    )
    frames = list(model.frames)
    shots = []
    for index, write in enumerate(orbs):
        end = orbs[index + 1].ns if index + 1 < len(orbs) else 1 << 62
        inside = [frame for frame in frames if write.ns <= frame.ns < end]
        shots.append(inside[-1].view if inside else None)
    if shots and shots[-1] is None:
        orbs, shots = orbs[:-1], shots[:-1]
    if any(shot is None for shot in shots):
        report.check(
            False, f"{label}: a frame snapshot fell out of the model's history"
        )
        return None
    if len(orbs) < 2:
        report.check(False, f"{label}: only {len(orbs)} orb frames to compare")
        return None
    renders = reference.orb(look.state, look.text, look.color, look.base, *look.band)
    steps = [0]
    for earlier, later in zip(orbs, orbs[1:], strict=False):
        steps.append(steps[-1] + round((later.ns - earlier.ns) / FRAME_NS))
    gaps = [
        abs((later.ns - earlier.ns) - FRAME_NS * (b - a))
        for (earlier, later), (a, b) in zip(
            zip(orbs, orbs[1:], strict=False),
            zip(steps, steps[1:], strict=False),
            strict=False,
        )
    ]
    report.check(
        max(gaps, default=0) < 3_000_000,
        f"{label}: frames land on the 30 ms grid (worst jitter "
        f"{max(gaps, default=0) / 1e6:.2f} ms)",
    )
    starts = [
        phase
        for phase in range(120)
        if np.array_equal(shots[0], renders[phase])
        and np.array_equal(shots[1], renders[(phase + steps[1]) % 120])
    ]
    if not report.check(bool(starts), f"{label}: the first two frames fix a phase"):
        return shots[-1]
    start = starts[0]
    wrong_render = wrong_layout = worst = boxes = 0
    lit = look.state != 2
    shown = look.text if lit else ""
    center_y = layout.center(look.state, look.text)
    target = (CENTER_X + 0.5, center_y + 0.5)
    offset = 0.0
    inks = []
    for index, (write, shot, step) in enumerate(zip(orbs, shots, steps, strict=True)):
        ink = orb_ink(shot, shown)
        if ink is not None:
            inks.append(ink)
            x, y = middle(ink)
            offset = max(offset, abs(x - target[0]), abs(y - target[1]))
        phase = (start + step) % 120
        if not np.array_equal(shot, renders[phase]):
            wrong_render += 1
        expected = layout.image(
            look.state, phase, look.text, look.color, look.base, *look.band
        )
        gap = channel_gap(shot, expected)
        worst = max(worst, gap)
        if gap:
            wrong_layout += 1
        if index:
            previous = (start + steps[index - 1]) % 120
            half = max(
                layout.half(phase, look.base, look.shown),
                layout.half(previous, look.base, look.shown),
            )
            if write.rect != orb_box(half, center_y):
                boxes += 1
    count = len(orbs)
    if lit:
        where = (
            f"the screen's true center {SCREEN_CENTER}"
            if not shown
            else f"({target[0]}, {target[1]}), above the text"
        )
        report.check(
            len(inks) == count and offset <= 1 and (shown or target == SCREEN_CENTER),
            f"{label}: the orb's lit pixels are centered on {where} within 1 px in "
            f"all {count} frames (worst {offset} px); last frame "
            f"{describe(inks[-1]) if inks else 'has no orb'}",
        )
    report.check(
        wrong_render == 0,
        f"{label}: all {count} frames equal display.cpp's render at the phase the "
        f"emulated clock predicts ({wrong_render} differ)",
    )
    report.check(
        wrong_layout == 0,
        f"{label}: all {count} frames equal the independent Python layout at that "
        f"phase bit for bit ({wrong_layout} differ, worst by {worst} color steps)",
    )
    report.check(
        boxes == 0,
        f"{label}: every frame pushes exactly the box for its phase and the one "
        f"before ({boxes} wrong)",
    )
    return shots[-1]


def move_rect(
    layout: Layout, before: Look, old: int, after: Look, new: int
) -> tuple[int, int, int, int]:
    boxes = [
        orb_box(
            layout.half(phase, look.base, look.shown),
            layout.center(look.state, look.text),
        )
        for look, phase in ((before, old), (after, new))
        if look.state != 2
    ]
    left = min(box[0] for box in boxes)
    top = min(box[1] for box in boxes)
    right = max(box[0] + box[2] for box in boxes)
    bottom = min(max(box[1] + box[3] for box in boxes), TEXT_TOP)
    return left, top, right - left, bottom - top


def check_move(
    report: Report,
    reference: Reference,
    layout: Layout,
    model: St7789,
    since: int,
    before: Look,
    after: Look,
    label: str,
) -> np.ndarray | None:
    writes = [w for w in model.writes if w.ns >= since]
    strip = next((i for i, w in enumerate(writes) if text_rect(w.rect)), None)
    if not report.check(
        bool(strip), f"{label}: the orb box and the text strip go out after the command"
    ):
        return None
    area, text_write = writes[strip - 1], writes[strip]
    frames = list(model.frames)
    earlier = [frame for frame in frames if frame.ns <= area.ns]
    later = [frame for frame in frames if frame.ns > text_write.ns]
    if not report.check(
        bool(earlier) and bool(later), f"{label}: frames on both sides of the move"
    ):
        return None
    old_view, new_view = earlier[-1].view, later[0].view
    old = next(
        (
            phase
            for phase in range(120)
            if np.array_equal(
                old_view,
                layout.image(
                    before.state,
                    phase,
                    before.text,
                    before.color,
                    before.base,
                    *before.band,
                ),
            )
        ),
        None,
    )
    new = next(
        (
            phase
            for phase in range(120)
            if np.array_equal(
                new_view,
                layout.image(
                    after.state, phase, after.text, after.color, after.base, *after.band
                ),
            )
        ),
        None,
    )
    report.check(
        old is not None,
        f"{label}: the last frame before the move equals the layout before it",
    )
    report.check(
        new is not None,
        f"{label}: the first frame after the move equals the independent layout on "
        "the whole screen, so the old orb leaves no pixels behind",
    )
    if old is None or new is None:
        return new_view
    renders = reference.orb(
        after.state, after.text, after.color, after.base, *after.band
    )
    report.check(
        np.array_equal(new_view, renders[new]),
        f"{label}: the first frame after the move equals display.cpp's full render",
    )
    expected = move_rect(layout, before, old, after, new)
    report.check(
        area.rect == expected and text_write.ns - area.ns < FRAME_NS,
        f"{label}: one frame pushes the union of the old and new orb boxes above the "
        f"text strip, {area.rect}, expected {expected}, then the text strip",
    )
    old_ink = orb_ink(old_view, before.text if before.state != 2 else "")
    new_ink = orb_ink(new_view, after.text if after.state != 2 else "")
    if old_ink and new_ink:
        report.note(
            f"{label}: orb center moves from {middle(old_ink)} to {middle(new_ink)}"
        )
    return new_view


async def observe(
    report: Report,
    reference: Reference,
    layout: Layout,
    bench: Breadboard,
    seconds: float,
    look: Look,
    label: str,
) -> np.ndarray | None:
    await bench.sleep(0.15)
    since = bench.now
    await bench.sleep(seconds)
    return verify_frames(report, reference, layout, bench.panel, since, look, label)


async def wait_line(bench: Breadboard, text: str, seconds: float = 10) -> str:
    return await bench.link.wait_for(text, seconds)


async def settle(bench: Breadboard, seconds: float) -> np.ndarray:
    await bench.sleep(seconds)
    model = bench.panel
    return model.frames[-1].view if model.frames else model.glass()


async def show_state(bench: Breadboard, state: int) -> None:
    bench.link.type(str(state))
    if bench.link.state() != state:
        await wait_line(bench, f"slate.state: {state}")


def check_text_lines(
    report: Report, view: np.ndarray, rows: list[int], lines: list[str], font
) -> None:
    margins = []
    starts = sorted(
        {rows[0] + 8 * GLYPH * ((y - rows[0]) // (8 * GLYPH)) for y in rows}
        if rows
        else []
    )
    for start, line in zip(starts, lines, strict=False):
        rows_of_line = slice(start, start + 8 * GLYPH)
        margins.append(cell_margins(view, rows_of_line, WHITE, font, line, GLYPH))
    report.check(
        len(margins) == len(lines)
        and all(pair and abs(pair[0] - pair[1]) <= 1 for pair in margins),
        f"each text line's glyph cells are centered left to right within 1 px, "
        f"(left, right) margins {margins}",
    )


def check_text_gap(report: Report, layout: Layout, text: str) -> None:
    lines = len(layout.wrap(text))
    for base, color in ((40.0, 0xFF8000), (45.0, 0xFFFFFF)):
        gaps = []
        for phase in range(120):
            image = layout.image(0, phase, text, color, base)
            orb = ink_box(image, slice(BAND_ROWS, TEXT_TOP))
            words = ink_box(image, slice(TEXT_TOP, HEIGHT))
            if orb and words:
                gaps.append(words[1] - orb[3] - 1)
        report.check(
            len(gaps) == 120 and min(gaps) >= TEXT_GAP,
            f"with {lines} text lines and set_orb radius {base:g}, at least "
            f"{min(gaps, default=0)} px of black separate the orb from the text at "
            f"every breathing phase, at least {TEXT_GAP}",
        )


def check_init(report: Report, model: St7789, since: int, label: str) -> None:
    log = [(ns, command, list(args)) for ns, command, args in model.log if ns >= since]
    sequence = [(command, args) for _, command, args in log[: len(INIT)]]
    report.check(
        sequence == INIT, f"{label}: init sequence is {[hex(c) for c, _ in sequence]}"
    )
    times = {command: ns for ns, command, _ in log[: len(INIT)]}
    if 0x01 in times and 0x11 in times:
        gap = (times[0x11] - times[0x01]) / 1e6
        report.check(
            gap >= 120, f"{label}: SLPOUT {gap:.1f} ms after SWRESET, at least 120 ms"
        )


def frame_stats(writes: list, start_ns: int, end_ns: int) -> dict:
    orbs = [write for write in writes if orb_rect(write.rect)]
    texts = [write for write in writes if text_rect(write.rect)]
    others = [
        write
        for write in writes
        if not orb_rect(write.rect)
        and not text_rect(write.rect)
        and not band_rect(write.rect)
    ]
    seconds = (end_ns - start_ns) / 1e9
    sizes = [
        later.bytes_before - earlier.bytes_before
        for earlier, later in zip(orbs, orbs[1:], strict=False)
    ]
    rates = [write.bits_per_second for write in orbs if write.bits_per_second]
    return {
        "fps": len(orbs) / seconds if seconds else 0,
        "orb_writes": len(orbs),
        "text_writes": len(texts),
        "other_writes": [write.rect for write in others],
        "bytes_min": min(sizes, default=0),
        "bytes_max": max(sizes, default=0),
        "bytes_mean": sum(sizes) / len(sizes) if sizes else 0,
        "box_min": min((write.width for write in orbs), default=0),
        "box_max": max((write.width for write in orbs), default=0),
        "incomplete": sum(not write.complete for write in writes),
        "spi_mbps": (sum(rates) / len(rates) / 1e6) if rates else 0,
        "seconds": seconds,
    }


def firmware_fps(lines: list[str], since: int) -> list[float]:
    found = []
    for line in lines[since:]:
        match = re.search(r"slate\.oled: \d+ frames in \d+ ms \(([\d.]+) fps\)", line)
        if match:
            found.append(float(match.group(1)))
    return found


async def measure(
    report: Report,
    reference: Reference,
    layout: Layout,
    bench: Breadboard,
    seconds: float,
    label: str,
) -> dict:
    model = bench.panel
    await bench.sleep(2.1)
    start_ns = bench.now
    first = len(model.writes)
    lines = len(bench.link.lines)
    await bench.sleep(seconds)
    writes = list(model.writes)[first:]
    stats = frame_stats(writes, start_ns, bench.now)
    stats["firmware_fps"] = firmware_fps(bench.link.lines, lines)
    verify_frames(report, reference, layout, model, start_ns, Look(0), label)
    report.note(
        f"{label}: {stats['fps']:.1f} orb frames per emulated second over "
        f"{stats['seconds']:.1f} s; firmware reports {stats['firmware_fps']}; "
        f"{stats['bytes_mean']:.0f} bytes per "
        f"frame ({stats['bytes_min']} to {stats['bytes_max']}); orb box "
        f"{stats['box_min']} to {stats['box_max']} px; text strip pushes "
        f"{stats['text_writes']}; other pushes {stats['other_writes']}; SPI data rate "
        f"{stats['spi_mbps']:.1f} Mbit/s"
    )
    return stats


async def normal_run(report: Report, reference: Reference, layout: Layout) -> None:
    async with breadboard(connect_cloud=False, panel="tft") as bench:
        model = bench.panel
        lines = "\n".join(bench.link.lines)
        report.check(
            "slate.boot: TFT on SCK=18 MOSI=23 CS=5 DC=16 RESET=17 BACKLIGHT=-1"
            in lines,
            "boot log names the TFT pins",
        )
        report.check(
            "slate.display: ST7789 320x240 set up at 8 MHz, drawing at 26.67 MHz, "
            "rotation 1" in lines,
            "boot log reports setup at 8 MHz and drawing at 26.67 MHz",
        )
        report.check("ERROR" not in lines, "boot log has no display error")
        check_init(report, model, 0, "boot")
        display_on = next((ns for ns, command, _ in model.log if command == 0x29), None)
        first_write = model.writes[0].ns if model.writes else None
        report.check(
            display_on is not None
            and first_write is not None
            and first_write > display_on,
            "the first pixels arrive after DISPON",
        )
        await bench.sleep(0.5)
        view = await observe(
            report, reference, layout, bench, 0.6, Look(0), "boot idle"
        )
        report.save("01-boot-idle", view, "Idle orb right after boot")

        stats = await measure(
            report, reference, layout, bench, 6.0, "idle steady state"
        )
        report.check(
            not stats["other_writes"] and stats["text_writes"] == 0,
            "steady idle pushes only the orb box, never the text strip or full screen",
        )
        report.check(stats["incomplete"] == 0, "every push fills its whole window")
        report.check(
            stats["bytes_max"] <= 2 * stats["box_max"] ** 2 + FRAME_COMMAND_BYTES,
            "bytes per frame are the orb box plus 11 command bytes",
        )
        report.check(
            stats["fps"] >= 32,
            f"orb holds 33 frames per emulated second ({stats['fps']:.1f})",
        )

        for state, name in enumerate(STATES):
            await show_state(bench, state)
            if state == 2:
                view = await settle(bench, 0.4)
                report.save(f"02-state-{state}-{name}", view, f"State {state}, {name}")
                expected = layout.image(2, 0)
                report.check(
                    not view[BAND_ROWS:].any()
                    and np.array_equal(view[:BAND_ROWS], expected[:BAND_ROWS]),
                    "mute blanks everything below the status band, which reads "
                    "Wi-Fi offline and Mic muted",
                )
                before = len(model.writes)
                await bench.sleep(1.0)
                report.check(
                    len(model.writes) == before,
                    "mute stops pushing once the orb is cleared",
                )
            else:
                view = await observe(
                    report, reference, layout, bench, 0.6, Look(state), f"{name} state"
                )
                report.save(f"02-state-{state}-{name}", view, f"State {state}, {name}")
        await show_state(bench, 0)

        bars_line = len(bench.link.lines)
        bench.link.type("b")
        await wait_line(bench, "slate.display: color bars on")
        view = await settle(bench, 0.6)
        expected = reference.pattern(CLOCKS[0])
        report.save("03-bars-26.67MHz", view, "Color bars at 26.67 MHz")
        wrong = int((view != expected).sum())
        report.check(
            wrong == 0,
            f"color bars match the reference pixel for pixel ({wrong} differ)",
        )
        glyphs = corner_glyphs(view)
        report.check(
            all(white > 20 and black > 100 for white, black in glyphs.values()),
            f"corner labels TL TR BL BR land in their own corners {glyphs}",
        )
        report.check(
            diagnose(view, expected) == "upright and correct", "bars read upright"
        )
        check_bars_layout(report, view, reference.font, CLOCKS[0])
        report.check(
            int(view[40, 30]) == RED
            and int(view[40, 100]) == GREEN
            and int(view[40, 180]) == BLUE
            and int(view[40, 250]) == WHITE,
            "bars read red, green, blue, white from left to right",
        )
        del bars_line

        measured: dict[int, float] = {}
        for step, clock in enumerate(CLOCKS[1:] + CLOCKS[:1], start=1):
            resets = model.resets
            since = bench.now
            bench.link.type("k")
            line = await wait_line(bench, "slate.display: SPI clock", 20)
            view = await settle(bench, 1.2)
            expected = reference.pattern(clock)
            mhz = f"{clock / 1e6:.2f}"
            report.save(
                f"04-k{step}-{mhz}MHz", view, f"After k step {step}: bars at {mhz} MHz"
            )
            report.check(model.resets == resets + 1, f"k step {step} pulses reset once")
            check_init(report, model, since, f"k step {step}")
            wrong = int((view != expected).sum())
            report.check(
                wrong == 0 and mhz in line,
                f"k step {step} redraws the bars at {mhz} MHz pixel for pixel "
                f"({wrong} differ)",
            )
            bars = [
                w
                for w in model.writes
                if w.ns >= since and w.width == 76 and w.height == 112
            ]
            rates = [w.bits_per_second for w in bars if w.bits_per_second]
            rate = max(rates) if rates else 0.0
            measured[clock] = rate
            low, high = SPI_EFFICIENCY
            report.check(
                len(bars) == 4 and low * clock <= rate <= high * clock,
                f"k step {step}: the four bar fills move data at {rate / 1e6:.1f} "
                f"Mbit/s, between {low:.0%} and {high:.0%} of the {mhz} MHz clock",
            )
        ordered = [measured[clock] for clock in sorted(measured)]
        report.check(
            ordered == sorted(ordered) and len(set(ordered)) == len(ordered),
            "measured SPI data rate rises with every faster k clock "
            f"{[round(rate / 1e6, 1) for rate in ordered]} Mbit/s",
        )

        bench.link.type("b")
        await wait_line(bench, "slate.display: color bars off")
        await bench.sleep(0.3)
        await observe(
            report, reference, layout, bench, 0.6, Look(0), "orb after leaving the bars"
        )

        peer = FirmwareDevice(bench.link, lambda: "check_tft")

        async def execute(command):
            return await peer.execute(command)

        sdk = DeviceSDK("check_tft", "check_tft", execute, lambda: True)
        await sdk.set_orb(OrbRequest(color="#ff8000", radius=40))
        orange = Look(0, "", 0xFF8000, 40.0)
        view = await observe(report, reference, layout, bench, 0.6, orange, "set_orb")
        report.save("05-set-orb-ff8000-r40", view, "set_orb color #ff8000 radius 40")
        text = "Turn left on Oak Street then walk two blocks to the cafe"
        first = len(model.writes)
        since = bench.now
        await sdk.show_text(TextRequest(text=text))
        noted = Look(0, text, 0xFF8000, 40.0)
        view = await observe(report, reference, layout, bench, 0.6, noted, "show_text")
        check_move(report, reference, layout, model, since, orange, noted, "show_text")
        report.save("06-show-text-three-lines", view, f"show_text '{text}'")
        strips = [w for w in list(model.writes)[first:] if text_rect(w.rect)]
        report.check(
            len(strips) == 1, f"show_text pushes the text strip once ({len(strips)})"
        )
        rows = [
            y for y in range(TEXT_TOP, TEXT_TOP + TEXT_ROWS) if (view[y] == WHITE).any()
        ]
        lines_drawn = len({(y - rows[0]) // 16 for y in rows}) if rows else 0
        report.check(
            lines_drawn == 3, f"the text wraps onto three lines ({lines_drawn})"
        )
        margin = HEIGHT - 1 - rows[-1] if rows else 0
        report.check(
            margin >= TEXT_BOTTOM,
            f"the last text line ends {margin} px above the bottom edge, at least "
            f"{TEXT_BOTTOM}",
        )
        check_text_lines(report, view, rows, layout.wrap(text), layout.font)
        check_text_gap(report, layout, text)
        since = bench.now
        cleared = asyncio.create_task(wait_line(bench, "slate.display: cleared"))
        await asyncio.sleep(0)
        bench.link.type("z")
        await cleared
        view = await observe(report, reference, layout, bench, 0.6, Look(0), "cleared")
        check_move(
            report,
            reference,
            layout,
            model,
            since,
            noted,
            Look(0),
            "clearing the text and the orb with the board's own z key",
        )
        report.save(
            "07-clear-display", view, "z on the board: text and orb color cleared"
        )
        report.check(
            not view[TEXT_TOP:].any(), "clearing the text blanks the text strip"
        )

        stats = await measure(
            report, reference, layout, bench, 4.0, "idle after the device commands"
        )

        bench.link.type("b")
        await wait_line(bench, "slate.display: color bars on")
        await bench.sleep(0.6)
        faults = [
            ("mirror", Faults(madctl_xor=0x80), "mirrored left to right"),
            ("rotation-3", Faults(madctl_xor=0xC0), "turned 180 degrees"),
            ("bgr", Faults(madctl_xor=0x08), "red and blue swapped"),
            ("inversion-off", Faults(invert_xor=True), "colors inverted"),
        ]
        for name, fault, expected_look in faults:
            model.rewire(fault)
            bench.link.type("k")
            line = await wait_line(bench, "slate.display: SPI clock", 20)
            clock = int(round(float(re.search(r"([\d.]+) MHz", line).group(1)) * 1e6))
            clock = min(CLOCKS, key=lambda value: abs(value - clock))
            view = await settle(bench, 1.2)
            look = diagnose(view, reference.pattern(clock))
            report.save(f"08-fault-{name}", view, f"Fault {name}: {look}")
            report.check(look == expected_look, f"fault {name} shows as '{look}'")
        model.rewire(Faults())
        bench.link.type("k")
        await wait_line(bench, "slate.display: SPI clock", 20)
        await bench.sleep(1.2)
        report.check(
            not model.issue_counts,
            "the model flagged nothing on the correct wiring "
            f"{dict(model.issue_counts)}",
        )


async def logged(bench: Breadboard, text: str, seconds: float = 30) -> str:
    existing = next((line for line in reversed(bench.link.lines) if text in line), None)
    return existing or await wait_line(bench, text, seconds)


async def answer_turn(
    bench: Breadboard, socket, delivery: str, reply: str, outcome: str
) -> str:
    bench.link.type("1")
    turn = (await receive(socket, "start"))["turn_id"]
    await socket.send(json.dumps({"type": "turn", "turn_id": turn}))
    bench.link.type("3")
    await receive(socket, "end")
    await socket.send(
        json.dumps(
            {
                "type": "reply",
                "turn_id": turn,
                "text": reply,
                "final": True,
                "delivery_id": delivery,
            }
        )
    )
    played = await receive(socket, "played")
    assert played == {"type": "played", "delivery_id": delivery}, played
    if bench.link.state() != 0:
        await wait_line(bench, "slate.state: 0")
    waiting = asyncio.create_task(wait_line(bench, f"slate.outcome: {outcome} {turn}"))
    await asyncio.sleep(0)
    await socket.send(json.dumps({"type": "outcome", "turn_id": turn, "kind": outcome}))
    await waiting
    return turn


async def states_run(report: Report, reference: Reference, layout: Layout) -> None:
    sockets: asyncio.Queue = asyncio.Queue()
    release = asyncio.Event()

    async def handler(socket):
        await sockets.put(socket)
        await release.wait()

    async with serve(handler, "127.0.0.1", 0, compression=None) as server:
        port = server.sockets[0].getsockname()[1]
        with provision(f"http://10.0.2.2:{port}"):
            async with breadboard(panel="tft") as bench:
                try:
                    model = bench.panel
                    async with asyncio.timeout(60):
                        socket = await sockets.get()
                    await receive(socket, "hello")
                    await logged(bench, "slate.cloud: connected")
                    ready = Look(0, link="online")
                    view = await observe(
                        report, reference, layout, bench, 0.6, ready, "online idle"
                    )
                    report.save("09-online-ready", view, "Online and idle: Ready")
                    request = "b" * 32
                    orb = {"color": "#ff0000", "radius": 40}
                    await socket.send(command(request, "stale-turn", "set_orb", orb))
                    receipt = await receive(socket, "receipt")
                    report.check(
                        receipt.get("error") == {"code": "turn_expired"},
                        f"set_orb outside a turn gets turn_expired ({receipt})",
                    )
                    await observe(
                        report,
                        reference,
                        layout,
                        bench,
                        0.6,
                        ready,
                        "idle after the turn_expired command",
                    )
                    bench.link.type("1")
                    turn = (await receive(socket, "start"))["turn_id"]
                    for operation, arguments, owner, code in (
                        (
                            "set_orb",
                            {"color": "#ff0000", "radius": 46},
                            turn,
                            "invalid_params",
                        ),
                        ("show_text", {"text": "It’s 54"}, turn, "invalid_params"),
                        ("reset_orb", {}, turn, "unsupported"),
                        ("show_text", {"text": "Late"}, "old-turn", "turn_expired"),
                    ):
                        await socket.send(command(request, owner, operation, arguments))
                        receipt = await receive(socket, "receipt")
                        report.check(
                            receipt.get("error") == {"code": code}
                            and receipt.get("ok") is False,
                            f"{operation} {arguments} in turn {owner} gets {code}",
                        )
                    view = await settle(bench, 0.4)
                    report.save(
                        "10-listening-after-rejections",
                        view,
                        "Listening after four rejected commands: no text, default orb",
                    )
                    bands = [
                        layout.image(1, 0, link="online", mic=mic)[:BAND_ROWS]
                        for mic in (False, True)
                    ]
                    report.check(
                        any(np.array_equal(view[:BAND_ROWS], band) for band in bands)
                        and not view[TEXT_TOP:].any(),
                        "listening shows its label, no rejected text, and Mic live "
                        "only while audio goes up",
                    )
                    bench.link.type("0")
                    await receive(socket, "cancel")
                    answer = (
                        "It’s 54° and sunny in West Lafayette. "
                        "Rain arrives after six tonight."
                    )
                    for delivery, reply, outcome, name in (
                        ("weather", answer, "completed", "11-completed-detail"),
                        (
                            "bill",
                            "I could not reach your bank, so nothing was paid.",
                            "unsuccessful",
                            "12-unsuccessful",
                        ),
                        (
                            "order",
                            "I need you to sign in to Amazon before I can order that.",
                            "unable_to_continue",
                            "13-unable-to-continue",
                        ),
                    ):
                        await answer_turn(bench, socket, delivery, reply, outcome)
                        detail = screen_detail(reply)
                        look = Look(0, detail, link="online", outcome=outcome)
                        view = await observe(
                            report, reference, layout, bench, 0.6, look, outcome
                        )
                        report.save(name, view, f"{outcome}: '{detail}'")
                    bench.link.type("1")
                    cut = (await receive(socket, "start"))["turn_id"]
                    await socket.close()
                    await wait_line(bench, f"slate.outcome: interrupted {cut}")
                    if bench.link.state() != 0:
                        await wait_line(bench, "slate.state: 0")
                    view = await observe(
                        report,
                        reference,
                        layout,
                        bench,
                        0.6,
                        Look(0, link="no_cloud", outcome="interrupted"),
                        "interrupted while the cloud is gone",
                    )
                    report.save(
                        "14-interrupted-cloud-offline",
                        view,
                        "The link dropped mid-turn: Cloud offline and Interrupted",
                    )
                    async with asyncio.timeout(60):
                        socket = await sockets.get()
                    await receive(socket, "hello")
                    interrupted = Look(0, link="online", outcome="interrupted")
                    view = await observe(
                        report,
                        reference,
                        layout,
                        bench,
                        0.6,
                        interrupted,
                        "interrupted after reconnecting",
                    )
                    report.save(
                        "15-interrupted-reconnected",
                        view,
                        "Back online: the interrupted turn stays Interrupted",
                    )
                    waiting = asyncio.create_task(
                        wait_line(bench, "slate.outcome: ignored completed")
                    )
                    await asyncio.sleep(0)
                    await socket.send(
                        json.dumps(
                            {"type": "outcome", "turn_id": cut, "kind": "completed"}
                        )
                    )
                    await waiting
                    await observe(
                        report,
                        reference,
                        layout,
                        bench,
                        0.6,
                        interrupted,
                        "a late completed for the interrupted turn changes nothing",
                    )
                    bench.link.type("2")
                    await wait_line(bench, "slate.state: 2")
                    view = await settle(bench, 0.4)
                    report.save("16-mic-muted", view, "Mic muted while online")
                    report.check(
                        np.array_equal(view, layout.image(2, 0, link="online")),
                        "mute while online equals the independent layout: no orb, "
                        "Mic muted",
                    )
                    report.check(
                        not model.issue_counts,
                        f"the model flagged nothing {dict(model.issue_counts)}",
                    )
                finally:
                    release.set()


async def fault_boot(
    report: Report, name: str, faults: Faults, psram: bool = True
) -> tuple[np.ndarray, Breadboard]:
    async with breadboard(
        connect_cloud=False, panel="tft", faults=faults, psram=psram
    ) as bench:
        view = await settle(bench, 1.5)
        await show_state(bench, 1)
        await show_state(bench, 0)
        bench.link.type("b")
        await bench.sleep(1.0)
        report.save(f"09-boot-{name}", bench.panel.glass(), f"Boot with {name}")
        return view, bench


async def fault_runs(report: Report) -> None:
    view, bench = await fault_boot(
        report, "dc-and-cs-swapped", Faults(swapped=("dc", "cs"))
    )
    model = bench.panel
    seed = St7789(model.pins).gram[::-1, :].T
    report.check(
        np.array_equal(view, seed) and model.bytes_ignored > 0,
        "D/C and CS swapped: the panel wakes but gets no pixel data, so it shows its "
        f"power-on noise ({model.commands} commands, {model.bytes_ignored} bytes "
        "ignored)",
    )
    view, bench = await fault_boot(
        report, "dc-and-reset-swapped", Faults(swapped=("dc", "reset"))
    )
    model = bench.panel
    report.check(
        not view.any(),
        "D/C and RESET swapped: every command byte pulls reset low, so the panel never "
        f"wakes and stays black ({model.commands} commands, {model.resets} resets, "
        f"{dict(model.issue_counts)})",
    )
    view, bench = await fault_boot(report, "no-cs", Faults(cs_connected=False))
    model = bench.panel
    lines = "\n".join(bench.link.lines)
    report.check(
        not view.any() and model.commands == 0 and "slate.state: 1" in lines,
        "dead panel with CS unwired: black screen, firmware keeps running and changes "
        "state; it cannot tell, since the panel never answers "
        f"({model.bytes_ignored} bytes ignored)",
    )
    report.check(
        "slate.display: ST7789 320x240 set up" in lines and "color bars on" in lines,
        "dead panel: boot log still claims setup and b still answers",
    )
    view, bench = await fault_boot(report, "no-psram", Faults(), psram=False)
    lines = "\n".join(bench.link.lines)
    error = next(
        (line for line in bench.link.lines if "slate.display: ERROR" in line), ""
    )
    report.check(
        "no PSRAM for the 153600 byte frame buffer" in error,
        f"no PSRAM: boot log says '{error.strip()}'",
    )
    report.check(
        "slate.state: 1" in lines
        and "the TFT is not running; see the boot log" in lines,
        "no PSRAM: state changes keep working and b points at the boot log",
    )
    report.check(bench.panel.commands == 0, "no PSRAM: nothing reaches the panel")


def request_wav(path: Path) -> Path:
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        spoken = path.with_suffix(".aiff")
        subprocess.run(["say", "-o", str(spoken), VOICE_REQUEST], check=True)
        subprocess.run(
            [
                "afconvert",
                "-f",
                "WAVE",
                "-d",
                "LEI16@16000",
                "-c",
                "1",
                str(spoken),
                str(path),
            ],
            check=True,
        )
        spoken.unlink()
    return path


async def voice_run(
    report: Report, reference: Reference, layout: Layout, wav: Path
) -> None:
    async with breadboard(panel="tft", realtime=True) as bench:
        model = bench.panel
        await wait_line(bench, "slate.cloud: connected", 120)
        seen: dict[str, np.ndarray] = {}
        stop = asyncio.Event()

        async def watch() -> None:
            while not stop.is_set():
                state = bench.link.state()
                view = model.frames[-1].view if model.frames else model.glass()
                key = f"{state}-{hash(view[TEXT_TOP:].tobytes()) & 0xFFFF:04x}"
                if state is not None and key not in seen:
                    seen[key] = view
                await asyncio.sleep(0.05)

        watcher = asyncio.create_task(watch())
        try:
            turn = await speak_turn(
                bench.link, "left", bench.play(stereo_pcm(wav, bench.slot))
            )
            await asyncio.sleep(3)
        finally:
            stop.set()
            await watcher
        report.note(
            f"voice turn: heard '{turn.transcript}', replied '{turn.reply[:160]}'"
        )
        report.check(
            bool(turn.transcript and turn.reply),
            "voice turn completed on the TFT image",
        )
        for index, (key, view) in enumerate(seen.items()):
            state = int(key.split("-")[0])
            report.save(
                f"10-voice-{index:02d}-{STATES[state]}",
                view,
                f"Voice turn, {STATES[state]}",
            )
        receipts = []
        for line in bench.link.lines:
            if line.startswith("slate.device:") and " {" in line:
                receipts.append(json.loads(line.split(" ", 1)[1]))
        operations = [body.get("operation") for body in receipts]
        report.note(f"voice turn: device commands from the cloud {operations}")
        shown = [body for body in receipts if body.get("operation") == "show_text"]
        tinted = [body for body in receipts if body.get("operation") == "set_orb"]
        report.check(
            bool(shown) and bool(bytes.fromhex(shown[-1].get("text_hex", ""))),
            "the agent sent show_text with a note "
            f"{[bytes.fromhex(b.get('text_hex', '')).decode() for b in shown]}",
        )
        requested = [(body.get("color"), body.get("radius")) for body in tinted]
        report.check(bool(tinted), f"the agent sent set_orb {requested}")
        if not receipts:
            return
        final = receipts[-1]
        text = bytes.fromhex(final.get("text_hex", "")).decode()
        color = int(final["color"].lstrip("#"), 16) if final.get("custom") else None
        base = float(final["radius"]) if final.get("custom") else RESTING_RADIUS
        if bench.link.state() != 0:
            bench.link.type("0")
            await wait_line(bench, "slate.state: 0")
        await asyncio.sleep(0.5)
        since = bench.now
        await asyncio.sleep(1.0)
        look = Look(0, text, color, base, "online")
        view = verify_frames(
            report, reference, layout, model, since, look, "panel after the voice turn"
        )
        if view is not None:
            report.save("11-voice-note-and-orb", view, f"After the turn: '{text}'")
            expected = layout.image(0, 0, text, color, base, "online")
            report.check(
                np.array_equal(view[TEXT_TOP:], expected[TEXT_TOP:]) and bool(text),
                f"the note '{text}' is on the simulated panel",
            )
            center_y = layout.center(0, text)
            report.check(
                color is not None
                and int(view[center_y, CENTER_X]) == int(expected[center_y, CENTER_X]),
                f"the orb center shows the requested color {final.get('color')}",
            )
        if text:
            peer = FirmwareDevice(bench.link, lambda: "check_tft")

            async def execute(command):
                return await peer.execute(command)

            sdk = DeviceSDK("check_tft", "check_tft", execute, lambda: True)
            since = bench.now
            await sdk.show_text(TextRequest(text=""))
            await asyncio.sleep(0.5)
            cleared = Look(0, "", color, base, "online")
            check_move(
                report,
                reference,
                layout,
                model,
                since,
                look,
                cleared,
                "clearing the voice turn's note",
            )
            since = bench.now
            await asyncio.sleep(1.0)
            view = verify_frames(
                report,
                reference,
                layout,
                model,
                since,
                cleared,
                "panel after clearing the note",
            )
            report.save(
                "12-voice-note-cleared",
                view,
                "After show_text '': the orb back at the center",
            )
        report.check(
            not model.issue_counts,
            "the model flagged nothing during the voice turn "
            f"{dict(model.issue_counts)}",
        )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, default=ROOT / ".local/tft-sim")
    parser.add_argument(
        "--voice", type=Path, default=ROOT / ".local/tft-voice-request.wav"
    )
    parser.add_argument("--skip-voice", action="store_true")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    report = Report(args.out)

    def run(name: str, work) -> None:
        try:
            asyncio.run(work)
        except Exception as error:
            report.check(False, f"{name} stopped: {type(error).__name__}: {error}")

    try:
        build_image(ENVIRONMENT)
        with tempfile.TemporaryDirectory(prefix="slate-tft-") as directory:
            reference = Reference(Path(directory))
            layout = Layout(reference.font)
            report.save(
                "00-reference-bars",
                reference.pattern(CLOCKS[0]),
                "Reference color bars",
            )
            report.save(
                "00-reference-idle", reference.orb(0)[0], "Reference idle orb, phase 0"
            )
            run("the main run", normal_run(report, reference, layout))
            run("the fault runs", fault_runs(report))
            run("the screen states", states_run(report, reference, layout))
            has_cloud = os.environ.get("SLATE_DEVICE_TOKEN") or CLOUD.exists()
            if args.skip_voice or not has_cloud:
                report.note("voice turn skipped: --skip-voice or no cloud settings")
            else:
                wav = request_wav(args.voice)
                run("the voice turn", voice_run(report, reference, layout, wav))
    except Exception as error:
        report.check(False, f"setup stopped: {type(error).__name__}: {error}")
    finally:
        report.write()
    print(
        f"slate.tft: {len(report.failures)} failures; frames and report in {args.out}"
    )
    if report.failures:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
