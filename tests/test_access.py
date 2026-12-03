import asyncio
import hashlib
import json
import os
import secrets
import tempfile
import time
import unittest
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
from slate.access.devices import DeviceError, Devices
from slate.app import WebApp, app
from slate.tasks.judge import RunTrace
from slate.tasks.store import FileStore, MemoryStore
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
        self.now = 1_000_000.0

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
        TestClient(app, base_url="https://slate.test") as client,
    ):
        client.app.state.voice.weather = None
        yield client


def signed_in(client: TestClient) -> None:
    invite = asyncio.run(client.app.state.devices.invite())
    response = client.post(
        "/api/owner/session", json={"invite": invite}, headers=CHANGE
    )
    assert response.status_code == 204, response.text


def link(
    client: TestClient, hardware_id: str | None = None, replace: bool = False
) -> tuple[str, dict]:
    token = secrets.token_urlsafe(32)
    response = client.post(
        "/api/devices",
        json={
            "verifier": verifier(token),
            "hardware_id": hardware_id or hardware(),
            "name": "Slate-A42F",
            "replace": replace,
        },
        headers=CHANGE,
    )
    assert response.status_code == 200, response.text
    return token, response.json()


class OwnerTests(unittest.TestCase):
    def test_setup_link_signs_in_once_with_a_strict_http_only_cookie(self):
        with service() as client:
            self.assertFalse(client.get("/api/owner").json()["signed_in"])
            invite = asyncio.run(client.app.state.devices.invite())
            response = client.post(
                "/api/owner/session", json={"invite": invite}, headers=CHANGE
            )
            self.assertEqual(response.status_code, 204)
            cookie = response.headers["set-cookie"].lower()
            for part in ("httponly", "secure", "samesite=strict", "path=/api"):
                self.assertIn(part, cookie)
            self.assertTrue(client.get("/api/owner").json()["signed_in"])
            again = client.post(
                "/api/owner/session", json={"invite": invite}, headers=CHANGE
            )
            self.assertEqual(again.status_code, 410)

    def test_every_refused_setup_link_says_so_in_one_plain_sentence(self):
        with service() as client:
            invite = asyncio.run(client.app.state.devices.invite())
            client.post("/api/owner/session", json={"invite": invite}, headers=CHANGE)
            client.cookies.clear()
            for sent, status in (
                (invite, 410),
                ("", 400),
                ("x" * 300, 400),
                (secrets.token_urlsafe(32), 404),
            ):
                with self.subTest(sent=sent[:8], status=status):
                    response = client.post(
                        "/api/owner/session", json={"invite": sent}, headers=CHANGE
                    )
                    self.assertEqual(response.status_code, status)
                    detail = response.json()["detail"]
                    self.assertIsInstance(detail, str)
                    self.assertTrue(detail.startswith("That setup link "), detail)
                    self.assertEqual(detail.count("That setup link"), 1)

    def test_expired_and_unknown_setup_links_are_refused(self):
        clock = Clock()
        devices = Devices(MemoryStore(), clock)
        invite = asyncio.run(devices.invite())
        clock.now += 3601
        with self.assertRaises(DeviceError) as caught:
            asyncio.run(devices.sign_in(invite))
        self.assertEqual(caught.exception.status, 410)
        with self.assertRaises(DeviceError) as caught:
            asyncio.run(devices.sign_in(secrets.token_urlsafe(32)))
        self.assertEqual(caught.exception.status, 404)

    def test_owner_routes_need_the_cookie_and_changes_need_the_request_header(self):
        with service() as client:
            self.assertEqual(client.get("/api/devices").status_code, 401)
            signed_in(client)
            self.assertEqual(client.get("/api/devices").status_code, 200)
            body = {"verifier": "0" * 64, "hardware_id": "0" * 12, "name": "Slate"}
            self.assertEqual(client.post("/api/devices", json=body).status_code, 403)
            client.delete("/api/owner/session")
            self.assertEqual(client.get("/api/devices").status_code, 401)

    def test_service_origin_follows_the_request_or_the_configured_url(self):
        with service() as client:
            signed_in(client)
            self.assertEqual(
                client.get("/api/service").json(), {"origin": "https://slate.test"}
            )
            with patch.dict(os.environ, {"SLATE_PUBLIC_URL": "https://example.run/"}):
                self.assertEqual(
                    client.get("/api/service").json(), {"origin": "https://example.run"}
                )


class DeviceLinkTests(unittest.TestCase):
    def test_a_linked_token_opens_the_device_socket_and_marks_it_online(self):
        with service() as client:
            signed_in(client)
            token, device = link(client)
            self.assertFalse(device["online"])
            with client.websocket_connect(
                "/api/device/socket", headers={"Authorization": f"Bearer {token}"}
            ) as socket:
                socket.send_text(HELLO)
                found = client.get(f"/api/devices/{device['id']}").json()
                self.assertTrue(found["online"])
                self.assertIsNotNone(found["last_seen_at"])
                listed = client.get("/api/devices").json()
                self.assertEqual([entry["id"] for entry in listed], [device["id"]])
                self.assertTrue(listed[0]["online"])

    def test_a_slate_that_disconnects_is_last_seen_when_it_dropped(self):
        with service() as client:
            signed_in(client)
            token, device = link(client)
            devices = client.app.state.devices
            with client.websocket_connect(
                "/api/device/socket", headers={"Authorization": f"Bearer {token}"}
            ) as socket:
                socket.send_text(HELLO)
                connected = client.get(f"/api/devices/{device['id']}").json()
                self.assertTrue(connected["online"])
                dropped = time.time() + 3600
                devices.clock = lambda: dropped
            for _ in range(100):
                found = client.get(f"/api/devices/{device['id']}").json()
                if not found["online"] and found["last_seen_at"] == dropped:
                    break
                time.sleep(0.02)
            self.assertFalse(found["online"])
            self.assertEqual(found["last_seen_at"], dropped)
            self.assertLess(connected["last_seen_at"], found["last_seen_at"])

    def test_registering_the_same_hash_twice_is_one_device(self):
        with service() as client:
            signed_in(client)
            token = secrets.token_urlsafe(32)
            body = {
                "verifier": verifier(token),
                "hardware_id": hardware(),
                "name": "Slate-A42F",
            }
            first = client.post("/api/devices", json=body, headers=CHANGE).json()
            second = client.post("/api/devices", json=body, headers=CHANGE).json()
            self.assertEqual(first["id"], second["id"])
            self.assertEqual(len(client.get("/api/devices").json()), 1)

    def test_linking_again_keeps_the_device_and_kills_the_old_token(self):
        with service() as client:
            signed_in(client)
            hardware_id = hardware()
            old, first = link(client, hardware_id)
            refused = client.post(
                "/api/devices",
                json={
                    "verifier": verifier("intruder"),
                    "hardware_id": hardware_id,
                    "name": "Slate-A42F",
                },
                headers=CHANGE,
            )
            self.assertEqual(refused.status_code, 409)
            self.assertEqual(refused.json()["detail"], "already_linked")
            with client.websocket_connect(
                "/api/device/socket", headers={"Authorization": f"Bearer {old}"}
            ) as socket:
                socket.send_text(HELLO)
                new, second = link(client, hardware_id, replace=True)
                self.assertEqual(json.loads(socket.receive_text()), {"type": "revoked"})
                with self.assertRaises(WebSocketDisconnect) as closed:
                    socket.receive_text()
                self.assertEqual(
                    (closed.exception.code, closed.exception.reason),
                    (4401, "Linked again"),
                )
            self.assertEqual(first["id"], second["id"])
            with client.websocket_connect(
                "/api/device/socket", headers={"Authorization": f"Bearer {old}"}
            ) as stale:
                self.assertEqual(json.loads(stale.receive_text()), {"type": "revoked"})
                with self.assertRaises(WebSocketDisconnect) as caught:
                    stale.receive_text()
            self.assertEqual(caught.exception.code, 4401)
            with client.websocket_connect(
                "/api/device/socket", headers={"Authorization": f"Bearer {new}"}
            ) as socket:
                socket.send_text(HELLO)

    def test_repeating_a_relink_never_closes_the_session_on_the_new_token(self):
        with service() as client:
            signed_in(client)
            hardware_id = hardware()
            link(client, hardware_id)
            new = secrets.token_urlsafe(32)
            relink = {
                "verifier": verifier(new),
                "hardware_id": hardware_id,
                "name": "Slate-A42F",
                "replace": True,
            }
            first = client.post("/api/devices", json=relink, headers=CHANGE)
            self.assertEqual(first.status_code, 200, first.text)
            with client.websocket_connect(
                "/api/device/socket", headers={"Authorization": f"Bearer {new}"}
            ) as socket:
                socket.send_text(HELLO)
                again = client.post("/api/devices", json=relink, headers=CHANGE)
                self.assertEqual(again.status_code, 200, again.text)
                self.assertEqual(again.json()["id"], first.json()["id"])
                self.assertTrue(again.json()["online"])
                socket.send_text(json.dumps({"type": "approve"}))
                self.assertEqual(json.loads(socket.receive_text())["type"], "error")

    def test_a_device_removed_before_its_hello_is_told_and_closed(self):
        with service() as client:
            signed_in(client)
            token, device = link(client)
            with client.websocket_connect(
                "/api/device/socket", headers={"Authorization": f"Bearer {token}"}
            ) as socket:
                removed = client.delete(f"/api/devices/{device['id']}", headers=CHANGE)
                self.assertEqual(removed.status_code, 204)
                socket.send_text(HELLO)
                self.assertEqual(json.loads(socket.receive_text()), {"type": "revoked"})
                with self.assertRaises(WebSocketDisconnect) as caught:
                    socket.receive_text()
            self.assertEqual(
                (caught.exception.code, caught.exception.reason),
                (4401, "Device removed"),
            )

    def test_forgetting_a_device_tells_it_closes_it_and_refuses_it_after(self):
        with service() as client:
            signed_in(client)
            token, device = link(client)
            auth = {"Authorization": f"Bearer {token}"}
            with client.websocket_connect("/api/device/socket", headers=auth) as socket:
                socket.send_text(HELLO)
                response = client.delete(f"/api/devices/{device['id']}", headers=CHANGE)
                self.assertEqual(response.status_code, 204)
                self.assertEqual(json.loads(socket.receive_text()), {"type": "revoked"})
                with self.assertRaises(WebSocketDisconnect) as caught:
                    socket.receive_text()
                self.assertEqual(caught.exception.code, 4401)
            self.assertEqual(client.get("/api/devices").json(), [])
            with client.websocket_connect("/api/device/socket", headers=auth) as late:
                self.assertEqual(json.loads(late.receive_text()), {"type": "revoked"})
                with self.assertRaises(WebSocketDisconnect) as caught:
                    late.receive_text()
            self.assertEqual(caught.exception.code, 4401)
            relinked = client.post(
                "/api/devices",
                json={
                    "verifier": verifier(token),
                    "hardware_id": device["hardware_id"],
                    "name": "Slate-A42F",
                },
                headers=CHANGE,
            )
            self.assertEqual(relinked.status_code, 409)
            _, fresh = link(client, device["hardware_id"])
            self.assertNotEqual(fresh["id"], device["id"])

    def test_change_wifi_asks_an_online_device_to_open_setup(self):
        with service() as client:
            signed_in(client)
            token, device = link(client)
            path = f"/api/devices/{device['id']}/setup"
            self.assertEqual(client.post(path, headers=CHANGE).status_code, 409)
            with client.websocket_connect(
                "/api/device/socket", headers={"Authorization": f"Bearer {token}"}
            ) as socket:
                socket.send_text(HELLO)
                self.assertEqual(client.post(path, headers=CHANGE).status_code, 202)
                self.assertEqual(json.loads(socket.receive_text()), {"type": "setup"})

    def test_first_turn_reports_what_slate_heard_and_said(self):
        with service() as client:
            signed_in(client)
            token, device = link(client)
            path = f"/api/devices/{device['id']}/turn"
            self.assertEqual(client.get(path).json(), {"online": False})
            with client.websocket_connect(
                "/api/device/socket", headers={"Authorization": f"Bearer {token}"}
            ) as socket:
                socket.send_text(HELLO)
                self.assertEqual(client.get(path).json(), {"online": True})
                session = client.app.state.voice.current
                session.remember("t1", {"transcript": "Hi there", "reply": "Hello."})
                self.assertEqual(
                    client.get(path).json(),
                    {
                        "online": True,
                        "turn_id": "t1",
                        "transcript": "Hi there",
                        "reply": "Hello.",
                    },
                )
            after = client.get(path).json()
            self.assertEqual(after["online"], False)
            self.assertEqual(after["transcript"], "Hi there")

    def test_rename_and_bad_input(self):
        with service() as client:
            signed_in(client)
            _, device = link(client)
            renamed = client.patch(
                f"/api/devices/{device['id']}",
                json={"name": "Kitchen"},
                headers=CHANGE,
            )
            self.assertEqual(renamed.json()["name"], "Kitchen")
            for body in (
                {"verifier": "g" * 64, "hardware_id": "0" * 12, "name": "Slate"},
                {"verifier": "0" * 64, "hardware_id": "Z" * 12, "name": "Slate"},
                {"verifier": "0" * 64, "hardware_id": "0" * 12, "name": "\x01"},
            ):
                with self.subTest(body=body):
                    response = client.post("/api/devices", json=body, headers=CHANGE)
                    self.assertEqual(response.status_code, 400)
            self.assertEqual(client.get("/api/devices/nothing").status_code, 404)


class SessionTests(unittest.TestCase):
    def test_owner_sessions_expire_on_the_server(self):
        clock = Clock()
        devices = Devices(MemoryStore(), clock)
        session = asyncio.run(devices.sign_in(asyncio.run(devices.invite())))
        self.assertTrue(asyncio.run(devices.owner(session)))
        clock.now += 181 * 86400
        self.assertFalse(asyncio.run(devices.owner(session)))


class ApprovalAuthTests(unittest.TestCase):
    def test_only_the_owner_operator_or_connected_slate_can_approve_or_read_tasks(
        self,
    ):
        with service() as client:
            signed_in(client)
            other, _ = link(client)
            current, _ = link(client)
            self.assertEqual(client.get("/api/tasks").status_code, 200)
            client.cookies.clear()
            with client.websocket_connect(
                "/api/device/socket", headers={"Authorization": f"Bearer {current}"}
            ) as socket:
                socket.send_text(HELLO)
                for token, status in ((other, 403), (BENCH, 200), (current, 200)):
                    with self.subTest(token=token[:6]):
                        found = client.get(
                            "/api/tasks", headers={"Authorization": f"Bearer {token}"}
                        )
                        self.assertEqual(found.status_code, status)
                decided = client.post(
                    "/api/approvals/nothing",
                    json={"run_id": "r", "choice": "once"},
                    headers={"Authorization": f"Bearer {other}"},
                )
                self.assertEqual(decided.status_code, 403)


class ApprovingAgent:
    def __init__(self) -> None:
        self.run_id = "run-web"
        self.approvals: list[tuple[str, str, str]] = []

    async def approve(self, run_id, request_id, choice):
        self.approvals.append((run_id, request_id, choice))


def open_approval(client: TestClient, request_id: str, agent: ApprovingAgent) -> None:
    tasks = client.app.state.tasks
    event = {
        "type": "approval.request",
        "run_id": agent.run_id,
        "request_id": request_id,
        "command": "Send an email to Maria",
    }
    client.portal.call(tasks.requested, event, agent, RunTrace(), None, None, "t1")


class OwnerApprovalTests(unittest.TestCase):
    def test_reading_and_answering_needs_the_owner_cookie_and_the_request_header(
        self,
    ):
        with service() as client:
            self.assertEqual(client.get("/api/owner/approvals").status_code, 401)
            choice = {"run_id": "run-web", "choice": "once"}
            refused = client.post(
                "/api/owner/approvals/q1", json=choice, headers=CHANGE
            )
            self.assertEqual(refused.status_code, 401)
            signed_in(client)
            agent = ApprovingAgent()
            open_approval(client, "q1", agent)
            unguarded = client.post("/api/owner/approvals/q1", json=choice)
            self.assertEqual(unguarded.status_code, 403)
            self.assertEqual(agent.approvals, [])

    def test_the_owner_sees_pending_approvals_and_approves_once(self):
        with service() as client:
            signed_in(client)
            agent = ApprovingAgent()
            seen: list[dict] = []
            client.app.state.events.publish = seen.append
            open_approval(client, "q1", agent)
            self.assertIn({"type": "approvals"}, seen)
            listed = client.get("/api/owner/approvals").json()["approvals"]
            self.assertEqual(
                [
                    (item["request_id"], item["run_id"], item["command"])
                    for item in listed
                ],
                [("q1", "run-web", "Send an email to Maria")],
            )
            seen.clear()
            approved = client.post(
                "/api/owner/approvals/q1",
                json={"run_id": "run-web", "choice": "once"},
                headers=CHANGE,
            )
            self.assertEqual(approved.status_code, 200, approved.text)
            self.assertEqual(approved.json(), {"request_id": "q1", "state": "approved"})
            self.assertEqual(agent.approvals, [("run-web", "q1", "once")])
            self.assertIn({"type": "approvals"}, seen)
            self.assertEqual(
                client.get("/api/owner/approvals").json(), {"approvals": []}
            )
            ledger = client.portal.call(client.app.state.tasks.ledger.approval, "q1")
            self.assertEqual(ledger.decided_by, "web")

    def test_the_owner_declines_and_a_second_answer_is_moot(self):
        with service() as client:
            signed_in(client)
            agent = ApprovingAgent()
            open_approval(client, "q2", agent)
            denied = client.post(
                "/api/owner/approvals/q2",
                json={"run_id": "run-web", "choice": "deny"},
                headers=CHANGE,
            )
            self.assertEqual(denied.json(), {"request_id": "q2", "state": "denied"})
            again = client.post(
                "/api/owner/approvals/q2",
                json={"run_id": "run-web", "choice": "once"},
                headers=CHANGE,
            )
            self.assertEqual(again.status_code, 409)
            self.assertIn("already declined", again.json()["detail"])
            self.assertEqual(agent.approvals, [("run-web", "q2", "deny")])

    def test_a_background_task_approval_carries_the_task_title(self):
        with service() as client:
            signed_in(client)
            tasks = client.app.state.tasks
            task = client.portal.call(
                partial(
                    tasks.ledger.accept,
                    title="Email Maria the notes",
                    request="send it",
                    read_only=False,
                )
            )
            agent = ApprovingAgent()
            event = {
                "type": "approval.request",
                "run_id": agent.run_id,
                "request_id": "q5",
                "command": "Send an email to Maria",
            }
            client.portal.call(
                tasks.requested, event, agent, RunTrace(), None, task.id, None
            )
            listed = client.get("/api/owner/approvals").json()["approvals"]
            self.assertEqual(listed[0]["title"], "Email Maria the notes")
            self.assertEqual(listed[0]["task_id"], task.id)

    def test_a_wrong_run_or_unknown_request_is_moot_and_never_acts(self):
        with service() as client:
            signed_in(client)
            agent = ApprovingAgent()
            open_approval(client, "q3", agent)
            for request_id, run_id in (("q3", "other-run"), ("nothing", "run-web")):
                with self.subTest(request_id=request_id):
                    found = client.post(
                        f"/api/owner/approvals/{request_id}",
                        json={"run_id": run_id, "choice": "once"},
                        headers=CHANGE,
                    )
                    self.assertEqual(found.status_code, 409)
                    self.assertIsInstance(found.json()["detail"], str)
            self.assertEqual(agent.approvals, [])
            listed = client.get("/api/owner/approvals").json()["approvals"]
            self.assertEqual([item["request_id"] for item in listed], ["q3"])

    def test_a_web_answer_clears_the_question_on_the_connected_slate(self):
        with service() as client:
            signed_in(client)
            token, _ = link(client)
            agent = ApprovingAgent()
            with client.websocket_connect(
                "/api/device/socket", headers={"Authorization": f"Bearer {token}"}
            ) as socket:
                socket.send_text(HELLO)
                open_approval(client, "q4", agent)
                client.post(
                    "/api/owner/approvals/q4",
                    json={"run_id": "run-web", "choice": "once"},
                    headers=CHANGE,
                )
                for _ in range(20):
                    frame = json.loads(socket.receive_text())
                    if frame.get("type") == "approval_cleared":
                        break
                self.assertEqual(
                    frame, {"type": "approval_cleared", "request_id": "q4"}
                )


class SocketAuthTests(unittest.TestCase):
    def test_bench_token_still_opens_the_socket_and_owner_cookie_needs_same_origin(
        self,
    ):
        with service() as client:
            with client.websocket_connect(
                "/api/device/socket", headers={"Authorization": f"Bearer {BENCH}"}
            ) as socket:
                socket.send_text(HELLO)
            signed_in(client)
            with client.websocket_connect(
                "wss://slate.test/api/device/socket",
                headers={"Origin": "https://slate.test"},
            ) as socket:
                socket.send_text(HELLO)
            with client.websocket_connect(
                "wss://slate.test/api/device/socket",
                headers={"Origin": "https://evil.test"},
            ) as socket:
                with self.assertRaises(WebSocketDisconnect) as caught:
                    socket.receive_text()
            self.assertEqual(caught.exception.code, 4403)
            self.assertEqual(caught.exception.reason, "Missing device token")

    def test_engines_accept_device_tokens_and_refuse_strangers(self):
        with service() as client:
            signed_in(client)
            token, _ = link(client)
            client.cookies.clear()
            ok = client.get(
                "/api/voice/engines", headers={"Authorization": f"Bearer {token}"}
            )
            self.assertEqual(ok.status_code, 200)
            refused = client.get(
                "/api/voice/engines", headers={"Authorization": "Bearer nope"}
            )
            self.assertEqual(refused.status_code, 401)


class PersistenceTests(unittest.TestCase):
    def test_links_survive_a_restart_on_the_volume_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "devices.json"
            token = secrets.token_urlsafe(32)
            first = Devices(FileStore(path))
            device_id = asyncio.run(
                first.register(verifier(token), "a1b2c3d4e5f6", "S")
            )
            second = Devices(FileStore(path))
            found = asyncio.run(second.authenticate(token))
            self.assertEqual(found.device_id, device_id)
            asyncio.run(second.revoke(device_id))
            self.assertIsNone(asyncio.run(Devices(FileStore(path)).authenticate(token)))


class LinkMachine(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.devices = Devices(MemoryStore())
        self.tokens: dict[str, str] = {}
        self.current: dict[str, str] = {}
        self.forgotten: set[str] = set()
        self.ids: dict[str, str] = {}

    @rule(hardware_id=st.sampled_from(["a" * 12, "b" * 12, "c" * 12]))
    def link(self, hardware_id: str) -> None:
        token = secrets.token_urlsafe(32)
        device_id = asyncio.run(
            self.devices.register(verifier(token), hardware_id, "Slate", replace=True)
        )
        if hardware_id in self.ids and hardware_id not in self.forgotten:
            assert device_id == self.ids[hardware_id]
        self.ids[hardware_id] = device_id
        self.forgotten.discard(hardware_id)
        self.tokens[token] = hardware_id
        self.current[hardware_id] = token

    @rule(hardware_id=st.sampled_from(["a" * 12, "b" * 12, "c" * 12]))
    def forget(self, hardware_id: str) -> None:
        if hardware_id not in self.ids or hardware_id in self.forgotten:
            return
        asyncio.run(self.devices.revoke(self.ids[hardware_id]))
        self.forgotten.add(hardware_id)

    @rule(data=st.data())
    def replay(self, data) -> None:
        if not self.tokens:
            return
        token = data.draw(st.sampled_from(sorted(self.tokens)))
        hardware_id = self.tokens[token]
        result = (
            asyncio.run(self.devices.register(verifier(token), hardware_id, "Slate"))
            if self.current.get(hardware_id) == token
            and hardware_id not in self.forgotten
            else None
        )
        if result is not None:
            assert result == self.ids[hardware_id]

    @invariant()
    def only_the_latest_live_token_opens_a_socket(self) -> None:
        for token, hardware_id in self.tokens.items():
            found = asyncio.run(self.devices.authenticate(token))
            live = (
                self.current[hardware_id] == token and hardware_id not in self.forgotten
            )
            assert (found is not None) == live, (token, hardware_id)
            if live:
                assert found.device_id == self.ids[hardware_id]
        listed = asyncio.run(self.devices.list())
        assert sorted(entry["id"] for entry in listed) == sorted(
            self.ids[h] for h in self.ids if h not in self.forgotten
        )


LinkMachine.TestCase.settings = settings(max_examples=60, stateful_step_count=25)
TestLinks = LinkMachine.TestCase


class OperatorTests(unittest.TestCase):
    def test_operator_key_mints_a_setup_link_that_signs_in(self):
        with (
            patch.dict(os.environ, {"SLATE_OWNER_KEY": "operator-key"}),
            service() as client,
        ):
            self.assertEqual(client.post("/api/owner/invites").status_code, 401)
            refused = client.post(
                "/api/owner/invites", headers={"Authorization": "Bearer wrong"}
            )
            self.assertEqual(refused.status_code, 401)
            link = client.post(
                "/api/owner/invites", headers={"Authorization": "Bearer operator-key"}
            ).json()["link"]
            self.assertTrue(link.startswith("https://slate.test/#invite="))
            invite = link.split("#invite=", 1)[1]
            response = client.post(
                "/api/owner/session", json={"invite": invite}, headers=CHANGE
            )
            self.assertEqual(response.status_code, 204)


class WebAppTests(unittest.TestCase):
    def test_pages_revalidate_and_hashed_assets_cache_for_a_year(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "assets").mkdir()
            (root / "index.html").write_text("<!doctype html>")
            (root / "assets/index-abc.js").write_text("1")
            site = Starlette()
            site.mount("/", WebApp(directory=root, html=True))
            with TestClient(site) as client:
                page = client.get("/")
                self.assertEqual(page.headers["cache-control"], "no-cache")
                asset = client.get("/assets/index-abc.js")
                self.assertIn("immutable", asset.headers["cache-control"])


class PasswordAccountTests(unittest.TestCase):
    def test_unauthenticated_account_management_and_missing_csrf_header_are_rejected(
        self,
    ):
        with service() as client:
            self.assertEqual(client.get("/api/owner/account").status_code, 401)
            created = client.post(
                "/api/owner/account",
                json={"username": "alice@example.com", "password": "correct-horse-99"},
                headers=CHANGE,
            )
            self.assertEqual(created.status_code, 401)
            no_header = client.post(
                "/api/owner/login",
                json={"username": "alice@example.com", "password": "correct-horse-99"},
            )
            self.assertEqual(no_header.status_code, 403)
            signed_in(client)
            no_header_account = client.post(
                "/api/owner/account",
                json={"username": "alice@example.com", "password": "correct-horse-99"},
            )
            self.assertEqual(no_header_account.status_code, 403)

    def test_weak_password_and_invalid_username_are_rejected_with_400(self):
        with service() as client:
            signed_in(client)
            for username, password in (
                ("ab", "valid-pass-123"),
                ("a" * 65, "valid-pass-123"),
                ("bad user", "valid-pass-123"),
                ("bad/name", "valid-pass-123"),
                ("alice@example.com", "short7!"),
                ("alice@example.com", ""),
                ("alice@example.com", "x" * 129),
            ):
                with self.subTest(username=username, password_len=len(password)):
                    response = client.post(
                        "/api/owner/account",
                        json={"username": username, "password": password},
                        headers=CHANGE,
                    )
                    self.assertEqual(response.status_code, 400)
                    self.assertIsInstance(response.json()["detail"], str)

    def test_account_stores_salted_scrypt_hash_and_never_plaintext_password(self):
        secret_pw = "Tr0ub4dor&3-slate!"
        with tempfile.TemporaryDirectory() as directory:
            store_path = Path(directory) / "devices.json"
            with (
                patch.dict(
                    os.environ,
                    {
                        "SLATE_DEVICE_TOKEN": BENCH,
                        "SLATE_DEVICES": f"file:{store_path}",
                        "SLATE_PUBLIC_URL": "",
                    },
                ),
                TestClient(app, base_url="https://slate.test") as client,
            ):
                client.app.state.voice.weather = None
                signed_in(client)
                with self.assertLogs("slate.devices", level="INFO") as logs:
                    saved = client.post(
                        "/api/owner/account",
                        json={
                            "username": "  Alice@Example.com ",
                            "password": secret_pw,
                        },
                        headers=CHANGE,
                    )
                self.assertEqual(saved.status_code, 200, saved.text)
                self.assertEqual(saved.json(), {"username": "alice@example.com"})
                for line in logs.output:
                    self.assertNotIn(secret_pw, line)
                raw_text = store_path.read_text()
                self.assertNotIn(secret_pw, raw_text)
                record = json.loads(raw_text)["account:alice@example.com"]
                self.assertEqual(record["username"], "alice@example.com")
                self.assertIsInstance(record["updated_at"], float)
                salt = bytes.fromhex(record["salt"])
                self.assertEqual(len(salt), 16)
                expected_hash = hashlib.scrypt(
                    secret_pw.encode("utf-8"),
                    salt=salt,
                    n=16384,
                    r=8,
                    p=1,
                    dklen=32,
                ).hex()
                self.assertEqual(record["hash"], expected_hash)
                restarted = Devices(FileStore(store_path))
                restarted_session = asyncio.run(
                    restarted.sign_in_password("alice@example.com", secret_pw)
                )
                self.assertTrue(asyncio.run(restarted.owner(restarted_session)))

    def test_password_login_cookie_protected_routes_and_sign_out_invalidation(self):
        with tempfile.TemporaryDirectory() as directory:
            with (
                patch.dict(
                    os.environ,
                    {
                        "SLATE_DEVICE_TOKEN": BENCH,
                        "SLATE_DEVICES": "memory",
                        "SLATE_MEMORY_DRIVE": str(Path(directory) / "memory"),
                        "SLATE_PUBLIC_URL": "",
                    },
                ),
                TestClient(app, base_url="https://slate.test") as client,
            ):
                client.app.state.voice.weather = None
                signed_in(client)
                self.assertEqual(
                    client.get("/api/owner").json(),
                    {"signed_in": True, "username": None},
                )
                client.post(
                    "/api/owner/account",
                    json={"username": "zoe@example.com", "password": "zoe-password-1"},
                    headers=CHANGE,
                )
                client.post(
                    "/api/owner/account",
                    json={
                        "username": "Alice@Example.com",
                        "password": "alice-password-1",
                    },
                    headers=CHANGE,
                )
                self.assertEqual(
                    client.get("/api/owner/account").json(),
                    {
                        "username": None,
                        "accounts": ["alice@example.com", "zoe@example.com"],
                    },
                )

                client.delete("/api/owner/session")
                self.assertEqual(client.get("/api/owner").json(), {"signed_in": False})
                self.assertEqual(client.get("/api/devices").status_code, 401)
                self.assertEqual(client.get("/api/owner/tasks").status_code, 401)
                self.assertEqual(client.get("/api/memory").status_code, 401)

                wrong_pw = client.post(
                    "/api/owner/login",
                    json={
                        "username": "alice@example.com",
                        "password": "wrong-password-1",
                    },
                    headers=CHANGE,
                )
                self.assertEqual(wrong_pw.status_code, 401)
                self.assertEqual(
                    wrong_pw.json()["detail"], "Incorrect username or password"
                )

                unknown_user = client.post(
                    "/api/owner/login",
                    json={
                        "username": "nobody@example.com",
                        "password": "alice-password-1",
                    },
                    headers=CHANGE,
                )
                self.assertEqual(unknown_user.status_code, 401)
                self.assertEqual(
                    unknown_user.json()["detail"], "Incorrect username or password"
                )

                logged_in = client.post(
                    "/api/owner/login",
                    json={
                        "username": " ALICE@EXAMPLE.COM ",
                        "password": "alice-password-1",
                    },
                    headers=CHANGE,
                )
                self.assertEqual(logged_in.status_code, 204)
                cookie_header = logged_in.headers["set-cookie"].lower()
                for part in ("httponly", "secure", "samesite=strict", "path=/api"):
                    self.assertIn(part, cookie_header)
                session_cookie = client.cookies.get("slate_owner")
                self.assertTrue(session_cookie)

                self.assertEqual(
                    client.get("/api/owner").json(),
                    {"signed_in": True, "username": "alice@example.com"},
                )
                self.assertEqual(
                    client.get("/api/owner/account").json(),
                    {
                        "username": "alice@example.com",
                        "accounts": ["alice@example.com", "zoe@example.com"],
                    },
                )
                self.assertEqual(client.get("/api/devices").status_code, 200)
                self.assertEqual(client.get("/api/owner/tasks").status_code, 200)
                self.assertEqual(client.get("/api/memory").status_code, 200)

                updated = client.post(
                    "/api/owner/account",
                    json={
                        "username": "alice@example.com",
                        "password": "alice-password-2",
                    },
                    headers=CHANGE,
                )
                self.assertEqual(updated.status_code, 200)

                signed_out = client.delete("/api/owner/session")
                self.assertEqual(signed_out.status_code, 204)
                self.assertEqual(client.get("/api/devices").status_code, 401)
                self.assertEqual(client.get("/api/owner/tasks").status_code, 401)
                self.assertEqual(client.get("/api/memory").status_code, 401)
                self.assertEqual(client.get("/api/owner/account").status_code, 401)

                client.cookies.set("slate_owner", session_cookie)
                self.assertEqual(client.get("/api/devices").status_code, 401)
                client.cookies.clear()

                old_pw = client.post(
                    "/api/owner/login",
                    json={
                        "username": "alice@example.com",
                        "password": "alice-password-1",
                    },
                    headers=CHANGE,
                )
                self.assertEqual(old_pw.status_code, 401)

                new_pw = client.post(
                    "/api/owner/login",
                    json={
                        "username": "alice@example.com",
                        "password": "alice-password-2",
                    },
                    headers=CHANGE,
                )
                self.assertEqual(new_pw.status_code, 204)
                self.assertEqual(client.get("/api/devices").status_code, 200)
