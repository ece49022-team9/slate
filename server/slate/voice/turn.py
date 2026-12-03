import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any
from uuid import uuid4

from slate.tasks.judge import RunTrace
from slate.voice.audio import MAX_AUDIO_SECONDS, SAMPLE_BYTES, SAMPLE_RATE
from slate.voice.timing import Timeline


class Turn:
    def __init__(
        self,
        *,
        announcement: bool = False,
        id: str | None = None,
        origin: str | None = None,
    ) -> None:
        self.id = id or uuid4().hex
        self.announcement = announcement
        self.origin = origin
        self.said = ""
        self.hint: str | None = None
        self.background_task: str | None = None
        self.parked: Any = None
        self.park: Callable[..., Awaitable[bool]] | None = None
        self.answer_for: str | None = None
        self.delivery_id: str | None = None
        self.record_id: str | None = None
        self.scope = uuid4().hex
        self.audio: asyncio.Queue[bytes | None] = asyncio.Queue()
        self.receiving = True
        self.ending = False
        self.received = 0
        self.timing = Timeline()
        self.timing.mark("turn_started")
        self.trace = RunTrace()
        self.card: dict | None = None
        self.pending_card: dict | None = None
        self.detail: str | None = None
        self.screen_id = self.id

    def push(self, pcm: bytes) -> None:
        if not self.receiving:
            return
        if not pcm or len(pcm) % SAMPLE_BYTES:
            raise ValueError("Audio must contain complete 16-bit samples")
        if self.received + len(pcm) > SAMPLE_RATE * SAMPLE_BYTES * MAX_AUDIO_SECONDS:
            self.finish()
            raise ValueError(f"Recordings are limited to {MAX_AUDIO_SECONDS} seconds")
        self.received += len(pcm)
        self.timing.mark("mic_first_frame")
        self.timing.mark("mic_last_frame", replace=True)
        self.audio.put_nowait(pcm)

    def finish(self) -> None:
        if self.receiving:
            self.receiving = False
            self.timing.mark("input_finished")
            self.audio.put_nowait(None)

    async def chunks(self) -> AsyncIterator[bytes]:
        while (chunk := await self.audio.get()) is not None:
            yield chunk
