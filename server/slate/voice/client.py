import asyncio
import logging
import os
import time
from collections.abc import AsyncIterable, AsyncIterator, Callable
from contextlib import aclosing
from dataclasses import dataclass

import modal

from slate.stack import STT_APP, TTS_APP
from slate.voice import gemini, scribe
from slate.voice.audio import read_wav, write_wav

logger = logging.getLogger("slate.voice.client")
QUEUE_BATCH = 256
WARM_SECONDS = 20
WARM_IDLE_SECONDS = 600
CSM_MAX_SECONDS = 30
TTS = os.getenv("SLATE_TTS", "gemini")
if TTS not in ("csm", "gemini"):
    raise ValueError(f"slate.voice: SLATE_TTS must be csm or gemini, not {TTS!r}")
STT = os.getenv("SLATE_STT", "moshi")
if STT not in ("moshi", "scribe"):
    raise ValueError(f"slate.voice: SLATE_STT must be moshi or scribe, not {STT!r}")
STEP_SECONDS = 0.08


@dataclass(frozen=True)
class Pause:
    step: int
    heads: tuple[float, ...]

    @property
    def seconds(self) -> float:
        return (self.step + 1) * STEP_SECONDS


def pause_item(value: object) -> Pause:
    if isinstance(value, dict):
        step, heads = value.get("step"), value.get("pause")
        if (
            isinstance(step, int)
            and step >= 0
            and isinstance(heads, list)
            and heads
            and all(isinstance(head, float | int) and 0 <= head <= 1 for head in heads)
        ):
            return Pause(step, tuple(float(head) for head in heads))
    raise RuntimeError(f"slate.stt: invalid pause item {value!r}")


def speech_backends() -> dict[str, modal.Cls]:
    backends = {}
    if STT == "moshi":
        backends[STT_APP] = modal.Cls.from_name(STT_APP, "SpeechToText")()
    if TTS == "csm":
        backends[TTS_APP] = modal.Cls.from_name(TTS_APP, "TextToSpeech")()
    return backends


async def keep_warm(name: str, backend: modal.Cls, wanted: Callable[[], bool]) -> None:
    started = time.monotonic()
    ready = False
    warming = True
    while True:
        if wanted():
            if not warming:
                warming = True
                ready = False
                started = time.monotonic()
                logger.info("slate.voice.warm: keeping %s warm again", name)
            try:
                await backend.warm.remote.aio()
                if not ready:
                    ready = True
                    logger.info(
                        "slate.voice.warm: %s ready after %.1f s",
                        name,
                        time.monotonic() - started,
                    )
            except Exception:
                current = asyncio.current_task()
                if current is not None and current.cancelling():
                    logger.info("slate.voice.warm: stopped pinging %s", name)
                    raise asyncio.CancelledError from None
                logger.warning(
                    "slate.voice.warm: ping to %s failed", name, exc_info=True
                )
        elif warming:
            warming = False
            logger.info(
                "slate.voice.warm: stopped keeping %s warm after %d s without a turn",
                name,
                WARM_IDLE_SECONDS,
            )
        await asyncio.sleep(WARM_SECONDS)


async def drain(queue: modal.Queue) -> AsyncIterator:
    while True:
        for value in await queue.get_many.aio(QUEUE_BATCH):
            if value is None:
                return
            yield value


async def send_audio(queue: modal.Queue, audio: AsyncIterable[bytes]) -> None:
    pending: asyncio.Queue[bytes | None] = asyncio.Queue()

    async def read() -> None:
        try:
            async for chunk in audio:
                pending.put_nowait(chunk)
        finally:
            pending.put_nowait(None)

    reader = asyncio.create_task(read())
    try:
        finished = False
        while not finished:
            chunks = [await pending.get()]
            while not pending.empty():
                chunks.append(pending.get_nowait())
            finished = chunks[-1] is None
            pcm = b"".join(chunk for chunk in chunks if chunk is not None)
            if pcm:
                await queue.put.aio(pcm)
        await reader
    finally:
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)
    await queue.put.aio(None)


async def transcribe(pcm: bytes) -> AsyncIterator[str]:
    async def chunks() -> AsyncIterator[bytes]:
        for start in range(0, len(pcm), 3840):
            yield pcm[start : start + 3840]

    async with aclosing(transcribe_stream(chunks())) as stream:
        async for piece in stream:
            yield piece


async def transcribe_stream(
    audio: AsyncIterable[bytes],
    *,
    timings: dict | None = None,
    pauses: bool = False,
    flush_seconds: float | None = None,
) -> AsyncIterator[str | Pause]:
    if STT == "scribe":
        stream = scribe.transcribe_stream(audio, timings=timings)
    else:
        stream = moshi_stream(
            audio, timings=timings, pauses=pauses, flush_seconds=flush_seconds
        )
    async with aclosing(stream) as pieces:
        async for piece in pieces:
            yield piece


FEATURE_SECONDS = 60
FEATURE_TIMEOUT = 2.0
_features: dict[str, tuple[float, bool]] = {}


async def stt_pauses() -> bool:
    if STT != "moshi":
        return False
    now = time.monotonic()
    cached = _features.get(STT_APP)
    if cached is not None and now - cached[0] < FEATURE_SECONDS:
        return cached[1]
    try:
        model = modal.Cls.from_name(STT_APP, "SpeechToText")()
        found = "pauses" in await asyncio.wait_for(
            model.features.remote.aio(), FEATURE_TIMEOUT
        )
    except Exception as error:
        logger.warning(
            "slate.voice.stt: %s has no pause hints (%s); turns use the old path",
            STT_APP,
            type(error).__name__,
        )
        found = False
    _features[STT_APP] = (now, found)
    return found


async def moshi_stream(
    audio: AsyncIterable[bytes],
    *,
    timings: dict | None = None,
    pauses: bool = False,
    flush_seconds: float | None = None,
) -> AsyncIterator[str | Pause]:
    marks = {"requested": time.monotonic_ns()} if timings is not None else None
    model = modal.Cls.from_name(STT_APP, "SpeechToText")()
    options = {}
    if pauses:
        options["pauses"] = True
    if flush_seconds is not None:
        options["flush_seconds"] = flush_seconds
    async with modal.Queue.ephemeral() as incoming, modal.Queue.ephemeral() as outgoing:
        if marks is not None:
            marks["queues_ready"] = time.monotonic_ns()
        call = await model.transcribe.spawn.aio(
            incoming, outgoing, timings is not None, **options
        )
        if marks is not None:
            marks["spawned"] = time.monotonic_ns()
        completed = False

        async def wait_for_result() -> None:
            nonlocal completed
            remote = await call.get.aio()
            if timings is not None:
                timings["remote"] = remote
            completed = True

        async def exchange() -> None:
            try:
                async with asyncio.TaskGroup() as tasks:
                    tasks.create_task(send_audio(incoming, audio))
                    tasks.create_task(wait_for_result())
            finally:
                await outgoing.put.aio(None)

        transfer = asyncio.create_task(exchange())
        try:
            async for piece in drain(outgoing):
                if not isinstance(piece, str):
                    if not pauses:
                        raise RuntimeError("slate.stt: pause items were not requested")
                    yield pause_item(piece)
                    continue
                if marks is not None:
                    marks.setdefault("first_text", time.monotonic_ns())
                yield piece
            await transfer
            if marks is not None:
                marks["completed"] = time.monotonic_ns()
                timings["client"] = marks
        finally:
            transfer.cancel()
            await asyncio.gather(transfer, return_exceptions=True)
            if not completed:
                await call.cancel.aio()


async def speak(
    text: str, max_seconds: int | None = None, *, timings: dict | None = None
) -> bytes:
    if TTS == "gemini":
        stream = gemini.speak_stream(
            text, max_seconds or gemini.MAX_SECONDS, timings=timings
        )
        return write_wav(b"".join([pcm async for pcm in stream]))
    return await csm_speak(text, max_seconds, timings=timings)


async def csm_speak(
    text: str, max_seconds: int | None = None, *, timings: dict | None = None
) -> bytes:
    marks = {"requested": time.monotonic_ns()} if timings is not None else None
    model = modal.Cls.from_name(TTS_APP, "TextToSpeech")()
    result = await model.speak.remote.aio(
        text, max_seconds or CSM_MAX_SECONDS, timings is not None
    )
    audio = result["audio"]
    read_wav(audio)
    if marks is not None:
        marks["completed"] = time.monotonic_ns()
        timings.update(client=marks, remote=result["timings"])
    return audio


async def speak_stream(
    text: str, max_seconds: int | None = None, *, timings: dict | None = None
) -> AsyncIterator[bytes]:
    if TTS == "gemini":
        engine, limit = gemini.speak_stream, max_seconds or gemini.MAX_SECONDS
    else:
        engine, limit = csm_stream, max_seconds or CSM_MAX_SECONDS
    async with aclosing(engine(text, limit, timings=timings)) as stream:
        async for pcm in stream:
            yield pcm


async def csm_stream(
    text: str, max_seconds: int = CSM_MAX_SECONDS, *, timings: dict | None = None
) -> AsyncIterator[bytes]:
    marks = {"requested": time.monotonic_ns()} if timings is not None else None
    model = modal.Cls.from_name(TTS_APP, "TextToSpeech")()
    async with modal.Queue.ephemeral() as outgoing:
        if marks is not None:
            marks["queues_ready"] = time.monotonic_ns()
        call = await model.speak_stream.spawn.aio(
            text, outgoing, max_seconds, timings is not None
        )
        if marks is not None:
            marks["spawned"] = time.monotonic_ns()
        completed = False

        async def wait_for_result() -> None:
            nonlocal completed
            try:
                remote = await call.get.aio()
                completed = True
                if timings is not None:
                    timings["remote"] = remote
            finally:
                await outgoing.put.aio(None)

        transfer = asyncio.create_task(wait_for_result())
        try:
            async for pcm in drain(outgoing):
                if not isinstance(pcm, bytes) or not pcm or len(pcm) % 2:
                    raise RuntimeError("slate.tts: invalid streamed PCM chunk")
                if marks is not None:
                    marks.setdefault("first_pcm", time.monotonic_ns())
                yield pcm
            await transfer
            if marks is not None:
                marks["completed"] = time.monotonic_ns()
                timings["client"] = marks
        finally:
            try:
                if not completed:
                    await call.cancel.aio()
            finally:
                transfer.cancel()
                await asyncio.gather(transfer, return_exceptions=True)
