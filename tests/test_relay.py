import asyncio
import base64
import hashlib
import json
import socket
import struct
import threading
import time
import unittest
import uuid

import uvicorn
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from modal._runtime import asgi
from slate import relay

ORIGINAL = asgi._proxy_websocket_request
DEFLATE = (b"sec-websocket-extensions", b"permessage-deflate; client_max_window_bits")
upstream = FastAPI()
heard: dict[str, dict] = {}


@upstream.websocket("/script")
async def script(socket: WebSocket) -> None:
    await socket.accept(
        subprotocol="slate" if "slate" in socket.scope["subprotocols"] else None
    )
    plan = json.loads(await socket.receive_text())
    for item in plan["send"]:
        if "text" in item:
            await socket.send_text(item["text"])
        else:
            await socket.send_bytes(bytes.fromhex(item["bytes"]))
    await socket.close(plan["code"], plan["reason"])


@upstream.websocket("/listen/{run}")
async def listen(socket: WebSocket, run: str) -> None:
    await socket.accept()
    record = heard[run] = {"messages": [], "code": None}
    try:
        while True:
            message = await socket.receive()
            if message["type"] == "websocket.disconnect":
                record["code"] = message.get("code")
                return
            if message.get("text") is not None:
                record["messages"].append({"text": message["text"]})
            else:
                record["messages"].append({"bytes": message["bytes"].hex()})
    except WebSocketDisconnect as error:
        record["code"] = error.code


@upstream.websocket("/remove-while-streaming")
async def remove_while_streaming(socket: WebSocket) -> None:
    await socket.accept()
    await socket.receive_text()
    await asyncio.sleep(0.3)
    for _ in range(5):
        await socket.send_bytes(b"\x01" * 640)
    await socket.send_text('{"type": "revoked"}')
    await socket.close(4401, "Device removed")


@upstream.websocket("/refuse")
async def refuse(socket: WebSocket) -> None:
    await socket.close(4401, "Unauthorized device")


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Upstream:
    def __init__(self) -> None:
        self.port = free_port()
        self.server = uvicorn.Server(
            uvicorn.Config(
                upstream, host="127.0.0.1", port=self.port, log_level="error"
            )
        )
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self) -> "Upstream":
        self.thread.start()
        deadline = time.monotonic() + 10
        while not self.server.started:
            if time.monotonic() > deadline:
                raise RuntimeError("upstream uvicorn did not start")
            time.sleep(0.02)
        return self

    def __exit__(self, *_) -> None:
        self.server.should_exit = True
        self.thread.join(10)


class Edge:
    def __init__(self, port: int) -> None:
        self.port = port
        self.app = asgi.web_server_proxy("127.0.0.1", port)
        self.state: dict = {}
        self.lifespan_in: asyncio.Queue = asyncio.Queue()
        self.lifespan_out: asyncio.Queue = asyncio.Queue()

    async def __aenter__(self) -> "Edge":
        self.lifespan = asyncio.create_task(
            self.app(
                {"type": "lifespan", "state": self.state},
                self.lifespan_in.get,
                self.lifespan_out.put,
            )
        )
        await self.lifespan_in.put({"type": "lifespan.startup"})
        assert (await self.lifespan_out.get())["type"] == "lifespan.startup.complete"
        return self

    async def __aexit__(self, *_) -> None:
        await self.lifespan_in.put({"type": "lifespan.shutdown"})
        await asyncio.wait_for(self.lifespan, 10)

    async def call(
        self,
        path: str,
        sent: list[dict],
        offer_deflate: bool = False,
        subprotocols: list[str] | None = None,
        disconnect: int | None = None,
    ) -> list[dict]:
        inbox: asyncio.Queue = asyncio.Queue()
        outbox: list[dict] = []
        closed = asyncio.Event()
        headers = [
            (b"host", f"127.0.0.1:{self.port}".encode()),
            (b"user-agent", b"slate-relay-test"),
        ]
        if offer_deflate:
            headers.append(DEFLATE)
        scope = {
            "type": "websocket",
            "path": path,
            "query_string": b"",
            "headers": headers,
            "subprotocols": subprotocols or [],
            "state": dict(self.state),
        }

        async def send(message: dict) -> None:
            outbox.append(message)
            if message["type"] == "websocket.close":
                closed.set()

        await inbox.put({"type": "websocket.connect"})
        for message in sent:
            await inbox.put({"type": "websocket.receive", **message})
        call = asyncio.create_task(self.app(scope, inbox.get, send))
        if disconnect is not None:
            await asyncio.sleep(0.2)
            await inbox.put({"type": "websocket.disconnect", "code": disconnect})
            await asyncio.wait_for(call, 10)
            return outbox
        await asyncio.wait_for(closed.wait(), 10)
        await inbox.put({"type": "websocket.disconnect", "code": 1000})
        await asyncio.wait_for(call, 10)
        return outbox


async def streaming_call(edge: Edge, consumer_delay: float) -> list[dict]:
    inbox: asyncio.Queue = asyncio.Queue()
    outbox: asyncio.Queue = asyncio.Queue(1)
    received: list[dict] = []
    closed = asyncio.Event()
    scope = {
        "type": "websocket",
        "path": "/remove-while-streaming",
        "query_string": b"",
        "headers": [(b"host", f"127.0.0.1:{edge.port}".encode())],
        "subprotocols": [],
        "state": dict(edge.state),
    }

    async def consume() -> None:
        while True:
            message = await outbox.get()
            received.append(message)
            if message["type"] == "websocket.close":
                closed.set()
                await inbox.put({"type": "websocket.disconnect", "code": 1006})
                return
            await asyncio.sleep(consumer_delay)

    async def microphone() -> None:
        while not closed.is_set():
            await inbox.put({"type": "websocket.receive", "bytes": b"\x00" * 640})
            await asyncio.sleep(0.02)

    await inbox.put({"type": "websocket.connect"})
    await inbox.put({"type": "websocket.receive", "text": "hello"})
    consumer = asyncio.create_task(consume())
    call = asyncio.create_task(edge.app(scope, inbox.get, outbox.put))
    mic = asyncio.create_task(microphone())
    await asyncio.wait_for(call, 15)
    await asyncio.wait([consumer], timeout=2)
    mic.cancel()
    consumer.cancel()
    return received


def frame(opcode: int, payload: bytes) -> bytes:
    if len(payload) < 126:
        return bytes([0x80 | opcode, len(payload)]) + payload
    return struct.pack("!BBH", 0x80 | opcode, 126, len(payload)) + payload


async def closing_service_that_stops_reading(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    request = await reader.readuntil(b"\r\n\r\n")
    key = next(
        line.split(":", 1)[1].strip()
        for line in request.decode().split("\r\n")
        if line.lower().startswith("sec-websocket-key:")
    )
    accept = base64.b64encode(
        hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
    ).decode()
    writer.write(
        (
            "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n"
        ).encode()
    )
    await writer.drain()
    writer.transport.pause_reading()
    await asyncio.sleep(0.15)
    for _ in range(10):
        writer.write(frame(0x2, b"\x01" * 1024))
    writer.write(frame(0x1, b'{"type": "revoked"}'))
    writer.write(frame(0x8, struct.pack("!H", 4401) + b"Device removed"))
    await writer.drain()
    await asyncio.sleep(0.05)
    writer.close()


async def flood_into_a_closing_service() -> list[dict]:
    service = await asyncio.start_server(
        closing_service_that_stops_reading, "127.0.0.1", 0
    )
    port = service.sockets[0].getsockname()[1]
    try:
        async with Edge(port) as edge:
            inbox: asyncio.Queue = asyncio.Queue()
            outbox: asyncio.Queue = asyncio.Queue(1)
            received: list[dict] = []
            scope = {
                "type": "websocket",
                "path": "/api/device/socket",
                "query_string": b"",
                "headers": [(b"host", f"127.0.0.1:{port}".encode())],
                "subprotocols": [],
                "state": dict(edge.state),
            }

            async def consume() -> None:
                while True:
                    message = await outbox.get()
                    received.append(message)
                    if message["type"] == "websocket.close":
                        await inbox.put({"type": "websocket.disconnect", "code": 1006})
                        return
                    await asyncio.sleep(0.05)

            await inbox.put({"type": "websocket.connect"})
            for _ in range(200):
                await inbox.put({"type": "websocket.receive", "bytes": bytes(65536)})
            consumer = asyncio.create_task(consume())
            await asyncio.wait_for(edge.app(scope, inbox.get, outbox.put), 15)
            await asyncio.wait([consumer], timeout=2)
            consumer.cancel()
            return received
    finally:
        service.close()
        await service.wait_closed()


def plan(send: list[dict], code: int, reason: str) -> dict:
    return {"text": json.dumps({"send": send, "code": code, "reason": reason})}


def after_accept(outbox: list[dict]) -> tuple[list[dict], dict]:
    assert outbox[0]["type"] == "websocket.accept", outbox
    frames = []
    for message in outbox[1:-1]:
        assert message["type"] == "websocket.send", message
        if message.get("text") is not None:
            frames.append({"text": message["text"]})
        else:
            frames.append({"bytes": message["bytes"].hex()})
    return frames, outbox[-1]


class RelayTests(unittest.TestCase):
    upstream: Upstream

    @classmethod
    def setUpClass(cls) -> None:
        cls.upstream = Upstream().__enter__()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.upstream.__exit__()

    def tearDown(self) -> None:
        asgi._proxy_websocket_request = ORIGINAL

    def relay(self, *calls) -> list[list[dict]]:
        async def run() -> list[list[dict]]:
            async with Edge(self.upstream.port) as edge:
                return [await edge.call(*args, **options) for args, options in calls]

        return asyncio.run(run())

    def test_modal_relay_drops_close_codes_and_compressed_frames(self):
        revoked = plan([{"text": '{"type": "revoked"}'}], 4401, "Device removed")
        plain, compressed = self.relay(
            (("/script", [revoked]), {}),
            (("/script", [revoked]), {"offer_deflate": True}),
        )
        frames, close = after_accept(plain)
        self.assertEqual(frames, [{"text": '{"type": "revoked"}'}])
        self.assertNotIn("code", close)
        frames, close = after_accept(compressed)
        self.assertEqual(frames, [])
        self.assertNotIn("code", close)

    def test_installed_relay_forwards_frames_close_code_and_reason(self):
        self.assertTrue(relay.install())
        self.assertIs(asgi._proxy_websocket_request, relay.relay_websocket)
        revoked = plan([{"text": '{"type": "revoked"}'}], 4401, "Device removed")
        for offer_deflate in (False, True):
            with self.subTest(offer_deflate=offer_deflate):
                (outbox,) = self.relay(
                    (("/script", [revoked]), {"offer_deflate": offer_deflate})
                )
                frames, close = after_accept(outbox)
                self.assertEqual(frames, [{"text": '{"type": "revoked"}'}])
                self.assertEqual(
                    close,
                    {
                        "type": "websocket.close",
                        "code": 4401,
                        "reason": "Device removed",
                    },
                )

    def test_close_code_survives_a_device_streaming_audio_into_the_close(self):
        relay.install()

        async def run() -> list[list[dict]]:
            async with Edge(self.upstream.port) as edge:
                return [
                    await streaming_call(edge, delay)
                    for delay in (0.0, 0.01, 0.05)
                    for _ in range(8)
                ]

        for received in asyncio.run(run()):
            texts = [m.get("text") for m in received if m["type"] == "websocket.send"]
            self.assertIn('{"type": "revoked"}', texts)
            self.assertEqual(
                received[-1],
                {"type": "websocket.close", "code": 4401, "reason": "Device removed"},
            )

    def test_close_reaches_the_device_when_its_audio_backs_up_into_a_reset(self):
        relay.install()
        for _ in range(3):
            received = asyncio.run(flood_into_a_closing_service())
            texts = [m.get("text") for m in received if m["type"] == "websocket.send"]
            self.assertIn('{"type": "revoked"}', texts)
            self.assertEqual(
                received[-1],
                {"type": "websocket.close", "code": 4401, "reason": "Device removed"},
            )

    def test_refused_upgrade_closes_before_accept_without_raising(self):
        relay.install()
        (outbox,) = self.relay((("/refuse", []), {}))
        self.assertEqual([message["type"] for message in outbox], ["websocket.close"])

    def test_subprotocol_is_selected_through_the_relay(self):
        relay.install()
        (outbox,) = self.relay(
            (
                ("/script", [plan([], 4403, "Unknown device token")]),
                {"subprotocols": ["slate", "token"]},
            )
        )
        self.assertEqual(
            outbox[0], {"type": "websocket.accept", "subprotocol": "slate"}
        )
        self.assertEqual(outbox[-1]["code"], 4403)

    def test_client_close_reaches_the_service_with_a_sendable_code(self):
        relay.install()
        for code, expected in ((1005, 1000), (1006, 1000), (4000, 4000), (1001, 1001)):
            with self.subTest(code=code):
                run = uuid.uuid4().hex
                with self.assertNoLogs("slate.relay", "WARNING"):
                    (outbox,) = self.relay(
                        (
                            (
                                f"/listen/{run}",
                                [{"text": "hello"}, {"bytes": b"\x01\x02"}],
                            ),
                            {"disconnect": code},
                        )
                    )
                self.assertEqual(
                    [message["type"] for message in outbox], ["websocket.accept"]
                )
                deadline = time.monotonic() + 5
                while heard.get(run, {}).get("code") is None:
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.02)
                self.assertEqual(
                    heard[run]["messages"], [{"text": "hello"}, {"bytes": "0102"}]
                )
                self.assertEqual(heard[run]["code"], expected)

    def test_install_refuses_when_modal_no_longer_calls_its_relay(self):
        original_proxy = asgi.web_server_proxy

        def bridge(host: str, port: int):
            async def app(scope, receive, send):
                return None

            return app

        asgi.web_server_proxy = bridge
        try:
            self.assertFalse(relay.install())
            self.assertIs(asgi._proxy_websocket_request, ORIGINAL)
        finally:
            asgi.web_server_proxy = original_proxy

    def test_install_refuses_a_relay_of_another_shape(self):
        async def other(scope, receive, send):
            return None

        asgi._proxy_websocket_request = other
        self.assertFalse(relay.install())
        self.assertIs(asgi._proxy_websocket_request, other)

    @settings(
        max_examples=40,
        deadline=None,
        suppress_health_check=[HealthCheck.too_slow],
    )
    @given(
        frames=st.lists(
            st.one_of(
                st.builds(lambda text: {"text": text}, st.text(max_size=300)),
                st.builds(lambda data: {"bytes": data.hex()}, st.binary(max_size=2000)),
            ),
            max_size=12,
        ),
        code=st.one_of(
            st.sampled_from([1000, 1001, 1003, 1007, 1008, 1009, 1011]),
            st.integers(3000, 4999),
        ),
        reason=st.text(st.characters(min_codepoint=32, max_codepoint=126), max_size=60),
        offer_deflate=st.booleans(),
    )
    def test_every_frame_and_the_close_reach_the_client_in_order(
        self, frames, code, reason, offer_deflate
    ):
        relay.install()
        (outbox,) = self.relay(
            (
                ("/script", [plan(frames, code, reason)]),
                {"offer_deflate": offer_deflate},
            )
        )
        received, close = after_accept(outbox)
        self.assertEqual(received, frames)
        self.assertEqual(
            close, {"type": "websocket.close", "code": code, "reason": reason}
        )


class SendableTests(unittest.TestCase):
    @settings(deadline=None)
    @given(st.integers(-10, 70000))
    def test_only_codes_a_server_may_send_pass(self, code):
        result = relay.sendable(code)
        allowed = (1000 <= code <= 1014 and code not in (1005, 1006)) or (
            3000 <= code <= 4999
        )
        self.assertEqual(result, code if allowed else None)


if __name__ == "__main__":
    unittest.main()
