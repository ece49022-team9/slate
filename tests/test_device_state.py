import asyncio
import json
import unittest
from unittest.mock import AsyncMock, Mock, patch

from slate.tasks.judge import RunTrace
from slate.tasks.ledger import Ledger
from slate.tasks.service import Delivery, Scope, Tasks
from slate.tasks.store import MemoryStore
from slate.voice.audio import SAMPLE_RATE
from slate.voice.session import Hello, VoiceSession


def setUpModule():
    backends = patch("slate.voice.session.speech_backends", return_value={})
    backends.start()
    unittest.addModuleCleanup(backends.stop)


class Worker:
    def __init__(self, release: asyncio.Event) -> None:
        self.release = release
        self.run_id = "run-worker"

    async def run(self, message, progress=None, **_):
        await self.release.wait()
        return "The 30th Fibonacci number is 832040."

    async def approve(self, *args):
        pass

    async def close(self):
        pass


async def speak(text, *, timings):
    yield b"\x01\x00" * 160


def frames(session):
    return [
        json.loads(call.args[0]) for call in session.socket.send_text.await_args_list
    ]


async def until(check, seconds=3.0):
    async with asyncio.timeout(seconds):
        while not check():
            await asyncio.sleep(0.005)


class DeviceStateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.release = asyncio.Event()
        self.tasks = Tasks(Ledger(MemoryStore()), lambda: Worker(self.release))
        socket = Mock(send_text=AsyncMock(), send_bytes=AsyncMock(), close=AsyncMock())
        with patch("slate.voice.session.create_agent", return_value=Mock()):
            self.session = VoiceSession(
                socket, Hello(type="hello", rate=SAMPLE_RATE), self.tasks
            )
        self.session.agent = Mock(close=AsyncMock())
        self.speech = patch("slate.voice.session.speak_stream", speak)
        self.speech.start()

    async def asyncTearDown(self):
        self.speech.stop()
        await self.session.close()
        await self.tasks.close()

    async def finished_task(self):
        trace = RunTrace()
        self.tasks.open_scope("scope", Scope(kind="turn", trace=trace))
        task = await self.tasks.accept("scope", "Fibonacci", "30th", True)
        self.release.set()
        await until(lambda: not self.tasks.running)
        return task

    async def state(self, resting, muted=False):
        await self.session.control(
            {"type": "device_state", "resting": resting, "muted": muted}
        )

    async def test_a_busy_device_holds_results_and_rests_into_them_on_one_connection(
        self,
    ):
        await self.tasks.start()
        self.tasks.connect(self.session)
        await self.state(False)
        task = await self.finished_task()
        await self.tasks.deliver_all()
        stored = await self.tasks.ledger.task(task.id)
        self.assertEqual((stored.delivery_attempts, stored.unconfirmed), (0, 0))
        self.assertFalse(any(f["type"] == "reply" for f in frames(self.session)))
        await self.state(True)
        await until(
            lambda: any(
                f["type"] == "reply" and f.get("final") for f in frames(self.session)
            )
        )
        final = [f for f in frames(self.session) if f["type"] == "reply"][-1]
        self.assertTrue(final["announcement"])
        self.assertEqual(final["delivery_id"], task.delivery_id + "-1")
        self.assertIn("832040", final["text"])
        self.session.played(final["delivery_id"])
        await until(lambda: self.session.turn is None)
        stored = await self.tasks.ledger.task(task.id)
        self.assertIsNotNone(stored.spoken_at)
        self.assertEqual(stored.delivery_attempts, 1)

    async def test_an_announcement_stopped_on_the_device_is_not_replayed_at_once(self):
        self.tasks.connect(self.session)
        await self.state(True)
        task = await self.finished_task()
        delivery = asyncio.create_task(self.tasks.deliver_all())
        await until(lambda: any(f["type"] == "reply" for f in frames(self.session)))
        await self.session.control({"type": "cancel"})
        await self.state(False)
        await self.state(True)
        await delivery
        for _ in range(3):
            await self.tasks.deliver_all()
        replies = {
            f["delivery_id"]
            for f in frames(self.session)
            if f["type"] == "reply" and f.get("delivery_id")
        }
        self.assertEqual(replies, {task.delivery_id + "-1"})
        stored = await self.tasks.ledger.task(task.id)
        self.assertIsNone(stored.spoken_at)
        self.assertEqual(stored.delivery_attempts, 1)
        self.assertIsNone(stored.given_up_at)

    async def test_the_device_volume_is_learned_on_every_state(self):
        await self.session.control(
            {"type": "device_state", "resting": True, "muted": False, "volume": 30}
        )
        self.assertEqual(self.session.volume, 30)
        await self.session.control(
            {"type": "device_state", "resting": True, "muted": False, "volume": 300}
        )
        self.assertEqual(self.session.volume, 30)

    async def test_busy_never_spends_a_try_however_often_it_is_asked(self):
        self.tasks.connect(self.session)
        await self.state(False)
        task = await self.finished_task()
        for _ in range(20):
            await self.tasks.deliver_all()
        stored = await self.tasks.ledger.task(task.id)
        self.assertEqual((stored.delivery_attempts, stored.given_up_at), (0, None))

    async def test_resting_wakes_the_delivery_loop_and_busy_does_not(self):
        self.tasks.wake.clear()
        await self.state(False)
        self.assertFalse(self.tasks.wake.is_set())
        await self.state(True)
        self.assertTrue(self.tasks.wake.is_set())
        self.tasks.wake.clear()
        await self.state(True, muted=True)
        self.assertTrue(self.tasks.wake.is_set())

    async def test_a_muted_resting_device_still_hears_announcements(self):
        await self.state(True, muted=True)
        item = Delivery("dt1", "Done.", "Done.", "completed", "t1")
        with patch("slate.voice.session.PLAYED_GRACE_SECONDS", 0.01):
            with self.assertLogs("slate.voice.session", "WARNING"):
                result = await self.session.deliver(item)
        self.assertEqual(result, "unconfirmed")
        self.assertTrue(self.session.muted)
        self.assertIn("reply", [f["type"] for f in frames(self.session)])

    async def test_a_busy_device_gets_nothing_spoken(self):
        await self.state(False)
        before = len(frames(self.session))
        item = Delivery("dt2", "Done.", "Done.", "completed", "t2")
        self.assertEqual(await self.session.deliver(item), "busy")
        self.assertEqual(len(frames(self.session)), before)
        self.assertEqual(self.session.socket.send_bytes.await_count, 0)

    async def test_firmware_without_device_state_keeps_todays_behavior(self):
        self.tasks.connect(self.session)
        trace = RunTrace()
        self.tasks.open_scope("scope", Scope(kind="turn", trace=trace))
        await self.tasks.accept("scope", "Fibonacci", "30th", True)
        item = Delivery("dt3", "Done.", "Done.", "completed", "t3")
        with patch("slate.voice.session.PLAYED_GRACE_SECONDS", 0.01):
            with self.assertLogs("slate.voice.session", "WARNING"):
                self.assertEqual(await self.session.deliver(item), "unconfirmed")
        self.release.set()
        await until(lambda: not self.tasks.running)
        await asyncio.sleep(0.01)
        self.assertNotIn("tasks", [f["type"] for f in frames(self.session)])
        self.assertIsNone(self.session.resting)

    async def test_task_counts_reach_the_device_on_its_first_state_and_on_change(self):
        self.tasks.connect(self.session)
        trace = RunTrace()
        self.tasks.open_scope("scope", Scope(kind="turn", trace=trace))
        await self.tasks.accept("scope", "Fibonacci", "30th", True)
        await self.state(False)
        await self.state(True)
        await until(lambda: len(self.counts()) == 1)
        self.release.set()
        await until(lambda: not self.tasks.running)
        await until(lambda: len(self.counts()) == 2)
        self.assertEqual(self.counts(), [1, 0])

    def counts(self):
        return [f["running"] for f in frames(self.session) if f["type"] == "tasks"]

    async def test_counts_are_capped_and_sent_only_on_change(self):
        await self.state(True)
        for running in (0, 3, 3, 150, 99, 2):
            self.session.background(running)
        await until(lambda: len(self.counts()) == 4)
        await asyncio.sleep(0.01)
        self.assertEqual(self.counts(), [0, 3, 99, 2])

    async def test_a_malformed_state_is_ignored(self):
        for message in (
            {"type": "device_state"},
            {"type": "device_state", "resting": "yes", "muted": False},
            {"type": "device_state", "resting": True, "muted": 1},
            {"type": "device_state", "resting": 0, "muted": False},
        ):
            with self.subTest(message=message):
                with self.assertLogs("slate.voice.session", "WARNING"):
                    await self.session.control(message)
                self.assertIsNone(self.session.resting)
        self.assertEqual(frames(self.session), [])


if __name__ == "__main__":
    unittest.main()
