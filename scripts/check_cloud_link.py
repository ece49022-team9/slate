import argparse
import asyncio
import json
import os
import struct
from contextlib import contextmanager

from check_resources import check, factors, parse
from slate.breadboard import breadboard, build_image, tone
from slate.display import mic_slot_pcm
from slate.link import Link
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

TOKEN = "slate-offline-fixture"
REPLY_TONE = tone(1000, 8000, 0.25, 16000)


@contextmanager
def provision(url: str):
    keys = {"SLATE_CLOUD_URL": url, "SLATE_DEVICE_TOKEN": TOKEN}
    previous = {key: os.environ.get(key) for key in keys}
    os.environ.update(keys)
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


async def line(link: Link, text: str, seconds: float = 20) -> str:
    existing = next((entry for entry in reversed(link.lines) if text in entry), None)
    return existing or await link.wait_for(text, seconds)


async def next_frame(socket):
    while True:
        frame = await socket.recv()
        if isinstance(frame, bytes) or json.loads(frame).get("type") != "device_state":
            return frame


async def receive(socket, kind: str):
    async with asyncio.timeout(20):
        while True:
            frame = await next_frame(socket)
            if isinstance(frame, str):
                document = json.loads(frame)
                if document["type"] == kind:
                    return document


def check_speaker(pcm: bytes, sent: list[int]) -> None:
    frames = list(struct.iter_unpack("<hh", pcm))
    if any(left != right for left, right in frames):
        raise ValueError("slate.cloud.check: reply speech differs between I2S channels")
    left = [sample for sample, _ in frames]
    start = next((i for i, sample in enumerate(left) if sample), None)
    if start is None:
        raise ValueError("slate.cloud.check: no reply speech reached the speaker")
    expected = sent[next(i for i, sample in enumerate(sent) if sample) :]
    played = left[start : start + len(expected)]
    if played != expected:
        pairs = zip(played, expected, strict=False)
        at = next((i for i, (a, b) in enumerate(pairs) if a != b), len(played))
        raise ValueError(
            f"slate.cloud.check: reply speech differs from sample {at} of "
            f"{len(expected)}: got {played[at : at + 6]}, "
            f"expected {expected[at : at + 6]}"
        )


def band(bench, line: int) -> set[int]:
    top = (1, 10)[line]
    pixels = bench.oled.frames[-1].pixels
    return {pixel for pixel in pixels[top * 128 : (top + 8) * 128] if pixel}


def command(request: str, turn: str, operation: str, arguments: dict) -> str:
    return json.dumps(
        {
            "type": "command",
            "request_id": request,
            "turn_id": turn,
            "operation": operation,
            "arguments": arguments,
        }
    )


async def rejected(socket, bench, request: str, code: str) -> None:
    receipt = await receive(socket, "receipt")
    assert receipt == {
        "type": "receipt",
        "request_id": request,
        "ok": False,
        "error": {"code": code},
    }, receipt
    await line(bench.link, f"slate.device.rejected: {request} {code}")
    print(f"slate.cloud.check: {code} receipt for {request[:6]}")


async def shows(bench, line: int, expected: set[int], seconds: float = 1.0) -> None:
    for _ in range(int(seconds / 0.05)):
        if band(bench, line) == expected:
            return
        await bench.sleep(0.05)
    raise AssertionError(f"band line {line} shows {band(bench, line)}, not {expected}")


async def silent(socket, seconds: float) -> None:
    try:
        async with asyncio.timeout(seconds):
            while True:
                frame = await next_frame(socket)
                assert not isinstance(frame, bytes), "microphone audio was sent"
    except TimeoutError:
        pass


def audible(pcm: bytes) -> bool:
    return any(struct.unpack(f"<{len(pcm) // 2}h", pcm[: len(pcm) // 2 * 2]))


SILENT_LINE = "slate.cloud: no frame from the service"


async def drain(socket) -> None:
    try:
        async for _ in socket:
            pass
    except ConnectionClosed:
        pass


async def silent_service(bench, socket, sockets: asyncio.Queue):
    await socket.send(json.dumps({"type": "keepalive", "turn_id": "old-server"}))
    await bench.sleep(20)
    assert not any(SILENT_LINE in entry for entry in bench.link.lines), (
        "a service that never sent a turnless keepalive was dropped"
    )
    print(
        "slate.cloud.check: 20 s after only a per-turn keepalive, as an old server "
        "sends, kept the link"
    )
    for _ in range(5):
        await socket.send(json.dumps({"type": "keepalive"}))
        await bench.sleep(5)
    assert not any(SILENT_LINE in entry for entry in bench.link.lines), (
        "a service sending keepalives every 5 s was dropped"
    )
    print("slate.cloud.check: keepalives every 5 s for 25 s kept the link")
    await socket.send(json.dumps({"type": "keepalive"}))
    silent_at = bench.now
    print(await bench.link.wait_for(SILENT_LINE, 25))
    noticed = (bench.now - silent_at) / 1e9
    async with asyncio.timeout(30):
        socket = await sockets.get()
    await receive(socket, "hello")
    back = (bench.now - silent_at) / 1e9
    assert 15 <= noticed < 17, noticed
    assert back < 20, back
    print(
        f"slate.cloud.check: idle service silent; board noticed after {noticed:.2f} s "
        f"and reconnected after {back:.2f} s"
    )
    socket, noticed, back, watchdog = await silent_turn(bench, socket, sockets, True)
    assert watchdog, "the silence watchdog did not drop a link the service kept"
    assert 15 <= noticed < 17, noticed
    assert back < 20, back
    print(
        f"slate.cloud.check: service silent mid-turn while still reading the mic "
        f"upload; board noticed after {noticed:.2f} s, latched the turn "
        f"interrupted, reconnected after {back:.2f} s"
    )
    socket, noticed, back, watchdog = await silent_turn(bench, socket, sockets, False)
    assert noticed < 17, noticed
    assert back < 20, back
    detector = "the silence watchdog" if watchdog else "the TCP stack"
    print(
        f"slate.cloud.check: service silent mid-turn and not reading the mic "
        f"upload; board dropped the link after {noticed:.2f} s ({detector}), "
        f"reconnected after {back:.2f} s"
    )
    assert not any("ignored keepalive" in entry for entry in bench.link.lines)
    return socket


async def silent_turn(bench, socket, sockets: asyncio.Queue, reading: bool):
    await socket.send(json.dumps({"type": "keepalive"}))
    await bench.sleep(0.2)
    bench.link.type("1")
    cut = (await receive(socket, "start"))["turn_id"]
    await socket.send(json.dumps({"type": "turn", "turn_id": cut}))
    await socket.send(json.dumps({"type": "keepalive", "turn_id": cut}))
    silent_at = bench.now
    bench.feed(mic_slot_pcm(tone(440, 12000, 1.0, 16000), bench.slot))
    before = sum(SILENT_LINE in entry for entry in bench.link.lines)
    reader = asyncio.create_task(drain(socket)) if reading else None
    print(
        await bench.link.wait_for(
            f"slate.outcome: interrupted {cut} cloud link lost", 25
        )
    )
    noticed = (bench.now - silent_at) / 1e9
    watchdog = sum(SILENT_LINE in entry for entry in bench.link.lines) > before
    await line(bench.link, "slate.state: 0")
    stalled = socket
    async with asyncio.timeout(30):
        socket = await sockets.get()
    await receive(socket, "hello")
    back = (bench.now - silent_at) / 1e9
    async with asyncio.timeout(10):
        await (reader if reader is not None else drain(stalled))
    await bench.sleep(0.1)
    await shows(bench, 0, set())
    await shows(bench, 1, {0xFD20})
    return socket, noticed, back, watchdog


async def offline(realtime: bool) -> None:
    sockets: asyncio.Queue = asyncio.Queue()
    release = asyncio.Event()

    async def handler(socket):
        assert socket.request.headers["Authorization"] == f"Bearer {TOKEN}"
        await sockets.put(socket)
        await release.wait()

    async with serve(handler, "127.0.0.1", 0, compression=None) as server:
        port = server.sockets[0].getsockname()[1]
        with provision(f"http://10.0.2.2:{port}"):
            async with breadboard(realtime=realtime) as bench:
                try:
                    async with asyncio.timeout(30):
                        socket = await sockets.get()
                    hello = await receive(socket, "hello")
                    assert hello == {
                        "type": "hello",
                        "mcu": "esp32-wroom-32",
                        "rate": 16000,
                        "speaker_rate": 16000,
                        "speaker_buffer_ms": 256,
                        "keepalive": True,
                    }
                    print(await line(bench.link, "slate.net: up"))
                    print(await line(bench.link, "slate.cloud: connected"))
                    await bench.sleep(0.2)
                    await shows(bench, 0, set())
                    await shows(bench, 1, {0x8410})
                    request = "a" * 32
                    orb = {"color": "#0000ff", "radius": 12}
                    await socket.send(command(request, "idle-turn", "set_orb", orb))
                    await rejected(socket, bench, request, "turn_expired")
                    bench.link.type("1")
                    fixture = (await receive(socket, "start"))["turn_id"]
                    await socket.send(json.dumps({"type": "turn", "turn_id": fixture}))
                    await socket.send(command(request, fixture, "set_orb", orb))
                    receipt = await receive(socket, "receipt")
                    assert receipt["ok"] is True and receipt["request_id"] == request
                    assert receipt["operation"] == "set_orb"
                    assert receipt["state"] == 1
                    assert receipt["color"] == "#0000ff" and receipt["radius"] == 12
                    await bench.sleep(0.1)
                    assert bench.oled.frames[-1].pixels[63 * 128 + 63] == 0x001F
                    revision = receipt["revision"]
                    for operation, arguments, turn, code in (
                        (
                            "set_orb",
                            {"color": "#0000ff", "radius": 99},
                            fixture,
                            "invalid_params",
                        ),
                        ("show_text", {"text": "caf\u00e9"}, fixture, "invalid_params"),
                        ("show_text", {"text": "A" * 65}, fixture, "invalid_params"),
                        ("get_status", {"verbose": True}, fixture, "invalid_params"),
                        ("reset_orb", {}, fixture, "unsupported"),
                        ("show_text", {"text": "Late"}, "another-turn", "turn_expired"),
                    ):
                        await socket.send(command(request, turn, operation, arguments))
                        await rejected(socket, bench, request, code)
                    await socket.send(
                        command(request, fixture, "show_text", {"text": "A"})
                    )
                    receipt = await receive(socket, "receipt")
                    assert receipt["text"] == "A" and receipt["revision"] > revision
                    await bench.sleep(0.1)
                    pixels = bench.oled.frames[-1].pixels
                    for column, bits in enumerate((0x7C, 0x12, 0x11, 0x12, 0x7C)):
                        for row in range(8):
                            expected = 0xFFFF if bits & (1 << row) else 0
                            assert pixels[(96 + row) * 128 + column + 1] == expected
                    bench.feed(mic_slot_pcm(tone(440, 12000, 1.0, 16000), bench.slot))
                    frames = []
                    async with asyncio.timeout(20):
                        while not any(audible(frame) for frame in frames):
                            frame = await next_frame(socket)
                            if isinstance(frame, bytes):
                                assert 640 <= len(frame) <= 1280
                                frames.append(frame)
                    await shows(bench, 0, {0x07FF})
                    bench.link.type("3")
                    await receive(socket, "end")
                    await socket.send(
                        json.dumps(
                            {
                                "type": "transcript",
                                "turn_id": fixture,
                                "text": "Tone captured",
                                "final": True,
                            }
                        )
                    )
                    await line(bench.link, "slate.transcript: Tone captured")
                    reply = struct.pack(f"<{len(REPLY_TONE)}h", *REPLY_TONE)
                    for final in (False, True):
                        await socket.send(
                            json.dumps(
                                {
                                    "type": "reply",
                                    "turn_id": fixture,
                                    "text": "Hello Slate",
                                    "final": final,
                                    "delivery_id": "delivery-1",
                                }
                            )
                        )
                        if final:
                            break
                        await line(bench.link, "slate.state: 4")
                        for offset in range(0, len(reply), 640):
                            await socket.send(reply[offset : offset + 640])
                    print(await line(bench.link, "slate.reply: Hello Slate"))
                    played = await receive(socket, "played")
                    assert played == {"type": "played", "delivery_id": "delivery-1"}
                    print(
                        await line(bench.link, f"slate.reply.audio: {len(reply)} bytes")
                    )
                    assert not any(
                        entry.startswith("slate.display.detail")
                        for entry in bench.link.lines
                    ), "a turn with show_text must keep the agent's text"
                    if not realtime:
                        check_speaker(bytes(bench.speaker_pcm), REPLY_TONE)
                    await bench.sleep(0.1)
                    assert bench.link.state() == 6
                    await line(bench.link, "slate.turn: FOLLOW_UP -> IDLE", 10)
                    await bench.sleep(0.1)
                    assert bench.link.state() == 0
                    await socket.send(
                        json.dumps(
                            {"type": "outcome", "turn_id": fixture, "kind": "completed"}
                        )
                    )
                    print(await line(bench.link, f"slate.outcome: completed {fixture}"))
                    await bench.sleep(0.1)
                    await shows(bench, 1, {0x07E0})
                    screen = bench.oled.frames[-1].pixels
                    kinds = ["completed", "unsuccessful", "unable_to_continue"]
                    kinds.append("interrupted")
                    for number in range(40):
                        await socket.send(
                            json.dumps(
                                {
                                    "type": "outcome",
                                    "turn_id": f"other-{number}",
                                    "kind": kinds[number % 4],
                                }
                            )
                        )
                    await line(
                        bench.link,
                        "slate.outcome: ignored interrupted for turn other-39, which "
                        "this board did not run",
                    )
                    ignored = [
                        entry
                        for entry in bench.link.lines
                        if entry.startswith("slate.outcome: ignored ")
                        and "for turn other-" in entry
                    ]
                    assert len(ignored) == 40, len(ignored)
                    assert not any(
                        entry.startswith("slate.outcome: ")
                        and "other-" in entry
                        and "ignored" not in entry
                        for entry in bench.link.lines
                    ), "an outcome for an unknown turn was latched"
                    for _ in range(10):
                        await bench.sleep(0.1)
                        await shows(bench, 1, {0x07E0}, 0.05)
                        now = bench.oled.frames[-1].pixels
                        assert now[: 18 * 128] == screen[: 18 * 128]
                        assert now[96 * 128 :] == screen[96 * 128 :]
                    print(
                        "slate.cloud.check: 40 outcomes for turns this board never "
                        "ran were dropped and the screen did not change"
                    )
                    heard = len(bench.speaker_pcm)
                    for final in (False, True):
                        await socket.send(
                            json.dumps(
                                {
                                    "type": "reply",
                                    "turn_id": "announce-1",
                                    "announcement": True,
                                    "text": "Hello Slate",
                                    "final": final,
                                    "delivery_id": "delivery-1",
                                }
                            )
                        )
                        if not final:
                            for offset in range(0, len(reply), 640):
                                await socket.send(reply[offset : offset + 640])
                    print(
                        await line(
                            bench.link, "slate.delivery: delivery-1 already played"
                        )
                    )
                    played = await receive(socket, "played")
                    assert played == {"type": "played", "delivery_id": "delivery-1"}
                    await line(bench.link, "slate.reply.audio: 0 bytes")
                    assert not audible(bytes(bench.speaker_pcm[heard:])), (
                        "a repeated delivery played again"
                    )
                    assert bench.link.state() == 0
                    answer = (
                        "It\u2019s 54\u00b0 and sunny in West Lafayette. "
                        "Rain arrives after six tonight."
                    )
                    for final in (False, True):
                        await socket.send(
                            json.dumps(
                                {
                                    "type": "reply",
                                    "turn_id": "replay-1",
                                    "replay": True,
                                    "text": answer,
                                    "final": final,
                                    "delivery_id": "delivery-2",
                                }
                            )
                        )
                        if not final:
                            await line(bench.link, "slate.state: 4")
                            for offset in range(0, len(reply), 640):
                                await socket.send(reply[offset : offset + 640])
                            await socket.send(
                                json.dumps(
                                    {
                                        "type": "outcome",
                                        "turn_id": "replay-1",
                                        "kind": "completed",
                                        "delivery_id": "delivery-2",
                                        "title": "Weather",
                                        "verified": True,
                                    }
                                )
                            )
                            await line(bench.link, "slate.outcome: completed replay-1")
                    detail = "It's 54 and sunny in West Lafayette."
                    print(await line(bench.link, f"slate.display.detail: {detail}"))
                    played = await receive(socket, "played")
                    assert played == {"type": "played", "delivery_id": "delivery-2"}
                    await bench.sleep(1.2)
                    assert bench.link.state() == 0
                    rows = bench.oled.frames[-1].pixels[96 * 128 :]
                    assert sum(pixel == 0xFFFF for pixel in rows) > 100
                    await shows(bench, 1, {0x07E0})
                    for bad in (
                        {"type": "outcome", "turn_id": "replay-1", "kind": "done"},
                        {"type": "outcome", "turn_id": "", "kind": "completed"},
                        {
                            "type": "outcome",
                            "turn_id": "replay-1",
                            "kind": "unsuccessful",
                            "title": "x" * 41,
                        },
                    ):
                        ignored = asyncio.create_task(
                            bench.link.wait_for("slate.outcome: ignored kind=", 10)
                        )
                        await asyncio.sleep(0)
                        await socket.send(json.dumps(bad))
                        await ignored
                    for turn, key, choice, clear in (
                        ("approve-1", "y", "once", None),
                        ("approve-2", "n", "deny", None),
                        ("approve-3", "y", None, "cloud"),
                        ("approve-4", "y", None, "turn"),
                        ("approve-5", "y", None, "moot"),
                    ):
                        await socket.send(
                            json.dumps(
                                {
                                    "type": "approval",
                                    "turn_id": turn,
                                    "announcement": True,
                                    "run_id": f"run-{turn}",
                                    "request_id": f"request-{turn}",
                                    "command": "Send Mom: I\u2019ll be home by six",
                                    "expires_in": 1,
                                }
                            )
                        )
                        await line(
                            bench.link, f"slate.approval: pending request-{turn}"
                        )
                        await shows(bench, 1, {0xFD20})
                        if clear == "cloud":
                            await bench.sleep(3.0)
                            await shows(bench, 1, {0xFD20})
                            assert not any(
                                "expired" in entry and turn in entry
                                for entry in bench.link.lines
                            ), "the approval expired on a timer"
                            await socket.send(
                                json.dumps(
                                    {
                                        "type": "approval_cleared",
                                        "request_id": f"request-{turn}",
                                        "reason": "task_finished",
                                    }
                                )
                            )
                            await line(
                                bench.link,
                                f"slate.approval: cleared by the cloud request-{turn}",
                            )
                        elif clear == "moot":
                            await socket.send(
                                json.dumps(
                                    {
                                        "type": "approval_moot",
                                        "request_id": f"request-{turn}",
                                        "message": "That answer came too late, so "
                                        "nothing was done.",
                                    }
                                )
                            )
                            await line(
                                bench.link,
                                f"slate.approval: moot request-{turn}: That answer "
                                "came too late, so nothing was done.",
                            )
                            await shows(bench, 1, {0x8410})
                        elif clear == "turn":
                            bench.link.type("1")
                            await receive(socket, "start")
                            await line(
                                bench.link,
                                "slate.approval: superseded by a new turn "
                                f"request-{turn}",
                            )
                            bench.link.type("0")
                            await receive(socket, "cancel")
                        nothing = asyncio.create_task(
                            bench.link.wait_for("slate.approval: nothing is waiting", 5)
                        )
                        await asyncio.sleep(0)
                        bench.link.type(key)
                        if choice:
                            nothing.cancel()
                            answer = await receive(socket, "approve")
                            assert answer == {
                                "type": "approve",
                                "run_id": f"run-{turn}",
                                "request_id": f"request-{turn}",
                                "choice": choice,
                                "turn_id": turn,
                            }, answer
                        else:
                            await nothing
                            try:
                                async with asyncio.timeout(1.0):
                                    while True:
                                        frame = await next_frame(socket)
                                        assert not (
                                            isinstance(frame, str)
                                            and json.loads(frame)["type"] == "approve"
                                        ), "a press after the clear sent an answer"
                            except TimeoutError:
                                pass
                        if clear != "turn":
                            await socket.send(
                                json.dumps(
                                    {
                                        "type": "reply",
                                        "turn_id": turn,
                                        "announcement": True,
                                        "text": "Okay.",
                                        "final": True,
                                    }
                                )
                            )
                            await line(bench.link, "slate.reply: Okay.")
                            await bench.sleep(1.2)
                    print(
                        "slate.cloud.check: approve, decline, no expiry, a cloud "
                        "clear, a moot notice and a new turn superseding the "
                        "approval passed"
                    )
                    await socket.send(
                        json.dumps(
                            {
                                "type": "reply",
                                "turn_id": "uninvited",
                                "text": "Open the mic",
                                "final": True,
                            }
                        )
                    )
                    await line(
                        bench.link, "slate.cloud: ignored reply for another turn"
                    )
                    bench.feed(mic_slot_pcm(tone(440, 12000, 0.5, 16000), bench.slot))
                    await silent(socket, 0.8)
                    assert bench.link.state() == 0
                    bench.link.type("1")
                    await receive(socket, "start")
                    bench.link.type("0")
                    await receive(socket, "cancel")
                    bench.link.type("ac")
                    await receive(socket, "live")
                    print(await line(bench.link, "slate.live: requested"))
                    await socket.send(
                        json.dumps(
                            {
                                "type": "live",
                                "state": "started",
                                "call_id": "live-fixture",
                            }
                        )
                    )
                    print(await line(bench.link, "slate.live: started live-fixture"))
                    bench.feed(mic_slot_pcm(tone(440, 12000, 0.3, 16000), bench.slot))
                    captured = 0
                    async with asyncio.timeout(20):
                        while captured < 5:
                            frame = await next_frame(socket)
                            assert isinstance(frame, bytes), (
                                f"unexpected live control: {frame!r}"
                            )
                            captured += 1
                    live_reply = [index - 240 for index in range(480)]
                    played_before = len(bench.speaker_pcm)
                    await socket.send(struct.pack("<480h", *live_reply))
                    if not realtime:
                        await bench.sleep(0.3)
                        check_speaker(
                            bytes(bench.speaker_pcm[played_before:]), live_reply
                        )
                    for kind, text in (("heard", "Hello live"), ("said", "Hello back")):
                        await socket.send(
                            json.dumps(
                                {"type": kind, "call_id": "live-fixture", "text": text}
                            )
                        )
                        print(await line(bench.link, f"slate.live.{kind}: {text}"))
                    await socket.send(
                        json.dumps(
                            {
                                "type": "tool",
                                "tool": "fixture_tool",
                                "turn_id": "handoff-fixture",
                            }
                        )
                    )
                    await line(bench.link, "slate.cloud.tool: fixture_tool")
                    await socket.send(
                        json.dumps({"type": "approval", "turn_id": "handoff-fixture"})
                    )
                    await line(bench.link, "slate.cloud.approval: requested")
                    await socket.send(
                        json.dumps(
                            {
                                "type": "error",
                                "turn_id": "handoff-fixture",
                                "message": "fixture live error",
                            }
                        )
                    )
                    await line(bench.link, "slate.cloud.error: fixture live error")
                    bench.link.type("3")
                    await line(bench.link, "slate.state: 3")
                    async with asyncio.timeout(10):
                        for _ in range(3):
                            assert isinstance(await next_frame(socket), bytes)
                    await bench.sleep(1.1)
                    assert bench.link.state() == 3
                    bench.link.type("2")
                    await line(bench.link, "slate.state: 2")
                    await bench.sleep(0.3)
                    bench.feed(mic_slot_pcm(tone(440, 12000, 1.0, 16000), bench.slot))
                    for nudge in (
                        {"type": "live", "state": "started", "call_id": "live-fixture"},
                        {"type": "reply", "turn_id": "x", "text": "hi", "final": True},
                        {"type": "cancelled", "turn_id": "x"},
                    ):
                        await socket.send(json.dumps(nudge))
                    for _ in range(200):
                        try:
                            async with asyncio.timeout(0.3):
                                await next_frame(socket)
                        except TimeoutError:
                            break
                    await silent(socket, 1.0)
                    assert bench.link.state() == 2, (
                        "the cloud took the board out of mute"
                    )
                    await bench.sleep(0.1)
                    await shows(bench, 1, {0xFFFF})
                    await shows(bench, 0, set())
                    print("slate.cloud.check: mute in a live call sends no mic audio")
                    bench.link.type("1")
                    bench.feed(mic_slot_pcm(tone(440, 12000, 0.5, 16000), bench.slot))
                    async with asyncio.timeout(10):
                        while not isinstance(await next_frame(socket), bytes):
                            pass
                    bench.link.type("c")
                    await receive(socket, "hangup")
                    print(await line(bench.link, "slate.live: hangup"))
                    await socket.send(
                        json.dumps(
                            {
                                "type": "live",
                                "state": "ended",
                                "call_id": "live-fixture",
                                "seconds": 1.25,
                            }
                        )
                    )
                    print(await line(bench.link, "slate.live: ended 1.25s"))
                    await bench.sleep(0.1)
                    assert bench.link.state() == 0
                    bench.link.type("1")
                    await receive(socket, "start")
                    bench.link.type("c")
                    await receive(socket, "cancel")
                    await receive(socket, "live")
                    await socket.send(
                        json.dumps({"type": "cancelled", "turn_id": "previous-turn"})
                    )
                    await socket.send(
                        json.dumps(
                            {
                                "type": "live",
                                "state": "started",
                                "call_id": "idle-fixture",
                            }
                        )
                    )
                    await line(bench.link, "slate.live: started idle-fixture")
                    await bench.sleep(0.1)
                    assert bench.link.state() == 1
                    bench.link.type("0")
                    await receive(socket, "hangup")
                    await socket.send(
                        json.dumps(
                            {
                                "type": "live",
                                "state": "ended",
                                "call_id": "idle-fixture",
                                "seconds": 0.5,
                                "error": "fixture ended",
                            }
                        )
                    )
                    print(
                        await line(
                            bench.link, "slate.live: ended 0.50s error=fixture ended"
                        )
                    )
                    await bench.sleep(0.1)
                    assert bench.link.state() == 0
                    bench.link.type("x")
                    perf = await bench.link.wait_for("slate.perf:", seconds=5)
                    print(perf)
                    assert not check("cloud", parse(perf), factors())
                    bench.link.type("c")
                    await receive(socket, "live")
                    await socket.send(
                        json.dumps(
                            {
                                "type": "live",
                                "state": "started",
                                "call_id": "disconnect-fixture",
                            }
                        )
                    )
                    await line(bench.link, "slate.live: started disconnect-fixture")
                    await socket.close()
                    print(await line(bench.link, "slate.live: ended disconnected"))
                    await bench.sleep(0.1)
                    assert bench.link.state() == 0
                    async with asyncio.timeout(30):
                        socket = await sockets.get()
                    await receive(socket, "hello")
                    await bench.sleep(0.2)
                    bench.link.type("1")
                    cut = (await receive(socket, "start"))["turn_id"]
                    await socket.send(json.dumps({"type": "turn", "turn_id": cut}))
                    offline = asyncio.create_task(
                        bench.link.wait_for("slate.cloud.link: no cloud", seconds=10)
                    )
                    idle = asyncio.create_task(
                        bench.link.wait_for("slate.state: 0", seconds=10)
                    )
                    await socket.close()
                    print(
                        await line(
                            bench.link,
                            f"slate.outcome: interrupted {cut} cloud link lost",
                        )
                    )
                    await offline
                    await shows(bench, 0, {0xF800})
                    await idle
                    await bench.sleep(0.1)
                    await shows(bench, 1, {0xFD20})
                    async with asyncio.timeout(30):
                        socket = await sockets.get()
                    await receive(socket, "hello")
                    await socket.send(
                        json.dumps(
                            {"type": "outcome", "turn_id": cut, "kind": "completed"}
                        )
                    )
                    await line(
                        bench.link,
                        f"slate.outcome: ignored completed for interrupted turn {cut}",
                    )
                    await bench.sleep(0.1)
                    await shows(bench, 0, set())
                    await shows(bench, 1, {0xFD20})
                    await socket.send(
                        json.dumps(
                            {
                                "type": "reply",
                                "turn_id": "replay-2",
                                "replay": True,
                                "text": "The bill payment did not go through.",
                                "final": False,
                                "delivery_id": "delivery-3",
                            }
                        )
                    )
                    await socket.send(
                        json.dumps(
                            {
                                "type": "outcome",
                                "turn_id": "replay-2",
                                "kind": "unsuccessful",
                            }
                        )
                    )
                    await line(bench.link, "slate.outcome: unsuccessful replay-2")
                    await bench.sleep(0.1)
                    await shows(bench, 1, {0xF800})
                    socket = await silent_service(bench, socket, sockets)
                    assert not any(TOKEN in entry for entry in bench.link.lines)
                    print(
                        f"slate.cloud.check: realtime={realtime} hello, bearer, "
                        "turn_expired, invalid_params and unsupported receipts, SPI "
                        "pixels, nonzero mic PCM, start/end, reply speech on the I2S "
                        "speaker, played receipts, the repeat filter, outcomes, the "
                        "reply detail, interruption on link loss, mute in a live call, "
                        "cancellation, live call and live reply speech, and "
                        "reconnecting after a silent service passed"
                    )
                finally:
                    release.set()


async def tls(url: str) -> None:
    with provision(url):
        async with breadboard(realtime=True) as bench:
            print(await line(bench.link, "slate.net: up"))
            print(await line(bench.link, "slate.cloud: TLS verified", seconds=90))
            perf = await bench.link.wait_for("slate.perf:", seconds=5)
            print(perf)
            failures = check("tls", parse(perf), factors())
            timing = [
                failure for failure in failures if failure.startswith("frame takes")
            ]
            for failure in timing:
                print(f"slate.cloud.check: TLS startup timing: {failure}")
            assert not [failure for failure in failures if failure not in timing]
            print("slate.cloud.check: verified TLS and memory/stack limits")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--tls-url")
    parser.add_argument("--realtime", action="store_true")
    args = parser.parse_args()
    build_image()
    asyncio.run(tls(args.tls_url) if args.tls_url else offline(args.realtime))


if __name__ == "__main__":
    main()
