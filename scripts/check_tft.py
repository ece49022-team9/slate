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
from slate.board import ROOT
from slate.breadboard import Breadboard, breadboard, build_image
from slate.device import DeviceSDK, FirmwareDevice, OrbRequest, TextRequest
from slate.st7789 import HEIGHT, WIDTH, Faults, St7789, png, rgb888
from slate.voice.device import CLOUD
from slate.voice.firmware import speak_turn, stereo_pcm

ENVIRONMENT = "sim-tft"
LIBS = ROOT / f"firmware/.pio/libdeps/{ENVIRONMENT}"
FONT = LIBS / "Adafruit GFX Library@1.12.6/glcdfont.c"
STATES = ["idle", "listen", "mute", "transcribe", "respond", "error"]
CLOCKS = [26_666_666, 16_000_000, 8_000_000, 40_000_000]
CENTER_X, CENTER_Y, TEXT_TOP, TEXT_ROWS = 159, 95, 192, 48
FRAME_COMMAND_BYTES = 11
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
  static uint16_t pixels[DISPLAY_PIXELS];
  DisplayRect changed[2];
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

    def save(self, name: str, view: np.ndarray, caption: str) -> None:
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
        lines = ["# TFT simulator run", ""]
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
        self, state: int, text: str = "", color: int | None = None, radius: float = 0
    ) -> np.ndarray:
        key = (state, text, color, radius)
        if key not in self.cache:
            output = subprocess.run(
                [
                    str(self.binary),
                    str(state),
                    "1" if color is not None else "0",
                    f"{color or 0:06x}",
                    str(radius),
                    text.encode().hex(),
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
            text(left + (bar - width) // 2, 74, names[i], inks[i], colors[i], 2)
        fill(0, 0, WIDTH, 1, WHITE)
        fill(0, HEIGHT - 1, WIDTH, 1, WHITE)
        fill(0, 0, 1, HEIGHT, WHITE)
        fill(WIDTH - 1, 0, 1, HEIGHT, WHITE)
        text(4, 4, "TL", WHITE, BLACK, 2)
        text(WIDTH - 26, 4, "TR", WHITE, BLACK, 2)
        text(4, HEIGHT - 19, "BL", WHITE, BLACK, 2)
        text(WIDTH - 26, HEIGHT - 19, "BR", WHITE, BLACK, 2)
        title = f"ST7789 {WIDTH}x{HEIGHT}"
        text((WIDTH - len(title) * 12) // 2, 148, title, YELLOW, BLACK, 2)
        speed = f"SPI {np.float32(clock) / np.float32(1e6):.2f} MHZ ROT 1"
        text((WIDTH - len(speed) * 12) // 2, 172, speed, CYAN, BLACK, 2)
        hint = "b: back to the orb   k: next SPI clock"
        text((WIDTH - len(hint) * 6) // 2, 204, hint, WHITE, BLACK, 1)
        return canvas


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
        "BL": (slice(HEIGHT - 19, HEIGHT - 3), slice(4, 28)),
        "BR": (slice(HEIGHT - 19, HEIGHT - 3), slice(WIDTH - 26, WIDTH - 2)),
    }
    for name, (rows, columns) in regions.items():
        block = view[rows, columns]
        found[name] = (int((block == WHITE).sum()), int((block == BLACK).sum()))
    return found


def orb_rect(rect: tuple[int, int, int, int]) -> bool:
    x, y, w, h = rect
    half = w // 2
    return (
        w == h and w % 2 == 0 and x == CENTER_X + 1 - half and y == CENTER_Y + 1 - half
    )


def text_rect(rect: tuple[int, int, int, int]) -> bool:
    return rect == (0, TEXT_TOP, WIDTH, TEXT_ROWS)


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


def match_orb(
    report: Report,
    reference: Reference,
    view: np.ndarray,
    name: str,
    state: int,
    text: str = "",
    color: int | None = None,
    radius: float = 0,
) -> bool:
    phase, wrong = best(view, reference.orb(state, text, color, radius))
    return report.check(
        wrong == 0,
        f"{name} equals the reference render of display.cpp at breathing phase "
        f"{phase} ({wrong} pixels differ)",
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
        if not orb_rect(write.rect) and not text_rect(write.rect)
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
    report: Report, bench: Breadboard, seconds: float, label: str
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
    report.note(
        f"{label}: {stats['fps']:.1f} orb frames/s over {stats['seconds']:.1f} s "
        f"emulated; firmware reports {stats['firmware_fps']}; "
        f"{stats['bytes_mean']:.0f} bytes per "
        f"frame ({stats['bytes_min']} to {stats['bytes_max']}); orb box "
        f"{stats['box_min']} to {stats['box_max']} px; text strip pushes "
        f"{stats['text_writes']}; other pushes {stats['other_writes']}; SPI data rate "
        f"{stats['spi_mbps']:.1f} Mbit/s"
    )
    return stats


async def normal_run(report: Report, reference: Reference) -> None:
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
        view = await settle(bench, 1.0)
        report.save("01-boot-idle", view, "Idle orb right after boot")
        match_orb(report, reference, view, "boot idle frame", 0)

        stats = await measure(report, bench, 6.0, "idle steady state")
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
            stats["fps"] >= 32, f"orb holds 33 fps in the sim ({stats['fps']:.1f})"
        )

        for state, name in enumerate(STATES):
            await show_state(bench, state)
            view = await settle(bench, 0.4)
            report.save(f"02-state-{state}-{name}", view, f"State {state}, {name}")
            if state == 2:
                report.check(not view.any(), "mute blanks the whole panel")
                before = len(model.writes)
                await bench.sleep(1.0)
                report.check(
                    len(model.writes) == before,
                    "mute stops pushing once the orb is cleared",
                )
            else:
                match_orb(report, reference, view, f"{name} frame", state)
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
        report.check(
            int(view[40, 30]) == RED
            and int(view[40, 100]) == GREEN
            and int(view[40, 180]) == BLUE
            and int(view[40, 250]) == WHITE,
            "bars read red, green, blue, white from left to right",
        )
        del bars_line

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
            if rates:
                report.note(
                    f"k step {step}: bar fills move data at "
                    f"{max(rates) / 1e6:.1f} Mbit/s with the SPI clock at {mhz} MHz"
                )

        bench.link.type("b")
        await wait_line(bench, "slate.display: color bars off")
        view = await settle(bench, 0.5)
        match_orb(report, reference, view, "orb after leaving the bars", 0)

        peer = FirmwareDevice(bench.link, lambda: "check_tft")

        async def execute(command):
            return (await peer.execute(command)).model_dump()

        sdk = DeviceSDK("check_tft", "check_tft", execute, lambda: True)
        await sdk.set_orb(OrbRequest(color="#ff8000", radius=40))
        view = await settle(bench, 0.5)
        report.save("05-set-orb-ff8000-r40", view, "set_orb color #ff8000 radius 40")
        match_orb(report, reference, view, "set_orb frame", 0, "", 0xFF8000, 40.0)
        text = "Turn left on Oak Street then walk two blocks to the cafe"
        first = len(model.writes)
        await sdk.show_text(TextRequest(text=text))
        view = await settle(bench, 0.5)
        report.save("06-show-text-three-lines", view, f"show_text '{text}'")
        match_orb(report, reference, view, "show_text frame", 0, text, 0xFF8000, 40.0)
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
        await sdk.show_text(TextRequest(text=""))
        await sdk.reset_orb()
        view = await settle(bench, 0.5)
        report.save(
            "07-clear-display", view, "show_text '' and reset_orb: the cleared display"
        )
        report.check(
            not view[TEXT_TOP:].any(), "clearing the text blanks the text strip"
        )
        match_orb(report, reference, view, "cleared frame", 0)

        stats = await measure(report, bench, 4.0, "idle after the device commands")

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


async def voice_run(report: Report, reference: Reference, wav: Path) -> None:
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
            f"voice turn: heard '{turn.transcript}', replied '{turn.reply[:120]}'"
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
        receipts = [
            line for line in bench.link.lines if line.startswith("slate.device:")
        ]
        report.note(f"voice turn: {len(receipts)} device commands from the cloud")
        final = model.frames[-1].view
        state = bench.link.state() or 0
        text = ""
        color = None
        radius = 0.0
        for line in receipts:
            body = json.loads(line.split(" ", 1)[1])
            text = bytes.fromhex(body.get("text_hex", "")).decode()
            if body.get("color") and body.get("custom"):
                color = int(body["color"].lstrip("#"), 16)
                radius = float(body.get("radius", 0))
        if state != 1:
            match_orb(
                report,
                reference,
                final,
                "frame after the voice turn",
                state,
                text,
                color,
                radius,
            )
        report.check(
            not model.issue_counts,
            "the model flagged nothing during the voice turn "
            f"{dict(model.issue_counts)}",
        )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, default=ROOT / ".local/tft-sim")
    parser.add_argument("--voice", type=Path, default=ROOT / ".local/voice-check.wav")
    parser.add_argument("--skip-voice", action="store_true")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    report = Report(args.out)
    build_image(ENVIRONMENT)
    with tempfile.TemporaryDirectory(prefix="slate-tft-") as directory:
        reference = Reference(Path(directory))
        report.save(
            "00-reference-bars", reference.pattern(CLOCKS[0]), "Reference color bars"
        )
        report.save(
            "00-reference-idle", reference.orb(0)[0], "Reference idle orb, phase 0"
        )
        asyncio.run(normal_run(report, reference))
        asyncio.run(fault_runs(report))
        has_cloud = os.environ.get("SLATE_DEVICE_TOKEN") or CLOUD.exists()
        if args.skip_voice or not has_cloud or not args.voice.exists():
            report.note("voice turn skipped: no cloud settings or WAV")
        else:
            asyncio.run(voice_run(report, reference, args.voice))
    report.write()
    print(
        f"slate.tft: {len(report.failures)} failures; frames and report in {args.out}"
    )
    if report.failures:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
