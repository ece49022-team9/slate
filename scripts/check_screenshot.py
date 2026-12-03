import argparse
import asyncio
import re
import statistics
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

import numpy as np
from check_tft import fixture_command
from slate.board import ROOT
from slate.breadboard import Breadboard, breadboard, build_image
from slate.screen.fixtures import SCENES
from slate.screen_frame import ScreenFrame
from slate.st7789 import HEIGHT, WIDTH

ENVIRONMENT = "sim-tft"
DEVICE_REPORT = re.compile(
    r"slate\.screen: frame (\d+) sent (\d+) bytes \((\w+)\) in (\d+) us; "
    r"copy (\d+) us, encode (\d+) us"
)
MIC_REPORT = re.compile(r"slate\.mic: (\d+) samples")
WINDOW = 6.0
MIC_WINDOW = 4.0
PERIODIC = 1.0
SCOPE = [
    "The firmware is the TFT image's tft.cpp, display.cpp and console.cpp built for "
    "the simulator's ESP32 with 4 MB of emulated PSRAM. It is not the S3 binary: "
    "the simulator's console is UART0, not the S3's native USB, so write times here "
    "are QEMU's UART, not USB. Copy and encode times are emulated CPU time.",
    "Each dumped frame is compared with the simulated ST7789's panel memory, as "
    "the glass shows it, at every chip-select release between the request and the "
    "frame's arrival. A match means the dump equals what the panel held after a "
    "whole push, so it is not torn mid-render.",
    "What this cannot show on real hardware: anything between the frame buffer and "
    "the glass, such as SPI wiring, a loose jumper, the panel's own init, gamma, "
    "backlight, or a dead panel. The frame buffer can be right while the glass is "
    "wrong; only a photo or the color bar screen catches that.",
]


@dataclass
class Report:
    out: Path
    results: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)

    def note(self, message: str) -> None:
        print(f"slate.screenshot: {message}", flush=True)
        self.results.append(message)

    def check(self, ok: bool, message: str) -> bool:
        if ok:
            self.note(f"ok: {message}")
        else:
            print(f"slate.screenshot: FAIL: {message}", flush=True)
            self.failures.append(message)
        return ok

    def write(self) -> None:
        lines = ["# Screen dump simulator run", "", "## What this run proves", ""]
        lines += [f"- {item}" for item in SCOPE]
        lines += ["", "## Results", ""]
        lines += [f"- {item}" for item in self.results]
        lines += ["", "## Failures", ""]
        lines += [f"- {item}" for item in self.failures] or ["- none"]
        (self.out / "report.md").write_text("\n".join(lines) + "\n")


@dataclass
class Dump:
    frame: ScreenFrame
    requested_ns: int
    arrived_ns: int
    device: re.Match | None
    match_ns: int | None
    stale_ns: int | None


async def dump(bench: Breadboard) -> Dump:
    lines = len(bench.link.lines)
    requested = bench.now
    waiting = asyncio.ensure_future(bench.link.next_screen(5))
    bench.link.request_screen()
    frame = await waiting
    arrived = bench.now
    device = None
    for _ in range(50):
        found = [
            match
            for line in bench.link.lines[lines:]
            if (match := DEVICE_REPORT.search(line))
            and int(match.group(1)) == frame.frame
        ]
        if found:
            device = found[0]
            break
        await bench.sleep(0.002)
    snapshots = [
        snapshot
        for snapshot in bench.panel.frames
        if requested <= snapshot.ns <= arrived
    ]
    before = [snapshot for snapshot in bench.panel.frames if snapshot.ns < requested]
    if before:
        snapshots.insert(0, before[-1])
    matched = [
        snapshot.ns
        for snapshot in snapshots
        if np.array_equal(snapshot.view, frame.pixels)
    ]
    glass = bench.panel.glass()
    return Dump(
        frame,
        requested,
        arrived,
        device,
        matched[-1] if matched else None,
        None if np.array_equal(glass, frame.pixels) else arrived,
    )


def orb_pushes(bench: Breadboard, start: int, end: int) -> list[int]:
    return [
        write.ns
        for write in list(bench.panel.writes)
        if start <= write.ns <= end and write.complete
    ]


def describe(item: Dump) -> str:
    frame = item.frame
    text = (
        f"frame {frame.frame} {frame.format_name} {frame.wire_bytes} bytes, "
        f"{(item.arrived_ns - item.requested_ns) / 1e6:.1f} ms emulated from request "
        "to last byte"
    )
    if item.device:
        text += (
            f", device copy {item.device.group(5)} us, encode {item.device.group(6)} "
            f"us, write {int(item.device.group(4)) / 1000:.1f} ms"
        )
    return text


async def check_match(report: Report, bench: Breadboard, label: str) -> Dump:
    item = await dump(bench)
    report.check(
        item.frame.width == WIDTH and item.frame.height == HEIGHT,
        f"{label}: dump is {item.frame.width}x{item.frame.height}",
    )
    report.check(
        item.match_ns is not None,
        f"{label}: dump equals the simulated panel memory pixel for pixel at "
        f"{(item.match_ns or 0) / 1e9:.3f} s emulated; {describe(item)}",
    )
    report.check(item.device is not None, f"{label}: the device logged its send time")
    report.check(not item.frame.pattern, f"{label}: the color bar flag is clear")
    return item


async def show_text(bench: Breadboard, text: str) -> None:
    request = uuid4().hex
    waiting = asyncio.ensure_future(bench.link.wait_for(f"slate.device:{request}", 5))
    bench.link.type(f"@{request} text {text.encode().hex()}\n")
    await waiting


async def window_fps(bench: Breadboard, seconds: float, dumps: str) -> dict:
    start = bench.now
    items: list[Dump] = []
    end_at = start + round(seconds * 1e9)
    while bench.now < end_at:
        if dumps == "none":
            await bench.sleep(min(0.25, (end_at - bench.now) / 1e9))
            continue
        began = bench.now
        items.append(await dump(bench))
        if dumps == "periodic":
            rest = PERIODIC - (bench.now - began) / 1e9
            if rest > 0:
                await bench.sleep(min(rest, max(0.0, (end_at - bench.now) / 1e9)))
    pushes = orb_pushes(bench, start, bench.now)
    gaps = np.diff(pushes) / 1e6 if len(pushes) > 1 else np.array([0.0])
    return {
        "fps": len(pushes) / ((bench.now - start) / 1e9),
        "gap_max_ms": float(gaps.max()),
        "gap_p50_ms": float(np.median(gaps)),
        "dumps": items,
    }


def summarize(items: list[Dump]) -> str:
    if not items:
        return "no dumps"
    sizes = [item.frame.wire_bytes for item in items]
    trips = [(item.arrived_ns - item.requested_ns) / 1e6 for item in items]
    copies = [int(item.device.group(5)) for item in items if item.device]
    encodes = [int(item.device.group(6)) for item in items if item.device]
    writes = [int(item.device.group(4)) / 1000 for item in items if item.device]
    return (
        f"{len(items)} dumps, {min(sizes)} to {max(sizes)} bytes, request to last "
        f"byte {min(trips):.1f} to {max(trips):.1f} ms, device copy "
        f"{statistics.median(copies) if copies else 0:.0f} us median, encode "
        f"{statistics.median(encodes) if encodes else 0:.0f} us median, write "
        f"{statistics.median(writes) if writes else 0:.1f} ms median"
    )


async def listen(bench) -> None:
    bench.link.type("1")
    await bench.link.wait_for("slate.state: 1")


async def rest(bench) -> None:
    bench.link.type("0")
    if bench.link.state() != 0:
        await bench.link.wait_for("slate.state: 0")


async def mic_window(bench: Breadboard, seconds: float, dumps: bool) -> dict:
    arrivals: list[int] = []
    queue = bench.link.audio
    original = queue.put_nowait

    def stamp(item: bytes) -> None:
        arrivals.append((bench.now, len(item)))
        original(item)

    queue.put_nowait = stamp
    lines = len(bench.link.lines)
    start = bench.now
    end_at = start + round(seconds * 1e9)
    items: list[Dump] = []
    try:
        while bench.now < end_at:
            if dumps:
                items.append(await dump(bench))
            else:
                await bench.sleep(0.25)
    finally:
        queue.put_nowait = original
    while not queue.empty():
        queue.get_nowait()
    times = [ns for ns, _ in arrivals if ns > start + 200_000_000]
    gaps = np.diff(times) / 1e6 if len(times) > 1 else np.array([0.0])
    samples = sum(size for ns, size in arrivals if ns > start + 200_000_000) // 2
    span = (bench.now - start - 200_000_000) / 1e9
    counts = [
        int(match.group(1))
        for line in bench.link.lines[lines:]
        if (match := MIC_REPORT.search(line))
    ]
    return {
        "rate": samples / span if span > 0 else 0,
        "gap_max_ms": float(gaps.max()),
        "gap_p50_ms": float(np.median(gaps)),
        "meter": counts[1:-1],
        "dumps": items,
    }


def speaker_gaps(bench: Breadboard, start: int) -> tuple[int, float]:
    blocks = [(ns, size) for ns, size in bench.speaker_blocks if ns >= start]
    total = sum(size for _, size in blocks)
    times = [ns for ns, _ in blocks]
    gaps = np.diff(times) / 1e6 if len(times) > 1 else np.array([0.0])
    return total, float(gaps.max())


async def tone(bench: Breadboard, dumps: bool) -> tuple[int, float, list[Dump]]:
    lines = len(bench.link.lines)
    start = bench.now
    bench.link.type("t")
    items: list[Dump] = []
    end_at = start + 900_000_000
    while bench.now < end_at:
        if dumps:
            items.append(await dump(bench))
        else:
            await bench.sleep(0.1)
    del lines
    total, gap = speaker_gaps(bench, start)
    return total, gap, items


async def run(report: Report) -> None:
    async with breadboard(connect_cloud=False, panel="tft") as bench:
        await bench.sleep(1.0)
        first = await check_match(report, bench, "idle orb")
        (report.out / "idle.png").write_bytes(first.frame.png())
        report.check(
            first.frame.format_name == "runs"
            and first.frame.wire_bytes < 2 * WIDTH * HEIGHT // 4,
            f"idle frame is run-length coded in {first.frame.wire_bytes} bytes, under "
            f"a quarter of the {2 * WIDTH * HEIGHT} raw bytes",
        )

        bench.link.type("1")
        await bench.link.wait_for("slate.state: 1")
        await bench.sleep(0.3)
        await check_match(report, bench, "listening orb")
        bench.link.type("0")
        await bench.link.wait_for("slate.state: 0")

        await show_text(bench, "Buy milk and eggs on the way home tonight")
        await bench.sleep(0.4)
        texted = await check_match(report, bench, "orb with show_text")
        (report.out / "text.png").write_bytes(texted.frame.png())

        await show_text(bench, "")
        await bench.sleep(0.4)
        cleared = await check_match(report, bench, "text cleared")
        (report.out / "cleared.png").write_bytes(cleared.frame.png())

        bench.link.type("2")
        await bench.link.wait_for("slate.state: 2")
        await bench.sleep(0.4)
        muted = await check_match(report, bench, "muted")
        (report.out / "muted.png").write_bytes(muted.frame.png())
        bench.link.type("0")
        await bench.link.wait_for("slate.state: 0")
        await bench.sleep(0.4)

        busy_line = len(bench.link.lines)
        seen = bench.link.screens
        waiting = asyncio.ensure_future(bench.link.next_screen(5))
        bench.link.type("vv")
        await waiting
        await bench.sleep(0.5)
        busy = [
            line
            for line in bench.link.lines[busy_line:]
            if "slate.screen: busy" in line
        ]
        report.check(
            bench.link.screens == seen + 1 and len(busy) == 1,
            "a second request while a frame is in flight gets one busy line and no "
            f"second frame ({bench.link.screens - seen} frames, {len(busy)} busy)",
        )
        report.check(
            not bench.link.screen_errors,
            f"no damaged frames reached the host ({bench.link.screen_errors})",
        )

        bench.link.type("b")
        await bench.link.wait_for("slate.display: color bars on")
        await bench.sleep(0.5)
        bars = await dump(bench)
        report.check(
            bars.frame.pattern and bars.stale_ns is not None,
            "with color bars up the dump sets the color bar flag, and it is the last "
            "orb frame rather than the bars on the glass, as documented",
        )
        bench.link.type("b")
        await bench.link.wait_for("slate.display: color bars off")
        await bench.sleep(0.5)

        base = await window_fps(bench, WINDOW, "none")
        periodic = await window_fps(bench, WINDOW, "periodic")
        flood = await window_fps(bench, WINDOW, "flood")
        for label, result in (("periodic", periodic), ("back to back", flood)):
            report.check(
                all(item.match_ns is not None for item in result["dumps"]),
                f"{label} dumps all equal the panel memory: "
                f"{summarize(result['dumps'])}",
            )
        report.note(
            f"orb frame rate over {WINDOW:g} s emulated: {base['fps']:.1f} fps with no "
            f"dumps (longest gap {base['gap_max_ms']:.1f} ms), {periodic['fps']:.1f} "
            f"fps with one dump a second (longest gap {periodic['gap_max_ms']:.1f} "
            f"ms), {flood['fps']:.1f} fps with dumps back to back (longest gap "
            f"{flood['gap_max_ms']:.1f} ms)"
        )
        report.check(
            periodic["fps"] >= base["fps"] - 1.0,
            "one dump a second costs the orb at most 1 frame per second",
        )

        await listen(bench)
        bench.link.type("a")
        await bench.link.wait_for("slate.audio: streaming")
        quiet = await mic_window(bench, MIC_WINDOW, False)
        await rest(bench)
        await listen(bench)
        busy_mic = await mic_window(bench, MIC_WINDOW, True)
        bench.link.type("x")
        await bench.link.wait_for("slate.audio: off")
        await rest(bench)
        report.note(
            f"mic audio streamed over the same serial console: "
            f"{quiet['rate']:.0f} samples/s, longest gap {quiet['gap_max_ms']:.1f} ms "
            f"without dumps; {busy_mic['rate']:.0f} samples/s, longest gap "
            f"{busy_mic['gap_max_ms']:.1f} ms with dumps back to back "
            f"({summarize(busy_mic['dumps'])}); half-second mic meter counts "
            f"{quiet['meter']} then {busy_mic['meter']}"
        )
        report.check(
            busy_mic["rate"] >= 0.98 * quiet["rate"],
            "back-to-back dumps lose no mic samples on the serial stream",
        )
        report.check(
            all(item.match_ns is not None for item in busy_mic["dumps"]),
            "dumps taken while mic audio streams still equal the panel memory",
        )
        report.check(
            not bench.link.screen_errors,
            "no audio frame or log line ever landed inside a screen frame",
        )

        await bench.sleep(0.3)
        quiet_total, quiet_gap = (await tone(bench, False))[:2]
        await bench.sleep(0.5)
        busy_total, busy_gap, tone_dumps = await tone(bench, True)
        report.note(
            f"speaker test tone: {quiet_total} bytes, longest gap between I2S blocks "
            f"{quiet_gap:.1f} ms without dumps; {busy_total} bytes, longest gap "
            f"{busy_gap:.1f} ms with dumps back to back ({summarize(tone_dumps)})"
        )
        report.check(
            busy_total >= quiet_total and busy_gap <= quiet_gap + 2.0,
            "dumps do not shorten or stall the speaker tone",
        )

        sizes = []
        for name, scene in SCENES.items():
            if not name[0].isdigit():
                continue
            bench.link.type(fixture_command(scene, name) + "\n")
            await bench.link.wait_for(f"slate.display.fixture: {name}")
            await bench.sleep(0.5)
            item = await check_match(report, bench, f"designed screen {name}")
            (report.out / f"scene-{name}.png").write_bytes(item.frame.png())
            sizes.append(item.frame.wire_bytes)
        report.note(
            f"{len(sizes)} designed screens dumped in {min(sizes)} to {max(sizes)} "
            f"bytes, median {int(statistics.median(sizes))}"
        )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, default=ROOT / ".local/screenshot-sim")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    report = Report(args.out)
    try:
        build_image(ENVIRONMENT)
        asyncio.run(run(report))
    except Exception as error:
        report.check(False, f"the run stopped: {type(error).__name__}: {error}")
    finally:
        report.write()
    print(
        f"slate.screenshot: {len(report.failures)} failures; report in {args.out}",
        flush=True,
    )
    if report.failures:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
