import asyncio
import json
import socket
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from aiohttp import web
from slate.browser.actions import Recorder
from slate.browser.proxy import Proxy
from slate.browser.routes import ACTIVE_SECONDS, machine_from, summary
from starlette.websockets import WebSocketDisconnect
from test_access import service, signed_in

SIGNED_OUT = 4401


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Machine:
    def __init__(self) -> None:
        self.recorder = Recorder()
        self.proxy = Proxy(self.recorder)
        self.port = free_port()
        self.loop = asyncio.new_event_loop()
        self.ready = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)

    def run(self) -> None:
        asyncio.set_event_loop(self.loop)
        runner = web.AppRunner(self.proxy.app())
        self.loop.run_until_complete(runner.setup())
        self.loop.run_until_complete(
            web.TCPSite(runner, "127.0.0.1", self.port).start()
        )
        self.ready.set()
        self.loop.run_forever()

    def __enter__(self) -> "Machine":
        self.thread.start()
        self.ready.wait(5)
        return self

    def __exit__(self, *_) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)


def owner(client) -> dict:
    return {"Cookie": f"slate_owner={client.cookies['slate_owner']}"}


def settle(check, seconds: float = 8.0) -> None:
    deadline = time.monotonic() + seconds
    while not check():
        if time.monotonic() > deadline:
            raise AssertionError("condition did not settle")
        time.sleep(0.05)


class SummaryTests(unittest.TestCase):
    def test_recent_agent_action_is_active(self) -> None:
        now = 1_000_000.0
        state = {
            "online": True,
            "held": False,
            "actions": [{"kind": "open", "at": (now - 5) * 1000}],
        }
        self.assertTrue(summary(state, now)["active"])

    def test_old_action_is_idle_and_user_hold_alone_does_not_count(self) -> None:
        now = 1_000_000.0
        old = (now - ACTIVE_SECONDS - 1) * 1000
        state = {
            "online": True,
            "held": False,
            "actions": [
                {"kind": "open", "at": old},
                {"kind": "hand back", "at": now * 1000},
            ],
        }
        self.assertFalse(summary(state, now)["active"])

    def test_held_browser_is_active(self) -> None:
        self.assertTrue(
            summary({"online": True, "held": True, "actions": []}, 0)["active"]
        )

    def test_offline_is_never_active(self) -> None:
        self.assertFalse(
            summary({"online": False, "held": True, "actions": []}, 0)["active"]
        )

    def test_machine_keeps_token_out_of_base(self) -> None:
        with TemporaryDirectory() as folder:
            state = Path(folder) / "browser.json"
            state.write_text(
                json.dumps(
                    {
                        "cdp_url": "wss://sandbox.modal.host/devtools/browser/abc?_modal_connect_token=secret"
                    }
                )
            )
            machine = machine_from(state)
        self.assertEqual(machine.base, "https://sandbox.modal.host")
        self.assertEqual(machine.headers(), {"Authorization": "Bearer secret"})
        self.assertNotIn("secret", machine.base)

    def test_missing_or_broken_state_is_offline(self) -> None:
        with TemporaryDirectory() as folder:
            state = Path(folder) / "browser.json"
            self.assertIsNone(machine_from(state))
            state.write_text("{}")
            self.assertIsNone(machine_from(state))


class RouteTests(unittest.TestCase):
    def assert_socket_refused(
        self, client, path: str, headers: dict | None = None
    ) -> None:
        with client.websocket_connect(path, headers=headers or {}) as socket:
            self.assertEqual(socket.receive_json()["type"], "signed_out")
            with self.assertRaises(WebSocketDisconnect) as closed:
                socket.receive_text()
        self.assertEqual(closed.exception.code, SIGNED_OUT)

    def test_signed_out_requests_to_every_route_are_refused(self) -> None:
        with service() as client:
            self.assertEqual(client.get("/api/browser/live").status_code, 401)
            self.assertEqual(
                client.get("/api/browser/live?version=3&wait=5").status_code, 401
            )
            self.assertEqual(client.get("/api/browser/stills/1").status_code, 401)
            self.assert_socket_refused(client, "/api/browser/screen")
            self.assert_socket_refused(client, "/api/browser/hold?mode=auto")

    def test_cross_site_sockets_are_refused_even_when_signed_in(self) -> None:
        with service() as client:
            signed_in(client)
            evil = {**owner(client), "Origin": "https://evil.example"}
            self.assert_socket_refused(client, "/api/browser/screen", evil)
            self.assert_socket_refused(client, "/api/browser/hold", evil)

    def test_signed_in_owner_sees_an_offline_browser(self) -> None:
        with TemporaryDirectory() as folder, service() as client:
            client.app.state.browser.state_path = Path(folder) / "browser.json"
            signed_in(client)
            response = client.get("/api/browser/live")
            self.assertEqual(response.status_code, 200)
            self.assertFalse(response.json()["online"])

    def test_take_over_and_hand_back_through_the_real_proxy(self) -> None:
        with TemporaryDirectory() as folder, Machine() as machine, service() as client:
            state = Path(folder) / "browser.json"
            state.write_text(
                json.dumps(
                    {
                        "cdp_url": f"ws://127.0.0.1:{machine.port}/devtools/browser/x"
                        "?_modal_connect_token=token"
                    }
                )
            )
            client.app.state.browser.state_path = state
            signed_in(client)
            settle(lambda: client.get("/api/browser/live").json()["online"])
            live = client.get("/api/browser/live").json()
            self.assertNotIn("token", json.dumps(live))
            with client.websocket_connect(
                "/api/browser/hold?mode=auto", headers=owner(client)
            ) as socket:
                self.assertEqual(socket.receive_text(), "held")
                self.assertTrue(machine.proxy.hold.held)
                settle(lambda: client.get("/api/browser/live").json()["held"])
                live = client.get("/api/browser/live").json()
                self.assertTrue(live["active"])
                self.assertEqual(live["actions"][-1]["kind"], "take over")
            settle(lambda: not machine.proxy.hold.held)
            settle(lambda: not client.get("/api/browser/live").json()["held"])
            kinds = [
                each["kind"]
                for each in client.get("/api/browser/live").json()["actions"]
            ]
            self.assertEqual(kinds[-2:], ["take over", "hand back"])

    def test_unknown_hold_mode_is_refused(self) -> None:
        with service() as client:
            signed_in(client)
            with client.websocket_connect(
                "/api/browser/hold?mode=steal", headers=owner(client)
            ) as socket:
                with self.assertRaises(WebSocketDisconnect) as closed:
                    socket.receive_text()
            self.assertEqual(closed.exception.code, 1008)


if __name__ == "__main__":
    unittest.main()


class DeviceLabelTests(unittest.IsolatedAsyncioTestCase):
    async def test_hold_shows_on_the_device_during_a_turn(self) -> None:
        from slate.voice.session import (
            BROWSER_BACK_LABEL,
            BROWSER_HELD_LABEL,
            VoiceSessions,
        )

        sent: list[dict] = []
        turn = object()

        class Session:
            id = "slate-a"
            closed = False

            def __init__(self) -> None:
                self.turn = turn
                self.tasks: list[asyncio.Task] = []

            async def publish(self, current, kind, /, **fields) -> None:
                if current is self.turn:
                    sent.append({"type": kind, **fields})

            def spawn(self, work) -> asyncio.Task:
                task = asyncio.ensure_future(work)
                self.tasks.append(task)
                return task

        sessions = VoiceSessions.__new__(VoiceSessions)
        sessions.current = None
        sessions.show_browser_hold(True)
        session = Session()
        sessions.current = session
        sessions.show_browser_hold(True)
        sessions.show_browser_hold(False)
        await asyncio.gather(*session.tasks)
        session.turn = None
        sessions.show_browser_hold(True)
        await asyncio.gather(*session.tasks)
        self.assertEqual(
            [each["label"] for each in sent], [BROWSER_HELD_LABEL, BROWSER_BACK_LABEL]
        )
        self.assertTrue(all(each["type"] == "tool" for each in sent))
