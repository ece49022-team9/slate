import asyncio
import json
import os
import struct
import time
from collections.abc import AsyncIterator, Callable
from contextlib import aclosing
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

import numpy as np
import soxr
import websockets
from websockets.protocol import State

from slate.device import command_error, rejection
from slate.stack import SETTINGS
from slate.voice.audio import SAMPLE_BYTES, SAMPLE_RATE, read_wav, write_wav
from slate.voice.timing import Timeline

CLOUD = SETTINGS
DEVICE_RATE = 16_000
LINK_SILENCE_SECONDS = 15.0


class LinkSilent(ConnectionError):
    pass


class Silence:
    def __init__(self, socket, limit: float | None = None) -> None:
        self.socket = socket
        self.limit = LINK_SILENCE_SECONDS if limit is None else limit
        self.armed = False
        self.heard_at = time.monotonic()
        self.silent_for: float | None = None

    def heard(self, event: dict | None = None) -> None:
        self.heard_at = time.monotonic()
        if (
            event is not None
            and event.get("type") == "keepalive"
            and not event.get("turn_id")
        ):
            self.armed = True

    def error(self) -> LinkSilent:
        return LinkSilent(
            f"slate.device: no frame from the service for {self.silent_for:.1f} s; "
            "the link is dead"
        )

    async def watch(self) -> None:
        while self.socket.state is not State.CLOSED:
            quiet = time.monotonic() - self.heard_at
            if self.armed and quiet >= self.limit:
                self.silent_for = quiet
                self.socket.transport.abort()
                return
            await asyncio.sleep(
                max(0.05, min(1.0, self.limit - quiet)) if self.armed else 1.0
            )


@dataclass
class VoiceResult:
    transcript: str
    reply: str
    audio: bytes
    timings: dict
    commands: list[dict] = field(default_factory=list)


def cloud() -> tuple[str, str]:
    settings = json.loads(CLOUD.read_text()) if CLOUD.exists() else {}
    url = os.getenv("SLATE_CLOUD_URL") or settings.get("url")
    token = os.getenv("SLATE_DEVICE_TOKEN") or settings.get("device_token")
    if not url or not token:
        raise RuntimeError("slate.voice: no cloud settings; run make cloud-deploy")
    return url, token


def socket_url(url: str) -> str:
    if url.startswith("https://"):
        url = "wss://" + url.removeprefix("https://")
    elif url.startswith("http://"):
        url = "ws://" + url.removeprefix("http://")
    return url.rstrip("/") + "/api/device/socket"


def trim_transport_silence(pcm: bytes) -> bytes:
    first = last = None
    for index, (sample,) in enumerate(struct.iter_unpack("<h", pcm)):
        if abs(sample) > 96:
            if first is None:
                first = index
            last = index
    if first is None or last is None:
        raise RuntimeError("No audible reply arrived from Slate")
    padding = SAMPLE_RATE // 5
    return pcm[2 * max(0, first - padding) : 2 * min(len(pcm) // 2, last + padding)]


class Display:
    def __init__(self) -> None:
        self.revision = 0
        self.color = "#4cc9f0"
        self.radius = 24.0
        self.text = ""
        self.custom = False

    def apply(self, command: dict, turn_id: str) -> dict:
        code = command_error(command, turn_id)
        if code is not None:
            return rejection(command.get("request_id"), code)
        arguments = command["arguments"]
        if command["operation"] == "set_orb":
            self.color, self.radius = arguments["color"].lower(), arguments["radius"]
            self.custom = True
            self.revision += 1
        elif command["operation"] == "show_text":
            self.text = arguments["text"]
            self.revision += 1
        return {
            "type": "receipt",
            "request_id": command["request_id"],
            "ok": True,
            "operation": command["operation"],
            "revision": self.revision,
            "state": 4,
            "color": self.color,
            "radius": float(self.radius),
            "text": self.text,
            "custom": self.custom,
        }


async def converse(
    audio: AsyncIterator[bytes],
    url: str,
    token: str,
    *,
    profile: bool = False,
    pause: float = 0,
) -> VoiceResult:
    timing = Timeline()
    display = Display()
    commands: list[dict] = []
    transcript = ""
    reply_audio = bytearray()
    reply_frames: list[list[int]] = []
    server_timing: dict = {}
    timing.mark("connect_requested")
    async with websockets.connect(
        socket_url(url),
        additional_headers={"Authorization": f"Bearer {token}"},
        compression=None,
        max_size=None,
    ) as socket:
        timing.mark("connected")
        await socket.send(
            json.dumps(
                {
                    "type": "hello",
                    "rate": DEVICE_RATE,
                    "profile": profile,
                    "keepalive": True,
                }
            )
        )
        silence = Silence(socket)
        watcher = asyncio.create_task(silence.watch())
        try:
            await asyncio.sleep(pause)
            timing.mark("turn_requested")
            await socket.send(json.dumps({"type": "start"}))
            while True:
                message = await socket.recv()
                if isinstance(message, bytes):
                    silence.heard()
                    continue
                turn = json.loads(message)
                silence.heard(turn)
                if turn.get("type") == "turn":
                    break
                if turn.get("type") in ("error", "cancelled"):
                    raise RuntimeError(
                        turn.get("message", f"slate.voice: start {turn['type']}")
                    )
            if turn.get("type") != "turn":
                raise RuntimeError(f"slate.voice: expected a turn, got {turn}")
            timing.mark("turn_ready")

            async def receive() -> str:
                nonlocal transcript, server_timing
                async for message in socket:
                    silence.heard()
                    if isinstance(message, bytes):
                        reply_frames.append([time.monotonic_ns(), len(message)])
                        timing.mark("reply_first_frame")
                        if "reply_first_audible" not in timing.marks and any(
                            abs(sample) > 96
                            for (sample,) in struct.iter_unpack("<h", message)
                        ):
                            timing.mark("reply_first_audible")
                        reply_audio.extend(message)
                        continue
                    event = json.loads(message)
                    silence.heard(event)
                    kind = event["type"]
                    if kind == "command":
                        commands.append(event)
                        await socket.send(
                            json.dumps(display.apply(event, turn["turn_id"]))
                        )
                    elif kind in ("error", "cancelled"):
                        raise RuntimeError(event.get("message", f"Voice turn {kind}"))
                    elif kind == "transcript":
                        if event["text"].strip():
                            timing.mark("stt_first_text")
                        if event["final"]:
                            timing.mark("transcript_received")
                            transcript = event["text"]
                            if not transcript:
                                return ""
                    elif kind == "reply":
                        timing.mark("reply_text_received")
                        if event["final"]:
                            timing.mark("reply_complete_received")
                            server_timing = event.get("timing", {})
                            return event["text"]
                raise RuntimeError("slate.voice: Slate closed the connection mid-turn")

            receiver = asyncio.create_task(receive())
            try:
                clock = asyncio.get_running_loop().time
                sent = 0.0
                started = clock()
                async with aclosing(aiter(audio)) as chunks:
                    async for chunk in chunks:
                        if not chunk or len(chunk) % SAMPLE_BYTES:
                            raise ValueError("slate.voice: incomplete PCM samples")
                        timing.mark("input_first_capture")
                        await socket.send(chunk)
                        timing.mark("input_last_capture", replace=True)
                        sent += len(chunk) / (DEVICE_RATE * SAMPLE_BYTES)
                        await asyncio.sleep(max(0, started + sent - clock()))
                timing.mark("end_requested")
                await socket.send(json.dumps({"type": "end"}))
                reply = await asyncio.wait_for(receiver, timeout=600)
                if reply:
                    await asyncio.sleep(0.5)
                    timing.mark("receive_drain_done")
                    if not reply_audio:
                        raise RuntimeError("Slate replied, but no reply audio arrived")
            finally:
                receiver.cancel()
                await asyncio.gather(receiver, return_exceptions=True)
        except websockets.ConnectionClosed as closed:
            if silence.silent_for is not None:
                raise silence.error() from closed
            raise
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
    return VoiceResult(
        transcript,
        reply,
        write_wav(trim_transport_silence(bytes(reply_audio))) if reply else b"",
        {
            **server_timing,
            "device": {**timing.snapshot(), "reply_frames": reply_frames},
        },
        commands,
    )


def device_pcm(path: Path) -> bytes:
    pcm = np.frombuffer(read_wav(path.read_bytes()), dtype="<i2")
    resampled = soxr.resample(pcm, SAMPLE_RATE, DEVICE_RATE)
    padding = np.zeros(DEVICE_RATE // 5, dtype="<i2")
    return np.concatenate([padding, resampled.astype("<i2"), padding]).tobytes()


async def simulate(
    input_file: Path, *, profile: bool = False, pause: float = 0
) -> VoiceResult:
    pcm = device_pcm(input_file)
    frame = DEVICE_RATE * SAMPLE_BYTES // 50

    async def chunks() -> AsyncIterator[bytes]:
        for offset in range(0, len(pcm), frame):
            yield pcm[offset : offset + frame]

    url, token = cloud()
    return await converse(chunks(), url, token, profile=profile, pause=pause)


@dataclass
class Heard:
    delivery_id: str
    turn_id: str
    replay: bool
    text: str = ""
    kind: str | None = None
    audio_bytes: int = 0
    final_at: float | None = None
    played_at: float | None = None


class ProtocolDevice:
    def __init__(
        self,
        url: str,
        token: str,
        *,
        played: bool = True,
        approve: bool = False,
        log: Callable[[dict], None] = lambda entry: None,
    ) -> None:
        self.approve_all = approve
        self.approved: set[str] = set()
        self.url = url
        self.token = token
        self.send_played = played
        self.log = log
        self.socket = None
        self.receiver: asyncio.Task | None = None
        self.display = Display()
        self.active: str | None = None
        self.events: list[dict] = []
        self.heard: dict[str, Heard] = {}
        self.audio: dict[str, int] = {}
        self.changed = asyncio.Event()
        self.drop_on_audio: str | None = None
        self.silence: Silence | None = None
        self.watcher: asyncio.Task | None = None
        self.lost: LinkSilent | None = None

    def note(self, kind: str, **fields) -> None:
        entry = {"at": time.time(), "kind": kind, **fields}
        self.log(entry)

    async def connect(self) -> None:
        if self.socket is not None:
            await self.drop()
        self.socket = await websockets.connect(
            socket_url(self.url),
            additional_headers={"Authorization": f"Bearer {self.token}"},
            compression=None,
            max_size=None,
        )
        await self.socket.send(
            json.dumps({"type": "hello", "rate": DEVICE_RATE, "keepalive": True})
        )
        self.active = None
        self.lost = None
        self.silence = Silence(self.socket)
        self.receiver = asyncio.create_task(self.receive())
        self.watcher = asyncio.create_task(self.silence.watch())
        self.note("connected")

    async def stop_watching(self) -> None:
        if self.watcher is not None:
            self.watcher.cancel()
            await asyncio.gather(self.watcher, return_exceptions=True)
            self.watcher = None

    async def drop(self) -> None:
        socket = self.socket
        if socket is None:
            return
        await self.stop_watching()
        socket.transport.abort()
        if self.receiver is not None:
            await asyncio.gather(self.receiver, return_exceptions=True)
        self.socket = None
        self.active = None
        self.note("dropped")

    async def close(self) -> None:
        await self.stop_watching()
        if self.socket is not None:
            await self.socket.close()
        if self.receiver is not None:
            await asyncio.gather(self.receiver, return_exceptions=True)
        self.socket = None

    async def receive(self) -> None:
        socket, silence = self.socket, self.silence
        try:
            async for message in socket:
                silence.heard()
                if isinstance(message, bytes):
                    self.on_audio(message)
                    continue
                event = json.loads(message)
                armed = silence.armed
                silence.heard(event)
                if event.get("type") == "keepalive":
                    if silence.armed and not armed:
                        self.changed.set()
                    continue
                event["received_at"] = time.time()
                self.events.append(event)
                await self.on_event(event)
                self.changed.set()
        except websockets.ConnectionClosed as closed:
            self.note("socket closed", code=closed.code)
        if self.silence is not silence:
            return
        if silence.silent_for is not None:
            self.lost = silence.error()
            self.note("silent", seconds=round(silence.silent_for, 1))
            self.active = None
        self.changed.set()

    def link_lost(self) -> LinkSilent | None:
        if self.lost is not None:
            return self.lost
        if self.silence is not None and self.silence.silent_for is not None:
            return self.silence.error()
        return None

    async def send(self, data: str | bytes) -> None:
        if (lost := self.link_lost()) is not None:
            raise lost
        try:
            await self.socket.send(data)
        except websockets.ConnectionClosed as closed:
            if (lost := self.link_lost()) is not None:
                raise lost from closed
            raise

    def on_audio(self, pcm: bytes) -> None:
        if self.active is None:
            return
        self.audio[self.active] = self.audio.get(self.active, 0) + len(pcm)
        for heard in self.heard.values():
            if heard.turn_id == self.active:
                heard.audio_bytes += len(pcm)
                if self.drop_on_audio == heard.delivery_id:
                    self.drop_on_audio = None
                    self.note("dropping mid-delivery", delivery_id=heard.delivery_id)
                    asyncio.get_running_loop().create_task(self.drop())

    async def on_event(self, event: dict) -> None:
        kind = event.get("type")
        if kind == "command":
            await self.socket.send(
                json.dumps(self.display.apply(event, self.active or ""))
            )
            return
        if kind == "approval" and self.approve_all:
            request_id = event.get("request_id")
            if request_id and request_id not in self.approved:
                self.approved.add(request_id)
                self.note(
                    "approving", request_id=request_id, command=event.get("command")
                )
                await self.approve(event["run_id"], request_id, "once")
        turn_id = event.get("turn_id")
        if event.get("announcement") and self.active is None and turn_id:
            self.active = turn_id
        if turn_id != self.active:
            self.note("ignored", type=kind, turn_id=turn_id)
            return
        delivery_id = event.get("delivery_id")
        if delivery_id and delivery_id not in self.heard:
            self.heard[delivery_id] = Heard(
                delivery_id, turn_id, bool(event.get("replay"))
            )
            self.note(
                "delivery started",
                delivery_id=delivery_id,
                turn_id=turn_id,
                replay=bool(event.get("replay")),
            )
        heard = self.heard.get(delivery_id) if delivery_id else None
        if kind == "outcome" and heard is not None:
            heard.kind = event.get("kind")
        if kind == "reply":
            if heard is not None:
                heard.text = event.get("text", "")
            if event.get("final"):
                self.active = None
                if heard is not None:
                    heard.final_at = time.time()
                    self.note(
                        "delivery heard",
                        delivery_id=heard.delivery_id,
                        text=heard.text,
                        outcome=heard.kind,
                        audio_seconds=round(
                            heard.audio_bytes / (SAMPLE_RATE * SAMPLE_BYTES), 1
                        ),
                    )
                    if self.send_played:
                        asyncio.get_running_loop().create_task(self.play_out(heard))
        elif kind in ("error", "cancelled"):
            self.active = None

    async def play_out(self, heard: Heard) -> None:
        await asyncio.sleep(1.0)
        if self.socket is None or self.link_lost() is not None:
            return
        await self.socket.send(
            json.dumps({"type": "played", "delivery_id": heard.delivery_id})
        )
        heard.played_at = time.time()
        self.note("played sent", delivery_id=heard.delivery_id)

    async def wait(self, check: Callable[[], object], seconds: float) -> object:
        deadline = time.monotonic() + seconds
        while not (found := check()):
            if (lost := self.link_lost()) is not None:
                raise lost
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("slate.device: waited too long")
            self.changed.clear()
            try:
                async with asyncio.timeout(min(remaining, 1.0)):
                    await self.changed.wait()
            except TimeoutError:
                pass
        return found

    async def talk(self, pcm: bytes, seconds: float = 600) -> list[dict]:
        turn_id = uuid4().hex[:16]
        self.active = turn_id
        start = len(self.events)
        await self.send(json.dumps({"type": "start", "turn_id": turn_id}))
        frame = DEVICE_RATE * SAMPLE_BYTES // 50
        clock = asyncio.get_running_loop().time
        began = clock()
        for offset in range(0, len(pcm), frame):
            await self.send(pcm[offset : offset + frame])
            await asyncio.sleep(max(0, began + offset / (2 * DEVICE_RATE) - clock()))
        await self.send(json.dumps({"type": "end", "turn_id": turn_id}))
        self.note("turn sent", turn_id=turn_id)

        def ended():
            for event in self.events[start:]:
                if event.get("turn_id") != turn_id:
                    continue
                if event["type"] in ("error", "cancelled"):
                    return True
                if event["type"] == "reply" and event.get("final"):
                    return True
            return False

        await self.wait(ended, seconds)
        events = [e for e in self.events[start:] if e.get("turn_id") == turn_id]
        self.note(
            "turn ended",
            turn_id=turn_id,
            transcript=next(
                (e["text"] for e in events if e["type"] == "transcript" and e["final"]),
                "",
            ),
            reply=next(
                (e["text"] for e in reversed(events) if e["type"] == "reply"), ""
            ),
            outcome=next((e["kind"] for e in events if e["type"] == "outcome"), None),
        )
        return events

    async def approve(self, run_id: str, request_id: str, choice: str) -> None:
        await self.socket.send(
            json.dumps(
                {
                    "type": "approve",
                    "run_id": run_id,
                    "request_id": request_id,
                    "choice": choice,
                }
            )
        )
