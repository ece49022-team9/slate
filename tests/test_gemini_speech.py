import os
import unittest
from contextlib import aclosing
from unittest.mock import patch

from slate.voice import client, gemini
from slate.voice.audio import SAMPLE_BYTES, SAMPLE_RATE

SECOND = SAMPLE_RATE * SAMPLE_BYTES


def fake_audio(seconds: float):
    async def request_audio(text, key):
        total = int(seconds * SECOND)
        sent = 0
        while sent < total:
            size = min(SECOND // 2, total - sent)
            sent += size
            yield b"\0" * size

    return request_audio


def recording_engine(calls):
    async def engine(text, max_seconds, *, timings=None):
        calls.append(max_seconds)
        yield b"\0\0"

    return engine


class SpeechLimitDefaultTests(unittest.IsolatedAsyncioTestCase):
    async def collect(self, **kwargs):
        async with aclosing(client.speak_stream("hello", **kwargs)) as stream:
            return [pcm async for pcm in stream]

    async def test_gemini_stream_defaults_to_its_own_limit(self):
        calls = []
        with (
            patch.object(client, "TTS", "gemini"),
            patch.object(gemini, "speak_stream", recording_engine(calls)),
        ):
            await self.collect()
        self.assertEqual(calls, [gemini.MAX_SECONDS])
        self.assertGreaterEqual(gemini.MAX_SECONDS, 45)

    async def test_csm_stream_uses_the_csm_server_cap(self):
        calls = []
        with (
            patch.object(client, "TTS", "csm"),
            patch.object(client, "csm_stream", recording_engine(calls)),
        ):
            await self.collect()
        self.assertEqual(calls, [30])

    async def test_explicit_limit_reaches_either_engine(self):
        calls = []
        with (
            patch.object(client, "TTS", "gemini"),
            patch.object(gemini, "speak_stream", recording_engine(calls)),
        ):
            await self.collect(max_seconds=7)
        with (
            patch.object(client, "TTS", "csm"),
            patch.object(client, "csm_stream", recording_engine(calls)),
        ):
            await self.collect(max_seconds=9)
        self.assertEqual(calls, [7, 9])

    async def test_whole_reply_speech_uses_gemini_limit(self):
        calls = []
        with (
            patch.object(client, "TTS", "gemini"),
            patch.object(gemini, "speak_stream", recording_engine(calls)),
        ):
            await client.speak("hello")
        self.assertEqual(calls, [gemini.MAX_SECONDS])


class LongGeminiSpeechTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        environment = patch.dict(os.environ, {"GEMINI_API_KEY": "test"})
        environment.start()
        self.addCleanup(environment.stop)

    async def speak(self, seconds: float) -> tuple[bytes, dict]:
        timings = {}
        with (
            patch.object(client, "TTS", "gemini"),
            patch.object(gemini, "request_audio", fake_audio(seconds)),
        ):
            sentence = "word " * 50
            async with aclosing(
                client.speak_stream(sentence, timings=timings)
            ) as stream:
                pcm = b"".join([chunk async for chunk in stream])
        return pcm, timings

    async def test_thirty_second_sentence_is_spoken_whole(self):
        pcm, timings = await self.speak(30)
        self.assertEqual(len(pcm), 30 * SECOND)
        self.assertEqual(timings["remote"]["audio_seconds"], 30)

    async def test_runaway_speech_still_stops(self):
        with self.assertRaisesRegex(RuntimeError, "max_seconds"):
            await self.speak(gemini.MAX_SECONDS + 5)


if __name__ == "__main__":
    unittest.main()
