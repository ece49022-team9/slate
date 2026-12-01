import asyncio
import json
import os
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

from fastapi.testclient import TestClient
from slate.app import app
from slate.tasks import speech
from slate.tasks.judge import RunTrace
from slate.tasks.ledger import Ledger, LedgerError
from slate.tasks.service import Tasks, short_title
from slate.tasks.store import MemoryStore
from slate.voice.audio import SAMPLE_RATE
from slate.voice.session import HANDOFF_SECONDS, Hello, VoiceSession, pieces
from slate.voice.turn import Turn

TOKEN = "device-token-for-tests"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
REQUEST = "Compare the three best espresso machines under 500 dollars"
ANSWER = "The Breville Bambino wins on value.\n---\nFull notes here."


def setUpModule():
    backends = patch("slate.voice.session.speech_backends", return_value={})
    backends.start()
    unittest.addModuleCleanup(backends.stop)


class SlowAgent:
    def __init__(self, answer=ANSWER, error=None, middle=None, early=None) -> None:
        self.answer = answer
        self.error = error
        self.middle = middle
        self.early = early
        self.release = asyncio.Event()
        self.run_id = None
        self.closed = False
        self.cancelled = False
        self.approvals = []
        self.timings = {}
        self.last_run = {}
        self.messages = []

    async def run(self, message, progress=None, **_):
        self.messages.append(message)
        self.run_id = "run-slow"
        if self.early is not None:
            await progress({"type": "reply.delta", "delta": self.early})
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        if self.middle is not None:
            await self.middle(self, progress)
        if self.error is not None:
            raise RuntimeError(self.error)
        await progress({"type": "answer.complete", "text": self.answer})
        return self.answer

    async def approve(self, run_id, request_id, choice):
        self.approvals.append((run_id, request_id, choice))

    async def close(self):
        self.closed = True


class Fresh:
    def __init__(self) -> None:
        self.made = []

    def __call__(self, **_):
        agent = Mock(close=AsyncMock(), timings={}, last_run={})
        self.made.append(agent)
        return agent


async def speak(text, *, timings):
    yield b"\x01\x00" * 160


async def until(check, seconds=3.0):
    async with asyncio.timeout(seconds):
        while not check():
            await asyncio.sleep(0.005)


class HandoffTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tasks = Tasks(Ledger(MemoryStore()), lambda: SlowAgent())
        self.fresh = Fresh()
        socket = Mock(send_text=AsyncMock(), send_bytes=AsyncMock(), close=AsyncMock())
        self.patches = [
            patch("slate.voice.session.create_agent", self.fresh),
            patch("slate.voice.session.speak_stream", self.speak),
            patch("slate.voice.session.HANDOFF_SECONDS", 0.05),
        ]
        for each in self.patches:
            each.start()
        self.session = VoiceSession(
            socket, Hello(type="hello", rate=SAMPLE_RATE), self.tasks
        )
        self.tasks.connect(self.session)
        self.spoken = []

    async def speak(self, text, *, timings):
        self.spoken.append(text)
        yield b"\x01\x00" * 160

    async def asyncTearDown(self):
        await self.session.close()
        await self.tasks.close()
        for each in self.patches:
            each.stop()

    def frames(self):
        return [
            json.loads(call.args[0])
            for call in self.session.socket.send_text.await_args_list
        ]

    async def busy(self):
        await self.session.control(
            {"type": "device_state", "resting": False, "muted": False}
        )

    async def rest(self):
        await self.session.control(
            {"type": "device_state", "resting": True, "muted": False}
        )

    async def turn(self, agent, text=REQUEST):
        self.session.agent = agent
        turn = Turn(id="t1")
        self.session.turn = turn
        started = time.monotonic()
        result = await asyncio.wait_for(self.session.respond(turn, text, []), 3)
        return turn, result, time.monotonic() - started

    async def only_task(self):
        tasks = await self.tasks.ledger.tasks()
        self.assertEqual(len(tasks), 1)
        return tasks[0]

    def test_the_handoff_waits_eight_seconds(self):
        self.assertEqual(HANDOFF_SECONDS, 8.0)

    async def test_a_silent_run_hands_off_and_its_result_is_announced_later(self):
        agent = SlowAgent()
        await self.busy()
        turn, result, took = await self.turn(agent)
        self.assertEqual(result, (speech.HANDOFF, "handed_off"))
        self.assertEqual(self.spoken, pieces(speech.HANDOFF))
        self.assertEqual(turn.said, speech.HANDOFF)
        self.assertLess(took, 1.0)
        self.assertFalse(agent.cancelled)
        self.assertIs(self.session.agent, self.fresh.made[-1])
        self.assertEqual(len(self.fresh.made), 2)
        task = await self.only_task()
        self.assertEqual(turn.background_task, task.id)
        self.assertEqual(
            (task.state, task.kind, task.turn_id, task.read_only),
            ("running", "background", "t1", False),
        )
        self.assertEqual(task.request, REQUEST)
        self.assertEqual(task.title, REQUEST)
        replies = [f for f in self.frames() if f["type"] == "reply"]
        self.assertEqual(replies[-1]["text"], speech.HANDOFF)
        self.session.turn = None
        await until(lambda: [0, 1] == self.counts())
        agent.release.set()
        await until(lambda: not self.tasks.running)
        self.assertEqual(self.counts(), [0, 1, 0])
        self.assertTrue(agent.closed)
        task = await self.tasks.ledger.task(task.id)
        self.assertEqual(task.outcome.kind, "finished")
        self.assertEqual(task.outcome.summary, "The Breville Bambino wins on value.")
        await self.tasks.deliver_all()
        self.assertEqual((await self.tasks.ledger.task(task.id)).delivery_attempts, 0)
        self.spoken.clear()
        with patch("slate.voice.session.PLAYED_GRACE_SECONDS", 0.01):
            await self.rest()
            with self.assertLogs("slate.voice.session", "WARNING"):
                await self.tasks.deliver_all()
        said = " ".join(self.spoken)
        self.assertTrue(said.startswith("Background task done: Compare the three"))
        self.assertIn("Breville Bambino wins on value.", said)
        self.assertNotIn("Full notes", said)
        announced = [f for f in self.frames() if f.get("announcement")]
        self.assertEqual(announced[-1]["delivery_id"], task.delivery_id + "-1")
        self.assertIn(
            ("outcome", "completed"), [(f["type"], f.get("kind")) for f in announced]
        )

    def counts(self):
        return [f["running"] for f in self.frames() if f["type"] == "tasks"]

    async def test_a_run_that_speaks_in_time_keeps_its_turn(self):
        early = "Twelve is the sum you asked for. "
        agent = SlowAgent(answer=early + "That is all.", early=early)

        async def later():
            await asyncio.sleep(0.15)
            agent.release.set()

        await self.busy()
        releaser = asyncio.create_task(later())
        turn, result, took = await self.turn(agent)
        await releaser
        self.assertEqual(result, (early + "That is all.", "completed"))
        self.assertGreater(took, 0.1)
        self.assertIsNone(turn.background_task)
        self.assertEqual(await self.tasks.ledger.tasks(), [])
        self.assertIs(self.session.agent, agent)
        self.assertNotIn(speech.HANDOFF, self.spoken)

    async def test_a_spoken_preamble_does_not_stop_the_handoff(self):
        class Preamble(SlowAgent):
            async def run(self, message, progress=None, **_):
                self.messages.append(message)
                await progress(
                    {"type": "reply.delta", "delta": "Let me look that up. "}
                )
                await progress(
                    {"type": "tool.started", "tool": "mcp__slate_device__web_search"}
                )
                await self.release.wait()
                return ANSWER

        agent = Preamble()
        await self.busy()
        turn, result, _ = await self.turn(agent)
        self.assertEqual(result, (speech.HANDOFF, "handed_off"))
        self.assertIsNotNone(turn.background_task)
        agent.release.set()

    async def test_an_intro_before_slow_tools_is_spoken_and_still_hands_off(self):
        class Intro(SlowAgent):
            async def run(self, message, progress=None, **_):
                await progress(
                    {"type": "message.interim", "text": "Let me look into that."}
                )
                await progress(
                    {"type": "tool.started", "tool": "mcp__slate_device__web_search"}
                )
                await self.release.wait()
                return ANSWER

        agent = Intro()
        await self.busy()
        turn, result, _ = await self.turn(agent)
        self.assertEqual(result, (speech.HANDOFF, "handed_off"))
        self.assertEqual(
            self.spoken, ["Let me look into that.", *pieces(speech.HANDOFF)]
        )
        self.assertIsNotNone(turn.background_task)
        agent.release.set()

    async def test_a_started_task_is_acknowledged_the_moment_it_is_saved(self):
        tasks = self.tasks
        heard = asyncio.Event()

        class Starter(SlowAgent):
            async def run(self, message, progress=None, **_):
                await progress(
                    {
                        "type": "tool.started",
                        "tool": "mcp__slate_device__start_background_task",
                    }
                )
                await tasks.accept(self.scope, "Compare espresso machines", "r", True)
                await until(lambda: len(self.spoken()) == 2)
                heard.set()
                await self.release.wait()
                await progress({"type": "answer.complete", "text": "OK"})
                return "OK"

        agent = Starter()
        agent.spoken = lambda: self.spoken
        await self.busy()
        self.session.agent = agent
        turn = Turn(id="t1")
        agent.scope = turn.scope
        self.session.turn = turn
        reply = asyncio.create_task(self.session.respond(turn, REQUEST, []))
        await asyncio.wait_for(heard.wait(), 2)
        self.assertFalse(reply.done())
        self.assertEqual(
            self.spoken,
            [
                "Started in the background: Compare espresso machines.",
                "I'll tell you when it's done.",
            ],
        )
        await asyncio.sleep(0.2)
        self.assertIsNone(turn.background_task)
        agent.release.set()
        display, kind = await asyncio.wait_for(reply, 2)
        self.assertEqual(kind, "completed")
        self.assertNotIn("OK", display)
        self.assertEqual(len(await self.tasks.ledger.tasks()), 1)

    async def test_a_run_already_in_the_background_cannot_start_a_second_task(self):
        tasks = self.tasks
        refused = []

        class Late(SlowAgent):
            async def run(self, message, progress=None, **_):
                await progress(
                    {"type": "tool.started", "tool": "mcp__slate_device__web_search"}
                )
                await self.release.wait()
                try:
                    await tasks.accept(
                        self.scope, "Compare espresso machines", "r", True
                    )
                except LedgerError as error:
                    refused.append(str(error))
                await progress({"type": "answer.complete", "text": ANSWER})
                return ANSWER

        agent = Late()
        await self.busy()
        self.session.agent = agent
        turn = Turn(id="t1")
        agent.scope = turn.scope
        self.session.turn = turn
        result = await asyncio.wait_for(self.session.respond(turn, REQUEST, []), 3)
        self.assertEqual(result, (speech.HANDOFF, "handed_off"))
        self.session.turn = None
        spoken = list(self.spoken)
        with self.assertLogs("slate.tasks", "WARNING"):
            agent.release.set()
            await until(lambda: not self.tasks.running)
        self.assertEqual(len(refused), 1)
        self.assertIn("already moved to the background", refused[0])
        self.assertEqual(self.spoken, spoken)
        task = await self.only_task()
        self.assertEqual(task.outcome.kind, "finished")

    def test_new_firmware_never_shows_a_bare_ok_after_a_started_task(self):
        trace = RunTrace()
        trace.accepted.append("t1")
        told = ["Started in the background: Espresso."]
        self.assertEqual(
            self.session.settle(trace, "OK.", told),
            ("", "Started in the background: Espresso. OK.", "completed"),
        )
        self.session.resting = True
        self.assertEqual(
            self.session.settle(trace, "OK.", told),
            ("", "Started in the background: Espresso.", "completed"),
        )
        self.assertEqual(
            self.session.settle(trace, "OK\n---\nThree picks", told),
            ("", "Started in the background: Espresso.\n---\nThree picks", "completed"),
        )
        self.assertEqual(
            self.session.settle(trace, "Also, it may take ten minutes.", told),
            (
                "Also, it may take ten minutes.",
                "Started in the background: Espresso. Also, it may take ten minutes.",
                "completed",
            ),
        )

    async def test_the_turn_after_a_handoff_knows_what_was_handed_off(self):
        class Quick(SlowAgent):
            async def run(self, message, progress=None, *, device_context=None, **_):
                self.messages.append((message, device_context))
                await progress({"type": "answer.complete", "text": "Sure."})
                return "Sure."

        self.session.device_id = "dev-1"
        slow = SlowAgent()
        await self.busy()
        _, result, _ = await self.turn(slow)
        self.assertEqual(result, (speech.HANDOFF, "handed_off"))
        follow = Quick()
        self.session.turn = None
        await self.turn(follow, "Only the ones with a milk frother")
        _, context = follow.messages[0]
        self.assertIn(f"still running; the user asked {REQUEST!r}", context)
        again = Quick()
        await self.turn(again, "What time is it")
        self.assertNotIn(REQUEST, again.messages[0][1])
        slow.release.set()

    async def test_a_ten_second_pixel_art_turn_keeps_its_turn_and_its_picture(self):
        tool = "mcp__slate_device__show_pixel_art"
        answer = "Here is a pixel cat."

        class Drawing(SlowAgent):
            async def run(self, message, progress=None, **_):
                self.messages.append(message)
                await progress({"type": "tool.started", "tool": tool})
                await asyncio.sleep(0.4)
                await progress({"type": "tool.completed", "tool": tool})
                await progress({"type": "answer.complete", "text": answer})
                return answer

        await self.busy()
        with patch("slate.voice.session.CARD_GRACE_SECONDS", 2.0):
            turn, result, took = await self.turn(Drawing())
        self.assertEqual(result, (answer, "completed"))
        self.assertGreater(took, 0.35)
        self.assertIsNone(turn.background_task)
        self.assertNotIn(speech.HANDOFF, self.spoken)
        self.assertEqual(await self.tasks.ledger.tasks(), [])

    async def test_a_picture_that_never_finishes_still_hands_off_after_the_grace(self):
        tool = "mcp__slate_device__show_picture"

        class Stuck(SlowAgent):
            async def run(self, message, progress=None, **_):
                self.messages.append(message)
                await progress({"type": "tool.started", "tool": tool})
                await self.release.wait()
                return ANSWER

        agent = Stuck()
        await self.busy()
        with patch("slate.voice.session.CARD_GRACE_SECONDS", 0.3):
            turn, result, took = await self.turn(agent)
        self.assertEqual(result, (speech.HANDOFF, "handed_off"))
        self.assertGreaterEqual(took, 0.25)
        agent.release.set()

    async def test_firmware_without_device_state_never_hands_off(self):
        agent = SlowAgent(answer="Done at last.")

        async def later():
            await asyncio.sleep(0.15)
            agent.release.set()

        releaser = asyncio.create_task(later())
        turn, result, took = await self.turn(agent)
        await releaser
        self.assertEqual(result, ("Done at last.", "completed"))
        self.assertIsNone(turn.background_task)
        self.assertEqual(await self.tasks.ledger.tasks(), [])
        self.assertNotIn("tasks", [f["type"] for f in self.frames()])

    async def test_a_run_that_fails_after_the_handoff_is_announced_as_failed(self):
        agent = SlowAgent(error="Hermes run failed: the site is down")
        await self.busy()
        await self.turn(agent)
        with self.assertLogs("slate.tasks", "ERROR"):
            agent.release.set()
            await until(lambda: not self.tasks.running)
        task = await self.only_task()
        self.assertEqual((task.state, task.outcome.display), ("failed", "unsuccessful"))
        self.assertTrue(speech.result(task).startswith("Background task failed:"))
        self.assertIn("the site is down", speech.result(task))

    async def test_an_approval_after_the_handoff_waits_in_the_ledger(self):
        approved = asyncio.Event()

        async def middle(agent, progress):
            await progress(
                {
                    "type": "approval.request",
                    "request_id": "ask-1",
                    "run_id": "run-slow",
                    "command": "Send a text to Sam",
                }
            )
            await approved.wait()

        agent = SlowAgent(middle=middle)
        await self.busy()
        await self.turn(agent)
        self.session.turn = None
        agent.release.set()
        await until(lambda: "ask-1" in self.tasks.live)
        task = await self.only_task()
        self.assertEqual(self.tasks.live["ask-1"].task_id, task.id)
        self.assertIsNone(self.tasks.live["ask-1"].notice)
        waiting = await self.tasks.pending_deliveries()
        self.assertEqual([item.approval["request_id"] for item in waiting], ["ask-1"])
        self.assertFalse(any(f["type"] == "approval" for f in self.frames()))
        await self.tasks.decide("ask-1", "run-slow", "once", "device")
        self.assertEqual(agent.approvals, [("run-slow", "ask-1", "once")])
        approved.set()
        await until(lambda: not self.tasks.running)
        task = await self.tasks.ledger.task(task.id)
        self.assertEqual(task.outcome.kind, "unverified")

    async def test_cancelling_before_the_handoff_stops_the_run(self):
        agent = SlowAgent()
        await self.busy()
        self.session.agent = agent
        turn = Turn(id="t1")
        self.session.turn = turn
        work = asyncio.create_task(self.session.respond(turn, REQUEST, []))
        await until(lambda: agent.run_id is not None)
        work.cancel()
        await asyncio.gather(work, return_exceptions=True)
        self.assertTrue(agent.cancelled)
        self.assertEqual(await self.tasks.ledger.tasks(), [])

    async def test_cancelling_while_the_task_is_saved_never_announces_it(self):
        agent = SlowAgent()
        saving = asyncio.Event()
        accept = self.tasks.ledger.accept

        async def slow_accept(**fields):
            saving.set()
            await asyncio.sleep(0.05)
            return await accept(**fields)

        self.tasks.ledger.accept = slow_accept
        await self.busy()
        self.session.agent = agent
        turn = Turn(id="t1")
        self.session.turn = turn
        work = asyncio.create_task(self.session.respond(turn, REQUEST, []))
        await saving.wait()
        work.cancel()
        await asyncio.gather(work, return_exceptions=True)
        with self.assertLogs("slate.tasks", "WARNING"):
            await until(lambda: not self.tasks.running)
        self.assertTrue(agent.cancelled)
        task = await self.only_task()
        self.assertEqual(task.state, "interrupted")
        self.assertIsNotNone(task.spoken_at)
        self.assertEqual(await self.tasks.pending_deliveries(), [])

    async def test_closing_the_session_after_the_handoff_keeps_the_run(self):
        agent = SlowAgent()
        await self.busy()
        await self.turn(agent)
        await self.session.close()
        self.assertFalse(agent.cancelled)
        self.assertFalse(agent.closed)
        self.assertTrue(self.fresh.made[-1].close.await_count)
        agent.release.set()
        await until(lambda: not self.tasks.running)
        self.assertEqual((await self.only_task()).state, "finished")

    async def test_a_ledger_that_cannot_save_keeps_the_turn_waiting(self):
        agent = SlowAgent(answer="Finally done.")

        async def refuse(**_):
            raise RuntimeError("store down")

        self.tasks.ledger.accept = refuse

        async def later():
            await asyncio.sleep(0.15)
            agent.release.set()

        await self.busy()
        releaser = asyncio.create_task(later())
        with self.assertLogs("slate", "ERROR"):
            turn, result, _ = await self.turn(agent)
        await releaser
        self.assertEqual(result, ("Finally done.", "completed"))
        self.assertIsNone(turn.background_task)
        self.assertIs(self.session.agent, agent)
        self.assertFalse(agent.closed)

    def test_long_requests_get_a_short_title(self):
        long = "please " * 30 + "find it"
        title = short_title(long)
        self.assertLessEqual(len(title), 80)
        self.assertTrue(title.endswith("..."))
        self.assertEqual(short_title("  What is  up? "), "What is up")


class HandoffSocketTests(unittest.TestCase):
    def test_a_long_voice_turn_hands_off_and_is_announced_once_the_device_rests(
        self,
    ):
        agent = SlowAgent()
        fresh = Fresh()
        made = iter([agent])

        def create(**options):
            return next(made, None) or fresh(**options)

        async def transcribe(audio, *, timings, pauses=False, flush_seconds=None):
            async for _ in audio:
                pass
            yield REQUEST

        with (
            patch.dict(os.environ, {"SLATE_DEVICE_TOKEN": TOKEN}),
            patch("slate.voice.session.create_agent", create),
            patch("slate.voice.session.transcribe_stream", transcribe),
            patch("slate.voice.session.speak_stream", speak),
            patch("slate.voice.session.HANDOFF_SECONDS", 0.2),
            TestClient(app) as client,
        ):
            with client.websocket_connect("/api/device/socket", headers=AUTH) as socket:
                socket.send_text(json.dumps({"type": "hello", "rate": 24000}))
                state = {"type": "device_state", "resting": True, "muted": False}
                socket.send_text(json.dumps(state))
                self.assertEqual(
                    json.loads(socket.receive_text()), {"type": "tasks", "running": 0}
                )
                socket.send_text(json.dumps({**state, "resting": False}))
                socket.send_text(json.dumps({"type": "start", "turn_id": "h1"}))
                socket.send_bytes(b"\x10\x00" * 480)
                socket.send_text(json.dumps({"type": "end", "turn_id": "h1"}))
                events = until_final(socket)
                final = events[-1]
                self.assertEqual(final["text"], speech.HANDOFF)
                self.assertEqual(final["turn_id"], "h1")
                self.assertIn({"type": "tasks", "running": 1}, events)
                self.assertFalse(any(e["type"] == "outcome" for e in events))
                report = client.get("/api/voice/reports", headers=AUTH).json()["h1"]
                self.assertTrue(report["background_task"].startswith("t"))
                client.portal.call(agent.release.set)
                self.assertEqual(
                    json.loads(socket.receive_text()), {"type": "tasks", "running": 0}
                )
                for _ in range(100):
                    tasks = client.get("/api/tasks", headers=AUTH).json()["tasks"]
                    if tasks[0]["state"] == "finished":
                        break
                    time.sleep(0.02)
                self.assertEqual(tasks[0]["state"], "finished")
                time.sleep(0.1)
                tasks = client.get("/api/tasks", headers=AUTH).json()["tasks"]
                self.assertEqual(tasks[0]["delivery_attempts"], 0)
                socket.send_text(json.dumps(state))
                events = until_final(socket)
                announced = events[-1]
                self.assertTrue(announced["announcement"])
                self.assertIn("Breville Bambino", announced["text"])
                socket.send_text(
                    json.dumps(
                        {"type": "played", "delivery_id": announced["delivery_id"]}
                    )
                )
                for _ in range(100):
                    tasks = client.get("/api/tasks", headers=AUTH).json()["tasks"]
                    if tasks[0]["spoken_at"]:
                        break
                    time.sleep(0.02)
                self.assertIsNotNone(tasks[0]["spoken_at"])
                self.assertTrue(agent.closed)


def until_final(socket):
    events = []
    while True:
        message = socket.receive()
        if message.get("bytes") is not None:
            continue
        event = json.loads(message["text"])
        events.append(event)
        if event["type"] == "reply" and event["final"]:
            return events


if __name__ == "__main__":
    unittest.main()
