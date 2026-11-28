import asyncio
import base64
import json
import logging
import os
import re
import time
from collections.abc import AsyncIterator
from contextlib import aclosing

import httpx

from slate.voice.audio import SAMPLE_BYTES, SAMPLE_RATE

logger = logging.getLogger("slate.voice.gemini")
SPEECH_MODEL = "gemini-3.8-flash-lite-tts"
SPEECH_VOICE = "Kore"
SPEECH_URL = (
    "https://generativelanguage.googleapis.com/v1beta/models/"
    f"{SPEECH_MODEL}:streamGenerateContent?alt=sse"
)
CONNECT_SECONDS = 5
READ_SECONDS = 10
FIRST_AUDIO_SECONDS = 4
ATTEMPTS = 2
http: httpx.AsyncClient | None = None


def client() -> httpx.AsyncClient:
    global http
    if http is None:
        http = httpx.AsyncClient(
            timeout=httpx.Timeout(READ_SECONDS, connect=CONNECT_SECONDS)
        )
    return http


def speech_request(text: str) -> dict:
    return {
        "contents": [{"parts": [{"text": text}]}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {
                "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": SPEECH_VOICE}}
            },
        },
    }


def audio_parts(event: dict) -> list[bytes]:
    parts = []
    for candidate in event.get("candidates", []):
        for part in candidate.get("content", {}).get("parts", []):
            inline = part.get("inlineData")
            if not inline:
                continue
            rate = re.search(r"rate=(\d+)", inline.get("mimeType", ""))
            if rate is None or int(rate.group(1)) != SAMPLE_RATE:
                raise RuntimeError(
                    f"slate.voice.gemini: unexpected audio {inline.get('mimeType')!r}"
                )
            parts.append(base64.b64decode(inline["data"]))
    return parts


async def request_audio(text: str) -> AsyncIterator[bytes]:
    carry = b""
    async with client().stream(
        "POST",
        SPEECH_URL,
        headers={"x-goog-api-key": os.environ["GEMINI_API_KEY"]},
        json=speech_request(text),
    ) as response:
        if response.status_code != 200:
            body = (await response.aread())[:500]
            logger.error("Gemini speech refused: %s %r", response.status_code, body)
            raise RuntimeError(f"slate.voice.gemini: speech {response.status_code}")
        async for line in response.aiter_lines():
            if not line.startswith("data:"):
                continue
            event = json.loads(line[5:])
            if "error" in event:
                logger.error("Gemini speech failed: %s", event["error"])
                raise RuntimeError("slate.voice.gemini: speech failed mid-stream")
            for pcm in audio_parts(event):
                pcm = carry + pcm
                usable = len(pcm) - len(pcm) % SAMPLE_BYTES
                pcm, carry = pcm[:usable], pcm[usable:]
                if pcm:
                    yield pcm


async def first_audio(text: str) -> tuple[AsyncIterator[bytes], bytes]:
    stream = request_audio(text)
    try:
        async with asyncio.timeout(FIRST_AUDIO_SECONDS):
            return stream, await anext(stream)
    except BaseException:
        await stream.aclose()
        raise


async def speak_stream(
    text: str, max_seconds: int = 15, *, timings: dict | None = None
) -> AsyncIterator[bytes]:
    marks = {"requested": time.monotonic_ns()}
    limit = max_seconds * SAMPLE_RATE * SAMPLE_BYTES
    for attempt in range(1, ATTEMPTS + 1):
        try:
            stream, pcm = await first_audio(text.strip())
            break
        except Exception as error:
            logger.warning(
                "Gemini speech sent no audio within %ss on attempt %d: %r",
                FIRST_AUDIO_SECONDS,
                attempt,
                error,
            )
            if attempt == ATTEMPTS:
                raise RuntimeError(
                    "slate.voice.gemini: no speech audio after retrying"
                ) from error
    marks["first_pcm"] = time.monotonic_ns()
    sent = 0
    async with aclosing(stream):
        while pcm is not None:
            sent += len(pcm)
            if sent > limit:
                raise RuntimeError(
                    "slate.voice.gemini: speech reached max_seconds before ending"
                )
            yield pcm
            pcm = await anext(stream, None)
    marks["completed"] = time.monotonic_ns()
    if timings is not None:
        timings["client"] = marks
        timings["remote"] = {
            "provider": "gemini",
            "model": SPEECH_MODEL,
            "attempts": attempt,
            "audio_seconds": sent / SAMPLE_BYTES / SAMPLE_RATE,
        }
