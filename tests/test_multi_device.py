import asyncio
import json
import os
import random
import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from hypothesis import given, settings
from hypothesis import strategies as st
from slate.app import app
from slate.device import router as device_router
from slate.tasks.judge import RunTrace
from slate.tasks.ledger import Ledger, MootError
from slate.tasks.records import Approval, Job, Task
from slate.tasks.service import Scope, Tasks, owner
from slate.tasks.store import MemoryStore
from slate.voice.audio import SAMPLE_RATE
from slate.voice.session import Hello, VoiceSessions
from slate.voice.turn import Turn
from test_access import BENCH, link, signed_in

A = "a" * 16
B = "b" * 16
C = "c" * 16
DEVICES = (A, B, C, None)
HELLO = json.dumps({"type": "hello", "mcu": "esp32s3"})


class Agent:
    run_id = None

    def __init__(self, answer: str = "It is done.") -> None:
        self.answer = answer

    async def run(self, message, progress=None, **_):
        return self.answer

    async def approve(self, run_id, request_id, choice):
        pass

    async def close(self):
        pass


class Listener:
    def __init__(self, device_id, answers=None) -> None:
        self.device_id = device_id
        self.closed = False
        self.heard = []
        self.cleared = []
        self.answers = list(answers or [])

    async def deliver(self, item):
        self.heard.append(item)
        return self.answers.pop(0) if self.answers else "played"

    async def clear(self, request_id):
        if self.closed:
            return False
        self.cleared.append(request_id)
        return True


def scope(tasks: Tasks, name: str, device_id: str | None) -> str:
    tasks.open_scope(
        name, Scope(kind="turn", trace=RunTrace(), turn_id=name, device_id=device_id)
    )
    return name


async def settle(tasks: Tasks) -> None:
    for _ in range(50):
        await asyncio.sleep(0)
    while tasks.running:
        await asyncio.gather(*tasks.running.values(), return_exceptions=True)
    await asyncio.sleep(0)


async def route_run(steps):
    tasks = Tasks(Ledger(MemoryStore()), lambda: Agent())
    listeners: dict[str | None, Listener] = {}
    every: list[Listener] = []
    homes: dict[str, str | None] = {}
    heard: list[tuple[str | None, str | None, bool]] = []
    for index, (action, device) in enumerate(steps):
        if action == "connect":
            listener = Listener(device)
            listeners[device] = listener
            every.append(listener)
            tasks.connect(listener)
        elif action == "drop" and device in listeners:
            listeners.pop(device).closed = True
        elif action == "task":
            token = scope(tasks, f"s{index}", device)
            task = await tasks.accept(token, f"T{index}", f"r{index}", True)
            homes[task.id] = device
            await settle(tasks)
        connected = {
            name for name, listener in listeners.items() if not listener.closed
        }
        before = {name: len(listener.heard) for name, listener in listeners.items()}
        await tasks.deliver_all()
        for name, listener in listeners.items():
            for item in listener.heard[before[name] :]:
                heard.append((name, homes.get(item.task_id), None in connected))
    for device in DEVICES:
        if device not in listeners or listeners[device].closed:
            listeners[device] = Listener(device)
            every.append(listeners[device])
            tasks.connect(listeners[device])
    await tasks.deliver_all()
    unspoken = [task.id for task in await tasks.ledger.unspoken()]
    final = {
        task_id: sorted(
            {
                listener.device_id
                for listener in every
                if any(item.task_id == task_id for item in listener.heard)
            },
            key=str,
        )
        for task_id in homes
    }
    return heard, homes, unspoken, final


class RoutingProperties(unittest.TestCase):
    @settings(max_examples=150, deadline=None)
    @given(
        st.lists(
            st.tuples(
                st.sampled_from(["connect", "drop", "task"]),
                st.sampled_from(DEVICES),
            ),
            max_size=25,
        )
    )
    def test_results_reach_only_the_device_whose_turn_made_them(self, steps):
        heard, homes, unspoken, final = asyncio.run(route_run(steps))
        for name, home, legacy_online in heard:
            if home is not None:
                self.assertEqual(name, home)
            elif legacy_online:
                self.assertIsNone(name)
        self.assertEqual(unspoken, [])
        for task_id, home in homes.items():
            if home is not None:
                self.assertEqual(final[task_id], [home])


class HomeTests(unittest.IsolatedAsyncioTestCase):
    async def test_homes_never_change_the_records_older_code_reads(self):
        store = MemoryStore()
        tasks = Tasks(Ledger(store), lambda: Agent())
        token = scope(tasks, "s1", A)
        await tasks.accept(token, "Weather", "check", True)
        await tasks.schedule(token, "Later", "r", True, tasks.clock() + 3600, None)
        await tasks.requested(
            {"type": "approval.request", "run_id": "run", "request_id": "ask"},
            Agent(),
            RunTrace(),
            None,
            None,
            "s1",
            A,
        )
        await settle(tasks)
        kinds = {"task/": Task, "job/": Job, "approval/": Approval}
        for prefix, record in kinds.items():
            found = await store.items(prefix)
            self.assertTrue(found)
            for _, value in found:
                record.model_validate(value)
                self.assertNotIn("device_id", value)
        homes = await store.items("home/")
        self.assertEqual({value["device_id"] for _, value in homes}, {A})
        self.assertEqual(
            {key.split("/")[1] for key, _ in homes}, {"task", "job", "approval"}
        )

    async def test_scheduled_results_go_to_the_device_that_scheduled_them(self):
        tasks = Tasks(Ledger(MemoryStore()), lambda: Agent("Rain at noon."))
        token = scope(tasks, "s1", B)
        await tasks.schedule(token, "Rain", "check", True, tasks.clock() - 1, None)
        fired = await tasks.fire()
        await settle(tasks)
        first, second = Listener(A), Listener(B)
        tasks.connect(first)
        tasks.connect(second)
        await tasks.deliver_all()
        self.assertEqual(first.heard, [])
        self.assertEqual([item.task_id for item in second.heard], [fired[0].id])

    async def test_a_moot_answer_is_told_only_to_the_device_that_gave_it(self):
        tasks = Tasks(Ledger(MemoryStore()), lambda: Agent())
        first, second = Listener(A), Listener(B)
        tasks.connect(first)
        tasks.connect(second)
        with self.assertRaises(MootError):
            await tasks.decide("gone", "run", "once", "device", B)
        await tasks.deliver_all()
        self.assertEqual(first.heard, [])
        self.assertEqual(len(second.heard), 1)

    async def test_approval_clears_reach_the_device_that_holds_the_approval(self):
        tasks = Tasks(Ledger(MemoryStore()), lambda: Agent())
        first, second = Listener(A), Listener(B)
        tasks.connect(first)
        tasks.connect(second)
        trace = RunTrace()
        await tasks.requested(
            {"type": "approval.request", "run_id": "run", "request_id": "ask"},
            Agent(),
            trace,
            None,
            None,
            "turn",
            B,
        )
        await tasks.release(trace)
        self.assertEqual((first.cleared, second.cleared), ([], ["ask"]))

    async def test_a_clear_waits_for_its_own_device(self):
        tasks = Tasks(Ledger(MemoryStore()), lambda: Agent())
        other = Listener(A)
        tasks.connect(other)
        trace = RunTrace()
        await tasks.requested(
            {"type": "approval.request", "run_id": "run", "request_id": "ask"},
            Agent(),
            trace,
            None,
            None,
            "turn",
            B,
        )
        await tasks.release(trace)
        self.assertEqual(other.cleared, [])
        holder = Listener(B)
        tasks.connect(holder)
        await tasks.deliver_all()
        self.assertEqual(holder.cleared, ["ask"])

    async def test_background_count_is_per_device(self):
        release = asyncio.Event()

        class Slow(Agent):
            async def run(self, message, progress=None, **_):
                await release.wait()
                return "ok"

        tasks = Tasks(Ledger(MemoryStore()), lambda: Slow())
        await tasks.accept(scope(tasks, "s1", A), "One", "r", True)
        await tasks.accept(scope(tasks, "s2", A), "Two", "r", True)
        await tasks.accept(scope(tasks, "s3", B), "Three", "r", True)
        for _ in range(20):
            await asyncio.sleep(0)
        self.assertEqual(
            (tasks.active_for(A), tasks.active_for(B), tasks.active_for(C)), (2, 1, 0)
        )
        release.set()
        await settle(tasks)

    async def test_a_slow_announcement_never_holds_up_another_device(self):
        gate = asyncio.Event()

        class Slow(Listener):
            async def deliver(self, item):
                self.heard.append(item)
                await gate.wait()
                return "played"

        tasks = Tasks(Ledger(MemoryStore()), lambda: Agent())
        await tasks.accept(scope(tasks, "s1", A), "Slow", "r", True)
        await tasks.accept(scope(tasks, "s2", B), "Fast", "r", True)
        await settle(tasks)
        slow, fast = Slow(A), Listener(B)
        tasks.connect(slow)
        tasks.connect(fast)
        await tasks.start()
        try:
            for _ in range(200):
                await asyncio.sleep(0.005)
                if fast.heard and slow.heard:
                    break
            self.assertEqual(len(fast.heard), 1)
            self.assertEqual(len(slow.heard), 1)
        finally:
            gate.set()
            await tasks.close()


class Socket:
    count = 0

    def __init__(self, sim: "Simulation", device: str | None) -> None:
        Socket.count += 1
        self.number = Socket.count
        self.sim = sim
        self.device = device
        self.inbox: asyncio.Queue[dict] = asyncio.Queue()
        self.frames: list[dict] = []
        self.audio = 0
        self.closed_with: tuple[int, str] | None = None
        self.gone = False

    def say(self, event: dict) -> None:
        self.inbox.put_nowait({"type": "websocket.receive", "text": json.dumps(event)})

    def drop(self) -> None:
        self.gone = True
        self.inbox.put_nowait({"type": "websocket.disconnect"})

    async def receive(self) -> dict:
        return await self.inbox.get()

    async def send_text(self, data: str) -> None:
        event = json.loads(data)
        self.frames.append(event)
        self.sim.saw(self, event)

    async def send_bytes(self, data: bytes) -> None:
        self.audio += len(data)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed_with = (code, reason)
        self.sim.closed(self, code)
        self.drop()


class TurnAgent:
    def __init__(self, sim: "Simulation") -> None:
        self.sim = sim
        self.timings = {}
        self.last_run = {}

    async def run(self, message, progress, *, device_context):
        token = device_context.split("opaque scope is ", 1)[1].split(".", 1)[0]
        device, action, turn_id = message.split()
        device = None if device == "legacy" else device
        if action == "command":
            response = await self.sim.http.post(
                "/api/device/set_orb",
                json={"color": "#112233", "radius": 30},
                headers={"Authorization": f"Bearer {token}"},
            )
            self.sim.commands.append((device, turn_id, response.status_code))
        elif action == "task":
            task = await self.sim.tasks.accept(token, f"T {turn_id}", "count", True)
            self.sim.homes[task.id] = device
        await progress({"type": "reply.delta", "delta": "Done."})
        return "Done."

    async def approve(self, run_id, request_id, choice):
        pass

    async def close(self):
        pass


class Simulation:
    def __init__(self, seed: int) -> None:
        self.random = random.Random(seed)
        self.seed = seed
        self.tasks = Tasks(Ledger(MemoryStore()), lambda: Agent("Counted to ten."))
        self.sessions = VoiceSessions(self.tasks)
        router_app = FastAPI()
        router_app.include_router(device_router, prefix="/api")
        router_app.state.voice = self.sessions
        self.http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=router_app), base_url="http://slate"
        )
        self.sockets: dict[str | None, Socket] = {}
        self.serving: set[asyncio.Task] = set()
        self.homes: dict[str, str | None] = {}
        self.turns: dict[str, str | None] = {}
        self.commands: list[tuple[str | None, str, int]] = []
        self.violations: list[str] = []
        self.evictions: list[tuple[str | None, int]] = []
        self.played: list[tuple[str | None, str]] = []

    def name(self, device: str | None) -> str:
        return "legacy" if device is None else device

    def saw(self, socket: Socket, event: dict) -> None:
        kind = event.get("type")
        if kind == "command":
            started_on = self.turns.get(event.get("turn_id"), "missing")
            if started_on != socket.device:
                self.violations.append(
                    f"command for turn {event.get('turn_id')} of "
                    f"{self.name(started_on)} reached {self.name(socket.device)}"
                )
            socket.say(
                {
                    "type": "receipt",
                    "request_id": event["request_id"],
                    "ok": True,
                    "operation": event["operation"],
                    "revision": 1,
                    "state": 4,
                    "color": "#112233",
                    "radius": 30.0,
                    "text": "",
                    "custom": True,
                }
            )
        delivery = event.get("delivery_id")
        if isinstance(delivery, str) and delivery.startswith("d"):
            task_id = owner(delivery)
            home = self.homes.get(task_id, "missing")
            legacy_up = self.up(None)
            if home is not None and home != socket.device:
                self.violations.append(
                    f"{delivery} of {self.name(home)} reached "
                    f"{self.name(socket.device)}"
                )
            if home is None and legacy_up and socket.device is not None:
                self.violations.append(
                    f"unattributed {delivery} skipped the legacy device"
                )
            if kind == "reply" and event.get("final"):
                self.played.append((socket.device, task_id))
                socket.say({"type": "played", "delivery_id": delivery})

    def closed(self, socket: Socket, code: int) -> None:
        if code != 4000:
            return
        newest = self.sockets.get(socket.device)
        if newest is None or newest is socket or newest.device != socket.device:
            self.violations.append(
                f"socket {socket.number} of {self.name(socket.device)} was evicted "
                "without a newer connection of its own device"
            )
        self.evictions.append((socket.device, socket.number))

    def up(self, device: str | None) -> bool:
        socket = self.sockets.get(device)
        return socket is not None and not socket.gone

    async def connect(self, device: str | None) -> None:
        socket = Socket(self, device)
        self.sockets[device] = socket
        session = await self.sessions.connect(socket, Hello(type="hello"), device)
        task = asyncio.create_task(session.serve())
        self.serving.add(task)
        task.add_done_callback(self.serving.discard)

    async def drop(self, device: str | None) -> None:
        if self.up(device):
            self.sockets[device].drop()

    async def turn(self, device: str | None, action: str) -> None:
        if not self.up(device):
            return
        socket = self.sockets[device]
        turn_id = f"t{self.random.getrandbits(40):010x}"
        self.turns[turn_id] = device
        socket.say({"type": "start", "turn_id": turn_id})
        socket.inbox.put_nowait(
            {"type": "websocket.receive", "bytes": b"\x01\x00" * 320}
        )
        socket.say({"type": "end", "turn_id": turn_id})
        socket.heard = f"{self.name(device)} {action} {turn_id}"

    async def quiet(self) -> None:
        for _ in range(400):
            await asyncio.sleep(0.005)
            busy = any(
                session.turn is not None
                or (session.turn_task is not None and not session.turn_task.done())
                for session in self.sessions.open()
            )
            working = bool(self.tasks.running) or any(
                connection.worker is not None and not connection.worker.done()
                for connection in self.tasks.connections.values()
            )
            waiting = any(
                not socket.inbox.empty()
                for socket in self.sockets.values()
                if not socket.gone
            )
            if not busy and not working and not waiting:
                return
        self.violations.append("the simulation did not settle")

    def check_online(self) -> None:
        for device in DEVICES:
            online = self.sessions.session(device) is not None
            if online != self.up(device):
                self.violations.append(
                    f"{self.name(device)} online={online} but its socket "
                    f"up={self.up(device)}"
                )

    async def step(self) -> None:
        moves = []
        for _ in range(self.random.randint(1, 3)):
            device = self.random.choice(DEVICES)
            move = self.random.choice(
                ["connect", "connect", "drop", "chat", "command", "task", "task"]
            )
            moves.append((move, device))
        work = []
        for move, device in moves:
            if move == "connect":
                work.append(self.connect(device))
            elif move == "drop":
                work.append(self.drop(device))
            else:
                work.append(self.turn(device, move))
        await asyncio.gather(*work)
        await self.quiet()
        self.check_online()

    async def run(self, steps: int) -> None:
        for _ in range(steps):
            await self.step()
        for device in DEVICES:
            if not self.up(device):
                await self.connect(device)
        await self.quiet()
        self.tasks.kick()
        await self.tasks.deliver_all()
        await self.quiet()
        self.check_online()
        for task in await self.tasks.ledger.unspoken():
            if task.outcome is not None:
                self.violations.append(f"{task.id} was never spoken")
        for device, task_id in self.played:
            home = self.homes.get(task_id)
            if home is not None and home != device:
                self.violations.append(f"{task_id} played on the wrong device")

    async def close(self) -> None:
        await self.sessions.close()
        for task in list(self.serving):
            task.cancel()
        await asyncio.gather(*self.serving, return_exceptions=True)
        await self.tasks.close()
        await self.http.aclose()


async def simulate(seed: int, steps: int = 25) -> Simulation:
    sim = Simulation(seed)

    async def transcribe(audio, *, timings):
        async for _ in audio:
            pass
        yield heard_text(sim)

    async def speak(text, *, timings):
        yield b"\x40\x10" * (SAMPLE_RATE // 100)

    with (
        patch("slate.voice.session.speech_backends", return_value={}),
        patch("slate.voice.session.create_agent", side_effect=lambda: TurnAgent(sim)),
        patch("slate.voice.session.transcribe_stream", transcribe),
        patch("slate.voice.session.speak_stream", speak),
        patch("slate.voice.session.device_time_zone", return_value=None),
    ):
        await sim.tasks.start()
        try:
            await sim.run(steps)
        finally:
            await sim.close()
    return sim


def heard_text(sim: Simulation) -> str:
    session_task = asyncio.current_task()
    for socket in sim.sockets.values():
        session = sim.sessions.session(socket.device)
        if session is not None and session.turn_task is session_task:
            return socket.heard
    return "nobody chat none"


class MultiDeviceSimulation(unittest.IsolatedAsyncioTestCase):
    async def test_seeded_devices_never_disturb_each_other(self):
        seeds = int(os.environ.get("SLATE_SIM_SEEDS", "25"))
        reached = {"commands": 0, "evictions": 0, "linked plays": 0, "legacy plays": 0}
        for seed in range(seeds):
            with self.subTest(seed=seed):
                sim = await simulate(seed)
                self.assertEqual(sim.violations, [], f"seed {seed}")
                self.assertTrue(
                    all(status == 200 for _, _, status in sim.commands),
                    f"seed {seed}: {sim.commands}",
                )
                reached["commands"] += len(sim.commands)
                reached["evictions"] += len(sim.evictions)
                for _, task_id in sim.played:
                    if sim.homes.get(task_id) is None:
                        reached["legacy plays"] += 1
                    else:
                        reached["linked plays"] += 1
        self.assertTrue(all(reached.values()), reached)


class SessionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for target, value in (
            ("speech_backends", {}),
            ("create_agent", Mock(close=AsyncMock())),
            ("device_time_zone", None),
        ):
            patcher = patch(f"slate.voice.session.{target}", return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_two_devices_hold_their_sessions_at_once(self):
        sessions = VoiceSessions()
        first = await sessions.connect(Mock(close=AsyncMock()), Hello(type="hello"), A)
        second = await sessions.connect(Mock(close=AsyncMock()), Hello(type="hello"), B)
        self.assertFalse(first.closed or second.closed)
        self.assertEqual((sessions.session(A), sessions.session(B)), (first, second))
        first.socket.close.assert_not_called()
        self.assertIs(sessions.newest(), second)
        await sessions.close()

    async def test_a_reconnect_replaces_only_its_own_device(self):
        sessions = VoiceSessions()
        old = await sessions.connect(Mock(close=AsyncMock()), Hello(type="hello"), A)
        other = await sessions.connect(Mock(close=AsyncMock()), Hello(type="hello"), B)
        new = await sessions.connect(Mock(close=AsyncMock()), Hello(type="hello"), A)
        self.assertTrue(old.closed)
        old.socket.close.assert_awaited_once_with(4000, "Replaced by a new connection")
        self.assertFalse(other.closed)
        other.socket.close.assert_not_called()
        self.assertEqual((sessions.session(A), sessions.session(B)), (new, other))
        await sessions.close()

    async def test_a_socket_that_never_closes_holds_up_no_one(self):
        sessions = VoiceSessions()
        hung = asyncio.Event()

        async def never(*_):
            await hung.wait()

        await sessions.connect(Mock(close=never), Hello(type="hello"), A)
        with patch("slate.voice.session.REPLACED_CLOSE_SECONDS", 0.05):
            replacing = asyncio.create_task(
                sessions.connect(Mock(close=AsyncMock()), Hello(type="hello"), A)
            )
            async with asyncio.timeout(1):
                other = await sessions.connect(
                    Mock(close=AsyncMock()), Hello(type="hello"), B
                )
            self.assertIs(sessions.session(B), other)
            with self.assertLogs("slate.voice.session", "WARNING"):
                async with asyncio.timeout(1):
                    new = await replacing
        self.assertIs(sessions.session(A), new)
        hung.set()
        for _ in range(5):
            await asyncio.sleep(0)
        self.assertEqual(sessions.closing, set())
        await sessions.close()

    async def test_device_commands_find_the_session_by_turn_scope(self):
        sessions = VoiceSessions()
        first = await sessions.connect(Mock(close=AsyncMock()), Hello(type="hello"), A)
        second = await sessions.connect(Mock(close=AsyncMock()), Hello(type="hello"), B)
        first.turn, second.turn = Turn(), Turn()
        self.assertIs(sessions.by_scope(first.turn.scope), first)
        self.assertIs(sessions.by_scope(second.turn.scope), second)
        self.assertIsNone(sessions.by_scope("not-a-scope"))
        first.turn = second.turn = None
        await sessions.close()


def linked(client) -> list[tuple[str, dict]]:
    signed_in(client)
    return [link(client, hardware_id=f"{index:012x}") for index in range(2)]


class LinkedDeviceTests(unittest.TestCase):
    def test_linked_devices_stay_online_together_and_commands_stay_home(self):
        heard = []

        class Control:
            timings = {}
            last_run = {}

            async def run(self, message, progress, *, device_context):
                token = device_context.split("opaque scope is ", 1)[1].split(".")[0]
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://slate"
                ) as client:
                    response = await client.post(
                        "/api/device/set_orb",
                        json={"color": "#112233", "radius": 30},
                        headers={"Authorization": f"Bearer {token}"},
                    )
                heard.append(response.status_code)
                return "Done."

            async def approve(self, *_):
                pass

            async def close(self):
                pass

        async def transcribe(audio, *, timings):
            async for _ in audio:
                pass
            yield "Make the orb blue."

        async def speak(text, *, timings):
            yield b"\x40\x10" * (SAMPLE_RATE // 50)

        with (
            patch("slate.voice.session.speech_backends", return_value={}),
            patch("slate.voice.session.create_agent", side_effect=lambda: Control()),
            patch("slate.voice.session.transcribe_stream", transcribe),
            patch("slate.voice.session.speak_stream", speak),
            patch("slate.voice.session.device_time_zone", return_value=None),
            patch.dict(
                os.environ,
                {
                    "SLATE_DEVICE_TOKEN": BENCH,
                    "SLATE_DEVICES": "memory",
                    "SLATE_PUBLIC_URL": "",
                },
            ),
            TestClient(app, base_url="https://slate.test") as client,
        ):
            (first_token, first), (second_token, second) = linked(client)
            with (
                client.websocket_connect(
                    "/api/device/socket",
                    headers={"Authorization": f"Bearer {first_token}"},
                ) as one,
                client.websocket_connect(
                    "/api/device/socket",
                    headers={"Authorization": f"Bearer {second_token}"},
                ) as two,
            ):
                one.send_text(HELLO)
                two.send_text(HELLO)
                for _ in range(100):
                    online = {
                        d["id"]: d["online"] for d in client.get("/api/devices").json()
                    }
                    if all(online.values()):
                        break
                self.assertEqual(online, {first["id"]: True, second["id"]: True})
                one.send_text(json.dumps({"type": "start", "turn_id": "turn-one"}))
                one.send_bytes(b"\x01\x00" * 320)
                one.send_text(json.dumps({"type": "end", "turn_id": "turn-one"}))
                events = []
                while True:
                    message = one.receive()
                    if message.get("text") is None:
                        continue
                    event = json.loads(message["text"])
                    events.append(event)
                    if event["type"] == "command":
                        one.send_text(
                            json.dumps(
                                {
                                    "type": "receipt",
                                    "request_id": event["request_id"],
                                    "ok": True,
                                    "operation": "set_orb",
                                    "revision": 1,
                                    "state": 4,
                                    "color": "#112233",
                                    "radius": 30.0,
                                    "text": "",
                                    "custom": True,
                                }
                            )
                        )
                    if event["type"] == "reply" and event["final"]:
                        break
                self.assertEqual(heard, [200])
                self.assertEqual(
                    [e["turn_id"] for e in events if e["type"] == "command"],
                    ["turn-one"],
                )
                two.send_text(json.dumps({"type": "start", "turn_id": "turn-two"}))
                self.assertEqual(
                    json.loads(two.receive_text()),
                    {"type": "turn", "turn_id": "turn-two"},
                )
                two.send_text(json.dumps({"type": "cancel"}))
                self.assertEqual(json.loads(two.receive_text())["type"], "cancelled")
                online = {
                    d["id"]: d["online"] for d in client.get("/api/devices").json()
                }
                self.assertEqual(online, {first["id"]: True, second["id"]: True})
            voice = client.app.state.voice
            self.assertEqual(
                (voice.session(first["id"]), voice.session(second["id"])), (None, None)
            )


if __name__ == "__main__":
    unittest.main()
