import json
import unittest
from unittest.mock import AsyncMock, Mock, patch

from hypothesis import given, settings
from hypothesis import strategies as st
from slate.voice.addressed import elsewhere
from slate.voice.audio import SAMPLE_RATE
from slate.voice.endpoint import FILLERS
from slate.voice.session import Hello, VoiceSession
from slate.voice.turn import Turn


def setUpModule():
    backends = patch("slate.voice.session.speech_backends", return_value={})
    backends.start()
    unittest.addModuleCleanup(backends.stop)


FOR_SLATE = (
    "What about tomorrow?",
    "And in Paris?",
    "Make it a large one.",
    "Yes, send it.",
    "No, the other one.",
    "Okay, set it.",
    "Slate, what about Friday?",
    "Hey Slate, how long will that take?",
    "Actually, make it three.",
    "Thanks, and what's the weather?",
    "Can you read that again?",
    "Wait, how much was it?",
    "Paris is the one I meant.",
    "Read me the second one",
    "Friday, what's on my calendar?",
    "Wow, and how tall is it?",
    "Listen, can you remind me at five?",
)
NOT_FOR_SLATE = (
    "Dinner",
    "Yeah.",
    "Thank you.",
    "Thanks!",
    "Okay thanks.",
    "No thanks.",
    "Got it.",
    "That's all.",
    "Never mind.",
    "John, where are my keys?",
    "Hey Maria, come look at this",
    "Honey, did you feed the dog?",
    "Mom! Dinner is ready",
    "Did you hear what Slate said?",
    "Ask Slate about the weather",
    "I think Slate just told us it's going to rain",
)


class ElsewhereTests(unittest.TestCase):
    def test_requests_that_continue_the_conversation_go_through(self):
        for heard in FOR_SLATE:
            with self.subTest(heard=heard):
                self.assertIsNone(elsewhere(heard))

    def test_room_talk_short_words_and_closings_are_dropped(self):
        for heard in NOT_FOR_SLATE:
            with self.subTest(heard=heard):
                self.assertIsNotNone(elsewhere(heard))

    def test_one_word_answers_count_after_a_question(self):
        for heard in ("Yes.", "Paris.", "Tomorrow", "Seven"):
            with self.subTest(heard=heard):
                self.assertIsNotNone(elsewhere(heard, asked=False))
                self.assertIsNone(elsewhere(heard, asked=True))
        self.assertIsNotNone(elsewhere("Hmm, um.", asked=True))
        self.assertIsNotNone(elsewhere("Thank you.", asked=True))

    @settings(max_examples=300, deadline=None)
    @given(st.lists(st.sampled_from(sorted(FILLERS)), max_size=5), st.booleans())
    def test_filler_alone_is_never_for_slate(self, fillers, asked):
        self.assertIsNotNone(elsewhere(" ".join(fillers), asked))

    @settings(max_examples=300, deadline=None)
    @given(
        st.sampled_from(FOR_SLATE),
        st.lists(st.sampled_from(sorted(FILLERS)), max_size=3),
    )
    def test_filler_around_a_request_does_not_drop_it(self, heard, fillers):
        padded = " ".join([*fillers, heard.lower()])
        self.assertIsNone(elsewhere(padded), padded)


class FollowUpTurnTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        socket = Mock(send_text=AsyncMock(), send_bytes=AsyncMock(), close=AsyncMock())
        with patch("slate.voice.session.create_agent", return_value=Mock()):
            self.session = VoiceSession(socket, Hello(type="hello", rate=SAMPLE_RATE))
        self.answered = []

    async def asyncTearDown(self):
        self.session.agent = Mock(close=AsyncMock())
        await self.session.close()

    def frames(self):
        return [
            json.loads(call.args[0])
            for call in self.session.socket.send_text.await_args_list
        ]

    async def turn(self, heard, origin="follow_up", said="Sure."):
        async def transcribe(audio, *, timings, pauses=False, flush_seconds=None):
            yield heard

        async def respond(turn, text, tts_timing):
            self.answered.append(text)
            turn.said = said
            return said, "completed"

        self.session.respond = respond
        self.session.turn = Turn(id="f1", origin=origin)
        with patch("slate.voice.session.transcribe_stream", transcribe):
            await self.session.transcribe(self.session.turn)
        return self.frames()[-1]

    async def test_room_talk_in_the_window_is_cancelled_quietly_and_logged(self):
        with self.assertLogs("slate.voice.session", "INFO") as logs:
            last = await self.turn("Honey, did you feed the dog?")
        self.assertEqual(
            last, {"type": "cancelled", "turn_id": "f1", "message": "Not for Slate"}
        )
        self.assertEqual(self.answered, [])
        self.assertEqual(self.session.socket.send_bytes.await_count, 0)
        self.assertTrue(any("was not for Slate" in line for line in logs.output))

    async def test_a_real_follow_up_is_answered_and_logged(self):
        with self.assertLogs("slate.voice.session", "INFO") as logs:
            last = await self.turn("What about tomorrow?")
        self.assertEqual(self.answered, ["What about tomorrow?"])
        self.assertEqual(last["type"], "reply")
        self.assertTrue(any("is for Slate" in line for line in logs.output))

    async def test_a_question_lets_a_one_word_answer_through_once(self):
        await self.turn("What should I name it?", origin="wake", said="Which name?")
        self.assertTrue(self.session.asked)
        await self.turn("Rover.")
        self.assertEqual(self.answered[-1], "Rover.")
        self.assertFalse(self.session.asked)
        last = await self.turn("Rover.")
        self.assertEqual(last["message"], "Not for Slate")

    async def test_other_origins_are_never_judged(self):
        for origin in ("wake", "button", None):
            with self.subTest(origin=origin):
                await self.turn("Honey, did you feed the dog?", origin=origin)
                self.assertEqual(self.answered[-1], "Honey, did you feed the dog?")

    async def test_a_volume_command_in_the_window_is_not_dropped(self):
        await self.session.control(
            {"type": "device_state", "resting": True, "muted": False}
        )
        with patch("slate.voice.session.speak_stream", speak):
            last = await self.turn("Louder")
        self.assertEqual(last["volume"], 100)
        self.assertEqual(self.answered, [])


async def speak(text, *, timings):
    yield b"\x01\x00" * 160


if __name__ == "__main__":
    unittest.main()
