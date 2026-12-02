import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch

from slate.tasks.ledger import Ledger
from slate.tasks.records import Outcome
from slate.tasks.service import Tasks
from slate.tasks.store import MemoryStore
from slate.voice.audio import SAMPLE_RATE
from slate.voice.session import RECALL_SECONDS, Hello, VoiceSession
from slate.voice.turn import Turn

ASKED = "Who do the Pacers play next?"
SAID = "The Pacers play the Knicks on Friday."


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


class Listening:
    def __init__(self) -> None:
        self.contexts: list[str] = []
        self.timings = {}
        self.last_run = {}

    async def run(self, message, progress, *, device_context, place=None):
        self.contexts.append(device_context)
        await progress({"type": "reply.delta", "delta": "Sure."})
        await progress({"type": "answer.complete", "text": "Sure."})
        return "Sure."

    async def close(self):
        pass


async def speak(text, *, timings):
    yield b"\x01\x00" * 160


class RecentTurnLedgerTests(unittest.IsolatedAsyncioTestCase):
    async def test_keeps_the_last_four_turns_of_each_device_trimmed(self):
        clock = Clock()
        ledger = Ledger(MemoryStore(), clock=clock)
        for index in range(6):
            clock.now += 10
            await ledger.keep_recent_turn(
                "dev-1", f"ask {index} " + "x" * 400, f"say {index}"
            )
        await ledger.keep_recent_turn("dev-2", "other device", "other answer")
        turns = await ledger.recent_turns("dev-1", 0)
        self.assertEqual([t["said"] for t in turns], [f"say {i}" for i in range(2, 6)])
        self.assertEqual(len(turns[0]["asked"]), 300)
        self.assertEqual(
            [t["asked"] for t in await ledger.recent_turns("dev-2", 0)],
            ["other device"],
        )
        self.assertEqual(await ledger.recent_turns("dev-3", 0), [])
        recent = await ledger.recent_turns("dev-1", clock.now - 15)
        self.assertEqual([t["said"] for t in recent], ["say 4", "say 5"])


class ReconnectTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.clock = Clock()
        self.ledger = Ledger(MemoryStore(), clock=self.clock)
        self.tasks = Tasks(self.ledger, Listening)
        self.patches = [
            patch("slate.voice.session.speak_stream", speak),
            patch("slate.voice.session.create_agent", Listening),
        ]
        for each in self.patches:
            each.start()
        self.sessions: list[VoiceSession] = []

    async def asyncTearDown(self):
        for session in self.sessions:
            await session.close()
        await self.tasks.close()
        for each in self.patches:
            each.stop()

    def connect(self, device="dev-1", reports_state=True) -> VoiceSession:
        socket = Mock(send_text=AsyncMock(), send_bytes=AsyncMock(), close=AsyncMock())
        session = VoiceSession(
            socket, Hello(type="hello", rate=SAMPLE_RATE), self.tasks
        )
        session.device_id = device
        if reports_state:
            session.resting = False
            session.muted = False
        self.sessions.append(session)
        return session

    async def ask(self, session: VoiceSession, text: str) -> str:
        turn = Turn(id=f"t{len(session.agent.contexts)}")
        session.turn = turn
        await asyncio.wait_for(session.respond(turn, text, []), 3)
        session.turn = None
        return session.agent.contexts[-1]

    async def finished_turn(self, session: VoiceSession, asked: str, said: str):
        turn = Turn(id="heard", origin="wake")
        session.turn = turn

        async def transcribe(audio, *, timings, pauses=False, flush_seconds=None):
            yield asked

        async def respond(turn, text, tts_timing):
            turn.said = said
            return said, "completed"

        session.respond = AsyncMock(side_effect=respond)
        with (
            patch("slate.voice.session.transcribe_stream", transcribe),
            patch("slate.voice.session.stt_pauses", AsyncMock(return_value=False)),
        ):
            await session.transcribe(turn)
        await asyncio.gather(*session.spawned)

    async def test_a_finished_turn_is_kept_for_the_next_connection(self):
        first = self.connect()
        await self.finished_turn(first, f" {ASKED}", SAID)
        turns = await self.ledger.recent_turns("dev-1", 0)
        self.assertEqual([(t["asked"], t["said"]) for t in turns], [(ASKED, SAID)])

    async def test_hey_slate_after_a_reconnect_knows_the_recent_turns(self):
        first = self.connect()
        await self.finished_turn(first, ASKED, SAID)
        await first.close()
        self.clock.now += 120
        again = self.connect()
        context = await self.ask(again, "What time is that game?")
        self.assertIn(repr(ASKED), context)
        self.assertIn(repr(SAID), context)
        self.assertIn("2 minutes ago", context)
        later = await self.ask(again, "And the one after?")
        self.assertNotIn(ASKED, later)

    async def test_turns_older_than_ten_minutes_never_come_back(self):
        first = self.connect()
        await self.finished_turn(first, ASKED, SAID)
        self.clock.now += RECALL_SECONDS + 1
        context = await self.ask(self.connect(), "What time is it?")
        self.assertNotIn(ASKED, context)
        self.assertNotIn("new conversation", context)

    async def test_another_device_never_sees_these_turns(self):
        await self.finished_turn(self.connect("dev-1"), ASKED, SAID)
        context = await self.ask(self.connect("dev-2"), "What time is it?")
        self.assertNotIn(ASKED, context)

    async def test_old_firmware_records_nothing_and_gets_no_recap(self):
        old = self.connect(reports_state=False)
        await self.finished_turn(old, ASKED, SAID)
        self.assertEqual(await self.ledger.recent_turns("dev-1", 0), [])
        await self.ledger.keep_recent_turn("dev-1", ASKED, SAID)
        context = await self.ask(self.connect(reports_state=False), "What time?")
        self.assertNotIn(ASKED, context)

    async def test_running_and_recent_tasks_are_named_but_old_ones_are_not(self):
        stale = await self.ledger.accept(
            title="Old research", request="old", read_only=True
        )
        await self.ledger.finish(stale.id, Outcome(kind="finished", summary="Done."))
        self.clock.now += RECALL_SECONDS + 1
        running = await self.ledger.accept(
            title="Compare headphones",
            request="Compare three headphones under 350 dollars",
            read_only=True,
        )
        done = await self.ledger.accept(title="Weather", request="w", read_only=True)
        await self.ledger.finish(
            done.id, Outcome(kind="finished", summary="Sunny all weekend.")
        )
        context = await self.ask(self.connect(), "How is that going?")
        self.assertNotIn("Old research", context)
        self.assertIn(
            f"Background task 'Compare headphones': still running; the user asked "
            f"{running.request!r}.",
            context,
        )
        self.assertIn(
            "Background task 'Weather': finished. Sunny all weekend.", context
        )

    async def test_a_ledger_that_cannot_be_read_starts_the_turn_without_a_recap(self):
        session = self.connect()
        self.ledger.recent_turns = AsyncMock(side_effect=OSError("dict down"))
        with self.assertLogs("slate.voice.session", "ERROR"):
            context = await self.ask(session, "What time is it?")
        self.assertNotIn("new conversation", context)
        self.assertEqual(len(session.agent.contexts), 1)

    async def test_a_ledger_that_cannot_save_never_fails_the_turn(self):
        session = self.connect()
        self.ledger.keep_recent_turn = AsyncMock(side_effect=OSError("dict down"))
        with self.assertLogs("slate.voice.session", "ERROR"):
            await self.finished_turn(session, ASKED, SAID)
        final = [
            call.args[0]
            for call in session.socket.send_text.await_args_list
            if '"final": true' in call.args[0]
        ]
        self.assertTrue(final)
        self.assertNotIn('"unsuccessful"', "".join(final))


if __name__ == "__main__":
    unittest.main()
