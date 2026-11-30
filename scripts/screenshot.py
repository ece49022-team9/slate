import argparse
import re
import sys
import time
from datetime import datetime
from pathlib import Path

import serial
from slate.board import ROOT
from slate.browser.board import discover_ports, pick_port
from slate.link import BAUD, Link
from slate.screen_frame import ScreenFrame

DEVICE_REPORT = re.compile(
    r"slate\.screen: frame (\d+) sent (\d+) bytes \((\w+)\) in (\d+) us; "
    r"copy (\d+) us, encode (\d+) us"
)
REPORT_SECONDS = 0.5


class Missed(Exception):
    pass


def open_port(port: str) -> serial.Serial:
    board = serial.Serial()
    board.port = port
    board.baudrate = BAUD
    board.timeout = 0.05
    board.dtr = True
    board.rts = False
    board.open()
    return board


def pump(board: serial.Serial, link: Link) -> None:
    chunk = board.read(max(1, board.in_waiting))
    if chunk:
        link.feed(chunk)


def capture(
    board: serial.Serial, link: Link, seconds: float
) -> tuple[ScreenFrame, float, re.Match | None]:
    settle = time.monotonic() + 0.05
    cap = settle + 0.5
    while time.monotonic() < settle or (board.in_waiting and time.monotonic() < cap):
        pump(board, link)
    seen = link.screens
    lines = len(link.lines)
    started = time.monotonic()
    link.request_screen()
    deadline = started + seconds
    while link.screens == seen:
        if time.monotonic() > deadline:
            errors = [line for line in link.lines[lines:] if "slate.screen" in line]
            hint = (
                "; ".join(errors)
                if errors
                else "is the TFT image (slate-s3-voice-test-tft) running on this port?"
            )
            raise Missed(f"no screen frame in {seconds:g} s: {hint}")
        pump(board, link)
    elapsed = time.monotonic() - started
    frame = link.screen
    report = None
    until = time.monotonic() + REPORT_SECONDS
    while report is None and time.monotonic() < until:
        for line in link.lines[lines:]:
            match = DEVICE_REPORT.search(line)
            if match and int(match.group(1)) == frame.frame:
                report = match
                break
        else:
            pump(board, link)
    return frame, elapsed, report


def describe(frame: ScreenFrame, elapsed: float, report: re.Match | None) -> str:
    text = (
        f"frame {frame.frame}, {frame.width}x{frame.height}, {frame.format_name} "
        f"{frame.wire_bytes} bytes, {elapsed * 1000:.0f} ms from request to last byte"
    )
    if report:
        text += (
            f"; device copy {int(report.group(5))} us, encode "
            f"{int(report.group(6))} us, write {int(report.group(4)) / 1000:.1f} ms"
        )
    if frame.pattern:
        text += (
            "; WARNING the color bar test screen is up, drawn straight to the panel, "
            "so this is the last frame the renderer drew under it"
        )
    return text


def save(frame: ScreenFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(frame.png())


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Save what the Slate TFT frame buffer holds as a PNG, over USB"
    )
    parser.add_argument("--port")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--watch", type=float, metavar="SECONDS")
    parser.add_argument("--count", type=int, default=0)
    parser.add_argument("--timeout", type=float, default=5)
    args = parser.parse_args()
    available = discover_ports()
    port = pick_port(args.port, available)
    if port is None:
        raise SystemExit(
            f"slate.screenshot: no board port; found {available or 'none'}. "
            "Pass --port or PORT=<port>"
        )
    board = open_port(port)
    link = Link(board.write, ROOT / ".local/screenshot-serial.log")
    try:
        if args.watch is None:
            try:
                frame, elapsed, report = capture(board, link, args.timeout)
            except Missed as error:
                raise SystemExit(f"slate.screenshot: {error}") from None
            path = args.out or ROOT / ".local/screens/screen.png"
            save(frame, path)
            print(
                f"slate.screenshot: saved {path} from {port}: "
                f"{describe(frame, elapsed, report)}"
            )
            return
        folder = args.out or ROOT / ".local/screens"
        taken = 0
        next_at = time.monotonic()
        while not args.count or taken < args.count:
            while time.monotonic() < next_at:
                pump(board, link)
            next_at += args.watch
            try:
                frame, elapsed, report = capture(board, link, args.timeout)
            except Missed as error:
                print(f"slate.screenshot: {error}", file=sys.stderr, flush=True)
                continue
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3]
            path = folder / f"screen-{stamp}-frame{frame.frame}.png"
            save(frame, path)
            save(frame, folder / "latest.png")
            taken += 1
            print(
                f"slate.screenshot: saved {path}: {describe(frame, elapsed, report)}",
                flush=True,
            )
    except KeyboardInterrupt:
        print("slate.screenshot: stopped", file=sys.stderr)
    finally:
        if link.screen_errors:
            print(
                f"slate.screenshot: dropped {len(link.screen_errors)} damaged frames: "
                f"{link.screen_errors[-1]}",
                file=sys.stderr,
            )
        board.close()
        link.close()


if __name__ == "__main__":
    main()
