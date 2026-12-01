import asyncio
import hashlib
import json
import os
import secrets
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from slate.access.devices import DeviceError, Devices
from slate.app import WebApp, app
from slate.tasks.store import MemoryStore
from starlette.applications import Starlette
from starlette.websockets import WebSocketDisconnect

BENCH = "bench-token-for-tests"
CHANGE = {"X-Slate-Request": "1"}
HELLO = json.dumps({"type": "hello", "rate": 16000})


def setUpModule():
    backends = patch("slate.voice.session.speech_backends", return_value={})
    backends.start()
    unittest.addModuleCleanup(backends.stop)


def verifier(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def hardware() -> str:
    return secrets.token_hex(6)


class Clock:
    def __init__(self) -> None:
        self.now = 2_000_000.0

    def __call__(self) -> float:
        return self.now


class FakeAgent:
    timings: dict = {}
    last_run: dict = {}

    async def run(self, message, progress, *, device_context, place=None):
        return "Hello."

    async def close(self):
        pass


@contextmanager
def service(base_url: str = "https://slate.test"):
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
        TestClient(app, base_url=base_url) as client,
    ):
        yield client


def signed_in(client: TestClient) -> None:
    invite = asyncio.run(client.app.state.devices.invite())
    response = client.post(
        "/api/owner/session", json={"invite": invite}, headers=CHANGE
    )
    assert response.status_code == 204, response.text


class ClaimRegistryTests(unittest.IsolatedAsyncioTestCase):
    async def test_claim_single_use_and_hashed(self):
        clock = Clock()
        store = MemoryStore()
        registry = Devices(store, clock=clock)
        claim_id, code, expires_at = await registry.create_claim(seconds=600)
        self.assertEqual(expires_at, clock.now + 600)
        for key, value in await store.items(""):
            self.assertNotIn(code, key)
            self.assertNotIn(code, json.dumps(value))
        status = await registry.claim_status(claim_id)
        self.assertEqual(status["status"], "pending")

        token = secrets.token_urlsafe(32)
        hw = hardware()
        result = await registry.redeem_claim(code, verifier(token), hw, "Slate-1A2B")
        self.assertEqual(result["status"], "claimed")
        device_id = result["device_id"]
        self.assertIsNotNone(await registry.authenticate(token))

        after = await registry.claim_status(claim_id)
        self.assertEqual(after["status"], "claimed")
        self.assertEqual(after["device_id"], device_id)

        with self.assertRaises(DeviceError) as replay:
            await registry.redeem_claim(
                code, verifier(secrets.token_urlsafe(32)), hardware(), "Slate-9999"
            )
        self.assertEqual(replay.exception.status, 410)

    async def test_claim_expiry_and_cancel(self):
        clock = Clock()
        registry = Devices(MemoryStore(), clock=clock)
        claim_id, code, _ = await registry.create_claim(seconds=600)
        clock.now += 601
        self.assertEqual((await registry.claim_status(claim_id))["status"], "expired")
        with self.assertRaises(DeviceError) as expired:
            await registry.redeem_claim(
                code, verifier(secrets.token_urlsafe(32)), hardware(), "Slate-0001"
            )
        self.assertEqual(expired.exception.status, 410)

        cancelled_id, cancelled_code, _ = await registry.create_claim(seconds=600)
        await registry.cancel_claim(cancelled_id)
        self.assertEqual(
            (await registry.claim_status(cancelled_id))["status"], "cancelled"
        )
        with self.assertRaises(DeviceError) as cancelled:
            await registry.redeem_claim(
                cancelled_code,
                verifier(secrets.token_urlsafe(32)),
                hardware(),
                "Slate-0002",
            )
        self.assertEqual(cancelled.exception.status, 410)

    async def test_relink_needs_owner_confirmation(self):
        clock = Clock()
        registry = Devices(MemoryStore(), clock=clock)
        hw = hardware()
        first_token = secrets.token_urlsafe(32)
        first_id = await registry.register(verifier(first_token), hw, "Slate-ABCD")

        claim_id, code, _ = await registry.create_claim(seconds=600)
        second_token = secrets.token_urlsafe(32)
        redeem = await registry.redeem_claim(
            code, verifier(second_token), hw, "Slate-ABCD"
        )
        self.assertEqual(redeem["status"], "needs_replace")
        self.assertIsNotNone(await registry.authenticate(first_token))
        self.assertIsNone(await registry.authenticate(second_token))

        pending = await registry.claim_status(claim_id)
        self.assertEqual(pending["status"], "needs_replace")
        self.assertEqual(pending["hardware_id"], hw)
        self.assertNotIn("verifier", pending)

        confirmed_id = await registry.confirm_claim(claim_id)
        self.assertEqual(confirmed_id, first_id)
        self.assertIsNone(await registry.authenticate(first_token))
        self.assertIsNotNone(await registry.authenticate(second_token))


class ClaimRoutesTests(unittest.TestCase):
    def test_owner_creates_device_redeems_and_socket_connects(self):
        with service() as client:
            self.assertEqual(
                client.post("/api/devices/claims", headers=CHANGE).status_code, 401
            )
            signed_in(client)
            created = client.post("/api/devices/claims", headers=CHANGE)
            self.assertEqual(created.status_code, 200, created.text)
            payload = created.json()
            self.assertEqual(payload["origin"], "https://slate.test")
            self.assertEqual(payload["bundle"], f"https://slate.test#{payload['code']}")

            polled = client.get(f"/api/devices/claims/{payload['id']}")
            self.assertEqual(polled.status_code, 200)
            self.assertEqual(polled.json()["status"], "pending")

            token = secrets.token_urlsafe(32)
            hw = hardware()
            device_client = TestClient(app, base_url="https://slate.test")
            redeem = device_client.post(
                "/api/devices/claim",
                json={
                    "code": payload["code"],
                    "verifier": verifier(token),
                    "hardware_id": hw,
                    "name": "Slate-4F12",
                },
            )
            self.assertEqual(redeem.status_code, 200, redeem.text)
            device_id = redeem.json()["device_id"]

            after = client.get(f"/api/devices/claims/{payload['id']}").json()
            self.assertEqual(after["status"], "claimed")
            self.assertEqual(after["device"]["id"], device_id)
            self.assertFalse(after["device"]["online"])

            with client.websocket_connect(
                "/api/device/socket", headers={"Authorization": f"Bearer {token}"}
            ) as socket:
                socket.send_text(HELLO)
                live = client.get(f"/api/devices/claims/{payload['id']}").json()
                self.assertTrue(live["device"]["online"])

    def test_claim_relink_confirm_route_and_cancel_route(self):
        with service() as client:
            signed_in(client)
            hw = hardware()
            first = secrets.token_urlsafe(32)
            client.post(
                "/api/devices",
                json={
                    "verifier": verifier(first),
                    "hardware_id": hw,
                    "name": "Slate-1",
                },
                headers=CHANGE,
            )

            claim = client.post("/api/devices/claims", headers=CHANGE).json()
            second = secrets.token_urlsafe(32)
            redeem = client.post(
                "/api/devices/claim",
                json={
                    "code": claim["code"],
                    "verifier": verifier(second),
                    "hardware_id": hw,
                    "name": "Slate-1",
                },
            )
            self.assertEqual(redeem.status_code, 202, redeem.text)
            self.assertEqual(redeem.json()["status"], "needs_replace")

            with client.websocket_connect(
                "/api/device/socket", headers={"Authorization": f"Bearer {first}"}
            ) as socket:
                socket.send_text(HELLO)
                confirmed = client.post(
                    f"/api/devices/claims/{claim['id']}/confirm", headers=CHANGE
                )
                self.assertEqual(json.loads(socket.receive_text()), {"type": "revoked"})
                with self.assertRaises(WebSocketDisconnect) as closed:
                    socket.receive_text()
            self.assertEqual(
                (closed.exception.code, closed.exception.reason),
                (4401, "Linked again"),
            )
            self.assertEqual(confirmed.status_code, 200, confirmed.text)
            self.assertEqual(confirmed.json()["hardware_id"], hw)

            extra = client.post("/api/devices/claims", headers=CHANGE).json()
            deleted = client.delete(
                f"/api/devices/claims/{extra['id']}", headers=CHANGE
            )
            self.assertEqual(deleted.status_code, 204)
            self.assertEqual(
                client.get(f"/api/devices/claims/{extra['id']}").json()["status"],
                "cancelled",
            )

    def test_pwa_headers_and_http_cookie(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "assets").mkdir()
            (root / "index.html").write_text("<!doctype html>")
            (root / "sw.js").write_text("self.addEventListener('fetch', () => {})")
            (root / "manifest.webmanifest").write_text('{"name":"Slate"}')
            (root / "assets/index-abc.js").write_text("1")
            site = Starlette()
            site.mount("/", WebApp(directory=root, html=True))
            with TestClient(site) as client:
                sw = client.get("/sw.js")
                self.assertIn("no-store", sw.headers["cache-control"])
                self.assertEqual(sw.headers["service-worker-allowed"], "/")
                manifest = client.get("/manifest.webmanifest")
                self.assertIn(
                    "application/manifest+json", manifest.headers["content-type"]
                )
                self.assertEqual(manifest.headers["cache-control"], "no-cache")

        with service(base_url="http://127.0.0.1:8000") as client:
            invite = asyncio.run(client.app.state.devices.invite())
            response = client.post(
                "/api/owner/session", json={"invite": invite}, headers=CHANGE
            )
            self.assertEqual(response.status_code, 204)
            self.assertNotIn("Secure", response.headers.get("set-cookie", ""))
