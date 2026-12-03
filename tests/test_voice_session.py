import asyncio
import json
import os
import time
import unittest
from contextlib import contextmanager
from unittest.mock import AsyncMock, Mock, patch

import httpx
import numpy as np
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from opuslib_next import APPLICATION_VOIP, Encoder
from pydantic import ValidationError
from slate.agent.guard import review
from slate.app import app
from slate.device import DeviceRejected, OrbRequest
from slate.screen.cards import verdict
from slate.tasks import speech
from slate.tasks.judge import RunTrace
from slate.tasks.service import Delivery
from slate.voice.audio import MAX_AUDIO_SECONDS, SAMPLE_BYTES, SAMPLE_RATE
from slate.voice.client import Pause
from slate.voice.session import (
    READ_TOOLS,
    TOOL_LABELS,
    Hello,
    VoiceSession,
    VoiceSessions,
    reads_only,
    tool_fields,
)
from slate.voice.turn import Turn
from starlette.websockets import WebSocketDisconnect

TOKEN = "device-token-for-tests"


def setUpModule():
    backends = patch("slate.voice.session.speech_backends", return_value={})
    backends.start()
    unittest.addModuleCleanup(backends.stop)


AUTH = {"Authorization": f"Bearer {TOKEN}"}


class TurnTests(unittest.IsolatedAsyncioTestCase):
    async def test_reconnect_replaces_a_device_whose_socket_already_dropped(self):
        sessions = VoiceSessions()
        dropped = Mock(close=AsyncMock(side_effect=WebSocketDisconnect(1006)))
        with patch("slate.voice.session.create_agent", return_value=FakeAgent()):
            first = await sessions.connect(dropped, Hello(type="hello"))
            second = await sessions.connect(Mock(), Hello(type="hello"))
        self.assertTrue(first.closed)
        self.assertIs(sessions.current, second)
        await sessions.close()

    async def test_keeps_audio_in_order_and_ignores_late_frames(self):
        turn = Turn()
        turn.push(b"\x01\x00")
        turn.push(b"\x02\x00")
        turn.finish()
        turn.push(b"\x03\x00")
        turn.finish()
        async with asyncio.timeout(1):
            audio = b"".join([chunk async for chunk in turn.chunks()])
        self.assertEqual(audio, b"\x01\x00\x02\x00")

    async def test_limits_audio_in_memory(self):
        turn = Turn()
        limit = MAX_AUDIO_SECONDS * SAMPLE_RATE * SAMPLE_BYTES
        turn.push(bytes(limit))
        with self.assertRaisesRegex(ValueError, "limited"):
            turn.push(b"\x00\x00")
        async with asyncio.timeout(1):
            size = sum([len(chunk) async for chunk in turn.chunks()])
        self.assertEqual(size, limit)

    async def test_rejects_partial_samples(self):
        turn = Turn()
        with self.assertRaisesRegex(ValueError, "complete"):
            turn.push(b"\x00")


class FakeAgent:
    def __init__(self, reply="Twelve.", control=False) -> None:
        self.reply = reply
        self.control = control
        self.pending = set()
        self.timings = {}
        self.last_run = {}
        self.messages = []
        self.receipts = []
        self.approvals = []

    async def run(self, message, progress, *, device_context, place=None):
        self.messages.append(message)
        if self.control:
            scope = device_context.split("opaque scope is ", 1)[1].split(".", 1)[0]
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://slate"
            ) as client:
                response = await client.post(
                    "/api/device/set_orb",
                    json={"color": "#112233", "radius": 30},
                    headers={"Authorization": f"Bearer {scope}"},
                )
                self.receipts.append((response.status_code, response.json()))
        await progress({"type": "reply.delta", "delta": self.reply})
        await progress({"type": "answer.complete", "text": self.reply})
        return self.reply

    async def approve(self, run_id, request_id, choice):
        self.approvals.append((run_id, request_id, choice))

    async def close(self):
        pass


class StartsTask(FakeAgent):
    async def run(self, message, progress, *, device_context, place=None):
        self.messages.append(message)
        scope = device_context.split("opaque scope is ", 1)[1].split(".", 1)[0]
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://slate"
        ) as client:
            response = await client.post(
                "/api/tasks",
                json={"title": "Fibonacci", "request": "30th", "read_only": True},
                headers={"Authorization": f"Bearer {scope}"},
            )
            response.raise_for_status()
        return "OK."


@contextmanager
def cloud(agent, heard=None, said=None):
    async def transcribe(audio, *, timings, pauses=False, flush_seconds=None):
        pcm = b"".join([chunk async for chunk in audio])
        if heard is not None:
            heard.append(pcm)
        yield "What is seven plus five?"

    async def speak(text, *, timings):
        if said is not None:
            said.append(text)
        yield b"\x40\x10" * (SAMPLE_RATE // 50)

    with (
        patch.dict(os.environ, {"SLATE_DEVICE_TOKEN": TOKEN}),
        patch("slate.voice.session.create_agent", return_value=agent),
        patch("slate.voice.session.transcribe_stream", transcribe),
        patch("slate.voice.session.stt_pauses", AsyncMock(return_value=True)),
        patch("slate.voice.session.speak_stream", speak),
        TestClient(app) as client,
    ):
        yield client


def receive_until_final(socket, receipt=None):
    events, audio = [], b""
    while True:
        message = socket.receive()
        if message.get("bytes") is not None:
            audio += message["bytes"]
            continue
        event = json.loads(message["text"])
        events.append(event)
        if event["type"] == "command" and receipt is not None:
            socket.send_text(json.dumps(receipt(event)))
        if event["type"] == "reply" and event["final"]:
            return events, audio


HEADER_TEXT = st.text(st.characters(min_codepoint=33, max_codepoint=126), max_size=80)


class DeviceSocketRefusalProperties(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.context = cloud(FakeAgent())
        cls.client = cls.context.__enter__()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.context.__exit__(None, None, None)

    def ending(self, **options) -> tuple[str | None, int, str]:
        with self.client.websocket_connect("/api/device/socket", **options) as socket:
            accepted = socket.accepted_subprotocol
            with self.assertRaises(WebSocketDisconnect) as caught:
                socket.receive_text()
        return accepted, caught.exception.code, caught.exception.reason

    @settings(
        max_examples=150, deadline=None, suppress_health_check=[HealthCheck.too_slow]
    )
    @given(
        scheme=st.sampled_from(["Bearer", "bearer", "Basic", "Token", ""]),
        token=HEADER_TEXT.filter(lambda text: text != TOKEN),
        protocols=st.lists(
            HEADER_TEXT.filter(lambda text: "," not in text), max_size=3
        ),
        browser=st.booleans(),
        origin=st.sampled_from([None, "https://evil.test", "http://testserver"]),
    )
    def test_every_unknown_credential_completes_the_handshake_then_ends_4403(
        self, scheme, token, protocols, browser, origin
    ):
        headers = {"Authorization": f"{scheme} {token}".strip()} if scheme else {}
        if origin is not None:
            headers["Origin"] = origin
        offered = (["slate", token] if browser else protocols) or None
        accepted, code, reason = self.ending(headers=headers, subprotocols=offered)
        self.assertEqual(code, 4403)
        self.assertIn(reason, ("Missing device token", "Unknown device token"))
        if offered and "slate" in offered:
            self.assertEqual(accepted, "slate")

    @settings(
        max_examples=150, deadline=None, suppress_health_check=[HealthCheck.too_slow]
    )
    @given(
        first=st.one_of(
            st.binary(max_size=400),
            st.text(max_size=200),
            st.dictionaries(
                st.sampled_from(["type", "rate", "codec", "speaker_rate", "mcu"]),
                st.one_of(st.integers(), st.text(max_size=10), st.none()),
            ).map(json.dumps),
        )
    )
    def test_any_first_frame_that_is_not_a_hello_ends_4400(self, first):
        try:
            Hello.model_validate_json(first)
        except ValueError:
            pass
        else:
            return
        with self.client.websocket_connect(
            "/api/device/socket", headers=AUTH
        ) as socket:
            if isinstance(first, bytes):
                socket.send_bytes(first)
            else:
                socket.send_text(first)
            with self.assertRaises(WebSocketDisconnect) as caught:
                socket.receive_text()
        self.assertEqual(
            (caught.exception.code, caught.exception.reason), (4400, "Send hello first")
        )


class DeviceSocketTests(unittest.TestCase):
    def test_refuses_missing_or_wrong_device_token_after_the_handshake(self):
        for headers, reason in (
            ({}, "Missing device token"),
            ({"Authorization": "Bearer wrong"}, "Unknown device token"),
            ({"Authorization": "Bearer " + "x" * 300}, "Unknown device token"),
        ):
            with self.subTest(headers=headers), cloud(FakeAgent()) as client:
                with client.websocket_connect(
                    "/api/device/socket", headers=headers
                ) as socket:
                    with self.assertRaises(WebSocketDisconnect) as caught:
                        socket.receive_text()
                self.assertEqual(caught.exception.code, 4403)
                self.assertEqual(caught.exception.reason, reason)

    def test_refusing_a_browser_still_selects_its_subprotocol(self):
        with cloud(FakeAgent()) as client:
            with client.websocket_connect(
                "/api/device/socket", subprotocols=["slate", "wrong"]
            ) as socket:
                self.assertEqual(socket.accepted_subprotocol, "slate")
                with self.assertRaises(WebSocketDisconnect) as caught:
                    socket.receive_text()
        self.assertEqual(caught.exception.code, 4403)

    def test_requires_hello_before_anything_else(self):
        for first in (
            json.dumps({"type": "start"}),
            "hello",
            json.dumps({"type": "hello", "codec": "opus", "rate": 11025}),
            b"\x00" * 320,
        ):
            with self.subTest(first=first[:20]), cloud(FakeAgent()) as client:
                with client.websocket_connect(
                    "/api/device/socket", headers=AUTH
                ) as socket:
                    if isinstance(first, bytes):
                        socket.send_bytes(first)
                    else:
                        socket.send_text(first)
                    with self.assertRaises(WebSocketDisconnect) as caught:
                        socket.receive_text()
                self.assertEqual(caught.exception.code, 4400)
                self.assertEqual(caught.exception.reason, "Send hello first")

    def test_a_device_that_announces_keepalive_hears_one_before_its_turn(self):
        with (
            patch("slate.voice.session.LINK_KEEPALIVE_SECONDS", 0.05),
            cloud(FakeAgent()) as client,
        ):
            with client.websocket_connect("/api/device/socket", headers=AUTH) as socket:
                socket.send_text(json.dumps({"type": "hello", "keepalive": True}))
                self.assertEqual(
                    json.loads(socket.receive_text()), {"type": "keepalive"}
                )
                socket.send_text(json.dumps({"type": "start"}))
                frames = [json.loads(socket.receive_text()) for _ in range(2)]
        self.assertIn("turn", [frame["type"] for frame in frames])

    def test_browser_can_authenticate_with_a_subprotocol(self):
        with cloud(FakeAgent()) as client:
            with client.websocket_connect(
                "/api/device/socket", subprotocols=["slate", TOKEN]
            ) as socket:
                self.assertEqual(socket.accepted_subprotocol, "slate")

    def test_spoken_turn_resamples_device_audio_and_streams_speech_back(self):
        agent, heard, said = FakeAgent(), [], []
        with cloud(agent, heard, said) as client:
            with client.websocket_connect("/api/device/socket", headers=AUTH) as socket:
                socket.send_text(json.dumps({"type": "hello", "rate": 16000}))
                socket.send_text(json.dumps({"type": "start"}))
                turn = json.loads(socket.receive_text())
                self.assertEqual(turn["type"], "turn")
                for _ in range(10):
                    socket.send_bytes(b"\x10\x00" * 320)
                socket.send_text(json.dumps({"type": "end"}))
                events, audio = receive_until_final(socket)
        self.assertEqual(agent.messages, ["What is seven plus five?"])
        self.assertEqual(said, ["Twelve."])
        self.assertEqual(audio, b"\x40\x10" * (SAMPLE_RATE // 50))
        self.assertAlmostEqual(len(heard[0]) / (10 * 640), 1.5, delta=0.1)
        self.assertTrue(all(event["turn_id"] == turn["turn_id"] for event in events))
        transcript = [e for e in events if e["type"] == "transcript" and e["final"]]
        self.assertEqual(transcript[0]["text"], "What is seven plus five?")
        self.assertEqual(events[-1], {**events[-1], "text": "Twelve.", "final": True})

    def test_a_follow_up_turn_whose_answer_asks_back_tells_the_device(self):
        agent, said = FakeAgent("Twelve. Want another sum?"), []
        with cloud(agent, said=said) as client:
            with client.websocket_connect("/api/device/socket", headers=AUTH) as socket:
                socket.send_text(json.dumps({"type": "hello", "rate": 24000}))
                socket.send_text(
                    json.dumps(
                        {"type": "device_state", "resting": True, "muted": False}
                    )
                )
                socket.send_text(
                    json.dumps(
                        {"type": "start", "turn_id": "f1", "origin": "follow_up"}
                    )
                )
                frame = json.loads(socket.receive_text())
                while frame["type"] != "turn":
                    frame = json.loads(socket.receive_text())
                self.assertEqual(frame["turn_id"], "f1")
                socket.send_bytes(b"\x10\x00" * 480)
                socket.send_text(json.dumps({"type": "end", "turn_id": "f1"}))
                events, _ = receive_until_final(socket)
        self.assertEqual(said, ["Twelve. Want another sum?"])
        self.assertEqual(
            events[-1],
            {
                "type": "reply",
                "turn_id": "f1",
                "text": "Twelve. Want another sum?",
                "final": True,
                "expects_reply": True,
            },
        )

    def test_background_result_survives_a_drop_and_is_spoken_once(self):
        release = asyncio.Event()

        class Worker:
            run_id = "run-worker"

            async def run(self, message, progress=None, **_):
                await release.wait()
                return "The 30th Fibonacci number is 832040."

            async def approve(self, *args):
                pass

            async def close(self):
                pass

        agent = StartsTask()
        with (
            patch("slate.app.create_task_agent", Worker),
            cloud(agent) as client,
        ):
            with client.websocket_connect("/api/device/socket", headers=AUTH) as socket:
                socket.send_text(json.dumps({"type": "hello"}))
                socket.send_text(json.dumps({"type": "start"}))
                socket.receive_text()
                socket.send_bytes(b"\x10\x00" * 320)
                socket.send_text(json.dumps({"type": "end"}))
                events, _ = receive_until_final(socket)
                replies = [e["text"] for e in events if e["type"] == "reply"]
                self.assertTrue(replies[0].startswith("Started in the background"))
                self.assertTrue(replies[-1].endswith("I'll tell you when it's done."))
                self.assertNotIn("OK", replies[-1])
                outcome = [e for e in events if e["type"] == "outcome"]
                self.assertEqual(outcome[0]["kind"], "completed")
                client.portal.call(release.set)
                events, _ = receive_until_final(socket)
                first = events[-1]
                self.assertTrue(first["announcement"])
                self.assertNotIn("replay", first)
                self.assertIn("832040", first["text"])
            state = client.get("/api/tasks", headers=AUTH).json()
            self.assertIsNone(state["tasks"][0]["spoken_at"])
            with client.websocket_connect("/api/device/socket", headers=AUTH) as socket:
                socket.send_text(json.dumps({"type": "hello"}))
                events, _ = receive_until_final(socket)
                replay = events[-1]
                self.assertTrue(replay["replay"])
                self.assertNotEqual(replay["delivery_id"], first["delivery_id"])
                self.assertNotEqual(replay["turn_id"], first["turn_id"])
                kinds = [e["kind"] for e in events if e["type"] == "outcome"]
                self.assertEqual(kinds, ["completed"])
                socket.send_text(
                    json.dumps({"type": "played", "delivery_id": replay["delivery_id"]})
                )
                for _ in range(100):
                    state = client.get("/api/tasks", headers=AUTH).json()
                    if state["tasks"][0]["spoken_at"]:
                        break
                    time.sleep(0.02)
                self.assertIsNotNone(state["tasks"][0]["spoken_at"])
            with client.websocket_connect("/api/device/socket", headers=AUTH) as socket:
                socket.send_text(json.dumps({"type": "hello"}))
                socket.send_text(json.dumps({"type": "start"}))
                self.assertEqual(json.loads(socket.receive_text())["type"], "turn")

    def test_opus_turn_decodes_each_packet_and_drops_a_corrupt_one(self):
        agent, heard = FakeAgent(), []
        encoder = Encoder(16_000, 1, APPLICATION_VOIP)
        tone = (
            8000 * np.sin(2 * np.pi * 440 * np.arange(16_000 // 5) / 16_000)
        ).astype("<i2")
        packets = [
            encoder.encode(frame.tobytes(), 320) for frame in tone.reshape(-1, 320)
        ]
        with cloud(agent, heard) as client:
            with client.websocket_connect("/api/device/socket", headers=AUTH) as socket:
                socket.send_text(
                    json.dumps({"type": "hello", "rate": 16000, "codec": "opus"})
                )
                socket.send_text(json.dumps({"type": "start"}))
                self.assertEqual(json.loads(socket.receive_text())["type"], "turn")
                for index, packet in enumerate(packets):
                    socket.send_bytes(packet)
                    if index == 4:
                        socket.send_bytes(b"\xff\xff\xff")
                socket.send_text(json.dumps({"type": "end"}))
                receive_until_final(socket)
        self.assertLess(max(map(len, packets)), 160)
        self.assertEqual(agent.messages, ["What is seven plus five?"])
        decoded = np.frombuffer(heard[0], dtype="<i2").astype(np.float64)
        self.assertAlmostEqual(len(decoded) / (len(packets) * 320), 1.5, delta=0.1)
        steady = decoded[len(decoded) // 4 :]
        self.assertGreater(np.sqrt(np.mean(steady**2)), 3000)
        spectrum = np.abs(np.fft.rfft(steady))
        peak_hz = np.argmax(spectrum) * SAMPLE_RATE / len(steady)
        self.assertAlmostEqual(peak_hz, 440, delta=20)

    def test_opus_hello_needs_a_rate_opus_supports(self):
        self.assertEqual(Hello(type="hello", codec="opus").rate, 16_000)
        with self.assertRaises(ValidationError):
            Hello(type="hello", codec="opus", rate=44_100)

    def test_reply_speech_arrives_at_the_device_speaker_rate(self):
        with cloud(FakeAgent()) as client:
            with client.websocket_connect("/api/device/socket", headers=AUTH) as socket:
                socket.send_text(
                    json.dumps({"type": "hello", "rate": 16000, "speaker_rate": 16000})
                )
                socket.send_text(json.dumps({"type": "start"}))
                socket.receive_text()
                socket.send_bytes(b"\x10\x00" * 320)
                socket.send_text(json.dumps({"type": "end"}))
                _, audio = receive_until_final(socket)
        samples = np.frombuffer(audio, dtype="<i2")
        self.assertAlmostEqual(len(samples), 16000 // 50, delta=2)
        self.assertEqual(int(np.median(samples)), 0x1040)

    def test_agent_controls_the_device_through_the_scoped_route(self):
        agent = FakeAgent(control=True)

        def receipt(command):
            self.assertEqual(command["operation"], "set_orb")
            self.assertEqual(command["arguments"], {"color": "#112233", "radius": 30.0})
            return {
                "type": "receipt",
                "request_id": command["request_id"],
                "operation": "set_orb",
                "revision": 7,
                "state": 4,
                "color": "#112233",
                "radius": 30.0,
                "text": "",
                "custom": True,
            }

        with cloud(agent) as client:
            with client.websocket_connect("/api/device/socket", headers=AUTH) as socket:
                socket.send_text(json.dumps({"type": "hello", "rate": 24000}))
                socket.send_text(json.dumps({"type": "start"}))
                socket.receive_text()
                socket.send_bytes(b"\x10\x00" * 480)
                socket.send_text(json.dumps({"type": "end"}))
                receive_until_final(socket, receipt)
            stale = client.get(
                "/api/device/status", headers={"Authorization": "Bearer stale-scope"}
            )
        self.assertEqual(agent.receipts[0][0], 200)
        self.assertEqual(agent.receipts[0][1]["revision"], 7)
        self.assertEqual(stale.status_code, 409)

    def test_new_connection_replaces_the_old_device(self):
        with cloud(FakeAgent()) as client:
            with client.websocket_connect("/api/device/socket", headers=AUTH) as first:
                first.send_text(json.dumps({"type": "hello"}))
                with client.websocket_connect(
                    "/api/device/socket", headers=AUTH
                ) as second:
                    second.send_text(json.dumps({"type": "hello"}))
                    with self.assertRaises(WebSocketDisconnect) as caught:
                        first.receive_text()
                    self.assertEqual(caught.exception.code, 4000)
                    second.send_text(json.dumps({"type": "start"}))
                    self.assertEqual(json.loads(second.receive_text())["type"], "turn")


class LinkKeepaliveTests(unittest.IsolatedAsyncioTestCase):
    def serving(self, hello):
        incoming = asyncio.Queue()
        socket = Mock(
            send_text=AsyncMock(),
            send_bytes=AsyncMock(),
            close=AsyncMock(),
            receive=incoming.get,
        )
        with patch("slate.voice.session.create_agent", return_value=FakeAgent()):
            session = VoiceSession(socket, hello)
        return session, incoming

    def frames(self, session):
        return [
            json.loads(call.args[0])
            for call in session.socket.send_text.await_args_list
        ]

    async def test_sends_keepalives_only_to_a_device_that_announces_them(self):
        with patch("slate.voice.session.LINK_KEEPALIVE_SECONDS", 0.02):
            for hello, expected in (
                (Hello(type="hello", keepalive=True), True),
                (Hello(type="hello"), False),
                (Hello(type="hello", mcu="esp32s3"), False),
                (Hello(type="hello", mcu="esp32s3", keepalive=False), False),
            ):
                with self.subTest(hello=hello.model_dump()):
                    session, incoming = self.serving(hello)
                    serving = asyncio.create_task(session.serve())
                    await asyncio.sleep(0.15)
                    keepalives = [
                        f for f in self.frames(session) if f["type"] == "keepalive"
                    ]
                    await incoming.put({"type": "websocket.disconnect"})
                    async with asyncio.timeout(1):
                        await serving
                    if expected:
                        self.assertGreaterEqual(len(keepalives), 4)
                        self.assertTrue(
                            all(f == {"type": "keepalive"} for f in keepalives)
                        )
                    else:
                        self.assertEqual(keepalives, [])

    async def test_the_first_keepalive_goes_out_at_once(self):
        with patch("slate.voice.session.LINK_KEEPALIVE_SECONDS", 60):
            session, incoming = self.serving(Hello(type="hello", keepalive=True))
            serving = asyncio.create_task(session.serve())
            await asyncio.sleep(0.05)
            self.assertEqual(self.frames(session), [{"type": "keepalive"}])
            await incoming.put({"type": "websocket.disconnect"})
            async with asyncio.timeout(1):
                await serving

    async def test_keepalives_stop_when_the_session_closes(self):
        with patch("slate.voice.session.LINK_KEEPALIVE_SECONDS", 0.01):
            session, incoming = self.serving(Hello(type="hello", keepalive=True))
            serving = asyncio.create_task(session.serve())
            await asyncio.sleep(0.05)
            await incoming.put({"type": "websocket.disconnect"})
            async with asyncio.timeout(1):
                await serving
            sent = session.socket.send_text.await_count
            await asyncio.sleep(0.1)
        self.assertTrue(session.closed)
        self.assertGreater(sent, 0)
        self.assertEqual(session.socket.send_text.await_count, sent)
        self.assertEqual(session.spawned, set())

    async def test_a_send_failure_ends_keepalives_quietly(self):
        with patch("slate.voice.session.LINK_KEEPALIVE_SECONDS", 0.01):
            session, incoming = self.serving(Hello(type="hello", keepalive=True))
            session.socket.send_text.side_effect = WebSocketDisconnect(1006)
            with self.assertLogs("slate.voice.session", "INFO") as logs:
                task = session.spawn(session.send_link_keepalives())
                async with asyncio.timeout(1):
                    await task
            await session.close()
        self.assertEqual(session.socket.send_text.await_count, 1)
        self.assertIn("slate.voice.keepalive: stopped", logs.output[0])

    def test_hello_keepalive_is_a_strict_bool_and_defaults_off(self):
        self.assertFalse(Hello(type="hello").keepalive)
        self.assertTrue(
            Hello.model_validate_json('{"type":"hello","keepalive":true}').keepalive
        )
        for value in ('"true"', "1", "null"):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                Hello.model_validate_json(f'{{"type":"hello","keepalive":{value}}}')


class VoiceStreamingTests(unittest.IsolatedAsyncioTestCase):
    def session(self, profile=True):
        socket = Mock(send_text=AsyncMock(), send_bytes=AsyncMock(), close=AsyncMock())
        with patch(
            "slate.voice.session.create_agent", return_value=Mock(pending=set())
        ):
            session = VoiceSession(
                socket, Hello(type="hello", rate=SAMPLE_RATE, profile=profile)
            )
        session.turn = Turn()
        return session

    def events(self, session):
        return [
            json.loads(call.args[0])
            for call in session.socket.send_text.await_args_list
        ]

    async def test_quiet_seconds_count_from_the_last_turn_and_stop_during_one(self):
        session = self.session()
        self.assertEqual(session.quiet_seconds(), 0.0)
        session.turn = None
        session.last_turn = time.monotonic() - 12
        self.assertGreaterEqual(session.quiet_seconds(), 12)
        session.call = Mock()
        self.assertEqual(session.quiet_seconds(), 0.0)

    async def test_dismissing_an_announcement_restarts_the_quiet_clock(self):
        session = self.session()
        session.turn = None
        session.last_turn = time.monotonic() - 60
        await session.control({"type": "cancel"})
        self.assertLess(session.quiet_seconds(), 1)

    async def test_a_cancel_during_an_announcement_marks_it_dismissed(self):
        session = self.session()
        session.turn = Turn(announcement=True)
        await session.control({"type": "cancel"})
        self.assertTrue(session.dismissed)
        session.turn = Turn()
        await session.control({"type": "cancel"})
        self.assertFalse(session.dismissed)

    async def test_starting_a_live_call_restarts_the_quiet_clock(self):
        session = self.session()
        session.turn = None
        session.last_turn = time.monotonic() - 60
        with patch.object(session, "_abort", AsyncMock(side_effect=RuntimeError)):
            with self.assertRaises(RuntimeError):
                await session.start_call("offer")
        self.assertLess(time.monotonic() - session.last_turn, 1)

    async def test_a_finished_turn_restarts_the_quiet_clock(self):
        session = self.session()
        session.last_turn = time.monotonic() - 60

        async def no_speech(chunks, *, timings):
            async for _ in chunks:
                pass
            return
            yield

        session.turn.finish()
        with patch("slate.voice.session.transcribe_stream", no_speech):
            await session.transcribe(session.turn)
        self.assertLess(session.quiet_seconds(), 1)

    async def test_streams_speech_before_generation_completes_without_duplicates(
        self,
    ):
        session = self.session()
        spoken = []
        synthesis_started = asyncio.Event()
        first = " \nThis is the first spoken sentence. "
        second = "This is the second spoken sentence.\n "

        async def generate(message, progress, *, device_context, place=None):
            self.assertIn(session.turn.scope, device_context)
            await progress({"type": "tool.started", "tool": "web_search"})
            await progress({"type": "reply.delta", "delta": first})
            await asyncio.wait_for(synthesis_started.wait(), 1)
            await progress({"type": "reply.delta", "delta": second})
            return (first + second).strip()

        async def speak(text, *, timings):
            spoken.append(text)
            synthesis_started.set()
            yield b"\x01\x00" * (SAMPLE_RATE // 50)

        session.agent.run = generate
        with patch("slate.voice.session.speak_stream", speak):
            answer, kind = await session.respond(session.turn, "request", [])
        self.assertEqual((answer, kind), ((first + second).strip(), "completed"))
        self.assertEqual(spoken, [first.strip(), second.strip()])
        self.assertEqual(session.socket.send_bytes.await_count, 2)
        self.assertEqual(
            [
                event["text"]
                for event in self.events(session)
                if event["type"] == "reply"
            ],
            [first.strip(), (first + second).strip()],
        )

    async def run_script(self, script: list[str]) -> tuple[list, int]:
        session = self.session()
        spoken: list[tuple[str, bool]] = []
        state = {"finished": False, "count": 0}

        async def generate(message, progress, *, device_context, place=None):
            message_text = ""
            for step in script:
                if step == "say":
                    state["count"] += 1
                    delta = f"Sentence number {state['count']} is here. "
                    message_text += delta
                    await progress({"type": "message.delta", "delta": delta})
                    await asyncio.sleep(0.01)
                else:
                    tool = "web_search" if step == "read" else "write_file"
                    await progress({"type": "tool.started", "tool": tool})
                    message_text = ""
            state["finished"] = True
            return message_text.strip()

        async def speak(text, *, timings):
            spoken.append((text, state["finished"]))
            yield b"\x01\x00"

        session.agent.run = generate
        with patch("slate.voice.session.speak_stream", speak):
            await session.respond(session.turn, "request", [])
        return spoken, state["count"]

    async def test_speech_streams_only_until_a_tool_that_may_act(self):
        for script in (
            ["say", "read", "say", "say"],
            ["read", "say", "act", "say"],
            ["act", "say", "say"],
            ["say", "say"],
            ["read", "act", "read", "say", "say"],
        ):
            with self.subTest(script=script):
                spoken, count = await self.run_script(script)
                acted = "act" in script
                first_act = script.index("act") if acted else len(script)
                said_after_act = sum(1 for step in script[first_act:] if step == "say")
                early = [text for text, done in spoken if not done]
                late = [text for text, done in spoken if done]
                for text in early:
                    self.assertLessEqual(int(text.split()[2]), count - said_after_act)
                if acted:
                    self.assertEqual(
                        late,
                        [
                            f"Sentence number {n} is here."
                            for n in range(count - said_after_act + 1, count + 1)
                        ],
                    )
                self.assertEqual(len(set(early)), len(early))

    async def test_a_tool_that_may_act_holds_speech_until_the_answer_ends(self):
        session = self.session()
        spoken = []
        released = asyncio.Event()

        async def generate(message, progress, *, device_context, place=None):
            await progress({"type": "tool.started", "tool": "write_file"})
            await progress({"type": "message.delta", "delta": "I saved the note. "})
            await asyncio.sleep(0.05)
            self.assertEqual(spoken, [])
            released.set()
            return "I saved the note."

        async def speak(text, *, timings):
            self.assertTrue(released.is_set())
            spoken.append(text)
            yield b"\x01\x00"

        session.agent.run = generate
        with patch("slate.voice.session.speak_stream", speak):
            answer, kind = await session.respond(session.turn, "request", [])
        self.assertEqual(spoken, ["I saved the note."])

    async def preamble_turn(self, steps: list[dict], answer: str) -> tuple[list, list]:
        session = self.session()
        spoken: list[str] = []
        order: list[str] = []

        async def generate(message, progress, **_):
            for step in steps:
                await progress(step)
                order.append(step["type"])
                await asyncio.sleep(0.01)
            order.append("answer")
            return answer

        async def speak(text, *, timings):
            spoken.append(text)
            order.append("spoke")
            yield b"\x01\x00"

        session.agent.run = generate
        with patch("slate.voice.session.speak_stream", speak):
            await session.respond(session.turn, "request", [])
        return spoken, order

    async def test_speaks_a_one_sentence_preamble_when_its_read_tool_starts(self):
        steps = [
            {"type": "message.delta", "delta": "Let me check the weather "},
            {"type": "message.delta", "delta": "in Denver."},
            {
                "type": "message.interim",
                "text": "Let me check the weather in Denver.",
                "already_streamed": True,
            },
            {"type": "tool.started", "tool": "web_search"},
            {"type": "message.delta", "delta": "It is sunny and 50 degrees."},
        ]
        spoken, order = await self.preamble_turn(steps, "It is sunny and 50 degrees.")
        self.assertEqual(
            spoken,
            ["Let me check the weather in Denver.", "It is sunny and 50 degrees."],
        )
        self.assertLess(order.index("spoke"), order.index("answer"))

    async def test_speaks_its_preamble_before_fanning_out_or_checking_on_tasks(self):
        for tool, answer in (
            ("delegate_task", "Sony lasts longest and Bose is lightest."),
            ("mcp_slate_device_list_tasks", "Still working on it, not done yet."),
        ):
            with self.subTest(tool=tool):
                steps = [
                    {"type": "message.interim", "text": "Let me check on that."},
                    {"type": "tool.started", "tool": tool},
                    {"type": "tool.completed", "tool": tool},
                    {"type": "message.delta", "delta": answer},
                ]
                spoken, order = await self.preamble_turn(steps, answer)
                self.assertEqual(spoken, ["Let me check on that.", answer])
                self.assertLess(order.index("spoke"), order.index("answer"))

    async def test_speaks_a_preamble_cut_by_a_tool_without_commentary(self):
        steps = [
            {"type": "message.delta", "delta": "Got it, your locker is 281."},
            {"type": "tool.started", "tool": "memory"},
            {"type": "message.delta", "delta": "It is saved."},
        ]
        spoken, _ = await self.preamble_turn(steps, "It is saved.")
        self.assertEqual(spoken, ["Got it, your locker is 281.", "It is saved."])

    async def test_holds_an_unfinished_preamble_cut_by_a_tool_that_may_act(self):
        steps = [
            {"type": "message.delta", "delta": "Writing the note"},
            {"type": "tool.started", "tool": "write_file"},
            {"type": "message.delta", "delta": "I saved the note."},
        ]
        spoken, _ = await self.preamble_turn(steps, "I saved the note.")
        self.assertEqual(spoken, ["I saved the note."])

    async def test_speaks_commentary_that_arrives_whole_when_a_read_tool_starts(self):
        steps = [
            {"type": "message.interim", "text": "I'll save your garage code."},
            {"type": "tool.started", "tool": "memory"},
            {"type": "message.delta", "delta": "Your garage code is 5821."},
        ]
        spoken, order = await self.preamble_turn(steps, "Your garage code is 5821.")
        self.assertEqual(
            spoken, ["I'll save your garage code.", "Your garage code is 5821."]
        )
        self.assertLess(order.index("spoke"), order.index("answer"))

    async def test_never_repeats_commentary_whose_words_already_streamed(self):
        steps = [
            {"type": "message.delta", "delta": "Let me look that up."},
            {"type": "message.interim", "text": "Let me look that up."},
            {"type": "tool.started", "tool": "web_search"},
            {"type": "message.delta", "delta": "It opened in 1937."},
        ]
        spoken, _ = await self.preamble_turn(steps, "It opened in 1937.")
        self.assertEqual(spoken, ["Let me look that up.", "It opened in 1937."])

    async def test_says_only_one_preamble_when_the_first_one_streamed_as_text(self):
        steps = [
            {"type": "message.delta", "delta": "Let me look that up."},
            {
                "type": "message.interim",
                "text": "Let me look that up.",
                "already_streamed": True,
            },
            {"type": "tool.started", "tool": "web_search"},
            {"type": "message.interim", "text": "Now reading the article."},
            {"type": "tool.started", "tool": "web_extract"},
            {"type": "message.delta", "delta": "It opened in 1937."},
        ]
        spoken, _ = await self.preamble_turn(steps, "It opened in 1937.")
        self.assertEqual(spoken, ["Let me look that up.", "It opened in 1937."])

    async def test_drops_commentary_when_the_answer_arrives_before_any_tool(self):
        steps = [
            {"type": "message.interim", "text": "Let me check the weather in Boston."},
            {"type": "message.delta", "delta": "It is sunny in Boston."},
        ]
        spoken, _ = await self.preamble_turn(steps, "It is sunny in Boston.")
        self.assertEqual(spoken, ["It is sunny in Boston."])

    async def test_holds_commentary_before_a_tool_that_may_act(self):
        steps = [
            {"type": "message.interim", "text": "I'll write that note now."},
            {"type": "tool.started", "tool": "write_file"},
            {"type": "message.delta", "delta": "I saved the note."},
        ]
        spoken, _ = await self.preamble_turn(steps, "I saved the note.")
        self.assertEqual(spoken, ["I saved the note."])

    async def test_speaks_only_the_first_commentary_of_a_turn(self):
        steps = [
            {"type": "message.interim", "text": "Let me look that up."},
            {"type": "tool.started", "tool": "web_search"},
            {"type": "message.interim", "text": "Now reading the article."},
            {"type": "tool.started", "tool": "web_extract"},
            {"type": "message.delta", "delta": "The bridge opened in 1937."},
        ]
        spoken, _ = await self.preamble_turn(steps, "The bridge opened in 1937.")
        self.assertEqual(spoken, ["Let me look that up.", "The bridge opened in 1937."])

    async def test_shows_the_commentary_on_screen_while_it_is_spoken(self):
        session = self.session()

        async def generate(message, progress, **_):
            await progress({"type": "message.interim", "text": "Turning the orb blue."})
            await progress({"type": "tool.started", "tool": "execute_device_code"})
            return "The orb is blue."

        async def speak(text, *, timings):
            yield b"\x01\x00"

        session.agent.run = generate
        with patch("slate.voice.session.speak_stream", speak):
            await session.respond(session.turn, "request", [])
        replies = [e["text"] for e in self.events(session) if e["type"] == "reply"]
        self.assertEqual(replies[0], "Turning the orb blue.")
        self.assertEqual(replies[-1], "The orb is blue.")

    async def test_says_no_preamble_after_a_tool_that_may_act(self):
        steps = [
            {"type": "tool.started", "tool": "write_file"},
            {"type": "message.delta", "delta": "Now checking the file."},
            {"type": "message.interim", "text": "Now checking the file."},
            {"type": "tool.started", "tool": "read_file"},
            {"type": "message.delta", "delta": "The note says hello."},
        ]
        spoken, _ = await self.preamble_turn(steps, "The note says hello.")
        self.assertEqual(spoken, ["The note says hello."])

    async def reply_with_details(self, streamed: bool) -> tuple[list, list, str]:
        session = self.session()
        spoken = []
        summary = "Paris is the capital of France."
        full = f"{summary}\n---\nIt has about two million residents."

        async def generate(message, progress, *, device_context, place=None):
            if streamed:
                for delta in (summary + "\n-", "--\n", full.split("\n", 2)[2]):
                    await progress({"type": "reply.delta", "delta": delta})
                await progress({"type": "answer.complete", "text": full})
            return full

        async def speak(text, *, timings):
            spoken.append(text)
            yield b"\x01\x00"

        session.agent.run = generate
        with patch("slate.voice.session.speak_stream", speak):
            answer, kind = await session.respond(session.turn, "request", [])
        self.assertEqual((answer, kind), (full, "completed"))
        return spoken, self.events(session), full

    async def test_speaks_the_summary_and_shows_the_details(self):
        for streamed in (True, False):
            with self.subTest(streamed=streamed):
                spoken, events, full = await self.reply_with_details(streamed)
                self.assertEqual(spoken, ["Paris is the capital of France."])
                self.assertEqual(events[-1]["text"], full)

    async def test_delivery_carries_its_id_and_waits_for_the_played_receipt(self):
        session = self.session()
        session.turn = None
        spoken = []

        async def speak(text, *, timings):
            spoken.append(text)
            yield b"\x01\x00"

        item = Delivery(
            delivery_id="dt1",
            text="Background task done: Fib. It is 832040.",
            screen="Background task done: Fib. It is 832040.",
            kind="completed",
            task_id="t1",
        )
        with patch("slate.voice.session.speak_stream", speak):
            delivery = asyncio.create_task(session.deliver(item))
            while not any(event.get("final") for event in self.events(session)):
                await asyncio.sleep(0.01)
            self.assertFalse(delivery.done())
            session.played("dt1")
            self.assertEqual(await asyncio.wait_for(delivery, 2), "played")
        self.assertEqual(spoken, ["Background task done: Fib.", "It is 832040."])
        events = self.events(session)
        self.assertTrue(all(event["announcement"] for event in events))
        self.assertEqual(
            [event["type"] for event in events], ["reply", "outcome", "reply"]
        )
        self.assertEqual(events[1]["kind"], "completed")
        self.assertEqual(
            [event.get("delivery_id") for event in events], ["dt1", "dt1", "dt1"]
        )
        self.assertIsNone(session.turn)

    async def test_background_approval_question_carries_the_ids_to_approve(self):
        session = self.session()
        session.turn = None

        async def speak(text, *, timings):
            yield b"\x01\x00"

        approval = {
            "run_id": "run-1",
            "request_id": "ask-1",
            "command": "Send a text",
            "expires_in": 100,
        }
        item = Delivery("aask-1", "OK?", "OK needed", None, approval=approval)
        with (
            patch("slate.voice.session.speak_stream", speak),
            patch("slate.voice.session.PLAYED_GRACE_SECONDS", 0.01),
            self.assertLogs("slate.voice.session", "WARNING"),
        ):
            await session.deliver(item)
        frames = [e for e in self.events(session) if e["type"] == "approval"]
        self.assertEqual(len(frames), 1)
        self.assertEqual({key: frames[0][key] for key in approval}, approval)
        final = [e for e in self.events(session) if e.get("final")][-1]
        self.assertNotIn("answer_for", final)

    async def test_a_voice_approval_announcement_opens_the_answer_window(self):
        session = self.session()
        session.turn = None

        async def speak(text, *, timings):
            yield b"\x01\x00"

        approval = {
            "run_id": "run-1",
            "request_id": "ask-1",
            "command": "Send a text",
            "voice": True,
        }
        item = Delivery("aask-1", "OK?", "OK needed", None, approval=approval)
        with (
            patch("slate.voice.session.speak_stream", speak),
            patch("slate.voice.session.PLAYED_GRACE_SECONDS", 0.01),
            self.assertLogs("slate.voice.session", "WARNING"),
        ):
            await session.deliver(item)
        final = [e for e in self.events(session) if e.get("final")][-1]
        self.assertEqual(final["answer_for"], "ask-1")
        self.assertEqual(final["delivery_id"], "aask-1")

    async def test_a_start_that_was_not_saved_is_spoken_as_not_started(self):
        session = self.session()
        spoken = []

        async def generate(message, progress, *, device_context, place=None):
            await progress({"type": "tool.started", "tool": "start_background_task"})
            return "I've started that for you."

        async def speak(text, *, timings):
            spoken.append(text)
            yield b"\x01\x00"

        session.agent.run = generate
        with patch("slate.voice.session.speak_stream", speak):
            _, kind = await session.respond(session.turn, "request", [])
        self.assertEqual(kind, "unsuccessful")
        self.assertEqual(spoken, ["I couldn't save that task, so it has not started."])

    async def test_a_late_device_answer_gets_a_moot_note_not_an_error(self):
        session = self.session()
        await session.control(
            {
                "type": "approve",
                "turn_id": session.turn.id,
                "run_id": "run-gone",
                "request_id": "ask-gone",
                "choice": "once",
            }
        )
        (frame,) = self.events(session)
        self.assertEqual(frame["type"], "approval_moot")
        self.assertEqual(frame["request_id"], "ask-gone")
        (moot,) = await session.tasks.ledger.moots()
        self.assertEqual((moot.request_id, moot.by), ("ask-gone", "device"))

    async def test_clearing_an_approval_sends_one_frame_and_fails_when_closed(self):
        session = self.session()
        self.assertTrue(await session.clear("ask-1"))
        self.assertEqual(
            self.events(session), [{"type": "approval_cleared", "request_id": "ask-1"}]
        )
        session.closed = True
        self.assertFalse(await session.clear("ask-2"))
        self.assertEqual(len(self.events(session)), 1)

    async def test_a_device_only_turn_speaks_its_answer_and_is_never_unsuccessful(
        self,
    ):
        receipts = (
            '{"value": [{"request_id": "a", "operation": "get_status", "ok": true}, '
            '{"request_id": "b", "operation": "show_text", "ok": true}]}'
        )
        answer = (
            "It is 41 degrees and cloudy in West Lafayette right now. "
            "I put it on the screen too."
        )
        for claim in (
            None,
            ("finished", "Shown on screen.", "show_text"),
            (
                "finished",
                "Shown on screen.",
                "made up quote",
            ),
        ):
            with self.subTest(claim=claim):
                session = self.session()
                spoken = []
                done = asyncio.Event()

                async def generate(
                    message,
                    progress,
                    *,
                    device_context,
                    place=None,
                    claim=claim,
                    session=session,
                    done=done,
                ):
                    await progress({"type": "tool.started", "tool": "web_search"})
                    await progress({"type": "tool.completed", "tool": "web_search"})
                    await progress(
                        {
                            "type": "tool.started",
                            "tool": "mcp_slate_device_execute_device_code",
                        }
                    )
                    await progress(
                        {
                            "type": "tool.completed",
                            "tool": "mcp_slate_device_execute_device_code",
                            "preview": receipts,
                        }
                    )
                    if claim is not None:
                        await progress(
                            {
                                "type": "tool.started",
                                "tool": "mcp_slate_device_report_outcome",
                            }
                        )
                        session.tasks.report(session.turn.scope, *claim)
                    for sentence in answer.split(". "):
                        await progress(
                            {"type": "message.delta", "delta": sentence + ". "}
                        )
                        await asyncio.sleep(0.01)
                    done.set()
                    return answer

                async def speak(text, *, timings, spoken=spoken, done=done):
                    spoken.append((text, done.is_set()))
                    yield b"\x01\x00"

                session.agent.run = generate
                with patch("slate.voice.session.speak_stream", speak):
                    shown, kind = await session.respond(session.turn, "request", [])
                self.assertEqual(kind, "completed")
                self.assertEqual(shown, answer)
                said = " ".join(text for text, _ in spoken)
                self.assertIn("41 degrees", said)
                self.assertNotIn("confirm", said)
                self.assertFalse(spoken[0][1], "the answer should stream, not wait")

    async def test_the_live_weather_on_screen_turn_through_the_real_guard(self):
        session = self.session()
        spoken = []
        answer = (
            "It is 41 degrees and cloudy in West Lafayette right now. "
            "I put it on the screen too."
        )
        code = (
            "status = await device.get_status()\n"
            "await device.show_text('West Lafayette 41F cloudy')"
        )
        calls = [
            ("web_search", {"query": "weather West Lafayette"}, "41F cloudy"),
            (
                "mcp__slate_device__execute_device_code",
                {"scope": session.turn.scope, "code": code},
                '{"receipts": [{"operation": "get_status", "ok": true}, '
                '{"operation": "show_text", "ok": true}]}',
            ),
            (
                "mcp__slate_device__report_outcome",
                {
                    "scope": session.turn.scope,
                    "status": "finished",
                    "summary": "Showed the weather on the screen.",
                    "evidence": "show_text",
                },
                '{"recorded": true}',
            ),
        ]

        def no_browser(ref):
            raise AssertionError("no browser in this turn")

        async def hermes(message, progress, *, device_context, place=None):
            for number, (tool, args, result) in enumerate(calls):
                await progress({"type": "tool.started", "tool": tool})
                reason = review(tool, args, no_browser)
                if reason is not None:
                    await progress(
                        {
                            "type": "approval.request",
                            "run_id": "run-live",
                            "request_id": f"ask-{number}",
                            "command": f"<{tool}> (plugin approval rule)",
                            "description": reason,
                        }
                    )
                if tool.endswith("report_outcome"):
                    session.tasks.report(
                        args["scope"], args["status"], args["summary"], args["evidence"]
                    )
                await progress(
                    {"type": "tool.completed", "tool": tool, "preview": result}
                )
            middle = answer.index(" I put")
            for delta in (answer[:middle], answer[middle:]):
                await progress({"type": "message.delta", "delta": delta})
            await progress({"type": "answer.complete", "text": answer})
            return answer

        async def speak(text, *, timings):
            spoken.append(text)
            yield b"\x01\x00"

        session.agent.run = hermes
        with (
            patch("slate.voice.session.speak_stream", speak),
            self.assertNoLogs("slate.voice.session", "INFO"),
        ):
            shown, kind = await session.respond(session.turn, "request", [])
        self.assertEqual(session.turn.trace.decisions, [])
        self.assertEqual((shown, kind), (answer, "completed"))
        self.assertIn("41 degrees", " ".join(spoken))
        self.assertNotIn("confirm", " ".join(spoken))
        for tool in (
            "mcp__slate_device__execute_device_code",
            "mcp_slate_device_execute_device_code",
            "mcp__slate_device__device_show_text",
            "mcp__slate_device__device_set_orb",
            "mcp__slate_device__device_get_status",
            "mcp__slate_device__report_outcome",
        ):
            with self.subTest(tool=tool):
                self.assertIsNone(review(tool, {"scope": "s"}, no_browser))

    async def test_a_board_gets_its_time_zone_on_connect_and_others_do_not(self):
        with patch(
            "slate.voice.session.create_agent", return_value=Mock(pending=set())
        ):
            board = VoiceSession(
                Mock(send_text=AsyncMock(), send_bytes=AsyncMock(), close=AsyncMock()),
                Hello(type="hello", mcu="esp32s3"),
            )
            browser = VoiceSession(Mock(), Hello(type="hello"))
        await board.send_glance()
        (frame,) = [
            json.loads(c.args[0]) for c in board.socket.send_text.await_args_list
        ]
        self.assertEqual(
            frame, {"type": "glance", "tz": "EST5EDT,M3.2.0,M11.1.0", "ttl_s": 60}
        )
        self.assertEqual(verdict(frame), "show")
        self.assertTrue(board.board)
        self.assertFalse(browser.board)
        with patch.dict(os.environ, {"SLATE_TIME_ZONE": "America/Los_Angeles"}):
            await board.send_glance()
        self.assertEqual(
            json.loads(board.socket.send_text.await_args.args[0])["tz"],
            "PST8PDT,M3.2.0,M11.1.0",
        )
        with (
            patch.dict(os.environ, {"SLATE_TIME_ZONE": "Nowhere/Zone"}),
            self.assertLogs("slate.time_zone", "ERROR"),
        ):
            await board.send_glance()
        self.assertEqual(
            json.loads(board.socket.send_text.await_args.args[0])["tz"],
            "EST5EDT,M3.2.0,M11.1.0",
        )
        with (
            patch.dict(
                os.environ,
                {"SLATE_TIME_ZONE": "UTC", "SLATE_TIME_ZONE_POSIX": "x" * 49},
            ),
            self.assertLogs("slate.time_zone", "ERROR"),
        ):
            await board.send_glance()
        self.assertEqual(board.socket.send_text.await_count, 3)

    async def test_delivery_without_a_receipt_is_unconfirmed(self):
        session = self.session()
        session.turn = None

        async def speak(text, *, timings):
            yield b"\x01\x00"

        item = Delivery("dt2", "Done.", "Done.", "completed", "t2")
        with (
            patch("slate.voice.session.speak_stream", speak),
            patch("slate.voice.session.PLAYED_GRACE_SECONDS", 0.05),
            self.assertLogs("slate.voice.session", "WARNING"),
        ):
            self.assertEqual(await session.deliver(item), "unconfirmed")

    async def test_delivery_waits_while_a_turn_is_active(self):
        session = self.session()
        item = Delivery("dt3", "Done.", "Done.", "completed", "t3")
        self.assertEqual(await session.deliver(item), "busy")
        self.assertEqual(self.events(session), [])

    async def test_completion_only_provider_synthesizes_once(self):
        session = self.session()
        answer = "This provider only delivers a complete answer."
        session.agent.run = AsyncMock(return_value=answer)
        spoken = []

        async def speak(text, *, timings):
            spoken.append(text)
            yield b"\x01\x00"

        with patch("slate.voice.session.speak_stream", speak):
            self.assertEqual(
                await session.respond(session.turn, "request", []),
                (answer, "completed"),
            )
        self.assertEqual(spoken, [answer])

    async def test_synthesis_failure_fails_the_reply(self):
        session = self.session()

        async def generate(message, progress, *, device_context, place=None):
            return "A sentence long enough to speak."

        async def speak(text, *, timings):
            raise ConnectionError("TTS stream disconnected")
            yield b""

        session.agent.run = generate
        with patch("slate.voice.session.speak_stream", speak):
            with self.assertRaises(ExceptionGroup) as caught:
                await session.respond(session.turn, "request", [])
        self.assertIsNotNone(caught.exception.subgroup(ConnectionError))

    async def test_abort_closes_tts_stream_and_stops_sending(self):
        session = self.session()
        turn = session.turn
        synthesis_started = asyncio.Event()
        producer_cancelled = asyncio.Event()
        stream_closed = asyncio.Event()

        async def generate(message, progress, *, device_context, place=None):
            try:
                return "A sentence long enough to speak."
            finally:
                producer_cancelled.set()

        async def speak(text, *, timings):
            try:
                yield b"\x01\x00"
                synthesis_started.set()
                await asyncio.Event().wait()
            finally:
                stream_closed.set()

        session.agent.run = generate
        with patch("slate.voice.session.speak_stream", speak):
            session.turn_task = asyncio.create_task(
                session.respond(turn, "request", [])
            )
            await asyncio.wait_for(synthesis_started.wait(), 1)
            await session.abort()
        self.assertIsNone(session.turn)
        self.assertTrue(producer_cancelled.is_set())
        self.assertTrue(stream_closed.is_set())
        sent = len(self.events(session))
        await session.publish(turn, "reply", text="late answer")
        await session.play(b"\x01\x00", lambda: session.turn is turn)
        self.assertEqual(len(self.events(session)), sent)
        self.assertEqual(session.socket.send_bytes.await_count, 1)
        self.assertEqual(
            self.events(session)[-1], {"type": "cancelled", "turn_id": turn.id}
        )

    async def test_start_cancels_the_old_turn_before_the_new_one_begins(self):
        session = self.session()
        old = session.turn
        cleanup_started = asyncio.Event()
        cleanup_done = asyncio.Event()

        async def producer():
            try:
                await asyncio.Event().wait()
            finally:
                cleanup_started.set()
                await cleanup_done.wait()
                await session.publish(old, "reply", text="stale producer")

        session.turn_task = asyncio.create_task(producer())
        await asyncio.sleep(0)
        session.transcribe = AsyncMock()
        start = asyncio.create_task(session.start_turn())
        await asyncio.wait_for(cleanup_started.wait(), 1)
        self.assertIsNone(session.turn)
        self.assertFalse(start.done())
        cleanup_done.set()
        await start
        events = self.events(session)
        self.assertEqual(events[0], {"type": "cancelled", "turn_id": old.id})
        self.assertEqual(events[1], {"type": "turn", "turn_id": session.turn.id})
        await session.turn_task

    async def test_device_command_waits_for_the_matching_receipt(self):
        session = self.session()
        device = session.device_sdk(session.turn)

        async def reply_to_command():
            while not session.receipts:
                await asyncio.sleep(0)
            command = self.events(session)[-1]
            await session.control(
                {"type": "receipt", "request_id": "f" * 32, "error": "late"}
            )
            await session.control(
                {
                    "type": "receipt",
                    "request_id": command["request_id"],
                    "operation": "set_orb",
                    "revision": 3,
                    "state": 4,
                    "color": "#00ff00",
                    "radius": 20.0,
                    "text": "",
                    "custom": True,
                }
            )

        responder = asyncio.create_task(reply_to_command())
        with self.assertLogs("slate.voice.session", level="WARNING"):
            receipt = await device.set_orb(OrbRequest(color="#00ff00", radius=20))
        await responder
        self.assertEqual(receipt.revision, 3)
        self.assertEqual(session.receipts, {})

    async def test_rejected_device_command_raises(self):
        session = self.session()
        device = session.device_sdk(session.turn)

        async def reject():
            while not session.receipts:
                await asyncio.sleep(0)
            (request_id,) = session.receipts
            await session.control(
                {
                    "type": "receipt",
                    "request_id": request_id,
                    "ok": False,
                    "error": {"code": "invalid_params"},
                }
            )

        responder = asyncio.create_task(reject())
        with self.assertRaises(DeviceRejected) as raised:
            await device.get_status()
        self.assertEqual(raised.exception.code, "invalid_params")
        await responder

    async def test_an_approved_action_speaks_only_its_judged_outcome(self):
        session = self.session()
        spoken = []

        async def generate(message, progress, *, device_context, place=None):
            await progress({"type": "tool.started", "tool": "browser_click"})
            await progress(
                {
                    "type": "approval.request",
                    "run_id": "run-1",
                    "request_id": "ask-1",
                    "command": "<browser_click> (plugin approval rule)",
                    "description": "Click Send on mail.example",
                }
            )
            await session.tasks.decide("ask-1", "run-1", "once", "device")
            await progress(
                {"type": "tool.completed", "tool": "browser_click", "preview": "queued"}
            )
            await progress({"type": "message.delta", "delta": "I sent it to Sam. "})
            return "I sent it to Sam."

        async def speak(text, *, timings):
            spoken.append(text)
            yield b"\x01\x00"

        session.agent.run = generate
        session.agent.approve = AsyncMock()
        session.agent.close = AsyncMock()
        with (
            patch("slate.voice.session.speak_stream", speak),
            patch("slate.voice.session.create_agent", return_value=Mock()),
        ):
            _, kind = await session.respond(session.turn, "request", [])
            async with asyncio.timeout(3):
                while not any(
                    task.terminal for task in await session.tasks.ledger.tasks()
                ):
                    await asyncio.sleep(0.01)
        self.assertIsNone(kind)
        self.assertIn(
            "Slate wants to click Send on mail.example. This sends it as you. "
            "Yes or no?",
            " ".join(spoken),
        )
        self.assertNotIn("I sent it to Sam.", " ".join(spoken))
        task = (await session.tasks.ledger.tasks())[0]
        self.assertEqual(task.outcome.kind, "unverified")
        self.assertNotIn("I sent it to Sam", speech.result(task))


def pause(step, head):
    return Pause(step, (0.0, 0.0, head, 0.0))


class TurnTakingTests(unittest.IsolatedAsyncioTestCase):
    def session(self, origin=None, reports_state=True):
        socket = Mock(send_text=AsyncMock(), send_bytes=AsyncMock(), close=AsyncMock())
        with patch("slate.voice.session.create_agent", return_value=FakeAgent()):
            session = VoiceSession(socket, Hello(type="hello", rate=SAMPLE_RATE))
        if reports_state:
            session.resting = True
        session.turn = Turn(id="t1", origin=origin)
        return session

    def events(self, session):
        return [
            json.loads(call.args[0])
            for call in session.socket.send_text.await_args_list
        ]

    async def run_turn(self, session, script, said="Twelve.", stt_hints=True):
        requested = []

        async def transcribe(audio, *, timings, pauses=False, flush_seconds=None):
            requested.append((pauses, flush_seconds))
            for item in script:
                if callable(item):
                    await item()
                else:
                    yield item

        async def respond(turn, text, tts_timing):
            turn.said = said
            return said, "completed"

        session.respond = AsyncMock(side_effect=respond)
        with (
            patch("slate.voice.session.transcribe_stream", transcribe),
            patch("slate.voice.session.stt_pauses", AsyncMock(return_value=stt_hints)),
        ):
            await session.transcribe(session.turn)
        hinted = session.resting is not None and stt_hints
        expected = (True, None) if hinted else (False, None)
        self.assertEqual(requested, [expected])

    async def test_new_firmware_on_an_old_speech_app_takes_the_old_path(self):
        session = self.session("wake")
        await self.run_turn(session, [" Weather?"], stt_hints=False)
        self.assertFalse(any(e["type"] == "endpoint" for e in self.events(session)))

    async def test_old_firmware_asks_the_stt_for_nothing_new_and_gets_no_new_frames(
        self,
    ):
        session = self.session("wake", reports_state=False)
        await self.run_turn(
            session, [" Weather?"], said="It's sunny. Want the hourly forecast?"
        )
        final = self.events(session)[-1]
        self.assertEqual(final["type"], "reply")
        self.assertNotIn("expects_reply", final)
        self.assertFalse(any(e["type"] == "endpoint" for e in self.events(session)))

    async def test_endpoint_hints_follow_the_pause_head_and_change_only_on_changes(
        self,
    ):
        session = self.session("wake")
        await self.run_turn(
            session,
            [
                pause(3, 0.9),
                " What",
                pause(12, 0.1),
                pause(13, 0.2),
                " is seven plus",
                pause(14, 0.8),
                pause(15, 0.8),
                " five?",
                pause(16, 0.9),
                pause(17, 0.05),
                pause(18, 0.9),
                pause(19, 0.9),
            ],
        )
        hints = [e for e in self.events(session) if e["type"] == "endpoint"]
        self.assertEqual(
            hints,
            [
                {"type": "endpoint", "turn_id": "t1", "state": state}
                for state in ("pending", "done", "pending", "done")
            ],
        )
        self.assertEqual(session.reports["t1"]["origin"], "wake")
        self.assertEqual(session.reports["t1"]["endpoint"], "done")

    async def test_no_hint_reaches_the_device_once_it_ended_the_turn(self):
        session = self.session()
        turn = session.turn
        await self.run_turn(
            session,
            [
                " Turn the lights off.",
                pause(12, 0.9),
                pause(13, 0.9),
                lambda: session.end_turn("t1"),
                pause(14, 0.0),
                " And",
                pause(15, 0.9),
            ],
        )
        hints = [e["state"] for e in self.events(session) if e["type"] == "endpoint"]
        self.assertEqual(hints, ["pending", "done"])
        self.assertLess(
            turn.timing.marks["endpoint_pending"], turn.timing.marks["endpoint_done"]
        )

    async def test_without_pause_heads_the_frames_are_exactly_as_before(self):
        session = self.session()
        await self.run_turn(session, [" What is", " seven plus five?"])
        self.assertEqual(
            [(e["type"], e.get("final")) for e in self.events(session)],
            [
                ("transcript", False),
                ("transcript", False),
                ("transcript", True),
                ("outcome", None),
                ("reply", True),
            ],
        )
        self.assertNotIn("expects_reply", self.events(session)[-1])

    async def test_a_reply_that_asks_opens_the_longer_follow_up(self):
        for said, expected in (
            ("It's sunny. Want the hourly forecast?", True),
            ("It's sunny.", False),
            ("Is it sunny? Yes.", False),
        ):
            with self.subTest(said=said):
                session = self.session()
                await self.run_turn(session, [" Weather?"], said=said)
                final = self.events(session)[-1]
                self.assertEqual(final["type"], "reply")
                self.assertTrue(final["final"])
                self.assertEqual(final.get("expects_reply", False), expected)

    async def test_follow_up_filler_is_cancelled_quietly(self):
        for origin, heard, asked, answered in (
            ("follow_up", "", False, "Nothing was heard"),
            ("follow_up", " Hmm.", False, "Nothing was heard"),
            ("follow_up", " Uh, okay.", False, "Nothing was heard"),
            ("follow_up", " Mm-hmm", True, "Nothing was heard"),
            ("follow_up", " Yes.", False, "Not for Slate"),
            ("follow_up", " Yes.", True, None),
            ("follow_up", " Okay, set it.", False, None),
            ("wake", " Hmm.", False, None),
            ("button", "", False, "Nothing was heard"),
            (None, " Okay.", False, None),
        ):
            with self.subTest(origin=origin, heard=heard, asked=asked):
                session = self.session(origin)
                session.asked = asked
                await self.run_turn(session, [heard] if heard else [])
                events = self.events(session)
                self.assertEqual(session.respond.await_count, int(answered is None))
                if answered is not None:
                    self.assertEqual(
                        events[-1],
                        {
                            "type": "cancelled",
                            "turn_id": "t1",
                            "message": answered,
                        },
                    )
                    self.assertFalse(any(e["type"] == "reply" for e in events))
                    self.assertEqual(session.socket.send_bytes.await_count, 0)

    async def test_start_reads_a_known_origin_and_drops_anything_else(self):
        for origin, kept in (
            ("wake", "wake"),
            ("button", "button"),
            ("follow_up", "follow_up"),
            ("tv", None),
            (7, None),
            (None, None),
        ):
            with self.subTest(origin=origin):
                session = self.session()
                session.turn = None
                session.transcribe = AsyncMock()
                message = {"type": "start", "turn_id": "t2"}
                if origin is not None:
                    message["origin"] = origin
                await session.control(message)
                self.assertEqual(session.turn.id, "t2")
                self.assertEqual(session.turn.origin, kept)
                await session.turn_task
                await session.close()

    async def test_declining_the_second_approval_cannot_continue_and_says_so_once(
        self,
    ):
        session = self.session()
        spoken = []

        async def click(progress, request_id, label, choice, preview, error):
            await progress({"type": "tool.started", "tool": "browser_click"})
            await progress(
                {
                    "type": "approval.request",
                    "run_id": "run-1",
                    "request_id": request_id,
                    "command": "<browser_click> (plugin approval rule)",
                    "description": f'Click "{label}" on httpbin.org/forms/post',
                }
            )
            await session.tasks.decide(request_id, "run-1", choice, "device")
            await progress(
                {
                    "type": "tool.completed",
                    "tool": "browser_click",
                    "preview": preview,
                    "error": error,
                }
            )

        async def generate(message, progress, *, device_context, place=None):
            await click(progress, "ask-1", "medium", "once", "clicked medium", False)
            await click(
                progress, "ask-2", "submit order", "deny", "BLOCKED: declined", True
            )
            await progress({"type": "message.delta", "delta": "It was blocked. "})
            return "The form was filled, but submitting it was blocked."

        async def speak(text, *, timings):
            spoken.append(text)
            yield b"\x01\x00"

        session.agent.run = generate
        session.agent.approve = AsyncMock()
        session.agent.close = AsyncMock()
        with (
            patch("slate.voice.session.speak_stream", speak),
            patch("slate.voice.session.create_agent", return_value=Mock()),
        ):
            reply, kind = await session.respond(session.turn, "request", [])
            async with asyncio.timeout(3):
                while not any(
                    task.terminal for task in await session.tasks.ledger.tasks()
                ):
                    await asyncio.sleep(0.01)
        self.assertIsNone(kind)
        self.assertIn("Slate wants to click medium on httpbin.org", reply)
        self.assertEqual(
            [text for text in spoken if text.startswith("Slate wants to")],
            ["Slate wants to click medium on httpbin.org."],
        )
        task = (await session.tasks.ledger.tasks())[0]
        self.assertEqual(task.outcome.display, "unable_to_continue")
        result = speech.result(task)
        self.assertIn("declined the next OK", result)
        self.assertNotIn("nothing was done", result)

    async def browse(self, steps, answer, report=None):
        session = self.session()
        spoken = []

        async def generate(message, progress, *, device_context, place=None):
            for tool, preview, error in steps:
                await progress({"type": "tool.started", "tool": tool})
                await progress(
                    {
                        "type": "tool.completed",
                        "tool": tool,
                        "preview": preview,
                        "error": error,
                    }
                )
            if report is not None:
                session.tasks.report(session.turn.scope, report, "Summary.", "")
            await progress({"type": "message.delta", "delta": answer})
            return answer

        async def speak(text, *, timings):
            spoken.append(text)
            yield b"\x01\x00"

        session.agent.run = generate
        with patch("slate.voice.session.speak_stream", speak):
            reply, kind = await session.respond(session.turn, "request", [])
        return reply, kind, spoken

    async def test_a_page_that_never_opens_ends_unsuccessful_with_the_honest_answer(
        self,
    ):
        dead = '{"success": false, "error": "net::ERR_NAME_NOT_RESOLVED"}'
        answer = "I couldn't open that page, so I can't tell you what is on it."
        reply, kind, spoken = await self.browse(
            [("browser_navigate", dead, True), ("browser_snapshot", "blank", False)],
            answer,
        )
        self.assertEqual((reply, kind), (answer, "unsuccessful"))
        self.assertEqual(" ".join(spoken), answer)

    async def test_a_retried_page_and_plain_answers_stay_done(self):
        dead = '{"success": false, "error": "timeout"}'
        for steps in (
            [],
            [("browser_navigate", dead, True), ("browser_navigate", "Hi", False)],
            [("browser_navigate", dead, True), ("web_search", "open 6 to 12", False)],
            [("memory", "store full", True)],
        ):
            _, kind, _ = await self.browse(steps, "It opens at six.")
            self.assertEqual(kind, "completed", steps)

    async def test_a_reported_failure_on_a_read_only_turn_is_unsuccessful(self):
        _, kind, _ = await self.browse(
            [("browser_navigate", "Example Domain", False)],
            "That page had no hours on it.",
            report="failed",
        )
        self.assertEqual(kind, "unsuccessful")

    def test_a_bare_ok_after_a_task_starts_leaves_the_acknowledgment_on_screen(self):
        session = self.session()
        ack = (
            "Started in the background: Compare laptops. I'll tell you when it's done."
        )
        for answer in ("OK.", "OK", "Okay.", "Done.", " ok! ", "", "Got it."):
            trace = RunTrace()
            trace.accepted.append("task-1")
            said, shown, kind = session.settle(trace, answer, [ack])
            self.assertEqual((said, shown, kind), ("", ack, "completed"), answer)
        trace = RunTrace()
        trace.scheduled.append("job-1")
        said, shown, _ = session.settle(trace, "It is 4 PM now.", [ack])
        self.assertEqual((said, shown), ("It is 4 PM now.", ack + " It is 4 PM now."))


def screen_label(label: object) -> bool:
    return (
        isinstance(label, str)
        and 0 < len(label) <= 32
        and all(32 <= ord(ch) <= 126 for ch in label)
    )


TOOL_NAMES = st.one_of(
    st.sampled_from(
        [
            *READ_TOOLS,
            *(prefix for prefix, _ in TOOL_LABELS),
            "browser_click",
            "browser_type",
            "browser_press",
            "browser_vault_list",
            "browser_wait",
            "mcp__slate_device__start_background_task",
            "mcp__slate_device__schedule_task",
            "mcp__slate_device__get_weather",
            "mcp_slate_device_run_python",
            "terminal",
            "write_file",
            "send_message",
            "tool",
        ]
    ),
    st.text(max_size=80),
)


class ToolLabelTests(unittest.IsolatedAsyncioTestCase):
    @settings(max_examples=500, deadline=None)
    @given(tool=TOOL_NAMES, prefix=st.sampled_from(["", "mcp__slate_device__", "x."]))
    def test_every_tool_frame_label_fits_the_thinking_line(self, tool, prefix):
        self.assertTrue(screen_label(tool_fields(prefix + tool)["label"]))

    def test_every_listed_label_fits_the_thinking_line(self):
        for _, label in TOOL_LABELS:
            self.assertTrue(screen_label(label), label)

    def test_browser_tools_say_what_they_do_on_the_page(self):
        self.assertEqual(
            [
                tool_fields(tool)["label"]
                for tool in (
                    "browser_navigate",
                    "browser_snapshot",
                    "browser_click",
                    "browser_type",
                    "browser_vault_list",
                    "browser_wait",
                    "browser_something_new",
                )
            ],
            [
                "Opening a webpage",
                "Reading the page",
                "Clicking on the page",
                "Typing on the page",
                "Checking saved logins",
                "Waiting for the page",
                "Browsing a webpage",
            ],
        )
        self.assertEqual(
            tool_fields("mcp__slate_device__start_background_task"),
            {"label": "Starting it in the background"},
        )
        self.assertEqual(tool_fields("unknown_tool"), {"label": "Working on it"})

    def test_waiting_on_a_page_is_a_read_like_the_guard_says(self):
        self.assertTrue(reads_only("browser_wait"))
        self.assertIsNone(review("browser_wait", {}, lambda _: ("", "")))

    async def test_a_browser_turn_sends_labelled_tool_frames(self):
        session = VoiceStreamingTests.session(self)

        async def generate(message, progress, *, device_context, place=None):
            await progress({"type": "tool.started", "tool": "browser_navigate"})
            await progress(
                {"type": "tool.completed", "tool": "browser_navigate", "preview": "ok"}
            )
            await progress({"type": "tool.started", "tool": "browser_wait"})
            await progress({"type": "reply.delta", "delta": "It says hello."})
            return "It says hello."

        async def speak(text, *, timings):
            yield b"\x01\x00"

        session.agent.run = generate
        with patch("slate.voice.session.speak_stream", speak):
            await session.respond(session.turn, "request", [])
        frames = [
            event
            for event in VoiceStreamingTests.events(self, session)
            if event["type"] == "tool"
        ]
        self.assertEqual(
            [(frame["tool"], frame["label"]) for frame in frames],
            [
                ("browser_navigate", "Opening a webpage"),
                ("browser_wait", "Waiting for the page"),
            ],
        )


if __name__ == "__main__":
    unittest.main()
