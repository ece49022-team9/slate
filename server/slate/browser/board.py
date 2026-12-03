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
from slate.screen_frame import ScreenFrame
from slate.voice.device import cloud, socket_url
from slate.wifi import wifi_command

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
    6: "follow-up",
}
MIC_RE = re.compile(r"rms=([0-9]+(?:\.[0-9]+)?)")
NET_UP_RE = re.compile(
    r"slate\.net: up (\S+)(?: rssi=(-?[0-9]+))?(?: dBm)?(?: ssid=(.+))?"
)
NET_DOWN_RE = re.compile(r"reason=([0-9]+)")
PROBE_SECONDS = 1.5
MAX_MESSAGES = 80
JOIN_SECONDS = 30
EAP_JOIN_SECONDS = 45
HEALTH_SECONDS = 30
SCREEN_SECONDS = 1.0
SCREEN_WAIT_SECONDS = 2.0
SCREEN_IDLE_SECONDS = 10.0
SCREEN_TRIES = 3
WRONG_PASSWORD = {15, 23, 202, 204}
NO_NETWORK = {201}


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
        self.net: dict[str, Any] = {"state": "unknown", "ip": None, "rssi": None}
        self.ssid: str | None = None
        self.joined_ssid: str | None = None
        self.enterprise = False
        self.setup: dict[str, Any] | None = None
        self.notice: dict[str, Any] | None = None
        self.turn: dict[str, Any] | None = None
        self.turn_count = 0
        self.last_line_at: int | None = None
        self.line_reported_at = 0
        self.requests: dict[str, str] = {}
        self.screen: ScreenFrame | None = None
        self.screen_at: int | None = None
        self.screen_ms: float | None = None
        self.screen_misses = 0
        self.screen_png: tuple[int, bytes] | None = None
        self.screen_wanted: Callable[[], bool] = lambda: True
        self.on_turn_done: Callable[[dict[str, Any]], Awaitable[None]] | None = None
        self._notify_task: asyncio.Task | None = None
        self._setup_task: asyncio.Task | None = None
        self._turn_task: asyncio.Task | None = None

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
            "net": self.net_snapshot(),
            "setup": dict(self.setup) if self.setup else None,
            "notice": dict(self.notice) if self.notice else None,
            "turn": dict(self.turn) if self.turn else None,
            "last_line_at": self.last_line_at,
            "screen": self.screen_snapshot(),
        }

    def screen_snapshot(self) -> dict[str, Any] | None:
        frame = self.screen
        if frame is None or not self.connected:
            return None
        return {
            "frame": frame.frame,
            "width": frame.width,
            "height": frame.height,
            "pattern": frame.pattern,
            "bytes": frame.wire_bytes,
            "ms": self.screen_ms,
            "at": self.screen_at,
        }

    def screen_image(self) -> bytes | None:
        frame = self.screen
        if frame is None or not self.connected:
            return None
        if self.screen_png is None or self.screen_png[0] != id(frame):
            self.screen_png = (id(frame), frame.png())
        return self.screen_png[1]

    def net_snapshot(self) -> dict[str, Any]:
        net = {**self.net, "ssid": self.ssid}
        if self.cloud == "connected" and net["state"] != "up":
            net["state"] = "up"
        return net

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

    def say(self, text: str, kind: str = "info") -> None:
        self.notice = {"text": text, "kind": kind, "at": now_ms()}

    def turn_open(self) -> bool:
        return (
            self.turn is not None
            and self.turn["done_at"] is None
            and self.turn["error"] is None
        )

    def begin_turn(self) -> None:
        self.turn_count += 1
        self.turn = {
            "number": self.turn_count,
            "ended_at": now_ms(),
            "transcript_at": None,
            "reply_text_at": None,
            "reply_audio_at": None,
            "done_at": None,
            "reply_bytes": None,
            "transcript": None,
            "error": None,
            "server": None,
        }

    def finish_turn(self, reply_bytes: int | None = None) -> None:
        if not self.turn_open():
            return
        self.turn["done_at"] = now_ms()
        self.turn["reply_bytes"] = reply_bytes
        if self.on_turn_done is not None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
            self._turn_task = loop.create_task(self.on_turn_done(self.turn))

    def track_turn(self, line: str) -> None:
        if self.live:
            return
        if line.startswith("slate.state: "):
            raw = line.split(": ", 1)[1].strip()
            if raw == "3" and not self.turn_open():
                self.begin_turn()
            elif raw == "4" and self.turn_open():
                self.turn["reply_text_at"] = self.turn["reply_text_at"] or now_ms()
            elif raw == "5" and self.turn_open():
                self.turn["error"] = self.error or "Board error"
            elif raw == "0" and self.turn_open() and self.turn["transcript_at"]:
                self.finish_turn()
        elif not self.turn_open():
            return
        elif line.startswith("slate.transcript: "):
            self.turn["transcript_at"] = self.turn["transcript_at"] or now_ms()
            self.turn["transcript"] = line[18:].strip()
        elif line.startswith("slate.speaker: reply audio"):
            self.turn["reply_audio_at"] = self.turn["reply_audio_at"] or now_ms()
        elif line.startswith("slate.reply.audio: "):
            size = line[19:].split(" ", 1)[0]
            self.finish_turn(int(size) if size.isdigit() else None)
        elif line.startswith("slate.cloud.error: "):
            self.turn["error"] = line[19:].strip() or "Cloud error"

    def handle_receipt(self, line: str) -> None:
        head, _, payload = line.partition(" ")
        request_id = head.removeprefix("slate.device:")
        purpose = self.requests.pop(request_id, None)
        try:
            receipt = json.loads(payload)
        except json.JSONDecodeError:
            receipt = {}
        if not isinstance(receipt, dict):
            receipt = {}
        failed = bool(receipt.get("error")) or not receipt
        if failed and purpose is not None:
            code = (receipt.get("error") or {}).get("code", "no receipt")
            self.say(f"The board rejected the {purpose} command: {code}", "error")
        if failed:
            return
        state_num = receipt.get("state")
        if isinstance(state_num, int) and state_num in STATE_NAMES:
            self.state = STATE_NAMES[state_num]
        if isinstance(receipt.get("color"), str):
            self.orb["color"] = receipt["color"]
        if isinstance(receipt.get("radius"), (int, float)):
            self.orb["radius"] = float(receipt["radius"])
        if isinstance(receipt.get("custom"), bool):
            self.orb["custom"] = receipt["custom"]
        if isinstance(receipt.get("network"), bool):
            rssi = receipt.get("rssi")
            self.net = {
                **self.net,
                "state": "up" if receipt["network"] else "down",
                "rssi": rssi if isinstance(rssi, int) else None,
            }
        if isinstance(receipt.get("cloud"), bool):
            self.cloud = "connected" if receipt["cloud"] else "disconnected"
        text_hex = receipt.get("text_hex")
        if isinstance(text_hex, str):
            try:
                self.orb["text"] = bytes.fromhex(text_hex).decode(
                    "utf-8", errors="replace"
                )
            except ValueError:
                pass

    def track_health(self, line: str) -> bool:
        if line.startswith("slate.net: up"):
            match = NET_UP_RE.match(line)
            self.net = {
                "state": "up",
                "ip": match.group(1) if match else None,
                "rssi": int(match.group(2)) if match and match.group(2) else None,
            }
            if match and match.group(3):
                self.ssid = self.joined_ssid = match.group(3)
            return True
        if line.startswith("slate.net: down"):
            match = NET_DOWN_RE.search(line)
            reason = int(match.group(1)) if match else None
            self.cloud = "disconnected"
            if reason in WRONG_PASSWORD:
                self.fail_setup(
                    f"Wrong {'username or ' if self.enterprise else ''}password for "
                    f"{self.ssid}. The board goes back to its previous network"
                )
            elif reason in NO_NETWORK:
                self.fail_setup(
                    f"No network named {self.ssid} in range. "
                    "The board needs 2.4 GHz, so turn on maximize compatibility "
                    "on a phone hotspot"
                )
            joining = self.setup is not None and self.setup["stage"] == "joining"
            self.net = {
                "state": "joining" if joining else "down",
                "ip": None,
                "rssi": None,
                "reason": reason,
            }
            return True
        if line.startswith("slate.net: could not join "):
            self.fail_setup(
                f"Could not join {self.ssid}. "
                "The board went back to its previous network"
            )
            return True
        if line.startswith("slate.net: invalid wifi provisioning"):
            problem = line.removeprefix("slate.net: invalid wifi provisioning").strip(
                ": "
            )
            self.fail_setup(
                "The board rejected those Wi-Fi settings"
                + (f": {problem}" if problem else "")
            )
            return True
        if line.startswith("slate.net: provisioning"):
            self.fail_setup(line.removeprefix("slate.net: ").capitalize())
            return True
        if line.startswith("slate.cloud: invalid"):
            self.fail_setup("The board rejected the cloud settings")
            return True
        if line.startswith("slate.speaker: could not start test") or line.startswith(
            "slate.speaker: test tone incomplete"
        ):
            self.say(line.removeprefix("slate.speaker: ").capitalize(), "error")
            return True
        if line.startswith("slate.device.error: "):
            self.say(line.removeprefix("slate.device.error: ").capitalize(), "error")
            return True
        return False

    def handle_line(self, line: str) -> None:
        self.last_line_at = now_ms()
        stale = self.last_line_at - self.line_reported_at > 3000
        if stale:
            self.line_reported_at = self.last_line_at
        self.track_turn(line)
        changed = self.track_health(line) or stale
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
            self.handle_receipt(line)
            changed = True
        elif line.startswith("slate.display: cleared"):
            self.orb = {**self.orb, "custom": False, "text": ""}
            self.say("Display cleared and orb back to state colors")
            changed = True
        elif line.startswith("slate.outcome: "):
            words = line.removeprefix("slate.outcome: ").split()
            if words and words[0] != "ignored":
                level = "info" if words[0] == "completed" else "warn"
                self.say(
                    "Screen shows " + words[0].replace("_", " ") + " for this turn",
                    level,
                )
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
        self.screen = None
        self.screen_misses = 0
        self.probe()
        self.schedule_notify()

    def detach(self) -> None:
        self.fail_setup("The board disconnected before it finished joining")
        self.link = None
        self.connected = False
        self.port = None
        self.net = {"state": "unknown", "ip": None, "rssi": None}
        self.cloud = "unknown"
        self.requests.clear()
        if self.turn_open():
            self.turn["error"] = "Board disconnected"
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

    async def watch_screen(self) -> None:
        while True:
            link = self.link
            if link is None or not self.connected or not self.screen_wanted():
                await asyncio.sleep(SCREEN_SECONDS)
                continue
            started = time.monotonic()
            try:
                waiting = asyncio.ensure_future(link.next_screen(SCREEN_WAIT_SECONDS))
                link.request_screen()
                frame = await waiting
            except TimeoutError:
                self.screen_misses += 1
                if self.screen is None and self.screen_misses >= SCREEN_TRIES:
                    await asyncio.sleep(SCREEN_IDLE_SECONDS)
                continue
            if link is not self.link:
                continue
            self.screen = frame
            self.screen_at = now_ms()
            self.screen_ms = round((time.monotonic() - started) * 1000, 1)
            self.screen_misses = 0
            self.schedule_notify()
            await asyncio.sleep(max(0.0, SCREEN_SECONDS - (time.monotonic() - started)))

    async def watch_health(self) -> None:
        while True:
            await asyncio.sleep(HEALTH_SECONDS)
            joining = self.setup is not None and self.setup["stage"] in (
                "joining",
                "cloud",
            )
            if (
                self.connected
                and self.state == "idle"
                and not self.live
                and not joining
            ):
                self.probe()

    def device(self, purpose: str, command: str) -> None:
        link = self.require_board()
        request_id = uuid4().hex
        self.requests[request_id] = purpose
        link.type(f"@{request_id} {command}\n")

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
            self.begin_turn()
            link.type("3")
            self.schedule_notify()
        return self.snapshot()

    def ptt_cancel(self) -> dict[str, Any]:
        link = self.require_board()
        if self.turn_open():
            self.turn["error"] = "Cancelled"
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

    def clear_display(self) -> dict[str, Any]:
        self.require_board().type("z")
        self.say("Clearing the display")
        self.schedule_notify()
        return self.snapshot()

    def speaker_test(self) -> dict[str, Any]:
        link = self.require_board()
        link.type("t")
        self.say("Playing a half-second 440 Hz tone on the board speaker")
        self.schedule_notify()
        return self.snapshot()

    def join_wifi(
        self,
        ssid: str,
        password: str,
        identity: str | None = None,
        anonymous_identity: str | None = None,
    ) -> dict[str, Any]:
        link = self.require_board()
        command = wifi_command(ssid, password, identity or None, anonymous_identity)
        if self._setup_task is not None:
            self._setup_task.cancel()
        self.enterprise = bool(identity)
        self.ssid = ssid
        self.set_setup("joining", ssid, f"Joining {ssid}")
        self.net = {"state": "joining", "ip": None, "rssi": None}
        self._setup_task = asyncio.get_running_loop().create_task(
            self.provision(link, command, ssid)
        )
        self.schedule_notify()
        return self.snapshot()

    def set_setup(self, stage: str, ssid: str, message: str) -> None:
        self.setup = {"stage": stage, "ssid": ssid, "message": message, "at": now_ms()}

    def fail_setup(self, message: str) -> None:
        if self.setup is None or self.setup["stage"] in ("done", "failed"):
            return
        self.set_setup("failed", self.setup["ssid"], message)
        self.ssid = self.joined_ssid
        task = self._setup_task
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    async def expect(
        self, link: Link, text: str, send: str, seconds: float = JOIN_SECONDS
    ) -> None:
        waiting = asyncio.ensure_future(link.wait_for(text, seconds))
        try:
            link.type(send)
            await waiting
        finally:
            waiting.cancel()

    async def provision(self, link: Link, command: str, ssid: str) -> None:
        seconds = EAP_JOIN_SECONDS if self.enterprise else JOIN_SECONDS
        try:
            link.type("!net ca clear\n")
            await self.expect(link, "slate.net: saved", f"!{command}\n", seconds)
        except TimeoutError:
            logger.warning("slate.browser.board: the board did not join %s", ssid)
            self.fail_setup(
                f"Could not join {ssid} in {seconds} s. Check the "
                f"{'username and ' if self.enterprise else ''}password and that "
                "the network is 2.4 GHz"
            )
            self.net = {"state": "down", "ip": None, "rssi": None}
            self.schedule_notify()
            return
        self.joined_ssid = ssid
        try:
            url, token = cloud()
        except (RuntimeError, ValueError) as error:
            logger.warning("slate.browser.board: skipped cloud provisioning: %s", error)
            self.set_setup(
                "done",
                ssid,
                f"Joined {ssid}. No cloud settings here, so the board keeps its "
                "saved cloud",
            )
            self.schedule_notify()
            return
        self.set_setup("cloud", ssid, "Connecting to Slate")
        self.schedule_notify()
        try:
            await self.expect(
                link, "slate.cloud: connected", f"!cloud {socket_url(url)} {token}\n"
            )
        except TimeoutError:
            logger.warning("slate.browser.board: the board did not reach %s", url)
            self.fail_setup(f"Joined {ssid}, but the board did not reach Slate")
            self.schedule_notify()
            return
        self.set_setup("done", ssid, f"Joined {ssid}")
        self.schedule_notify()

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
