import asyncio
import gc
import json
import os
import threading
import time
import unittest
from unittest.mock import patch

import anyio
import uvicorn
from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    invariant,
    precondition,
    rule,
)
from modal._runtime.asgi import web_server_proxy
from slate import serving
from slate.access import routes
from slate.app import app
from starlette.websockets import WebSocketDisconnect
from test_access import BENCH, CHANGE, HELLO, FakeAgent, link, service, signed_in

HOST = "slate.test"
ORIGIN = f"https://{HOST}"
BROWSER_EXTENSIONS = b"permessage-deflate; client_max_window_bits"


def settle(check, seconds: float = 2.0) -> None:
    deadline = time.monotonic() + seconds
    while not check():
        if time.monotonic() > deadline:
            raise AssertionError("condition did not settle")
        time.sleep(0.005)


def owner(client, origin: str = "http://testserver") -> dict:
    return {
        "Cookie": f"slate_owner={client.cookies['slate_owner']}",
        "Origin": origin,
    }


def receive(socket, seconds: float = 5.0) -> dict:
    async def bounded():
        with anyio.fail_after(seconds):
            return await socket._send_rx.receive()

    message = socket.portal.call(bounded)
    socket._raise_on_close(message)
    return json.loads(message["text"])


def subscribers(client) -> int:
    return len(client.app.state.events.subscribers)


class EventSocketTests(unittest.TestCase):
    def test_the_owner_gets_rename_and_online_events_in_order(self):
        with service() as client:
            signed_in(client)
            token, device = link(client)
            with client.websocket_connect(
                "/api/events", headers=owner(client)
            ) as events:
                renamed = client.patch(
                    f"/api/devices/{device['id']}",
                    json={"name": "Kitchen"},
                    headers=CHANGE,
                )
                self.assertEqual(renamed.status_code, 200)
                with client.websocket_connect(
                    "/api/device/socket", headers={"Authorization": f"Bearer {token}"}
                ) as slate:
                    slate.send_text(HELLO)
                    self.assertEqual(receive(events), {"type": "devices"})
                    self.assertEqual(
                        receive(events),
                        {"type": "device", "device_id": device["id"], "online": True},
                    )
                self.assertEqual(
                    receive(events),
                    {"type": "device", "device_id": device["id"], "online": False},
                )
            settle(lambda: subscribers(client) == 0)

    def test_without_an_owner_session_it_is_accepted_then_closed_4401(self):
        with service() as client:
            with client.websocket_connect("/api/events") as events:
                self.assertEqual(receive(events), {"type": "signed_out"})
                with self.assertRaises(WebSocketDisconnect) as closed:
                    receive(events)
            self.assertEqual(closed.exception.code, 4401)
            self.assertEqual(subscribers(client), 0)

    def test_a_page_from_another_origin_is_closed_4401(self):
        with service() as client:
            signed_in(client)
            with client.websocket_connect(
                "/api/events", headers=owner(client, "https://elsewhere.example")
            ) as events:
                self.assertEqual(receive(events), {"type": "signed_out"})
                with self.assertRaises(WebSocketDisconnect) as closed:
                    receive(events)
            self.assertEqual(closed.exception.code, 4401)
            self.assertEqual(subscribers(client), 0)

    def test_a_device_token_is_not_an_owner(self):
        with service() as client:
            with client.websocket_connect(
                "/api/events", headers={"Authorization": f"Bearer {BENCH}"}
            ) as events:
                self.assertEqual(receive(events), {"type": "signed_out"})
                with self.assertRaises(WebSocketDisconnect) as closed:
                    receive(events)
            self.assertEqual(closed.exception.code, 4401)

    def test_quiet_streams_ping_and_close_once_the_owner_signs_out(self):
        with service() as client, patch.object(routes, "EVENT_PING_SECONDS", 0.05):
            signed_in(client)
            with client.websocket_connect(
                "/api/events", headers=owner(client)
            ) as events:
                self.assertEqual(receive(events), {"type": "ping"})
                self.assertEqual(receive(events), {"type": "ping"})
                signed_out = client.delete("/api/owner/session")
                self.assertEqual(signed_out.status_code, 204)
                received = []
                with self.assertRaises(WebSocketDisconnect) as closed:
                    while len(received) < 20:
                        received.append(receive(events))
                self.assertEqual(received[-1], {"type": "signed_out"})
                self.assertTrue(all(item == {"type": "ping"} for item in received[:-1]))
            self.assertEqual(closed.exception.code, 4401)
            settle(lambda: subscribers(client) == 0)

    def test_a_busy_stream_still_closes_soon_after_the_owner_signs_out(self):
        with service() as client, patch.object(routes, "EVENT_PING_SECONDS", 0.2):
            signed_in(client)
            stop = threading.Event()

            def chatter() -> None:
                while not stop.is_set():
                    client.portal.call(
                        client.app.state.events.publish, {"type": "devices"}
                    )
                    time.sleep(0.02)

            talker = threading.Thread(target=chatter)
            try:
                with client.websocket_connect(
                    "/api/events", headers=owner(client)
                ) as events:
                    talker.start()
                    self.assertEqual(receive(events), {"type": "devices"})
                    signed_out_at = time.monotonic()
                    self.assertEqual(
                        client.delete("/api/owner/session").status_code, 204
                    )
                    received = []
                    with self.assertRaises(WebSocketDisconnect) as closed:
                        while len(received) < 500:
                            received.append(receive(events))
                    waited = time.monotonic() - signed_out_at
            finally:
                stop.set()
                if talker.is_alive():
                    talker.join()
            self.assertEqual(received[-1], {"type": "signed_out"})
            self.assertGreater(len(received), 3)
            self.assertLess(waited, 1.5)
            self.assertEqual(closed.exception.code, 4401)
            settle(lambda: subscribers(client) == 0)


EVENTS = st.one_of(
    st.just({"type": "devices"}),
    st.builds(
        lambda device, online: {
            "type": "device",
            "device_id": device,
            "online": online,
        },
        st.text(min_size=1, max_size=12),
        st.booleans(),
    ),
    st.builds(
        lambda claim, status: {"type": "claim", "id": claim, "status": status},
        st.text(max_size=16),
        st.sampled_from(["claimed", "cancelled", "linked"]),
    ),
    st.builds(
        lambda device, turn, transcript, reply: {
            "type": "turn",
            "device_id": device,
            "turn_id": turn,
            "transcript": transcript,
            "reply": reply,
            "online": True,
        },
        st.text(min_size=1, max_size=12),
        st.text(min_size=1, max_size=12),
        st.text(max_size=80),
        st.text(max_size=80),
    ),
)


class EventSocketMachine(RuleBasedStateMachine):
    client = None

    def __init__(self) -> None:
        super().__init__()
        self.open: list[tuple[object, object, list[dict]]] = []
        settle(lambda: subscribers(self.client) == 0)

    @precondition(lambda self: len(self.open) < 4)
    @rule()
    def connect(self) -> None:
        context = self.client.websocket_connect(
            "/api/events", headers=owner(self.client)
        )
        socket = context.__enter__()
        self.open.append((context, socket, []))

    @precondition(lambda self: self.open)
    @rule(data=st.data())
    def leave(self, data) -> None:
        index = data.draw(st.integers(0, len(self.open) - 1))
        context, _, _ = self.open.pop(index)
        context.__exit__(None, None, None)

    @rule(event=EVENTS)
    def publish(self, event: dict) -> None:
        self.client.portal.call(self.client.app.state.events.publish, event)
        for _, _, expected in self.open:
            expected.append(event)

    @invariant()
    def every_open_socket_gets_every_event_once_in_order(self) -> None:
        for _, socket, expected in self.open:
            while expected:
                assert receive(socket) == expected.pop(0)

    @invariant()
    def subscribers_match_open_sockets(self) -> None:
        settle(lambda: subscribers(self.client) == len(self.open))

    def teardown(self) -> None:
        extras = []
        for _, socket, expected in self.open:
            if expected:
                continue
            try:
                extras.append(receive(socket, 0.05))
            except TimeoutError:
                pass
        while self.open:
            context, _, _ = self.open.pop()
            context.__exit__(None, None, None)
        settle(lambda: subscribers(self.client) == 0)
        assert extras == [], extras


class EventSocketPropertyTests(unittest.TestCase):
    def test_sockets_opening_leaving_and_events_interleaved(self):
        with service() as client:
            signed_in(client)
            EventSocketMachine.client = client
            try:
                runner = EventSocketMachine.TestCase()
                runner.settings = settings(
                    max_examples=40, stateful_step_count=25, deadline=None
                )
                runner.runTest()
            finally:
                EventSocketMachine.client = None


class ModalProxyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.problems: list[dict] = []
        self.requests: list[asyncio.Task] = []
        asyncio.get_running_loop().set_exception_handler(
            lambda loop, context: self.problems.append(context)
        )
        environment = patch.dict(
            os.environ,
            {
                "SLATE_DEVICE_TOKEN": BENCH,
                "SLATE_DEVICES": "memory",
                "SLATE_PUBLIC_URL": "",
            },
        )
        environment.start()
        self.addCleanup(environment.stop)
        agent = patch("slate.voice.session.create_agent", return_value=FakeAgent())
        agent.start()
        self.addCleanup(agent.stop)
        self.stops: list = []
        self.proxy, self.state = await self.serve(serving.OPTIONS, "on")
        devices = app.state.devices
        self.owner = await devices.sign_in(await devices.invite())

    async def asyncTearDown(self) -> None:
        for task in self.requests:
            task.cancel()
        await asyncio.gather(*self.requests, return_exceptions=True)
        for stop in reversed(self.stops):
            await stop()

    async def serve(self, options: dict, lifespan: str):
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                host="127.0.0.1",
                port=0,
                log_config=None,
                lifespan=lifespan,
                timeout_graceful_shutdown=2,
                **options,
            )
        )
        serving_task = asyncio.create_task(server.serve())
        while not server.started:
            await asyncio.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        proxy = web_server_proxy("127.0.0.1", port)
        state: dict = {}
        messages: asyncio.Queue = asyncio.Queue()
        started = asyncio.Event()

        async def lifespan_send(message):
            if message["type"] == "lifespan.startup.complete":
                started.set()

        await messages.put({"type": "lifespan.startup"})
        lifespan_task = asyncio.create_task(
            proxy({"type": "lifespan", "state": state}, messages.get, lifespan_send)
        )
        await started.wait()

        async def stop():
            await messages.put({"type": "lifespan.shutdown"})
            await lifespan_task
            server.should_exit = True
            await serving_task

        self.stops.append(stop)
        return proxy, state

    def headers(self, owner: bool = True) -> list[tuple[bytes, bytes]]:
        found = [
            (b"host", HOST.encode()),
            (b"origin", ORIGIN.encode()),
            (b"sec-websocket-extensions", BROWSER_EXTENSIONS),
        ]
        if owner:
            found.append((b"cookie", f"slate_owner={self.owner}".encode()))
        return found

    async def unretrieved(self) -> list[str]:
        for _ in range(3):
            gc.collect()
            await asyncio.sleep(0.05)
        return [
            f"{problem.get('message')} {problem.get('exception')!r}"
            for problem in self.problems
        ]

    async def settled_subscribers(self) -> int:
        for _ in range(200):
            if not app.state.events.subscribers:
                break
            await asyncio.sleep(0.005)
        return len(app.state.events.subscribers)

    async def socket(self, owner: bool = True, proxy=None, state=None):
        inbox: asyncio.Queue = asyncio.Queue()
        outbox: asyncio.Queue = asyncio.Queue()
        await inbox.put({"type": "websocket.connect"})
        scope = {
            "type": "websocket",
            "path": "/api/events",
            "query_string": b"",
            "headers": self.headers(owner),
            "client": ("203.0.113.7", 50000),
            "subprotocols": [],
            "state": state if state is not None else self.state,
        }
        task = asyncio.create_task((proxy or self.proxy)(scope, inbox.get, outbox.put))
        self.requests.append(task)
        return task, inbox, outbox

    async def test_a_browser_leaving_the_events_socket_logs_nothing(self):
        codes = [1000, 1001, 1005, 1006, None]
        for cycle in range(30):
            task, inbox, outbox = await self.socket()
            accepted = await asyncio.wait_for(outbox.get(), 5)
            self.assertEqual(accepted["type"], "websocket.accept")
            for sequence in range(cycle % 3 + 1):
                app.state.events.publish({"type": "devices", "sequence": sequence})
            for sequence in range(cycle % 3 + 1):
                message = await asyncio.wait_for(outbox.get(), 5)
                self.assertEqual(message["type"], "websocket.send")
                self.assertEqual(
                    json.loads(message["text"]),
                    {"type": "devices", "sequence": sequence},
                )
            code = codes[cycle % len(codes)]
            leaving = {"type": "websocket.disconnect"}
            if code is not None:
                leaving["code"] = code
            await inbox.put(leaving)
            await asyncio.wait_for(task, 5)
        self.assertEqual(await self.settled_subscribers(), 0)
        self.assertEqual(await self.unretrieved(), [])

    async def test_a_page_without_a_session_is_refused_without_a_traceback(self):
        task, _, outbox = await self.socket(owner=False)
        await asyncio.wait_for(task, 5)
        sent = [outbox.get_nowait() for _ in range(outbox.qsize())]
        self.assertEqual(
            [message["type"] for message in sent],
            ["websocket.accept", "websocket.send", "websocket.close"],
        )
        self.assertEqual(json.loads(sent[1]["text"]), {"type": "signed_out"})
        self.assertEqual(await self.settled_subscribers(), 0)
        self.assertEqual(await self.unretrieved(), [])

    async def test_witness_leaving_the_old_sse_stream_logs_the_proxy_traceback(self):
        inbox: asyncio.Queue = asyncio.Queue()
        await inbox.put({"type": "http.request", "body": b"", "more_body": False})
        first = asyncio.Event()

        async def send(message):
            if message["type"] == "http.response.body" and message.get("body"):
                first.set()

        scope = {
            "type": "http",
            "method": "GET",
            "path": "/api/events",
            "query_string": b"",
            "headers": self.headers(),
            "client": ("203.0.113.7", 50000),
            "state": self.state,
        }
        task = asyncio.create_task(self.proxy(scope, inbox.get, send))
        self.requests.append(task)
        await asyncio.wait_for(first.wait(), 5)
        await inbox.put({"type": "http.disconnect"})
        await asyncio.wait_for(task, 5)
        found = await self.unretrieved()
        self.assertTrue(
            any(
                "Task exception was never retrieved" in line
                and "ClientPayloadError" in line
                for line in found
            ),
            found,
        )
        self.problems.clear()

    async def test_witness_uvicorn_compression_drops_the_first_event_through_the_proxy(
        self,
    ):
        proxy, state = await self.serve(
            {**serving.OPTIONS, "ws_per_message_deflate": True}, "off"
        )
        task, _, outbox = await self.socket(proxy=proxy, state=state)
        accepted = await asyncio.wait_for(outbox.get(), 5)
        self.assertEqual(accepted["type"], "websocket.accept")
        await asyncio.sleep(0.1)
        app.state.events.publish({"type": "devices"})
        ended = await asyncio.wait_for(outbox.get(), 5)
        self.assertEqual(ended["type"], "websocket.close")
        await asyncio.wait_for(task, 5)

    async def test_events_and_pings_reach_a_browser_that_offers_compression(self):
        with patch.object(routes, "EVENT_PING_SECONDS", 0.2):
            task, inbox, outbox = await self.socket()
            accepted = await asyncio.wait_for(outbox.get(), 5)
            self.assertEqual(accepted["type"], "websocket.accept")
            await asyncio.sleep(0.05)
            for sequence in range(5):
                app.state.events.publish({"type": "devices", "sequence": sequence})
            received = []
            while len(received) < 6:
                message = await asyncio.wait_for(outbox.get(), 5)
                self.assertEqual(message["type"], "websocket.send")
                received.append(json.loads(message["text"]))
            self.assertEqual(
                received,
                [{"type": "devices", "sequence": n} for n in range(5)]
                + [{"type": "ping"}],
            )
            await inbox.put({"type": "websocket.disconnect", "code": 1001})
            await asyncio.wait_for(task, 5)
        self.assertEqual(await self.settled_subscribers(), 0)
        self.assertEqual(await self.unretrieved(), [])


if __name__ == "__main__":
    unittest.main()
