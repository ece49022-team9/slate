import asyncio
import json
import time
import unittest
from unittest.mock import patch

import websockets
from slate.voice.device import LinkSilent, ProtocolDevice, converse

SILENCE = 0.4


class FakeService:
    def __init__(self, keepalive: dict | None) -> None:
        self.keepalive = keepalive
        self.hellos: list[dict] = []
        self.connections = 0
        self.went_silent_at: list[float] = []

    async def handle(self, socket) -> None:
        self.connections += 1
        self.hellos.append(json.loads(await socket.recv()))
        if self.keepalive is not None:
            await socket.send(json.dumps(self.keepalive))
        self.went_silent_at.append(time.monotonic())
        try:
            async for message in socket:
                if isinstance(message, str) and json.loads(message)["type"] == "start":
                    await socket.send(json.dumps({"type": "turn", "turn_id": "t1"}))
        except websockets.ConnectionClosed:
            pass

    async def __aenter__(self):
        self.server = await websockets.serve(self.handle, "127.0.0.1", 0)
        port = self.server.sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"
        return self

    async def __aexit__(self, *exc):
        self.server.close()
        await self.server.wait_closed()


class ProtocolDeviceSilenceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        patcher = patch("slate.voice.device.LINK_SILENCE_SECONDS", SILENCE)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_drops_and_raises_once_a_keepalive_service_goes_silent(self):
        notes = []
        async with FakeService({"type": "keepalive"}) as service:
            device = ProtocolDevice(service.url, "token", log=notes.append)
            await device.connect()
            with self.assertRaisesRegex(LinkSilent, "no frame from the service"):
                await device.wait(lambda: False, 5)
            noticed = time.monotonic() - service.went_silent_at[0]
            self.assertGreaterEqual(noticed, SILENCE)
            self.assertLess(noticed, SILENCE + 1.0)
            self.assertIsNotNone(device.link_lost())
            old_receiver, old_watcher = device.receiver, device.watcher
            await device.connect()
            self.assertIn("silent", [note["kind"] for note in notes])
            self.assertTrue(old_receiver.done())
            self.assertTrue(old_watcher is None or old_watcher.done())
            self.assertIsNone(device.link_lost())
            await device.wait(lambda: service.connections == 2, 2)
            await device.close()
        self.assertEqual(
            service.hellos[0], {"type": "hello", "rate": 16000, "keepalive": True}
        )
        self.assertEqual(device.events, [])

    async def test_a_turn_streaming_audio_into_a_silent_service_raises(self):
        async with FakeService({"type": "keepalive"}) as service:
            device = ProtocolDevice(service.url, "token")
            await device.connect()
            started = time.monotonic()
            with self.assertRaises(LinkSilent):
                await device.talk(b"\x01\x00" * 16000 * 3, seconds=5)
            self.assertLess(time.monotonic() - started, SILENCE + 1.5)
            await device.drop()
            await device.close()

    async def test_a_send_racing_the_silence_drop_raises_link_silent(self):
        async with FakeService({"type": "keepalive"}) as service:
            device = ProtocolDevice(service.url, "token")
            await device.connect()
            await device.wait(lambda: device.silence.armed, 2)
            device.silence.silent_for = SILENCE
            device.socket.transport.abort()
            with self.assertRaises(LinkSilent):
                await device.send(b"\x00\x00")
            await device.drop()

    async def test_arming_wakes_a_waiter_at_once(self):
        async with FakeService({"type": "keepalive"}) as service:
            device = ProtocolDevice(service.url, "token")
            started = time.monotonic()
            await device.connect()
            await device.wait(lambda: device.silence.armed, 2)
            self.assertLess(time.monotonic() - started, 0.5)
            await device.close()

    async def test_a_service_that_never_sends_keepalive_is_never_dropped(self):
        for keepalive in (None, {"type": "keepalive", "turn_id": "t0"}):
            with self.subTest(keepalive=keepalive):
                async with FakeService(keepalive) as service:
                    device = ProtocolDevice(service.url, "token")
                    await device.connect()
                    with self.assertRaises(TimeoutError):
                        await device.wait(lambda: False, SILENCE * 3)
                    self.assertIsNotNone(device.socket)
                    self.assertIsNone(device.lost)
                    await device.close()

    async def test_frames_keep_a_quiet_but_live_service_connected(self):
        async def chatty(socket):
            await socket.recv()
            try:
                for _ in range(8):
                    await socket.send(json.dumps({"type": "keepalive"}))
                    await asyncio.sleep(SILENCE / 2)
            except websockets.ConnectionClosed:
                pass
            await socket.wait_closed()

        async with websockets.serve(chatty, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            device = ProtocolDevice(f"http://127.0.0.1:{port}", "token")
            await device.connect()
            with self.assertRaises(TimeoutError):
                await device.wait(lambda: False, SILENCE * 3)
            self.assertIsNone(device.lost)
            await device.close()

    async def test_converse_raises_when_the_service_refuses_the_start(self):
        async def refusing(socket):
            await socket.recv()
            await socket.send(json.dumps({"type": "keepalive"}))
            await socket.recv()
            await socket.send(json.dumps({"type": "cancelled", "message": "busy"}))
            try:
                while True:
                    await asyncio.sleep(SILENCE / 4)
                    await socket.send(json.dumps({"type": "keepalive"}))
            except websockets.ConnectionClosed:
                pass

        async def chunks():
            yield b"\x01\x00" * 320

        async with websockets.serve(refusing, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            async with asyncio.timeout(3):
                with self.assertRaisesRegex(RuntimeError, "busy"):
                    await converse(chunks(), f"http://127.0.0.1:{port}", "token")

    async def test_converse_raises_instead_of_hanging_on_a_silent_service(self):
        async def chunks():
            yield b"\x01\x00" * 320

        async with FakeService({"type": "keepalive"}) as service:
            started = time.monotonic()
            with self.assertRaises(LinkSilent):
                await converse(chunks(), service.url, "token")
            self.assertLess(time.monotonic() - started, SILENCE + 1.5)
        self.assertTrue(service.hellos[0]["keepalive"])


if __name__ == "__main__":
    unittest.main()
