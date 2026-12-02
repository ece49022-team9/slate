import argparse
import asyncio
import base64
import json
import os
import re
import subprocess
import time
from dataclasses import dataclass, field, replace
from pathlib import Path

import numpy as np
from check_cloud_link import command, provision, receive
from PIL import Image, ImageDraw, ImageFont
from slate.board import ROOT
from slate.breadboard import Breadboard, breadboard, build_image
from slate.device import (
    DeviceSDK,
    FirmwareDevice,
    OrbRequest,
    TextRequest,
    screen_detail,
)
from slate.screen.bitmaps import Bitmap, photo, pixel_art
from slate.screen.cards import verdict
from slate.screen.fixtures import SCENES, WINDOW_MS
from slate.screen.host import scene_input
from slate.screen.screens import FOLLOW, Outcome, Scene, render
from slate.screen.visual_fixtures import CAT, CAT_PALETTE
from slate.st7789 import HEIGHT, WIDTH, Faults, St7789, png, rgb888
from slate.visuals import cards as visual_cards
from slate.visuals.market import Instrument, yahoo_series
from slate.visuals.sports import BY_KEY, scoreboard_from, standings_from
from slate.voice.device import CLOUD
from slate.voice.firmware import speak_turn, stereo_pcm
from slate.weather import forecast_from, glance, weather_card
from websockets.asyncio.server import serve

ENVIRONMENT = "sim-tft"
LIBS = ROOT / f"firmware/.pio/libdeps/{ENVIRONMENT}"
FONT = LIBS / "Adafruit GFX Library@1.12.6/glcdfont.c"
FONTS = ROOT / "firmware/fonts"
MOCKUPS = ROOT / ".local/sprint3/design/states"
WEATHER_RECORDS = ROOT / "tests/fixtures/weather"
VISUAL_RECORDS = ROOT / "tests/fixtures/visuals"
CLOCKS = [26_666_666, 16_000_000, 8_000_000, 40_000_000]
FRAME_NS = 30_000_000
PHASES = 240
GROUP_GAP_NS = 8_000_000
SPI_EFFICIENCY = (0.7, 1.0)
FIXTURE_LIMIT = 767
VOICE_REQUEST = "Please show the note buy milk on the screen, and make the orb red."
BASE = Scene(link="online", wifi=3, battery=-1)
HEAVY = [
    "03-listening",
    "05-thinking",
    "08-card-weather",
    "09-card-timer",
    "12-confirm",
    "28-set-orb",
    "31-loudest",
    "51-follow-50",
]
SCOPE = [
    "The firmware is the TFT image's display code, display.cpp, display_tft.cpp, "
    "tft.cpp and the Adafruit ST7789 library, built for the simulator's ESP32 with "
    "4 MB of emulated PSRAM. It is not the S3 binary and does not run on the S3's "
    "SPI controller.",
    "Each screen is set up through the simulator image's display fixture command, "
    "which sets the same display state the cloud, the controller and device "
    "commands set on the board. State keys, set_orb and show_text also run through "
    "their real paths.",
    "Every complete frame on the simulated panel is compared bit for bit with the "
    "Python reference renderer in server/slate/screen at the breathing phase the "
    "emulated clock predicts. The reference is the design's renderer made "
    "integer-exact.",
    "The panel link is modeled at the byte level: QEMU hands the model whole bytes "
    "together with the D/C and CS levels. Wrong SCLK or MOSI routing, timing and "
    "signal quality are not covered.",
    "Frame rates, render times and SPI times are emulated time: QEMU charges 4 ns "
    "per instruction and holds VSPI busy for the bits at the programmed clock. They "
    "rank screens against each other; they are not S3 measurements.",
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
    (0x36, [0xC0]),
]
SIM_SCENES = {name: scene for name, scene in SCENES.items() if name[0].isdigit()}
SIM_SCENES["31-loudest"] = replace(
    SCENES["28-set-orb"], state=1, level=1000, mic_live=True
)
SIM_SCENES["40-eyes-asleep"] = replace(SCENES["18-offline"], eye_since=2000)
SIM_SCENES["41-eyes-tween"] = replace(
    SCENES["01-idle"], state=1, eye_from="neutral", eye_since=4
)
SIM_SCENES["42-eyes-laughing"] = replace(SCENES["01-idle"], expression="laughing")
SIM_SCENES["43-eyes-angry-header"] = replace(SCENES["14-completed"], expression="angry")


@dataclass
class Group:
    ns: int
    view: np.ndarray
    rects: list[tuple[int, int, int, int]] = field(default_factory=list)
    bytes: int = 0
    spi_ns: int = 0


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


def glcd_font() -> np.ndarray:
    return np.array(
        [
            int(value, 16)
            for value in re.findall(r"0x([0-9A-Fa-f]{2})", FONT.read_text())
        ],
        np.uint8,
    )


def bars_reference(font: np.ndarray, clock: int) -> np.ndarray:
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
                    bits = int(font[code * 5 + column])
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
        size = 2 if len(names[i]) * 12 - 2 <= bar else 1
        width = len(names[i]) * 6 * size - size
        top = 75 if size == 2 else 78
        text(left + (bar - width) // 2, top, names[i], inks[i], colors[i], size)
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
    speed = f"SPI {np.float32(clock) / np.float32(1e6):.2f} MHZ ROT 0"
    text((WIDTH - (len(speed) * 12 - 2)) // 2, 172, speed, CYAN, BLACK, 2)
    hint = "b: back to the orb   k: next SPI clock"
    text((WIDTH - (len(hint) * 6 - 1)) // 2, 204, hint, WHITE, BLACK, 1)
    return canvas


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
    speed = f"SPI {np.float32(clock) / np.float32(1e6):.2f} MHZ ROT 0"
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


def describe(box: tuple[int, int, int, int]) -> str:
    left, top, right, bottom = box
    return (
        f"rows {top}..{bottom}, columns {left}..{right}: {top} px above, "
        f"{HEIGHT - 1 - bottom} below, {left} left, {WIDTH - 1 - right} right"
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


class Expected:
    def __init__(self, scene: Scene):
        self.scene = scene
        self.cache: dict[int, np.ndarray] = {}

    def at(self, phase: int) -> np.ndarray:
        phase %= PHASES
        if phase not in self.cache:
            self.cache[phase] = render(replace(self.scene, frame=phase)).pixels()
        return self.cache[phase]

    def matches(self, view: np.ndarray) -> set[int]:
        return {
            phase for phase in range(PHASES) if np.array_equal(view, self.at(phase))
        }

    def find(self, view: np.ndarray, guess: int | None) -> int | None:
        order = list(range(PHASES))
        if guess is not None:
            order = [guess % PHASES] + order
        for phase in order:
            if np.array_equal(view, self.at(phase)):
                return phase % PHASES
        return None


def fixture_command(scene: Scene, name: str, pin_eyes: bool = True) -> str:
    data = scene_input(scene)
    data.pop("op")
    data.pop("frame")
    data["name"] = name
    if data["outcome"]["kind"] == "none":
        data.pop("outcome")
    else:
        data["outcome"] = {
            key: value for key, value in data["outcome"].items() if value
        }
    for key in list(data):
        if (
            key != "link"
            and data[key] in ("", False, None, 0)
            and key not in ("battery", "eye_since")
        ):
            data.pop(key)
    if not pin_eyes:
        data.pop("eye_since")
        data.pop("eye_from", None)
    text = "%" + json.dumps(data, separators=(",", ":"))
    if len(text) - 1 > FIXTURE_LIMIT:
        raise ValueError(
            f"fixture {name} is {len(text) - 1} bytes, over {FIXTURE_LIMIT}"
        )
    return text


async def show(
    bench: Breadboard, scene: Scene, name: str, pin_eyes: bool = True
) -> None:
    bench.link.type(fixture_command(scene, name, pin_eyes) + "\n")
    await wait_line(bench, f"slate.display.fixture: {name}")


def groups(model: St7789, since: int) -> list[Group]:
    found: list[Group] = []
    snapshots = [frame for frame in model.frames if frame.ns >= since]
    writes = [write for write in model.writes if write.ns >= since]
    for snapshot in snapshots:
        if found and snapshot.ns - found[-1].ns < GROUP_GAP_NS:
            found[-1].ns = snapshot.ns
            found[-1].view = snapshot.view
        else:
            found.append(Group(snapshot.ns, snapshot.view))
    for write in writes:
        for group in found:
            if write.ns <= group.ns:
                group.rects.append(write.rect)
                group.bytes += write.width * write.height * 2
                if write.first_ns is not None and write.last_ns is not None:
                    group.spi_ns += write.last_ns - write.first_ns
                break
    return found


async def verify_scene(
    report: "Report",
    bench: Breadboard,
    scene: Scene,
    name: str,
    label: str,
    seconds: float = 0.6,
    settle_s: float = 0.35,
) -> np.ndarray | None:
    await bench.sleep(settle_s)
    since = bench.now
    await bench.sleep(seconds)
    found = groups(bench.panel, since)
    expected = Expected(scene)
    if not report.check(len(found) >= 2, f"{label}: {len(found)} frames to compare"):
        return found[-1].view if found else None
    matches = [expected.matches(group.view) for group in found]
    steps = [0]
    for earlier, later in zip(found, found[1:], strict=False):
        steps.append(steps[-1] + round((later.ns - earlier.ns) / FRAME_NS))

    def fits(start: int) -> int:
        return sum(
            (start + step) % PHASES in match
            for step, match in zip(steps, matches, strict=True)
        )

    start = max(sorted(matches[0]), key=fits, default=None)
    phases: list[int | None] = [next(iter(match), None) for match in matches]
    late = 0
    if start is not None:
        late = sum(
            bool(match) and (start + step) % PHASES not in match
            for step, match in zip(steps, matches, strict=True)
        )
    wrong = sum(phase is None for phase in phases)
    report.check(
        wrong == 0,
        f"{label}: all {len(found)} frames equal the reference renderer bit for bit "
        f"({wrong} differ)",
    )
    report.check(
        late == 0,
        f"{label}: each frame's breathing phase is the one the emulated clock predicts "
        f"({late} off the 30 ms grid)",
    )
    most = max(len(group.rects) for group in found)
    report.check(most <= 8, f"{label}: at most 8 pushes per frame ({most})")
    if wrong:
        bad = next(i for i, phase in enumerate(phases) if phase is None)
        view = found[bad].view
        nearest = min(range(PHASES), key=lambda p: int((expected.at(p) != view).sum()))
        diff = expected.at(nearest) != view
        ys, xs = np.nonzero(diff)
        report.note(
            f"{label}: frame {bad} is closest to phase {nearest}, {int(diff.sum())} "
            f"pixels differ in x {xs.min()}..{xs.max()}, y {ys.min()}..{ys.max()}"
        )
        report.save(f"{name}-wrong", view, f"{label}: the frame that differs")
        report.save(f"{name}-expected", expected.at(nearest), f"{label}: the reference")
    return found[-1].view


def perf_numbers(lines: list[str]) -> dict:
    numbers: dict[str, list[float]] = {}
    for line in lines:
        match = re.search(r"slate\.oled: \d+ frames in \d+ ms \(([\d.]+) fps\)", line)
        if match:
            numbers.setdefault("fps", []).append(float(match.group(1)))
        if "slate.perf:" in line:
            for key, value in re.findall(
                r"(\w+)=([\d/]+)", line.split("slate.perf:", 1)[1]
            ):
                parts = [float(part) for part in value.split("/")]
                numbers.setdefault(key, []).append(parts[0])
                if len(parts) > 1:
                    numbers.setdefault(f"{key}_max", []).append(parts[1])
    return numbers


async def measure_scene(
    report: "Report", bench: Breadboard, scene: Scene, name: str
) -> dict:
    await show(bench, scene, name)
    await bench.sleep(0.3)
    first = len(bench.link.lines)
    since = bench.now
    await bench.sleep(4.3)
    found = groups(bench.panel, since)
    numbers = perf_numbers(bench.link.lines[first:])
    sizes = [group.bytes for group in found]
    spi = [group.spi_ns for group in found]
    result = {
        "name": name,
        "frames": len(found),
        "seconds": (bench.now - since) / 1e9,
        "fps_model": len(found) / ((bench.now - since) / 1e9),
        "fps_firmware": numbers.get("fps", []),
        "render_us": numbers.get("render_us", []),
        "render_us_max": numbers.get("render_us_max", []),
        "spi_us": numbers.get("spi_us", []),
        "spi_us_max": numbers.get("spi_us_max", []),
        "bytes_mean": sum(sizes) / len(sizes) if sizes else 0,
        "bytes_max": max(sizes, default=0),
        "spi_ms_mean": sum(spi) / len(spi) / 1e6 if spi else 0,
        "spi_ms_max": max(spi, default=0) / 1e6,
        "heap_internal_block": numbers.get("heap_internal_block", []),
        "heap_internal_free": numbers.get("heap_internal_free", []),
        "stack_oled": numbers.get("stack_oled", []),
    }
    report.note(
        f"{name}: {result['fps_model']:.1f} frames per emulated second on the panel, "
        f"firmware says {result['fps_firmware']} fps; render {result['render_us']} us "
        f"(max {result['render_us_max']}); SPI {result['spi_us']} us (max "
        f"{result['spi_us_max']}); {result['bytes_mean']:.0f} bytes per frame (max "
        f"{result['bytes_max']}), {result['spi_ms_mean']:.2f} ms on the bus per frame "
        f"(max {result['spi_ms_max']:.2f}); internal heap free "
        f"{result['heap_internal_free']}, largest block "
        f"{result['heap_internal_block']}; display task stack left "
        f"{result['stack_oled']} words"
    )
    return result


def contact_sheet(out: Path, rows: list[tuple[str, np.ndarray, Path | None]]) -> Path:
    gap, label_h, pairs = 16, 24, 3
    mock_w, mock_h = 320, 240
    pair_w = mock_w + gap + WIDTH
    tile_h = max(mock_h, HEIGHT)
    lines = (len(rows) + pairs - 1) // pairs
    width = gap + pairs * (pair_w + 2 * gap)
    height = 64 + lines * (tile_h + label_h + gap)
    sheet = Image.new("RGB", (width, height), (24, 26, 30))
    draw = ImageDraw.Draw(sheet)
    font = ImageFont.truetype(str(FONTS / "Inter-SemiBold.ttf"), 15)
    title = ImageFont.truetype(str(FONTS / "Inter-SemiBold.ttf"), 20)
    draw.text(
        (gap, 18),
        "Each pair: the picked landscape mockup on the left, the simulator's "
        "portrait panel on the right (true pixels)",
        font=title,
        fill=(235, 238, 243),
    )
    for index, (name, view, mockup) in enumerate(rows):
        x0 = gap + (index % pairs) * (pair_w + 2 * gap)
        y = 64 + (index // pairs) * (tile_h + label_h + gap)
        if mockup:
            image = Image.open(mockup).convert("RGB")
            top = y + (tile_h - image.height) // 2
            sheet.paste(image, (x0, top))
            draw.rectangle(
                [x0 - 1, top - 1, x0 + image.width, top + image.height],
                outline=(60, 64, 72),
            )
        else:
            draw.text(
                (x0 + 110, y + 150), "new screen", font=font, fill=(150, 150, 150)
            )
        x = x0 + mock_w + gap
        sheet.paste(Image.fromarray(rgb888(view)), (x, y))
        draw.rectangle([x - 1, y - 1, x + WIDTH, y + HEIGHT], outline=(60, 64, 72))
        draw.text((x0, y + tile_h + 4), name, font=font, fill=(200, 205, 214))
    path = out / "contact-sheet.png"
    sheet.save(path)
    return path


async def normal_run(report: "Report", font: np.ndarray, mockups: Path) -> list[dict]:
    measured: list[dict] = []
    async with breadboard(connect_cloud=False, panel="tft") as bench:
        model = bench.panel
        lines = "\n".join(bench.link.lines)
        report.check(
            "slate.boot: TFT on SCK=18 MOSI=23 CS=5 DC=16 RESET=17 BACKLIGHT=-1"
            in lines,
            "boot log names the TFT pins",
        )
        report.check(
            "slate.display: ST7789 240x320 set up at 8 MHz, drawing at 26.67 MHz, "
            "rotation 0" in lines,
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

        sheet: list[tuple[str, np.ndarray, Path | None]] = []
        for name, scene in SIM_SCENES.items():
            await show(bench, scene, name)
            view = await verify_scene(report, bench, scene, name, name)
            if view is not None:
                report.save(name, view, f"Simulator: {name}")
                mockup = mockups / f"{name}.png"
                sheet.append((name, view, mockup if mockup.exists() else None))
        if sheet:
            path = contact_sheet(report.out, sheet)
            report.note(
                f"contact sheet of simulator frames next to the mockups: {path}"
            )

        await show(bench, BASE, "base", pin_eyes=False)
        await bench.sleep(0.3)
        for state in range(FOLLOW + 1):
            await show_state(bench, state)
            scene = replace(BASE, state=state, follow_ms=WINDOW_MS)
            await verify_scene(
                report, bench, scene, f"key-{state}", f"state key {state}"
            )
        await show_state(bench, 0)
        await verify_scene(report, bench, BASE, "key-back", "back to idle")

        peer = FirmwareDevice(bench.link, lambda: "check_tft")

        async def execute(command):
            return await peer.execute(command)

        sdk = DeviceSDK("check_tft", "check_tft", execute, lambda: True)
        await sdk.set_orb(OrbRequest(color="#ff8000", radius=40))
        orange = replace(BASE, color=0xFF8000, radius=40.0)
        view = await verify_scene(report, bench, orange, "set-orb", "set_orb")
        report.save(
            "40-set-orb", view, "set_orb #ff8000 radius 40 through device_command"
        )
        text = "Turn left on Oak Street then walk two blocks to the cafe"
        await sdk.show_text(TextRequest(text=text))
        noted = replace(orange, content="note", note=text)
        view = await verify_scene(
            report, bench, noted, "show-text", "show_text note card"
        )
        report.save("41-show-text", view, f"show_text '{text}' through device_command")
        cleared = asyncio.create_task(wait_line(bench, "slate.display: cleared"))
        await asyncio.sleep(0)
        bench.link.type("z")
        await cleared
        view = await verify_scene(
            report, bench, BASE, "cleared", "z clears text and orb"
        )
        report.save("42-cleared", view, "z on the board clears the note and the orb")

        for name in HEAVY:
            measured.append(await measure_scene(report, bench, SIM_SCENES[name], name))
        await show(bench, BASE, "steady", pin_eyes=False)
        await bench.sleep(0.5)
        since = bench.now
        await bench.sleep(2.0)
        found = groups(model, since)
        rects = {rect for group in found for rect in group.rects}
        report.check(
            all(rect[1] >= 24 and rect[1] + rect[3] <= 226 for rect in rects),
            "steady idle pushes only the orb box below the status bar "
            f"{sorted(rects)[:4]}",
        )
        report.check(
            all(
                write.complete
                for write in model.writes
                if write.ns >= since and write is not model.write
            ),
            "every finished push fills its whole window",
        )

        bench.link.type("b")
        await wait_line(bench, "slate.display: color bars on")
        view = await settle(bench, 0.6)
        expected = bars_reference(font, CLOCKS[0])
        report.save("50-bars-26.67MHz", view, "Color bars at 26.67 MHz")
        wrong = int((view != expected).sum())
        report.check(wrong == 0, f"color bars match the reference ({wrong} differ)")
        glyphs = corner_glyphs(view)
        report.check(
            all(white > 20 and black > 100 for white, black in glyphs.values()),
            f"corner labels TL TR BL BR land in their own corners {glyphs}",
        )
        report.check(
            diagnose(view, expected) == "upright and correct", "bars read upright"
        )
        check_bars_layout(report, view, font, CLOCKS[0])
        rates: dict[int, float] = {}
        for step, clock in enumerate(CLOCKS[1:] + CLOCKS[:1], start=1):
            resets = model.resets
            since = bench.now
            bench.link.type("k")
            line = await wait_line(bench, "slate.display: SPI clock", 20)
            view = await settle(bench, 1.2)
            mhz = f"{clock / 1e6:.2f}"
            report.save(f"51-k{step}-{mhz}MHz", view, f"After k step {step}: {mhz} MHz")
            report.check(model.resets == resets + 1, f"k step {step} pulses reset once")
            check_init(report, model, since, f"k step {step}")
            wrong = int((view != bars_reference(font, clock)).sum())
            report.check(
                wrong == 0 and mhz in line,
                f"k step {step} redraws the bars at {mhz} MHz ({wrong} differ)",
            )
            bars = [
                w
                for w in model.writes
                if w.ns >= since and w.width == (WIDTH - 16) // 4 and w.height == 112
            ]
            measured_rates = [w.bits_per_second for w in bars if w.bits_per_second]
            rate = max(measured_rates) if measured_rates else 0.0
            rates[clock] = rate
            low, high = SPI_EFFICIENCY
            report.check(
                len(bars) == 4 and low * clock <= rate <= high * clock,
                f"k step {step}: bar fills move {rate / 1e6:.1f} Mbit/s at {mhz} MHz",
            )
        ordered = [rates[clock] for clock in sorted(rates)]
        report.check(
            ordered == sorted(ordered) and len(set(ordered)) == len(ordered),
            "SPI data rate rises with every faster clock "
            f"{[round(r / 1e6, 1) for r in ordered]}",
        )
        bench.link.type("b")
        await wait_line(bench, "slate.display: color bars off")
        await verify_scene(
            report, bench, BASE, "after-bars", "the screen after the bars"
        )

        flipped = asyncio.create_task(wait_line(bench, "slate.display: rotation 2"))
        await asyncio.sleep(0)
        bench.link.type("u")
        await flipped
        await bench.sleep(0.4)
        since = bench.now
        await bench.sleep(0.6)
        expected = Expected(BASE)
        upside = [
            g for g in groups(model, since) if not expected.matches(g.view[::-1, ::-1])
        ]
        report.check(
            not upside,
            "u turns the panel upside down until reboot: every frame equals the "
            f"reference turned 180 degrees ({len(upside)} differ)",
        )
        report.save("53-flipped", model.frames[-1].view, "After u: rotation 2")
        restored = asyncio.create_task(wait_line(bench, "slate.display: rotation 0"))
        await asyncio.sleep(0)
        bench.link.type("u")
        await restored
        await verify_scene(report, bench, BASE, "unflipped", "u again turns it back")

        bench.link.type("b")
        await wait_line(bench, "slate.display: color bars on")
        await bench.sleep(0.6)
        faults = [
            ("row-order", Faults(madctl_xor=0x80), "flipped top to bottom"),
            ("column-order", Faults(madctl_xor=0x40), "mirrored left to right"),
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
            look = diagnose(view, bars_reference(font, clock))
            report.save(f"52-fault-{name}", view, f"Fault {name}: {look}")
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
    return measured


async def voice_run(report: "Report", wav: Path) -> None:
    async with breadboard(panel="tft", realtime=True) as bench:
        model = bench.panel
        await wait_line(bench, "slate.cloud: connected", 120)
        seen: dict[str, np.ndarray] = {}
        stop = asyncio.Event()

        async def watch() -> None:
            while not stop.is_set():
                state = bench.link.state()
                view = model.frames[-1].view if model.frames else model.glass()
                key = f"{state}-{hash(view[180:].tobytes()) & 0xFFFF:04x}"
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
            bool(turn.transcript and turn.reply), "voice turn completed on the TFT"
        )
        for index, (key, view) in enumerate(seen.items()):
            report.save(f"60-voice-{index:02d}-state-{key}", view, f"Voice turn, {key}")
        report.check(
            not model.issue_counts,
            "the model flagged nothing during the voice turn "
            f"{dict(model.issue_counts)}",
        )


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
    seed = St7789(model.pins).gram[::-1, ::-1]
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
        "slate.display: ST7789 240x320 set up" in lines and "color bars on" in lines,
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


LIVE = Scene(link="online", wifi=3, battery=-1)
CLOCK_WINDOW_MIN = 15


class Clock:
    def __init__(self):
        self.candidates: dict[str, list] = {}

    def options(self, scene: Scene) -> list:
        key = repr(scene)
        if key not in self.candidates:
            now = int(time.time()) // 60 * 60
            offsets = sorted(range(-CLOCK_WINDOW_MIN, CLOCK_WINDOW_MIN + 1), key=abs)

            def still(epoch: int | None) -> np.ndarray:
                renders = [
                    render(replace(scene, epoch=epoch, frame=phase)).pixels()
                    for phase in range(PHASES)
                ]
                return np.logical_and.reduce([r == renders[0] for r in renders[1:]])

            masks = {True: still(now), False: still(None)}
            found = []
            for epoch in [now + 60 * k for k in offsets] + [None]:
                reference = render(replace(scene, epoch=epoch, frame=0)).pixels()
                found.append((epoch, reference, masks[epoch is not None]))
            self.candidates[key] = found
        return self.candidates[key]

    def epoch(self, scene: Scene, view: np.ndarray) -> int | None | bool:
        for epoch, reference, still in self.options(scene):
            if np.array_equal(reference[still], view[still]):
                return epoch
        return False


async def verify_live(
    report: "Report",
    bench: Breadboard,
    clock: Clock,
    scene: Scene,
    name: str,
    label: str,
    seconds: float = 0.6,
) -> np.ndarray | None:
    await bench.sleep(0.35)
    since = bench.now
    await bench.sleep(seconds)
    found = groups(bench.panel, since)
    if not report.check(len(found) >= 2, f"{label}: {len(found)} frames to compare"):
        return found[-1].view if found else None
    wrong = 0
    bad = None
    shown_epochs = set()
    expected: dict = {}
    for group in found:
        epoch = clock.epoch(scene, group.view)
        if epoch is False:
            wrong += 1
            bad = group.view if bad is None else bad
            continue
        shown_epochs.add(epoch)
        exact = expected.setdefault(epoch, Expected(replace(scene, epoch=epoch)))
        if not exact.matches(group.view):
            wrong += 1
            bad = group.view if bad is None else bad
    clocks = sorted(
        "no clock" if e is None else time.strftime("%H:%M", time.gmtime(e))
        for e in shown_epochs
    )
    report.check(
        wrong == 0,
        f"{label}: all {len(found)} frames equal the reference bit for bit "
        f"({wrong} differ; clock shown {clocks})",
    )
    if wrong:
        report.save(f"{name}-wrong", bad, f"{label}: the first frame that differs")
        guess = next(iter(shown_epochs), None)
        near = Expected(replace(scene, epoch=guess))
        phase = min(range(PHASES), key=lambda p: int((near.at(p) != bad).sum()))
        diff = near.at(phase) != bad
        ys, xs = np.nonzero(diff)
        report.note(
            f"{label}: the first wrong frame is closest to phase {phase}, "
            f"{int(diff.sum())} pixels differ in x {xs.min()}..{xs.max()}, "
            f"y {ys.min()}..{ys.max()}"
        )
        report.save(f"{name}-nearest", near.at(phase), f"{label}: nearest reference")
        epoch = next(iter(shown_epochs), None)
        report.save(
            f"{name}-expected",
            render(replace(scene, epoch=epoch, frame=0)).pixels(),
            f"{label}: reference",
        )
    report.check(
        max(len(group.rects) for group in found) <= 8,
        f"{label}: at most 8 pushes per frame",
    )
    view = found[-1].view
    report.save(name, view, label)
    return view


async def logged(bench: Breadboard, text: str, seconds: float = 30) -> str:
    existing = next((line for line in reversed(bench.link.lines) if text in line), None)
    return existing or await wait_line(bench, text, seconds)


async def send(socket, frame: dict | str) -> None:
    await socket.send(frame if isinstance(frame, str) else json.dumps(frame))


async def finish_reply(
    bench: Breadboard, socket, turn: str, text: str, delivery: str, **extra
) -> None:
    await send(
        socket,
        {
            "type": "reply",
            "turn_id": turn,
            "text": text,
            "final": True,
            "delivery_id": delivery,
            **extra,
        },
    )
    played = await receive(socket, "played")
    assert played == {"type": "played", "delivery_id": delivery}, played
    if bench.link.state() != 0:
        await wait_line(bench, "slate.state: 0")


async def latch(bench: Breadboard, socket, frame: dict) -> None:
    waiting = asyncio.create_task(
        wait_line(bench, f"slate.outcome: {frame['kind']} {frame['turn_id']}")
    )
    await asyncio.sleep(0)
    await send(socket, {"type": "outcome", **frame})
    await waiting


async def cloud_run(report: "Report") -> None:
    sockets: asyncio.Queue = asyncio.Queue()
    release = asyncio.Event()

    refusing = asyncio.Event()

    async def handler(socket):
        if refusing.is_set():
            await socket.close()
            return
        await sockets.put(socket)
        await release.wait()

    clock = Clock()
    async with serve(handler, "127.0.0.1", 0, compression=None) as server:
        port = server.sockets[0].getsockname()[1]
        with provision(f"http://10.0.2.2:{port}"):
            async with breadboard(panel="tft") as bench:
                try:
                    model = bench.panel
                    async with asyncio.timeout(60):
                        socket = await sockets.get()
                    hello = await receive(socket, "hello")
                    report.check(
                        hello.get("cards") == 2,
                        f"the TFT image announces cards version 2 ({hello})",
                    )
                    await logged(bench, "slate.cloud: connected")
                    await verify_live(
                        report,
                        bench,
                        clock,
                        LIVE,
                        "70-cloud-online",
                        "online and idle through F's link setter",
                    )

                    glance = {
                        "type": "glance",
                        "weather": {
                            "temp": 48,
                            "sky": "cloudy",
                            "text": "Cloudy, rain at 6",
                        },
                        "next": {"at": "5:00 PM", "title": "Senior design review"},
                        "ttl_s": 1800,
                    }
                    await send(socket, glance)
                    await logged(bench, "slate.display: glance")
                    glanced = replace(
                        LIVE,
                        glance={"weather": glance["weather"], "next": glance["next"]},
                    )
                    await verify_live(
                        report,
                        bench,
                        clock,
                        glanced,
                        "71-cloud-glance",
                        "glance frame on the idle home screen",
                    )

                    await send(
                        socket,
                        command(
                            "b" * 32,
                            "stale-turn",
                            "set_orb",
                            {"color": "#ff0000", "radius": 40},
                        ),
                    )
                    receipt = await receive(socket, "receipt")
                    report.check(
                        receipt.get("error") == {"code": "turn_expired"},
                        f"set_orb outside a turn gets turn_expired ({receipt})",
                    )

                    bench.link.type("1")
                    turn = (await receive(socket, "start"))["turn_id"]
                    await send(socket, {"type": "turn", "turn_id": turn})
                    await send(
                        socket,
                        {
                            "type": "transcript",
                            "turn_id": turn,
                            "text": "what's the weather this evening",
                            "final": False,
                        },
                    )
                    await bench.sleep(0.4)
                    listening = replace(
                        LIVE,
                        state=1,
                        live="what's the weather this evening",
                        mic_live=True,
                    )
                    quiet = replace(listening, mic_live=False)
                    view = await settle(bench, 0.3)
                    epoch = clock.epoch(listening, view)
                    ring = epoch is not False
                    if not ring:
                        epoch = clock.epoch(quiet, view)
                    report.check(
                        epoch is not False
                        and any(
                            Expected(replace(look, epoch=epoch)).matches(view)
                            for look in (listening, quiet)
                        ),
                        "a transcript partial shows on the listening screen through "
                        f"receive_text (mic ring {'on' if ring else 'off'})",
                    )
                    report.save(
                        "72-cloud-listening",
                        view,
                        "Listening with the partial transcript",
                    )
                    bench.link.type("3")
                    await receive(socket, "end")
                    await send(
                        socket,
                        {
                            "type": "transcript",
                            "turn_id": turn,
                            "text": "What's the weather this evening?",
                            "final": True,
                        },
                    )
                    await send(
                        socket,
                        {
                            "type": "tool",
                            "turn_id": turn,
                            "tool": "weather",
                            "label": "Checking the forecast",
                        },
                    )
                    await logged(bench, "slate.cloud.tool: weather")
                    await bench.sleep(0.3)
                    await verify_live(
                        report,
                        bench,
                        clock,
                        replace(LIVE, state=3, live="Checking the forecast"),
                        "73-cloud-thinking",
                        "tool label on the thinking screen",
                    )
                    card = {
                        "type": "card",
                        "turn_id": turn,
                        "card_id": "c1",
                        "kind": "answer",
                        "ttl_s": 600,
                        "data": {
                            "label": "Quick answer",
                            "value": "48",
                            "sub": "Rain after 6 PM",
                            "title": "Tonight in West Lafayette",
                            "source": "National Weather Service",
                        },
                    }
                    await send(socket, card)
                    await logged(bench, "slate.display: card answer")
                    answer = {k: v for k, v in card["data"].items()} | {
                        "kind": "answer"
                    }
                    await verify_live(
                        report,
                        bench,
                        clock,
                        replace(LIVE, state=3, content="card", card=answer),
                        "74-cloud-card-thinking",
                        "answer card while thinking",
                    )
                    await send(socket, dict(card, turn_id="someone-else"))
                    await logged(
                        bench,
                        "slate.display: dropped a card for another turn someone-else",
                    )
                    bad = json.loads(json.dumps(card))
                    bad["data"]["value"] = "x" * 11
                    await send(socket, bad)
                    await logged(
                        bench, "slate.display: dropped a answer card: value is too long"
                    )
                    report.check(
                        True,
                        "a card for another turn and a card over its limit are "
                        "dropped and logged",
                    )
                    await finish_reply(
                        bench,
                        socket,
                        turn,
                        "It's 48 degrees with rain after six.",
                        "weather",
                    )
                    await latch(
                        bench,
                        socket,
                        {
                            "turn_id": turn,
                            "kind": "completed",
                            "label": "Weather",
                            "verified": True,
                        },
                    )
                    done = replace(
                        LIVE,
                        content="card",
                        card=answer,
                        outcome=Outcome("completed", "Weather", verified=True),
                    )
                    await verify_live(
                        report,
                        bench,
                        clock,
                        done,
                        "75-cloud-card-done",
                        "answer card stays with the green done orb",
                    )

                    bench.link.type("1")
                    bill = (await receive(socket, "start"))["turn_id"]
                    await send(socket, {"type": "turn", "turn_id": bill})
                    bench.link.type("3")
                    await receive(socket, "end")
                    await finish_reply(
                        bench, socket, bill, "The card was declined.", "bill"
                    )
                    texts = {
                        "label": "Bill not paid",
                        "title": "Duke Energy, $84.12",
                        "detail": "The card was declined. Nothing was charged.",
                        "footer": 'Say "try again" to retry',
                    }
                    await latch(
                        bench,
                        socket,
                        {"turn_id": bill, "kind": "unsuccessful", **texts},
                    )
                    failed = replace(
                        LIVE,
                        content="outcome",
                        note=screen_detail("The card was declined."),
                        outcome=Outcome("unsuccessful", **texts),
                    )
                    await verify_live(
                        report,
                        bench,
                        clock,
                        failed,
                        "76-cloud-unsuccessful",
                        "unsuccessful outcome card with the server's words",
                    )

                    replayed = "Your table for 2 on Friday is booked."
                    task = {
                        "type": "card",
                        "turn_id": "replay-1",
                        "kind": "task",
                        "data": {
                            "task_id": "t-9",
                            "title": "Table for 2, Friday",
                            "steps": [{"text": "Booked Tavern 101", "state": "done"}],
                            "since": "3:51 PM",
                        },
                    }
                    reply = {"type": "reply", "turn_id": "replay-1", "replay": True}
                    await send(socket, dict(reply, text=replayed, final=False))
                    await send(socket, task)
                    await send(
                        socket,
                        dict(reply, text=replayed, final=True, delivery_id="replay-1"),
                    )
                    played = await receive(socket, "played")
                    report.check(
                        played == {"type": "played", "delivery_id": "replay-1"},
                        f"the replayed result plays as its own delivery ({played})",
                    )
                    if bench.link.state() != 0:
                        await wait_line(bench, "slate.state: 0")
                    await logged(bench, "slate.display: card task")
                    await latch(
                        bench,
                        socket,
                        {
                            "turn_id": "replay-1",
                            "kind": "completed",
                            "title": "Table booked",
                            "verified": True,
                        },
                    )
                    booked = dict(task["data"], kind="task")
                    replay_done = replace(
                        LIVE,
                        content="card",
                        card=booked,
                        note=screen_detail(replayed),
                        outcome=Outcome(
                            "completed", title="Table booked", verified=True
                        ),
                    )
                    await verify_live(
                        report,
                        bench,
                        clock,
                        replay_done,
                        "77-cloud-replay",
                        "a replayed announcement clears the unsuccessful turn and "
                        "shows its own card and done",
                    )

                    bench.link.type("1")
                    cut = (await receive(socket, "start"))["turn_id"]
                    refusing.set()
                    await socket.close()
                    await logged(bench, f"slate.outcome: interrupted {cut}", 60)
                    if bench.link.state() != 0:
                        await wait_line(bench, "slate.state: 0")
                    gone = replace(
                        LIVE,
                        link="no_cloud",
                        content="outcome",
                        outcome=Outcome("interrupted"),
                    )
                    await verify_live(
                        report,
                        bench,
                        clock,
                        gone,
                        "78-cloud-interrupted",
                        "interrupted with the offline strip while the cloud is gone",
                    )
                    refusing.clear()
                    async with asyncio.timeout(60):
                        socket = await sockets.get()
                    await receive(socket, "hello")
                    back = replace(gone, link="online")
                    await verify_live(
                        report,
                        bench,
                        clock,
                        back,
                        "79-cloud-interrupted-back",
                        "back online the interrupted turn stays interrupted",
                    )
                    waiting = asyncio.create_task(
                        wait_line(bench, "slate.outcome: ignored completed")
                    )
                    await asyncio.sleep(0)
                    await send(
                        socket, {"type": "outcome", "turn_id": cut, "kind": "completed"}
                    )
                    await waiting
                    await verify_live(
                        report,
                        bench,
                        clock,
                        back,
                        "80-cloud-late-done",
                        "a late completed for the interrupted turn changes nothing",
                    )
                    bench.link.type("2")
                    await wait_line(bench, "slate.state: 2")
                    await verify_live(
                        report,
                        bench,
                        clock,
                        replace(back, state=2),
                        "81-cloud-muted",
                        "mute while online keeps the interrupted card",
                    )
                    bench.link.type("0")
                    await wait_line(bench, "slate.state: 0")
                    cleared = asyncio.create_task(
                        wait_line(bench, "slate.display: cleared")
                    )
                    await asyncio.sleep(0)
                    bench.link.type("z")
                    await cleared
                    await verify_live(
                        report,
                        bench,
                        clock,
                        replace(glanced, outcome=Outcome()),
                        "82-cloud-glance-clock",
                        "after z the stored glance shows once SNTP set the clock",
                    )
                    await weather_run(report, bench, socket, clock)
                    await visuals_run(report, bench, socket, clock)
                    report.check(
                        not model.issue_counts,
                        f"the model flagged nothing {dict(model.issue_counts)}",
                    )
                finally:
                    release.set()


def recorded_forecast():
    place = json.loads((WEATHER_RECORDS / "geocode-san-francisco.json").read_text())
    data = json.loads((WEATHER_RECORDS / "forecast-san-francisco.json").read_text())
    return forecast_from(place["results"][0], data, "fahrenheit")


def recorded_weather(turn_id: str) -> dict:
    card = weather_card(turn_id, [recorded_forecast()])
    assert card is not None, "the recorded forecast gives no card"
    return card


def card_scene(card: dict) -> dict:
    return {"kind": card["kind"], **card["data"]}


async def weather_run(report: "Report", bench: Breadboard, socket, clock: Clock):
    bench.link.type("1")
    turn = (await receive(socket, "start"))["turn_id"]
    await send(socket, {"type": "turn", "turn_id": turn})
    bench.link.type("3")
    await receive(socket, "end")
    await send(
        socket,
        {
            "type": "transcript",
            "turn_id": turn,
            "text": "What's the weather in San Francisco?",
            "final": True,
        },
    )
    await send(
        socket,
        {
            "type": "tool",
            "turn_id": turn,
            "tool": "mcp_slate_device_get_weather",
            "label": "Checking the forecast",
        },
    )
    await logged(bench, "slate.cloud.tool: mcp_slate_device_get_weather")
    card = recorded_weather(turn)
    await send(socket, card)
    await logged(bench, "slate.display: card weather")
    await verify_live(
        report,
        bench,
        clock,
        replace(LIVE, state=3, content="card", card=card_scene(card)),
        "83-cloud-weather-card",
        "the server's weather card for the turn while it answers",
    )
    await finish_reply(
        bench,
        socket,
        turn,
        "It's partly cloudy and 57 degrees in San Francisco.",
        "weather-turn",
    )
    await latch(bench, socket, {"turn_id": turn, "kind": "completed"})
    await verify_live(
        report,
        bench,
        clock,
        replace(
            LIVE,
            content="card",
            card=card_scene(card),
            outcome=Outcome("completed"),
        ),
        "84-cloud-weather-done",
        "the weather card stays after the answer with the done orb",
    )

    bench.link.type("c")
    await receive(socket, "live")
    await logged(bench, "slate.live: requested")
    call = "call-weather-1"
    await send(
        socket,
        {"type": "live", "state": "started", "call_id": call, "transport": "websocket"},
    )
    await logged(bench, f"slate.live: started {call}")
    stale = recorded_weather("turn-before-the-call")
    await send(socket, stale)
    await logged(
        bench, "slate.display: dropped a card for another turn turn-before-the-call"
    )
    live_card = recorded_weather(call)
    shown = asyncio.create_task(wait_line(bench, "slate.display: card weather"))
    await asyncio.sleep(0)
    await send(socket, live_card)
    await shown
    view = await settle(bench, 0.6)
    calling = replace(LIVE, state=1, content="card", card=card_scene(live_card))
    looks = [calling, replace(calling, mic_live=True)]
    epochs = [clock.epoch(look, view) for look in looks]
    report.check(
        any(
            epoch is not False and Expected(replace(look, epoch=epoch)).matches(view)
            for look, epoch in zip(looks, epochs, strict=True)
        ),
        "a live call shows the weather card sent for its call id, and drops one "
        "for an earlier turn",
    )
    report.save("85-cloud-live-weather", view, "Weather card during a live call")
    bench.link.type("c")
    await receive(socket, "hangup")
    await send(
        socket, {"type": "live", "state": "ended", "call_id": call, "seconds": 4}
    )
    await logged(bench, "slate.live: ended")
    after = recorded_weather(call)
    await send(socket, after)
    await logged(bench, f"slate.display: dropped a card for another turn {call}")
    report.check(True, "after hanging up a card for the old call is dropped")
    if bench.link.state() != 0:
        await wait_line(bench, "slate.state: 0")
    cleared = asyncio.create_task(wait_line(bench, "slate.display: cleared"))
    await asyncio.sleep(0)
    bench.link.type("z")
    await cleared
    home = glance(recorded_forecast(), None, 1800)
    assert home is not None and "weather" in home, home
    shown = asyncio.create_task(wait_line(bench, "slate.display: glance"))
    await asyncio.sleep(0)
    await send(socket, home)
    await shown
    await verify_live(
        report,
        bench,
        clock,
        replace(LIVE, glance={"weather": home["weather"]}),
        "86-cloud-glance-home-weather",
        "the idle glance with the home weather the server built",
    )


def recorded_visuals() -> list[tuple[str, str, dict, Bitmap | None]]:
    def record(*parts: str) -> object:
        return json.loads(VISUAL_RECORDS.joinpath(*parts).read_text())

    apple = Instrument("AAPL", "Apple Inc.", "stock")
    week = yahoo_series(record("market", "yahoo-aapl-week.json"), apple, "week", 0)
    day = yahoo_series(record("market", "yahoo-aapl-day.json"), apple, "day", 0)
    spx = yahoo_series(
        record("market", "yahoo-gspc-day.json"),
        Instrument("^GSPC", "S&P 500", "index"),
        "day",
        0,
    )
    btc = yahoo_series(
        record("market", "yahoo-btc-usd-week.json"),
        Instrument("BTC-USD", "Bitcoin", "crypto"),
        "week",
        0,
    )
    league = BY_KEY["eng.1"]
    matches = scoreboard_from(
        record("sports", "espn-eng1-scoreboard-20261129.json"), league, 1796054040
    )
    match = max(matches, key=lambda m: len(m.events))
    table = standings_from(record("sports", "espn-eng1-standings.json"), league, {})
    cat = pixel_art([CAT], CAT_PALETTE)
    sunset = photo((ROOT / "tests/fixtures/visuals/picture.png").read_bytes())
    art = {"layout": "art", "title": "Pixel cat", "caption": "Drawn by Slate"}
    picture = {"layout": "photo", "title": "Gradient", "caption": "Test picture"}
    return [
        ("90-cloud-stock-week", "stock chart", visual_cards.stock_chart(week), None),
        ("91-cloud-index-day", "index day chart", visual_cards.stock_chart(spx), None),
        ("92-cloud-crypto-tile", "crypto tile", visual_cards.stock_stat(btc), None),
        (
            "93-cloud-watchlist",
            "watchlist table",
            visual_cards.watchlist([day, spx, btc]),
            None,
        ),
        ("94-cloud-score", "scoreboard", visual_cards.score_card(match), None),
        (
            "95-cloud-standings",
            "league table",
            visual_cards.standings_table(table, "Arsenal"),
            None,
        ),
        ("96-cloud-pixel-art", "pixel art", {"kind": "image", "data": art}, cat),
        ("97-cloud-photo", "photo", {"kind": "image", "data": picture}, sunset),
    ]


async def visuals_run(report: "Report", bench: Breadboard, socket, clock: Clock):
    bench.link.type("1")
    turn = (await receive(socket, "start"))["turn_id"]
    await send(socket, {"type": "turn", "turn_id": turn})
    bench.link.type("3")
    await receive(socket, "end")
    await send(
        socket,
        {
            "type": "transcript",
            "turn_id": turn,
            "text": "How's Apple doing this week?",
            "final": True,
        },
    )
    for index, (name, label, card, bitmap) in enumerate(recorded_visuals()):
        data = dict(card["data"])
        chunks: list[dict] = []
        if bitmap is not None:
            picture_id = f"v{index}"
            data["bitmap"] = bitmap.meta(picture_id)
            chunks = bitmap.chunks(picture_id, turn)
        frame = {
            "type": "card",
            "turn_id": turn,
            "kind": card["kind"],
            "ttl_s": 600,
            "data": data,
        }
        report.check(
            all(verdict(part) == "show" for part in [*chunks, frame]),
            f"{label}: the server's validator accepts the card and its chunks",
        )
        shown = asyncio.create_task(
            wait_line(bench, f"slate.display: card {card['kind']}")
        )
        await asyncio.sleep(0)
        for chunk in chunks:
            await send(socket, chunk)
        await send(socket, frame)
        await shown
        scene_card = {"kind": card["kind"], **data}
        if bitmap is not None:
            scene_card["blob"] = bitmap.blob
        await verify_live(
            report,
            bench,
            clock,
            replace(LIVE, state=3, content="card", card=scene_card),
            name,
            f"{label} drawn from a cloud card",
        )
    cat = pixel_art([CAT], CAT_PALETTE)
    meta = cat.meta("bad")
    broken = cat.chunks("bad", turn)
    raw = bytearray(base64.b64decode(broken[0]["data"]))
    raw[len(raw) // 2] ^= 0x40
    broken[0]["data"] = base64.b64encode(bytes(raw)).decode()
    image = {
        "type": "card",
        "turn_id": turn,
        "kind": "image",
        "data": {"layout": "art", "bitmap": meta},
    }
    dropped = asyncio.create_task(
        wait_line(bench, "slate.display: dropped an image card: its picture fails")
    )
    await asyncio.sleep(0)
    for chunk in broken:
        await send(socket, chunk)
    await send(socket, image)
    await dropped
    missing = asyncio.create_task(
        wait_line(bench, "slate.display: dropped an image card: its picture never")
    )
    await asyncio.sleep(0)
    await send(socket, image)
    await missing
    stray = asyncio.create_task(
        wait_line(bench, "slate.display: dropped a picture chunk for another turn")
    )
    await asyncio.sleep(0)
    await send(socket, dict(cat.chunks("bad", "someone-else")[0]))
    await stray
    report.check(
        True,
        "a corrupt picture, an image card without its chunks and a chunk for "
        "another turn are each logged and dropped",
    )
    last_name, last_label, last_card, last_bitmap = recorded_visuals()[-1]
    await verify_live(
        report,
        bench,
        clock,
        replace(
            LIVE,
            state=3,
            content="card",
            card={
                "kind": "image",
                **last_card["data"],
                "bitmap": last_bitmap.meta(f"v{len(recorded_visuals()) - 1}"),
                "blob": last_bitmap.blob,
            },
        ),
        "98-cloud-photo-kept",
        "the last good picture stays after bad ones are dropped",
    )
    await finish_reply(
        bench, socket, turn, "Apple is down half a percent this week.", "viz-turn"
    )
    await latch(bench, socket, {"turn_id": turn, "kind": "completed"})


def write_measurements(out: Path, measured: list[dict]) -> None:
    (out / "measurements.json").write_text(json.dumps(measured, indent=2) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, default=ROOT / ".local/tft-sim")
    parser.add_argument("--mockups", type=Path, default=MOCKUPS)
    parser.add_argument(
        "--voice", type=Path, default=ROOT / ".local/tft-voice-request.wav"
    )
    parser.add_argument("--skip-voice", action="store_true")
    parser.add_argument("--skip-faults", action="store_true")
    parser.add_argument("--no-build", action="store_true")
    parser.add_argument("--cloud-only", action="store_true")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    report = Report(args.out)

    def run(name: str, work):
        try:
            return asyncio.run(work)
        except Exception as error:
            report.check(False, f"{name} stopped: {type(error).__name__}: {error}")
            return None

    try:
        if not args.no_build:
            build_image(ENVIRONMENT)
        font = glcd_font()
        report.save(
            "00-reference-bars", bars_reference(font, CLOCKS[0]), "Reference bars"
        )
        if not args.cloud_only:
            measured = run("the main run", normal_run(report, font, args.mockups))
            write_measurements(args.out, measured or [])
        if not args.skip_faults:
            run("the fault runs", fault_runs(report))
        run("the cloud run", cloud_run(report))
        has_cloud = os.environ.get("SLATE_DEVICE_TOKEN") or CLOUD.exists()
        if args.skip_voice or not has_cloud:
            report.note("voice turn skipped: --skip-voice or no cloud settings")
        else:
            run("the voice turn", voice_run(report, request_wav(args.voice)))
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
