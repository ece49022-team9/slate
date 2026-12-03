import asyncio
import hashlib
import json
import os
import secrets
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from fastapi.testclient import TestClient
from slate.app import app
from slate.tasks.judge import RunTrace
from slate.tasks.service import Scope
from slate.voice.turn import Turn
from starlette.websockets import WebSocketDisconnect

BENCH = "bench-token-session-binding"
CHANGE = {"X-Slate-Request": "1"}
HELLO = json.dumps({"type": "hello", "rate": 16000})


def setUpModule():
    backends = patch("slate.voice.session.speech_backends", return_value={})
    backends.start()
    unittest.addModuleCleanup(backends.stop)


def verifier(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class FakeAgent:
    timings: dict = {}
    last_run: dict = {}

    async def run(self, message, progress, *, device_context, place=None):
        return "Hello."

    async def close(self):
        pass


async def fake_transcribe(chunks, **_kwargs):
    async for _ in chunks:
        pass
    if False:
        yield ""


@contextmanager
def service():
    with (
        patch.dict(
            os.environ,
            {
                "SLATE_DEVICE_TOKEN": BENCH,
                "SLATE_DEVICES": "memory",
                "SLATE_PUBLIC_URL": "",
            },
        ),
        patch("slate.voice.session.create_agent", return_value=FakeAgent()),
        patch("slate.voice.session.transcribe_stream", side_effect=fake_transcribe),
        TestClient(app, base_url="https://slate.test") as client,
    ):
        client.app.state.voice.weather = None
        yield client


def register_device(client: TestClient, name: str = "Slate-Bind") -> tuple[str, str]:
    invite = asyncio.run(client.app.state.devices.invite())
    signed = client.post("/api/owner/session", json={"invite": invite}, headers=CHANGE)
    assert signed.status_code == 204, signed.text
    token = secrets.token_urlsafe(32)
    created = client.post(
        "/api/devices",
        json={
            "verifier": verifier(token),
            "hardware_id": secrets.token_hex(6),
            "name": name,
            "replace": False,
        },
        headers=CHANGE,
    )
    assert created.status_code == 200, created.text
    client.cookies.clear()
    return token, created.json()["id"]


class SessionBindingTests(unittest.TestCase):
    def test_http_device_routes_validate_device_id_and_session_id(self):
        with service() as client:
            token_a, device_a = register_device(client, "Slate-A")
            token_b, device_b = register_device(client, "Slate-B")
            auth_a = {"Authorization": f"Bearer {token_a}"}
            auth_b = {"Authorization": f"Bearer {token_b}"}

            self.assertEqual(
                client.get("/api/voice/engines", headers=auth_a).status_code, 200
            )
            self.assertEqual(
                client.get(
                    "/api/voice/engines",
                    headers={**auth_a, "X-Slate-Device-Id": device_a},
                ).status_code,
                200,
            )
            self.assertEqual(
                client.get(
                    "/api/voice/engines",
                    headers={**auth_a, "X-Slate-Device-Id": device_b},
                ).status_code,
                403,
            )
            self.assertEqual(
                client.get(
                    f"/api/voice/engines?device_id={device_b}",
                    headers=auth_a,
                ).status_code,
                403,
            )
            self.assertEqual(
                client.get(
                    "/api/voice/engines",
                    headers={**auth_a, "X-Slate-Session-Id": "no-active-session"},
                ).status_code,
                403,
            )

            with client.websocket_connect("/api/device/socket", headers=auth_a) as ws:
                ws.send_text(HELLO)
                ws.send_text(
                    json.dumps(
                        {"type": "device_state", "resting": True, "muted": False}
                    )
                )
                session = client.app.state.voice.current
                self.assertIsNotNone(session)
                session_id = session.id

                matched = {
                    **auth_a,
                    "X-Slate-Device-Id": device_a,
                    "X-Slate-Session-Id": session_id,
                }
                self.assertEqual(
                    client.get("/api/voice/engines", headers=matched).status_code, 200
                )
                self.assertEqual(
                    client.get("/api/voice/reports", headers=matched).status_code, 200
                )
                self.assertEqual(
                    client.get("/api/tasks", headers=matched).status_code, 200
                )
                self.assertEqual(
                    client.get("/api/warm", headers=matched).status_code, 200
                )
                self.assertEqual(
                    client.get(
                        f"/api/voice/reports?device_id={device_a}&session_id={session_id}",
                        headers=auth_a,
                    ).status_code,
                    200,
                )

                for bad_headers in (
                    {
                        **auth_a,
                        "X-Slate-Device-Id": device_b,
                        "X-Slate-Session-Id": session_id,
                    },
                    {
                        **auth_a,
                        "X-Slate-Device-Id": device_a,
                        "X-Slate-Session-Id": "wrong-session",
                    },
                    {**auth_a, "X-Slate-Device-Id": ""},
                    {**auth_a, "X-Slate-Session-Id": ""},
                    {
                        **auth_b,
                        "X-Slate-Device-Id": device_a,
                        "X-Slate-Session-Id": session_id,
                    },
                ):
                    with self.subTest(bad_headers=bad_headers):
                        self.assertEqual(
                            client.get(
                                "/api/voice/reports", headers=bad_headers
                            ).status_code,
                            403,
                        )
                        self.assertEqual(
                            client.get("/api/tasks", headers=bad_headers).status_code,
                            403,
                        )

                self.assertEqual(
                    client.get(
                        f"/api/voice/reports?device_id={device_b}",
                        headers={**auth_a, "X-Slate-Device-Id": device_a},
                    ).status_code,
                    403,
                )

    def test_websocket_handshake_and_hello_reject_mismatched_identity_or_session(self):
        with service() as client:
            token_a, device_a = register_device(client, "Slate-A")
            _, device_b = register_device(client, "Slate-B")
            auth_a = {"Authorization": f"Bearer {token_a}"}

            with self.assertRaises(WebSocketDisconnect) as ctx:
                with client.websocket_connect(
                    "/api/device/socket",
                    headers={**auth_a, "X-Slate-Device-Id": device_b},
                ) as ws:
                    ws.receive_text()
            self.assertEqual(ctx.exception.code, 4403)

            with self.assertRaises(WebSocketDisconnect) as ctx:
                with client.websocket_connect(
                    "/api/device/socket?session_id=forged-session",
                    headers=auth_a,
                ) as ws:
                    ws.receive_text()
            self.assertEqual(ctx.exception.code, 4403)

            with client.websocket_connect("/api/device/socket", headers=auth_a) as ws:
                ws.send_text(
                    json.dumps({"type": "hello", "rate": 16000, "device_id": device_b})
                )
                error = json.loads(ws.receive_text())
                self.assertEqual(error["type"], "error")
                self.assertEqual(error["code"], "identity_mismatch")
                with self.assertRaises(WebSocketDisconnect) as ctx:
                    ws.receive_text()
                self.assertEqual(ctx.exception.code, 4403)

            with client.websocket_connect("/api/device/socket", headers=auth_a) as ws:
                ws.send_text(
                    json.dumps(
                        {"type": "hello", "rate": 16000, "session_id": "forged-session"}
                    )
                )
                error = json.loads(ws.receive_text())
                self.assertEqual(error["type"], "error")
                self.assertEqual(error["code"], "session_mismatch")
                with self.assertRaises(WebSocketDisconnect) as ctx:
                    ws.receive_text()
                self.assertEqual(ctx.exception.code, 4403)

            with client.websocket_connect(
                "/api/device/socket",
                headers={**auth_a, "X-Slate-Device-Id": device_a},
            ) as ws:
                ws.send_text(
                    json.dumps({"type": "hello", "rate": 16000, "device_id": device_a})
                )
                ws.send_text(json.dumps({"type": "start", "turn_id": "t-ok-hello"}))
                reply = json.loads(ws.receive_text())
                self.assertEqual(reply, {"type": "turn", "turn_id": "t-ok-hello"})

    def test_websocket_frames_reject_mismatched_device_id_or_session_id(self):
        with service() as client:
            token_a, device_a = register_device(client, "Slate-A")
            _, device_b = register_device(client, "Slate-B")
            auth_a = {"Authorization": f"Bearer {token_a}"}

            with client.websocket_connect("/api/device/socket", headers=auth_a) as ws:
                ws.send_text(HELLO)
                ws.send_text(json.dumps({"type": "start", "turn_id": "t-init"}))
                first = json.loads(ws.receive_text())
                self.assertEqual(first, {"type": "turn", "turn_id": "t-init"})
                session = client.app.state.voice.current
                self.assertIsNotNone(session)
                session_id = session.id

                ws.send_text(
                    json.dumps(
                        {
                            "type": "start",
                            "turn_id": "t-bad-dev",
                            "device_id": device_b,
                            "session_id": session_id,
                        }
                    )
                )
                err = json.loads(ws.receive_text())
                self.assertEqual(err["type"], "error")
                self.assertEqual(err["code"], "identity_mismatch")
                self.assertEqual(err["turn_id"], "t-bad-dev")
                self.assertEqual(session.turn.id, "t-init")

                ws.send_text(
                    json.dumps(
                        {
                            "type": "start",
                            "turn_id": "t-bad-sess",
                            "device_id": device_a,
                            "session_id": "wrong-session",
                        }
                    )
                )
                err = json.loads(ws.receive_text())
                self.assertEqual(err["type"], "error")
                self.assertEqual(err["code"], "session_mismatch")
                self.assertEqual(err["turn_id"], "t-bad-sess")
                self.assertEqual(session.turn.id, "t-init")

                ws.send_text(
                    json.dumps(
                        {
                            "type": "device_state",
                            "resting": True,
                            "muted": True,
                            "device_id": 12345,
                        }
                    )
                )
                err = json.loads(ws.receive_text())
                self.assertEqual(err["code"], "identity_mismatch")
                self.assertIsNone(session.resting)

                ws.send_text(
                    json.dumps(
                        {
                            "type": "device_state",
                            "resting": True,
                            "muted": False,
                            "device_id": device_a,
                            "session_id": session_id,
                        }
                    )
                )
                ws.send_text(
                    json.dumps(
                        {
                            "type": "start",
                            "turn_id": "t-matched",
                            "device_id": device_a,
                            "session_id": session_id,
                        }
                    )
                )
                seen = []
                for _ in range(4):
                    frame = json.loads(ws.receive_text())
                    seen.append(frame)
                    if frame.get("type") == "turn":
                        break
                self.assertIn({"type": "turn", "turn_id": "t-matched"}, seen)
                self.assertTrue(session.resting)

    def test_scoped_device_and_task_endpoints_reject_mismatched_binding(self):
        with service() as client:
            token_a, device_a = register_device(client, "Slate-A")
            _, device_b = register_device(client, "Slate-B")
            auth_a = {"Authorization": f"Bearer {token_a}"}

            with client.websocket_connect("/api/device/socket", headers=auth_a) as ws:
                ws.send_text(HELLO)
                ws.send_text(
                    json.dumps(
                        {"type": "device_state", "resting": True, "muted": False}
                    )
                )
                session = client.app.state.voice.current
                self.assertIsNotNone(session)
                turn = Turn(id="turn-scoped")
                session.turn = turn
                client.app.state.tasks.open_scope(
                    turn.scope,
                    Scope(
                        kind="turn",
                        trace=RunTrace(),
                        turn_id=turn.id,
                        device_id=device_a,
                        session_id=session.id,
                    ),
                )
                scope_auth = {"Authorization": f"Bearer {turn.scope}"}

                self.assertEqual(
                    client.get(
                        "/api/device/status",
                        headers={**scope_auth, "X-Slate-Device-Id": device_b},
                    ).status_code,
                    403,
                )
                self.assertEqual(
                    client.get(
                        "/api/device/status",
                        headers={**scope_auth, "X-Slate-Session-Id": "wrong-session"},
                    ).status_code,
                    403,
                )
                self.assertEqual(
                    client.get(
                        "/api/tasks/status",
                        headers={**scope_auth, "X-Slate-Device-Id": device_b},
                    ).status_code,
                    403,
                )
                self.assertEqual(
                    client.get(
                        "/api/tasks/status",
                        headers={**scope_auth, "X-Slate-Session-Id": "wrong-session"},
                    ).status_code,
                    403,
                )
                self.assertEqual(
                    client.get(
                        "/api/tasks/status",
                        headers={
                            **scope_auth,
                            "X-Slate-Device-Id": device_a,
                            "X-Slate-Session-Id": session.id,
                        },
                    ).status_code,
                    200,
                )
                self.assertEqual(
                    client.get("/api/tasks/status", headers=scope_auth).status_code,
                    200,
                )
                self.assertEqual(
                    client.post(
                        "/api/outcome",
                        json={
                            "status": "finished",
                            "summary": "Done.",
                            "evidence": "",
                        },
                        headers={**scope_auth, "X-Slate-Device-Id": device_b},
                    ).status_code,
                    403,
                )
                self.assertEqual(
                    client.post(
                        "/api/outcome",
                        json={
                            "status": "finished",
                            "summary": "Done.",
                            "evidence": "",
                        },
                        headers={
                            **scope_auth,
                            "X-Slate-Device-Id": device_a,
                            "X-Slate-Session-Id": session.id,
                        },
                    ).status_code,
                    200,
                )
