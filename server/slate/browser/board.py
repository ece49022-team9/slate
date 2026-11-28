import asyncio
import glob
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

import serial_asyncio_fast

from slate.board import ROOT
from slate.link import BAUD, Link

logger = logging.getLogger("slate.browser.board")
PORT_PATTERNS = (
    "/dev/cu.usbmodem*",
    "/dev/cu.usbserial*",
    "/dev/cu.wchusbserial*",
    "/dev/cu.SLAB_USBtoUART*",
    "/dev/ttyUSB*",
    "/dev/ttyACM*",
)
STATE_NAMES = {
    0: "idle",
    1: "listening",
    2: "muted",
    3: "transcribing",
    4: "responding",
    5: "error",
}
MIC_RE = re.compile(r"rms=([0-9]+(?:\.[0-9]+)?)")
PROBE_SECONDS = 1.5
MAX_MESSAGES = 80


def discover_ports() -> list[str]:
    found: list[str] = []
    for pattern in PORT_PATTERNS:
        for path in sorted(glob.glob(pattern)):
            if path not in found:
                found.append(path)
    return found


def pick_port(requested: str | None, available: list[str]) -> str | None:
    if requested:
        return requested if requested in available or Path(requested).exists() else None
    if not available:
        return None
    if len(available) == 1:
        return available[0]
    modems = [path for path in available if "/cu.usbmodem" in path]
    if len(modems) == 1:
        return modems[0]
    return available[0]


def now_ms() -> int:
    return int(time.time() * 1000)


class BoardBridge:
    def __init__(
        self,
        port: str | None = None,
        log: Path = ROOT / ".local/demo-serial.log",
        on_change: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.requested_port = port
        self.log = log
        self.on_change = on_change
        self.link: Link | None = None
        self.connected = False
        self.port: str | None = None
        self.available_ports: list[str] = []
        self.state = "idle"
        self.live = False
        self.live_status = "off"
        self.live_started_at: int | None = None
        self.cloud = "unknown"
        self.mic_rms = 0.0
        self.orb = {"color": "#34d399", "radius": 24.0, "text": ""}
        self.error: str | None = None
        self.messages: list[dict[str, Any]] = []
        self.next_id = 1
        self._notify_task: asyncio.Task | None = None

    def snapshot(self) -> dict[str, Any]:
        return {
            "connected": self.connected,
            "port": self.port,
            "available_ports": list(self.available_ports),
            "state": self.state,
            "live": self.live,
            "live_status": self.live_status,
            "live_started_at": self.live_started_at,
            "cloud": self.cloud,
            "mic_rms": round(self.mic_rms, 1),
            "orb": dict(self.orb),
            "error": self.error,
            "messages": list(self.messages),
        }

    def schedule_notify(self) -> None:
        if self.on_change is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._notify_task is not None and not self._notify_task.done():
            return
        self._notify_task = loop.create_task(self.on_change())

    def append_message(
        self, role: str, mode: str, text: str, merge_live: bool = False
    ) -> None:
        if not text:
            return
        if (
            merge_live
            and self.messages
            and self.messages[-1]["role"] == role
            and self.messages[-1]["mode"] == mode
        ):
            self.messages[-1]["text"] += text
            self.messages[-1]["at"] = now_ms()
            return
        clean = text.strip() if not merge_live else text.lstrip()
        if not clean:
            return
        self.messages.append(
            {
                "id": self.next_id,
                "role": role,
                "mode": mode,
                "text": clean,
                "at": now_ms(),
            }
        )
        self.next_id += 1
        if len(self.messages) > MAX_MESSAGES:
            self.messages = self.messages[-MAX_MESSAGES:]

    def handle_line(self, line: str) -> None:
        changed = False
        if line.startswith("slate.state: "):
            raw = line.split(": ", 1)[1].strip()
            if raw.isdigit():
                name = STATE_NAMES.get(int(raw), "idle")
                if name != self.state:
                    self.state = name
                    if name == "idle":
                        self.mic_rms = 0.0
                    changed = True
        elif line.startswith("slate.device:"):
            _, _, payload = line.partition(" ")
            try:
                receipt = json.loads(payload)
            except json.JSONDecodeError:
                receipt = {}
            if isinstance(receipt, dict) and not receipt.get("error"):
                state_num = receipt.get("state")
                if isinstance(state_num, int) and state_num in STATE_NAMES:
                    self.state = STATE_NAMES[state_num]
                if isinstance(receipt.get("color"), str):
                    self.orb["color"] = receipt["color"]
                if isinstance(receipt.get("radius"), (int, float)):
                    self.orb["radius"] = float(receipt["radius"])
                text_hex = receipt.get("text_hex")
                if isinstance(text_hex, str):
                    try:
                        self.orb["text"] = bytes.fromhex(text_hex).decode(
                            "utf-8", errors="replace"
                        )
                    except ValueError:
                        pass
                changed = True
        elif line.startswith("slate.cloud: connected"):
            self.cloud = "connected"
            self.error = None
            changed = True
        elif line.startswith("slate.cloud: disconnected"):
            self.cloud = "disconnected"
            if self.live:
                self.live = False
                self.live_status = "off"
                self.live_started_at = None
            changed = True
        elif line.startswith("slate.net: down"):
            self.cloud = "disconnected"
            changed = True
        elif line.startswith("slate.live: requested"):
            self.live = True
            self.live_status = "connecting"
            if self.live_started_at is None:
                self.live_started_at = now_ms()
            self.error = None
            changed = True
        elif line.startswith("slate.live: started"):
            self.live = True
            self.live_status = "active"
            self.cloud = "connected"
            if self.live_started_at is None:
                self.live_started_at = now_ms()
            self.error = None
            changed = True
        elif line.startswith("slate.live: hangup") or line.startswith(
            "slate.live: ended"
        ):
            self.live = False
            self.live_status = "off"
            self.live_started_at = None
            self.mic_rms = 0.0
            if "error=" in line:
                message = line.split("error=", 1)[1].strip()
                if message:
                    self.error = message
                    self.append_message("error", "live", message)
            changed = True
        elif line.startswith("slate.live.heard: "):
            self.cloud = "connected"
            self.append_message("user", "live", line[18:], merge_live=True)
            changed = True
        elif line.startswith("slate.live.said: "):
            self.cloud = "connected"
            self.append_message("assistant", "live", line[17:], merge_live=True)
            changed = True
        elif line.startswith("slate.transcript: "):
            self.cloud = "connected"
            self.error = None
            self.append_message("user", "ptt", line[18:])
            changed = True
        elif line.startswith("slate.reply: "):
            self.cloud = "connected"
            self.append_message("assistant", "ptt", line[13:])
            changed = True
        elif line.startswith("slate.cloud.tool: "):
            self.cloud = "connected"
            mode = "live" if self.live else "ptt"
            self.append_message("tool", mode, line[18:])
            changed = True
        elif line.startswith("slate.cloud.error: "):
            message = line[19:].strip()
            self.error = message or "Cloud error"
            mode = "live" if self.live else "ptt"
            self.append_message("error", mode, self.error)
            changed = True
        elif line.startswith("slate.mic: "):
            match = MIC_RE.search(line)
            if match:
                self.mic_rms = float(match.group(1))
                changed = True
        if changed:
            self.schedule_notify()

    def attach(self, link: Link, port: str) -> None:
        self.link = link
        self.port = port
        self.connected = True
        self.error = None
        original = link.line

        def wrapped(line: str) -> None:
            original(line)
            self.handle_line(line)

        link.line = wrapped
        self.probe()
        self.schedule_notify()

    def detach(self) -> None:
        self.link = None
        self.connected = False
        self.port = None
        self.state = "idle"
        self.live = False
        self.live_status = "off"
        self.live_started_at = None
        self.mic_rms = 0.0
        self.schedule_notify()

    def probe(self) -> None:
        if self.link is None:
            return
        self.link.type(f"@{uuid4().hex} status\n")

    def require_board(self) -> Link:
        if self.link is None or not self.connected:
            raise RuntimeError("No Slate board is connected over USB")
        return self.link

    def ptt_start(self) -> dict[str, Any]:
        link = self.require_board()
        if self.live:
            link.type("0")
            self.live = False
            self.live_status = "off"
            self.live_started_at = None
        self.error = None
        self.state = "listening"
        link.type("1")
        self.schedule_notify()
        return self.snapshot()

    def ptt_stop(self) -> dict[str, Any]:
        link = self.require_board()
        if self.state == "listening" and not self.live:
            self.state = "transcribing"
            self.mic_rms = 0.0
            link.type("3")
            self.schedule_notify()
        return self.snapshot()

    def ptt_cancel(self) -> dict[str, Any]:
        link = self.require_board()
        self.state = "idle"
        self.live = False
        self.live_status = "off"
        self.live_started_at = None
        self.mic_rms = 0.0
        link.type("0")
        self.schedule_notify()
        return self.snapshot()

    def live_start(self) -> dict[str, Any]:
        link = self.require_board()
        if self.live:
            return self.snapshot()
        self.error = None
        self.live = True
        self.live_status = "connecting"
        self.live_started_at = now_ms()
        self.state = "listening"
        link.type("c")
        self.schedule_notify()
        return self.snapshot()

    def live_stop(self) -> dict[str, Any]:
        link = self.require_board()
        if self.live:
            self.live = False
            self.live_status = "off"
            self.live_started_at = None
            self.state = "idle"
            self.mic_rms = 0.0
            link.type("0")
            self.schedule_notify()
        return self.snapshot()

    def clear_messages(self) -> dict[str, Any]:
        self.messages = []
        self.error = None
        self.schedule_notify()
        return self.snapshot()

    async def follow(self) -> None:
        while True:
            available = discover_ports()
            if available != self.available_ports:
                self.available_ports = available
                self.schedule_notify()
            port = pick_port(self.requested_port, available)
            if port is None:
                await asyncio.sleep(PROBE_SECONDS)
                continue
            try:
                reader, writer = await serial_asyncio_fast.open_serial_connection(
                    url=port, baudrate=BAUD
                )
            except Exception as error:
                logger.warning(
                    "slate.browser.board: could not open %s: %s", port, error
                )
                await asyncio.sleep(PROBE_SECONDS)
                continue
            serial_port = getattr(writer.transport, "serial", None)
            if serial_port is not None:
                try:
                    serial_port.dtr = True
                    serial_port.rts = False
                except Exception:
                    pass
            link = Link(writer.write, self.log)
            self.attach(link, port)
            logger.info("slate.browser.board: connected to %s", port)
            try:
                while chunk := await reader.read(65536):
                    link.feed(chunk)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                logger.warning("slate.browser.board: lost %s: %s", port, error)
            finally:
                writer.close()
                link.close()
                self.detach()
                logger.info("slate.browser.board: disconnected from %s", port)
            await asyncio.sleep(PROBE_SECONDS)
