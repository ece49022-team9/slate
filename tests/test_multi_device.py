import asyncio
import contextvars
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
from slate.home import Place
from slate.tasks.judge import RunTrace
from slate.tasks.ledger import Ledger, MootError
from slate.tasks.records import Approval, Job, Task
from slate.tasks.service import Scope, Tasks, owner
from slate.tasks.store import CachedStore, MemoryStore
from slate.voice.audio import SAMPLE_RATE
from slate.voice.session import Hello, VoiceSession, VoiceSessions
from slate.voice.turn import Turn
from test_access import BENCH, link, signed_in

A = "a" * 16
B = "b" * 16
C = "c" * 16
DEVICES = (A, B, C, None)
HELLO = json.dumps({"type": "hello", "mcu": "esp32s3"})
PLACES = {
    device: Place(
        city=f"Town {index}",
        region="Indiana",
        country="United States",
        latitude=40.0 + index,
        longitude=-86.0,
        time_zone=zone,
    )
    for index, (device, zone) in enumerate(
        zip(
            DEVICES,
            ("America/Indiana/Indianapolis", "America/Chicago", "Europe/London", "UTC"),
            strict=True,
        )
    )
}


async def home_of(device_id):
    return PLACES[device_id]


CONNECTING: contextvars.ContextVar = contextvars.ContextVar("connecting", default="")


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


class Paced(Listener):
    def __init__(self, device_id, delays, inflight, overlaps) -> None:
        super().__init__(device_id)
        self.delays = delays
        self.inflight = inflight
        self.overlaps = overlaps

    async def deliver(self, item):
        if item.key in self.inflight:
            self.overlaps.append(item.key)
        self.inflight.add(item.key)
        self.heard.append(item)
        try:
            await asyncio.sleep(self.delays.pop(0) if self.delays else 0)
        finally:
            self.inflight.discard(item.key)
        return "played"


async def route_run(steps, delays):
    tasks = Tasks(Ledger(MemoryStore()), lambda: Agent())
    listeners: dict[str | None, Listener] = {}
    every: list[Listener] = []
    homes: dict[str, str | None] = {}
    unattributed: set[str] = set()
    retired: set[str] = set()
    inflight: set[str] = set()
    overlaps: list[str] = []
    await tasks.start()
    try:
        for index, (action, device) in enumerate(steps):
            if action == "connect" and device not in retired:
                listener = Paced(device, list(delays), inflight, overlaps)
                listeners[device] = listener
                every.append(listener)
                tasks.connect(listener)
            elif action == "drop" and device in listeners:
                listeners.pop(device).closed = True
            elif action == "task":
                token = scope(tasks, f"s{index}", device)
                task = await tasks.accept(token, f"T{index}", f"r{index}", True)
                homes[task.id] = device
            elif action == "old task":
                task = await tasks.ledger.accept(
                    title=f"Old {index}", request="r", read_only=True
                )
                tasks.launch(task)
                unattributed.add(task.id)
            elif action == "remove" and device is not None:
                retired.add(device)
                if device in listeners:
                    listeners.pop(device).closed = True
                tasks.retire(device)
            tasks.kick()
            await asyncio.sleep(0.002)
        for device in DEVICES:
            if device in retired:
                continue
            if device not in listeners or listeners[device].closed:
                listeners[device] = Paced(device, [], inflight, overlaps)
                every.append(listeners[device])
                tasks.connect(listeners[device])
        tasks.kick()
        for _ in range(400):
            await asyncio.sleep(0.005)
            if not await tasks.ledger.unspoken() and not tasks.inflight:
                break
        unspoken = [task.id for task in await tasks.ledger.unspoken()]
    finally:
        await tasks.close()
    heard: dict[str, list[str | None]] = {}
    for listener in every:
        for item in listener.heard:
            heard.setdefault(item.task_id, []).append(listener.device_id)
    return heard, homes, unattributed, retired, unspoken, overlaps


class RoutingProperties(unittest.TestCase):
    @settings(max_examples=120, deadline=None)
    @given(
        st.lists(
            st.tuples(
                st.sampled_from(
                    ["connect", "connect", "drop", "task", "task", "old task", "remove"]
                ),
                st.sampled_from(DEVICES),
            ),
            max_size=25,
        ),
        st.lists(st.sampled_from([0, 0, 0.001, 0.004]), max_size=6),
    )
    def test_results_reach_only_the_device_whose_turn_made_them(self, steps, delays):
        heard, homes, unattributed, retired, unspoken, overlaps = asyncio.run(
            route_run(steps, delays)
        )
        self.assertEqual(overlaps, [])
        self.assertEqual(unspoken, [])
        for task_id, devices in heard.items():
            self.assertEqual(len(devices), 1, task_id)
        for task_id, home in homes.items():
            if home in retired:
                self.assertTrue(heard.get(task_id), task_id)
            else:
                self.assertEqual(set(heard.get(task_id, [])), {home}, task_id)
        for task_id in unattributed:
            self.assertTrue(heard.get(task_id), task_id)


class RoutingExamples(unittest.TestCase):
    def test_a_result_held_elsewhere_never_blocks_the_next_one(self):
        steps = [
            ("task", A),
            ("task", A),
            ("old task", A),
            ("connect", A),
            ("connect", A),
            ("connect", A),
            ("connect", A),
            ("old task", A),
        ]
        for _ in range(5):
            heard, _, unattributed, _, unspoken, overlaps = asyncio.run(
                route_run(steps, [0.004])
            )
            self.assertEqual((unspoken, overlaps), ([], []))
            self.assertTrue(all(heard.get(task_id) for task_id in unattributed))


class HomeTests(unittest.IsolatedAsyncioTestCase):
    async def test_owners_never_change_the_records_older_code_reads(self):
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
        await asyncio.gather(*tasks.writes)
        kinds = {"task/": Task, "job/": Job, "approval/": Approval}
        for prefix, record in kinds.items():
            found = await store.items(prefix)
            self.assertTrue(found)
            for _, value in found:
                record.model_validate(value)
                self.assertNotIn("device_id", value)
        owners = await store.items("owner/")
        self.assertEqual({value["device_id"] for _, value in owners}, {A})
        self.assertEqual(
            {key.split("/")[1] for key, _ in owners}, {"task", "job", "approval"}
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

    async def test_an_old_result_in_flight_is_never_spoken_twice(self):
        gate = asyncio.Event()

        class Held(Listener):
            async def deliver(self, item):
                self.heard.append(item)
                await gate.wait()
                return "played"

        tasks = Tasks(Ledger(MemoryStore()), lambda: Agent())
        task = await tasks.ledger.accept(title="Old", request="r", read_only=True)
        tasks.launch(task)
        await settle(tasks)
        holder, newcomer = Held(A), Listener(None)
        tasks.connect(holder)
        await tasks.start()
        try:
            for _ in range(100):
                await asyncio.sleep(0.002)
                if holder.heard:
                    break
            tasks.connect(newcomer)
            for _ in range(50):
                await asyncio.sleep(0.002)
            self.assertEqual((len(holder.heard), newcomer.heard), (1, []))
            gate.set()
            for _ in range(100):
                await asyncio.sleep(0.002)
                if (await tasks.ledger.task(task.id)).spoken_at is not None:
                    break
            stored = await tasks.ledger.task(task.id)
            self.assertEqual(stored.delivery_attempts, 1)
            self.assertIsNotNone(stored.spoken_at)
            self.assertEqual(newcomer.heard, [])
        finally:
            gate.set()
            await tasks.close()

    async def test_legacy_results_wait_for_the_legacy_device(self):
        tasks = Tasks(Ledger(MemoryStore()), lambda: Agent())
        task = await tasks.accept(scope(tasks, "s1", None), "Mine", "r", True)
        await settle(tasks)
        linked = Listener(A)
        tasks.connect(linked)
        await tasks.deliver_all()
        self.assertEqual(linked.heard, [])
        legacy = Listener(None)
        tasks.connect(legacy)
        await tasks.deliver_all()
        self.assertEqual([item.task_id for item in legacy.heard], [task.id])

    async def test_a_removed_device_hands_its_results_to_another(self):
        tasks = Tasks(Ledger(MemoryStore()), lambda: Agent())
        task = await tasks.accept(scope(tasks, "s1", A), "Gone", "r", True)
        await settle(tasks)
        other = Listener(B)
        tasks.connect(other)
        await tasks.deliver_all()
        self.assertEqual(other.heard, [])
        tasks.retire(A)
        await tasks.deliver_all()
        self.assertEqual([item.task_id for item in other.heard], [task.id])
        fresh = Tasks(tasks.ledger, lambda: Agent())
        stored = await tasks.ledger.task(task.id)
        self.assertEqual(await fresh.task_owner(stored), A)

        async def removed(device_id):
            return device_id == A

        fresh.removed = removed
        fresh.retired.clear()
        self.assertIsNone(await fresh.task_owner(stored))

    async def test_an_old_approval_is_cleared_where_it_was_asked(self):
        tasks = Tasks(Ledger(MemoryStore()), lambda: Agent())
        task = await tasks.ledger.accept(title="Old", request="r", read_only=False)
        legacy = Listener(None)
        tasks.connect(legacy)
        await tasks.requested(
            {"type": "approval.request", "run_id": "run", "request_id": "ask1"},
            Agent(),
            RunTrace(),
            None,
            task.id,
            None,
        )
        await tasks.deliver_all()
        self.assertEqual([item.delivery_id for item in legacy.heard], ["aask1"])
        legacy.closed = True
        linked = Listener(A)
        tasks.connect(linked)
        tasks.live.pop("ask1", None)
        await tasks.cancel_approval("ask1", "run ended")
        self.assertEqual(linked.cleared, [])
        back = Listener(None)
        tasks.connect(back)
        await tasks.deliver_all()
        self.assertEqual(back.cleared, ["ask1"])
        self.assertEqual(tasks.clears, {})

    async def test_a_web_answer_clears_its_owner_or_every_open_slate(self):
        for holder, cleared in ((B, {B: ["ask"]}), (None, {A: ["ask"], B: ["ask"]})):
            with self.subTest(holder=holder):
                tasks = Tasks(Ledger(MemoryStore()), lambda: Agent())
                slates = {device: Listener(device) for device in (A, B)}
                for listener in slates.values():
                    tasks.connect(listener)
                await tasks.requested(
                    {"type": "approval.request", "run_id": "run", "request_id": "ask"},
                    Agent(),
                    RunTrace(),
                    None,
                    None,
                    "turn",
                    holder,
                )
                await tasks.decide("ask", "run", "once", "web")
                self.assertEqual(
                    {device: s.cleared for device, s in slates.items() if s.cleared},
                    cleared,
                )
                self.assertEqual(tasks.clears, {})

    async def test_a_stuck_device_never_holds_up_another(self):
        hung = asyncio.Event()

        class Stuck(Listener):
            async def clear(self, request_id):
                await hung.wait()
                return True

        tasks = Tasks(Ledger(MemoryStore()), lambda: Agent())
        stuck, other = Stuck(A), Listener(B)
        tasks.connect(stuck)
        tasks.connect(other)
        held, mine = RunTrace(), RunTrace()
        for trace, request_id, device in ((held, "askA", A), (mine, "askB", B)):
            await tasks.requested(
                {"type": "approval.request", "run_id": "r", "request_id": request_id},
                Agent(),
                trace,
                None,
                None,
                "turn",
                device,
            )
        with patch("slate.tasks.service.CLEAR_SECONDS", 0.05):
            stalled = asyncio.create_task(tasks.release(held))
            await asyncio.sleep(0.01)
            async with asyncio.timeout(0.5):
                await tasks.release(mine)
            self.assertEqual(other.cleared, ["askB"])
            await tasks.accept(scope(tasks, "s1", B), "Fast", "r", True)
            await settle(tasks)
            async with asyncio.timeout(0.5):
                await tasks.deliver_to(tasks.connections[B])
            self.assertEqual(len(other.heard), 1)
            with self.assertLogs("slate.tasks", "WARNING"):
                await stalled
        self.assertIn("askA", tasks.clears)
        hung.set()


class LaggyStore(MemoryStore):
    def __init__(self) -> None:
        super().__init__()
        self.lag = 0.0

    async def get(self, key):
        await asyncio.sleep(self.lag)
        return await super().get(key)

    async def put(self, key, value):
        await asyncio.sleep(self.lag)
        await super().put(key, value)

    async def items(self, prefix):
        found = await super().items(prefix)
        await asyncio.sleep(self.lag)
        return found


class LaggyScans(MemoryStore):
    def __init__(self) -> None:
        super().__init__()
        self.lag = 0.0

    async def items(self, prefix):
        found = await super().items(prefix)
        await asyncio.sleep(self.lag)
        return found


class Timed(Listener):
    def __init__(self, device_id, seconds=0.0, result="played") -> None:
        super().__init__(device_id)
        self.seconds = seconds
        self.result = result
        self.release = asyncio.Event()
        if not seconds:
            self.release.set()

    async def deliver(self, item):
        self.heard.append((item.task_id, item.delivery_id[-2:], item.replay))
        if self.result == "cancelled":
            await self.release.wait()
        else:
            await asyncio.sleep(self.seconds)
        return self.result


async def old_results(tasks: Tasks, *titles: str) -> None:
    for title in titles:
        task = await tasks.ledger.accept(
            title=title, request="r", read_only=True, key=title
        )
        tasks.launch(task)
    await settle(tasks)


class DeliveryLoopTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_busy_device_is_tried_once_per_wake(self):
        for device in (None, A):
            with self.subTest(device=device):
                tasks = Tasks(Ledger(MemoryStore()), lambda: Agent())
                await tasks.accept(scope(tasks, "s", device), "Done", "r", True)
                await settle(tasks)
                busy = Timed(device, result="busy")
                tasks.connect(busy)
                await tasks.start()
                await asyncio.sleep(0.3)
                await tasks.close()
                self.assertEqual(len(busy.heard), 1)

    async def test_a_reconnect_mid_announcement_keeps_the_replay_order(self):
        for device in (None, A):
            with self.subTest(device=device):
                store = LaggyStore()
                tasks = Tasks(Ledger(store), lambda: Agent())
                await old_results(tasks, "first", "second")
                if device is not None:
                    for task in await tasks.ledger.tasks():
                        tasks.set_owner(f"task/{task.id}", device)
                old = Timed(device, result="cancelled")
                tasks.connect(old)
                await tasks.start()
                await asyncio.sleep(0.2)
                store.lag = 0.05
                old.closed = True
                tasks.disconnect(old)
                old.release.set()
                await asyncio.sleep(0)
                new = Timed(device)
                tasks.connect(new)
                await asyncio.sleep(1.5)
                await tasks.close()
                first, second = [task.id for task in await tasks.ledger.tasks()]
                self.assertEqual(old.heard, [(first, "-1", False)])
                self.assertEqual(
                    new.heard, [(first, "-2", True), (second, "-1", False)]
                )

    async def test_a_stale_snapshot_never_plays_a_result_twice(self):
        for second, laggy in ((B, LaggyStore), (None, LaggyStore), (B, LaggyScans)):
            with self.subTest(second=second, store=laggy.__name__):
                store = laggy()
                tasks = Tasks(Ledger(store), lambda: Agent())
                await old_results(tasks, "only")
                first = Timed(A if second is not None else None, seconds=0.3)
                tasks.connect(first)
                await tasks.start()
                await asyncio.sleep(0.15)
                store.lag = 0.1
                late = Timed(second)
                tasks.connect(late)
                await asyncio.sleep(1.5)
                await tasks.close()
                self.assertEqual(len(first.heard) + len(late.heard), 1)


class QuietTests(unittest.IsolatedAsyncioTestCase):
    async def test_talk_over_waits_and_timers_belong_to_one_device(self):
        tasks = Tasks(Ledger(MemoryStore()), lambda: Agent())
        await tasks.accept(scope(tasks, "s1", A), "Mine", "r", True)
        await tasks.accept(scope(tasks, "s2", B), "Yours", "r", True)
        await settle(tasks)
        talker = Timed(A, result="cancelled")
        talker.release.set()
        talker.quiet_seconds = lambda: 0.0
        other = Timed(B)
        other.quiet_seconds = lambda: 0.0
        tasks.connect(talker)
        tasks.connect(other)
        await tasks.deliver_all()
        self.assertEqual((len(talker.heard), len(other.heard)), (1, 1))
        held = tasks.connections[A]
        self.assertIsNotNone(held.waking)
        self.assertIsNone(tasks.connections[B].waking)
        await tasks.deliver_all()
        self.assertEqual(len(talker.heard), 1)
        tasks.wake_after(tasks.connections[B], 5)
        tasks.disconnect(talker)
        self.assertIsNone(held.waking)
        self.assertIsNotNone(tasks.connections[B].waking)
        tasks.connections[B].rest()
        back = Timed(A)
        tasks.connect(back)
        await tasks.deliver_all()
        self.assertEqual([entry[1:] for entry in back.heard], [("-2", True)])


class BusySlotTests(unittest.IsolatedAsyncioTestCase):
    async def test_busy_devices_never_wake_each_other_in_a_loop(self):
        jitter = random.Random(11)

        class Remote(LaggyStore):
            def pause(self):
                return self.lag * (1 + jitter.uniform(-0.3, 0.3))

            async def get(self, key):
                await asyncio.sleep(self.pause())
                return await MemoryStore.get(self, key)

            async def put(self, key, value):
                await asyncio.sleep(self.pause())
                await MemoryStore.put(self, key, value)

            async def items(self, prefix):
                found = await MemoryStore.items(self, prefix)
                await asyncio.sleep(self.pause())
                return found

        remote = Remote()
        tasks = Tasks(Ledger(CachedStore(remote)), lambda: Agent())
        devices = (A, B, C)
        for device in devices:
            await tasks.accept(scope(tasks, f"s{device}", device), "Done", "r", True)
        await settle(tasks)
        busy = [Timed(device, result="busy") for device in devices]
        tasks.connect(busy[0])
        await tasks.start()
        remote.lag = 0.04
        for listener in busy[1:]:
            await asyncio.sleep(0.02)
            tasks.connect(listener)
        await asyncio.sleep(4)
        await tasks.close()
        counts = [len(listener.heard) for listener in busy]
        self.assertTrue(all(count <= 3 for count in counts), counts)

    async def test_a_device_removed_later_is_noticed(self):
        removed = set()

        async def gone(device_id):
            return device_id in removed

        tasks = Tasks(Ledger(MemoryStore()), lambda: Agent())
        tasks.removed = gone
        task = await tasks.accept(scope(tasks, "s1", A), "Late", "r", True)
        await settle(tasks)
        self.assertEqual(await tasks.task_owner(task), A)
        removed.add(A)
        self.assertIsNone(await tasks.task_owner(task))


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

    async def run(self, message, progress, *, device_context, place=None):
        token = device_context.split("opaque scope is ", 1)[1].split(".", 1)[0]
        device, action, turn_id = message.split()
        device = None if device == "legacy" else device
        if place != PLACES[device]:
            self.sim.violations.append(
                f"turn {turn_id} of {self.sim.name(device)} ran with {place}"
            )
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
            self.sim.task_titles[task.id] = f"T {turn_id}"
        elif action == "approval":
            request_id = f"ask-{turn_id}"
            self.sim.approvals[request_id] = device
            await progress(
                {
                    "type": "approval.request",
                    "request_id": request_id,
                    "run_id": f"run-{turn_id}",
                    "command": "Send a text",
                }
            )
        await progress({"type": "reply.delta", "delta": "Done."})
        return "Done."

    async def approve(self, run_id, request_id, choice):
        pass

    async def close(self):
        pass


class PlacedAgent(Agent):
    def __init__(self, sim: "Simulation") -> None:
        super().__init__("Counted to ten.")
        self.sim = sim

    async def run(self, message, progress=None, **kwargs):
        title = message.rsplit("Task: ", 1)[-1].split("\n", 1)[0]
        task_id = next(
            (
                task_id
                for task_id, turn in self.sim.task_titles.items()
                if turn == title
            ),
            None,
        )
        if task_id is not None:
            self.sim.places_checked += 1
            owner = self.sim.homes[task_id]
            if kwargs.get("place") != PLACES[owner]:
                self.sim.violations.append(
                    f"task {task_id} of {self.sim.name(owner)} ran with "
                    f"{kwargs.get('place')}"
                )
        return self.answer


class Simulation:
    def __init__(self, seed: int) -> None:
        self.random = random.Random(seed)
        self.seed = seed
        self.tasks = Tasks(
            Ledger(MemoryStore()), lambda: PlacedAgent(self), homes=home_of
        )
        self.sessions = VoiceSessions(self.tasks, homes=home_of)
        router_app = FastAPI()
        router_app.include_router(device_router, prefix="/api")
        router_app.state.voice = self.sessions
        self.http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=router_app), base_url="http://slate"
        )
        self.sockets: dict[str | None, Socket] = {}
        self.serving: set[asyncio.Task] = set()
        self.homes: dict[str, str | None] = {}
        self.task_titles: dict[str, str] = {}
        self.places_checked = 0
        self.turns: dict[str, str | None] = {}
        self.commands: list[tuple[str | None, str, int]] = []
        self.violations: list[str] = []
        self.evictions: list[tuple[str | None, int]] = []
        self.played: list[tuple[str | None, str]] = []
        self.results: dict[str, int] = {}
        self.steps = 0
        self.talk_overs = 0
        self.approvals: dict[str, str | None] = {}
        self.asked: list[tuple[str | None, str]] = []
        self.cleared: list[tuple[str | None, str]] = []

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
        if kind in ("approval", "approval_cleared"):
            request_id = event.get("request_id")
            holder = self.approvals.get(request_id, "missing")
            if holder != socket.device:
                self.violations.append(
                    f"{kind} {request_id} of {self.name(holder)} reached "
                    f"{self.name(socket.device)}"
                )
            target = self.asked if kind == "approval" else self.cleared
            target.append((socket.device, request_id))
        delivery = event.get("delivery_id")
        if isinstance(delivery, str) and delivery.startswith("d"):
            task_id = owner(delivery)
            home = self.homes.get(task_id, "missing")
            if home != socket.device:
                self.violations.append(
                    f"{delivery} of {self.name(home)} reached "
                    f"{self.name(socket.device)}"
                )
            if kind == "reply" and event.get("final"):
                self.played.append((socket.device, task_id))
                socket.say({"type": "played", "delivery_id": delivery})

    def closed(self, socket: Socket, code: int) -> None:
        if code != 4000:
            return
        if CONNECTING.get() != socket.device or self.sockets[socket.device] is socket:
            self.violations.append(
                f"socket {socket.number} of {self.name(socket.device)} was evicted "
                "without a newer connection of its own device"
            )
        self.evictions.append((socket.device, socket.number))

    def up(self, device: str | None) -> bool:
        socket = self.sockets.get(device)
        return socket is not None and not socket.gone

    async def connect(self, device: str | None) -> None:
        CONNECTING.set(device)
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

    async def talk_over(self, device: str | None) -> None:
        if not self.up(device):
            return
        socket = self.sockets[device]
        await self.turn(device, "task")
        mark = len(socket.frames)
        for _ in range(400):
            await asyncio.sleep(0.005)
            if not self.up(device) or self.sockets[device] is not socket:
                return
            if any(
                frame.get("type") == "reply"
                and frame.get("delivery_id")
                and not frame.get("final")
                for frame in socket.frames[mark:]
            ):
                await self.turn(device, "chat")
                self.talk_overs += 1
                return

    async def quiet(self) -> None:
        loop = asyncio.get_running_loop()
        for _ in range(400):
            await asyncio.sleep(0.005)
            busy = any(
                session.turn is not None
                or (session.turn_task is not None and not session.turn_task.done())
                for session in self.sessions.open()
            )
            working = bool(self.tasks.running) or any(
                not worker.done() for worker in self.tasks.workers.values()
            )
            waiting = any(
                not socket.inbox.empty()
                for socket in self.sockets.values()
                if not socket.gone
            )
            timing = any(
                connection.waking is not None and connection.waking.when() > loop.time()
                for connection in self.tasks.connections.values()
            )
            if not busy and not working and not waiting and not timing:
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
        self.steps += 1
        moves = []
        for _ in range(self.random.randint(1, 3)):
            device = self.random.choice(DEVICES)
            move = self.random.choice(
                [
                    "connect",
                    "connect",
                    "drop",
                    "chat",
                    "command",
                    "task",
                    "task",
                    "approval",
                    "talk over",
                ]
            )
            moves.append((move, device))
        work = []
        for move, device in moves:
            if move == "connect":
                work.append(self.connect(device))
            elif move == "drop":
                work.append(self.drop(device))
            elif move == "talk over":
                work.append(self.talk_over(device))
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
            if home != device:
                self.violations.append(f"{task_id} played on the wrong device")
        tasks_played = [task_id for _, task_id in self.played]
        for task_id in set(tasks_played):
            if tasks_played.count(task_id) > 1:
                self.violations.append(f"{task_id} was played twice")
        if self.results.get("busy", 0) > 10 * (self.steps + 1):
            self.violations.append(
                f"{self.results['busy']} busy deliveries in {self.steps} steps"
            )

    async def close(self) -> None:
        await self.sessions.close()
        for task in list(self.serving):
            task.cancel()
        await asyncio.gather(*self.serving, return_exceptions=True)
        await self.tasks.close()
        await self.http.aclose()


async def simulate(
    seed: int, steps: int = 25, opening: list[tuple[str, str | None]] = ()
) -> Simulation:
    sim = Simulation(seed)

    async def transcribe(audio, *, timings):
        async for _ in audio:
            pass
        yield heard_text(sim)

    async def speak(text, *, timings):
        yield b"\x40\x10" * (SAMPLE_RATE // 100)

    deliver = VoiceSession.deliver

    async def counted(session, item):
        result = await deliver(session, item)
        sim.results[result] = sim.results.get(result, 0) + 1
        return result

    with (
        patch.object(VoiceSession, "deliver", counted),
        patch("slate.tasks.service.QUIET_SECONDS", 0.05),
        patch("slate.tasks.service.LONGEST_QUIET_SECONDS", 0.2),
        patch("slate.voice.session.speech_backends", return_value={}),
        patch("slate.voice.session.create_agent", side_effect=lambda: TurnAgent(sim)),
        patch("slate.voice.session.transcribe_stream", transcribe),
        patch("slate.voice.session.speak_stream", speak),
        patch("slate.voice.session.device_time_zone", return_value=None),
    ):
        await sim.tasks.start()
        try:
            for move, device in opening:
                if move == "connect":
                    await sim.connect(device)
                else:
                    await sim.connect(device)
                    await sim.quiet()
                    await sim.talk_over(device)
                await sim.quiet()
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
        reached = {
            "commands": 0,
            "evictions": 0,
            "linked plays": 0,
            "legacy plays": 0,
            "approvals": 0,
            "clears": 0,
            "task places": 0,
            "talked over": 0,
        }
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
                reached["approvals"] += len(sim.asked)
                reached["clears"] += len(sim.cleared)
                reached["task places"] += sim.places_checked
                reached["talked over"] += sim.results.get("cancelled", 0)
                for _, task_id in sim.played:
                    if sim.homes.get(task_id) is None:
                        reached["legacy plays"] += 1
                    else:
                        reached["linked plays"] += 1
        self.assertTrue(all(reached.values()), reached)


class TalkOverTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_result_talked_over_is_spoken_on_its_own_slate_once_quiet(self):
        for device in (A, None):
            with self.subTest(device=device):
                sim = await simulate(
                    0, steps=0, opening=[("connect", B), ("talk", device)]
                )
                self.assertEqual(sim.violations, [])
                self.assertEqual(sim.talk_overs, 1)
                self.assertGreaterEqual(sim.results.get("cancelled", 0), 1)
                spoken = [task for owner, task in sim.played if owner == device]
                self.assertEqual(len(spoken), 1)
                self.assertTrue(all(owner == device for owner, _ in sim.played))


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

    async def test_each_device_gets_its_own_home_time_zone(self):
        sessions = VoiceSessions(homes=home_of)
        sockets = {}
        for device in (A, B):
            socket = Mock(close=AsyncMock(), send_text=AsyncMock())
            sockets[device] = socket
            await sessions.connect(socket, Hello(type="hello"), device)
        with patch(
            "slate.voice.session.device_time_zone",
            side_effect=lambda zone: zone,
        ):
            for device in (A, B):
                await sessions.session(device).send_time_zone()
        for device in (A, B):
            frames = [
                json.loads(call.args[0])
                for call in sockets[device].send_text.await_args_list
            ]
            self.assertEqual(
                [frame["tz"] for frame in frames], [PLACES[device].time_zone]
            )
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

            async def run(self, message, progress, *, device_context, **_):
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
