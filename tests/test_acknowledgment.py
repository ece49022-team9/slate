import asyncio
import json
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

from slate.voice import session as voice_session
from slate.voice.audio import SAMPLE_RATE
from slate.voice.session import Hello, VoiceSession
from slate.voice.turn import Turn

DELAY = 0.3
FRAME = b"\x01\x00" * (SAMPLE_RATE // 50)
PHRASES = set(voice_session.ACKNOWLEDGMENT_PHRASES)


class AcknowledgmentTimingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.log = []
        self.spoken = []
        self.ack_speech_seconds = 0.0
        voice_session.acknowledgment_audio.clear()
        for target, value in (
            ("slate.voice.session.ACKNOWLEDGE", True),
            ("slate.voice.session.ACKNOWLEDGMENT_SECONDS", DELAY),
            ("slate.voice.session.speak_stream", self.speak),
        ):
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(voice_session.acknowledgment_audio.clear)

    async def asyncSetUp(self):
        await voice_session.prepare_acknowledgments()
        self.spoken.clear()

    def session(self):
        clock = time.monotonic

        async def text(data):
            self.log.append(("text", clock(), json.loads(data)))

        async def audio(data):
            self.log.append(("audio", clock(), data))

        socket = Mock(
            send_text=AsyncMock(side_effect=text),
            send_bytes=AsyncMock(side_effect=audio),
            close=AsyncMock(),
        )
        with patch(
            "slate.voice.session.create_agent", return_value=Mock(pending=set())
        ):
            session = VoiceSession(
                socket, Hello(type="hello", rate=SAMPLE_RATE, profile=False)
            )
        session.turn = Turn()
        return session

    async def speak(self, text, max_seconds=15, *, timings):
        self.spoken.append(text)
        if text in PHRASES:
            await asyncio.sleep(self.ack_speech_seconds)
            yield b"\x02\x00" * (SAMPLE_RATE // 10)
            return
        yield FRAME

    def replies(self):
        return [entry[2] for entry in self.log if entry[0] == "text"]

    def acknowledgments(self):
        return [event for event in self.replies() if event.get("acknowledgment")]

    def first_audio(self):
        return next(entry for entry in self.log if entry[0] == "audio")

    async def respond(self, session, generate):
        session.agent.run = generate
        started = time.monotonic()
        answer = await session.respond(session.turn, "request", [])
        return answer, time.monotonic() - started

    async def test_slow_search_turn_without_tool_events_gets_one_acknowledgment(self):
        session = self.session()

        async def generate(message, progress, *, device_context):
            await asyncio.sleep(DELAY * 2.5)
            await progress({"type": "reply.delta", "delta": "It is sunny today."})
            await progress({"type": "answer.complete", "text": "It is sunny today."})
            return "It is sunny today."

        answer, _ = await self.respond(session, generate)
        self.assertEqual(answer, "It is sunny today.")
        acknowledgments = self.acknowledgments()
        self.assertEqual(len(acknowledgments), 1)
        self.assertIn(acknowledgments[0]["text"], PHRASES)
        self.assertFalse(acknowledgments[0]["final"])
        kinds = [entry[0] for entry in self.log]
        self.assertEqual(kinds[0], "text")
        self.assertTrue(self.log[0][2].get("acknowledgment"))
        self.assertEqual(self.first_audio()[2][:2], b"\x02\x00")
        self.assertEqual(self.replies()[-1]["text"], "It is sunny today.")
        self.assertNotIn("acknowledgment", self.replies()[-1])
        real_audio = [entry for entry in self.log if entry[0] == "audio"]
        self.assertEqual(real_audio[-1][2][:2], b"\x01\x00")
        ack_text_at = self.log[0][1]
        ack_audio_at = self.first_audio()[1]
        self.assertLessEqual(ack_text_at, ack_audio_at)

    async def test_acknowledgment_waits_for_the_delay_after_the_transcript(self):
        session = self.session()

        async def generate(message, progress, *, device_context):
            await asyncio.sleep(DELAY * 2)
            await progress({"type": "answer.complete", "text": "Done."})
            return "Done."

        started = time.monotonic()
        await self.respond(session, generate)
        spoke_at = self.first_audio()[1] - started
        self.assertGreaterEqual(spoke_at, DELAY * 0.95)
        self.assertLess(spoke_at, DELAY + 0.15)

    async def test_fast_turn_gets_no_acknowledgment_and_is_not_held_back(self):
        session = self.session()

        async def generate(message, progress, *, device_context):
            await asyncio.sleep(DELAY / 6)
            await progress({"type": "reply.delta", "delta": "Orb set to blue."})
            await progress({"type": "answer.complete", "text": "Orb set to blue."})
            return "Orb set to blue."

        _, seconds = await self.respond(session, generate)
        self.assertEqual(self.acknowledgments(), [])
        self.assertTrue(PHRASES.isdisjoint(self.spoken))
        self.assertLess(seconds, DELAY)

    async def test_tool_events_alone_do_not_trigger_an_acknowledgment(self):
        session = self.session()

        async def generate(message, progress, *, device_context):
            await progress({"type": "tool.started", "tool": "set_orb"})
            await asyncio.sleep(DELAY / 3)
            await progress({"type": "answer.complete", "text": "Done."})
            return "Done."

        await self.respond(session, generate)
        self.assertEqual(self.acknowledgments(), [])

    async def test_streaming_answer_text_at_the_deadline_suppresses_it(self):
        session = self.session()

        async def generate(message, progress, *, device_context):
            await asyncio.sleep(DELAY * 0.8)
            await progress({"type": "reply.delta", "delta": "The forecast for"})
            await asyncio.sleep(DELAY * 0.6)
            await progress({"type": "reply.delta", "delta": " today is rain."})
            await progress(
                {"type": "answer.complete", "text": "The forecast for today is rain."}
            )
            return "The forecast for today is rain."

        await self.respond(session, generate)
        self.assertEqual(self.acknowledgments(), [])

    async def test_queued_answer_sentence_suppresses_it(self):
        session = self.session()

        async def generate(message, progress, *, device_context):
            await asyncio.sleep(DELAY * 0.9)
            await progress({"type": "reply.delta", "delta": "First part. "})
            await asyncio.sleep(DELAY * 0.5)
            await progress({"type": "tool.started", "tool": "web_search"})
            await asyncio.sleep(DELAY * 1.5)
            await progress({"type": "answer.complete", "text": "Found it."})
            return "Found it."

        await self.respond(session, generate)
        self.assertEqual(self.acknowledgments(), [])

    async def test_unprepared_phrase_is_skipped_without_holding_the_answer(self):
        voice_session.acknowledgment_audio.clear()
        self.ack_speech_seconds = DELAY * 3
        session = self.session()

        async def generate(message, progress, *, device_context):
            await asyncio.sleep(DELAY * 1.5)
            await progress({"type": "reply.delta", "delta": "Here you go."})
            await progress({"type": "answer.complete", "text": "Here you go."})
            return "Here you go."

        _, seconds = await self.respond(session, generate)
        self.assertEqual(self.acknowledgments(), [])
        audio = [entry[2] for entry in self.log if entry[0] == "audio"]
        self.assertTrue(all(chunk[:2] == b"\x01\x00" for chunk in audio if chunk))
        self.assertLess(seconds, DELAY * 2.5)
        await asyncio.sleep(DELAY * 10)
        self.assertEqual(set(voice_session.acknowledgment_audio), PHRASES)

    async def test_pending_approval_suppresses_it(self):
        session = self.session()

        async def generate(message, progress, *, device_context):
            await progress(
                {
                    "type": "approval.request",
                    "run_id": "run",
                    "request_id": "request",
                    "command": "rm notes.txt",
                }
            )
            await asyncio.sleep(DELAY * 1.5)
            await progress({"type": "answer.complete", "text": "Deleted."})
            return "Deleted."

        await self.respond(session, generate)
        self.assertEqual(self.acknowledgments(), [])

    async def test_long_turn_with_several_quiet_stretches_acknowledges_once(self):
        session = self.session()

        async def generate(message, progress, *, device_context):
            await asyncio.sleep(DELAY * 1.5)
            await progress({"type": "reply.delta", "delta": "Looking"})
            await progress({"type": "tool.started", "tool": "web_search"})
            await asyncio.sleep(DELAY * 1.5)
            await progress({"type": "message.interim", "text": "still"})
            await asyncio.sleep(DELAY * 1.5)
            await progress({"type": "answer.complete", "text": "Found two results."})
            return "Found two results."

        await self.respond(session, generate)
        self.assertEqual(len(self.acknowledgments()), 1)
        phrase_audio = [
            entry
            for entry in self.log
            if entry[0] == "audio" and entry[2][:2] == b"\x02\x00"
        ]
        self.assertGreaterEqual(len(phrase_audio), 1)
        self.assertEqual(
            {round(entry[1], 1) for entry in phrase_audio},
            {round(phrase_audio[0][1], 1)},
        )

    async def test_cancelled_turn_says_nothing(self):
        session = self.session()

        async def generate(message, progress, *, device_context):
            session.turn = Turn()
            await asyncio.sleep(DELAY * 1.5)
            return "Too late."

        await self.respond(session, generate)
        self.assertEqual(self.log, [])

    async def test_off_by_default_says_nothing_extra(self):
        session = self.session()

        async def generate(message, progress, *, device_context):
            await asyncio.sleep(DELAY * 1.5)
            await progress({"type": "answer.complete", "text": "Done."})
            return "Done."

        with patch("slate.voice.session.ACKNOWLEDGE", False):
            await self.respond(session, generate)
        self.assertEqual(self.acknowledgments(), [])
        self.assertTrue(PHRASES.isdisjoint(self.spoken))

    async def test_announcements_are_never_acknowledged(self):
        session = self.session()
        session.turn = Turn(announcement=True)

        async def generate(message, progress, *, device_context):
            await asyncio.sleep(DELAY * 1.5)
            await progress({"type": "answer.complete", "text": "Your timer is done."})
            return "Your timer is done."

        await self.respond(session, generate)
        self.assertEqual(self.acknowledgments(), [])

    async def test_phrases_are_prepared_once_and_reused(self):
        voice_session.acknowledgment_audio.clear()
        await voice_session.prepare_acknowledgments()
        await voice_session.prepare_acknowledgments()
        self.assertEqual(sorted(self.spoken), sorted(PHRASES))


if __name__ == "__main__":
    unittest.main()
