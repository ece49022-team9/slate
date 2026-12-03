import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager


class EventBus:
    def __init__(self, maxsize: int = 64) -> None:
        self.maxsize = maxsize
        self.subscribers: set[asyncio.Queue[dict]] = set()

    def publish(self, event: dict) -> None:
        for queue in tuple(self.subscribers):
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                pass

    @asynccontextmanager
    async def subscribe(self) -> AsyncIterator[asyncio.Queue[dict]]:
        queue: asyncio.Queue[dict] = asyncio.Queue(maxsize=self.maxsize)
        self.subscribers.add(queue)
        try:
            yield queue
        finally:
            self.subscribers.discard(queue)


class ObservableLatest(dict):
    def __init__(self, events: EventBus | None = None) -> None:
        super().__init__()
        self.events = events

    def __setitem__(self, device_id, value) -> None:
        super().__setitem__(device_id, value)
        if self.events is not None and device_id is not None:
            turn_id, report = value
            self.events.publish(
                {
                    "type": "turn",
                    "device_id": device_id,
                    "turn_id": turn_id,
                    "transcript": report.get("transcript", ""),
                    "reply": report.get("reply", ""),
                    "online": True,
                    **({"card": report["card"]} if "card" in report else {}),
                }
            )
