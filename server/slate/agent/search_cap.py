import asyncio
import threading
import weakref
from collections.abc import Callable
from typing import Any

SEARCH_SECONDS = 6.0
SEARCH_SLOT = "_parallel_client"
READ_SECONDS = 20.0
READ_SLOT = "_async_parallel_client"


def bounded(client: Any, seconds: float) -> bool:
    return (
        getattr(client, "timeout", None) == seconds
        and getattr(client, "max_retries", None) == 0
    )


def bound(
    web_tools: Any,
    key: str | None,
    build: Callable[[], Any],
    slot: str,
    seconds: float,
) -> bool:
    key = (key or "").strip()
    if not key:
        return False
    held = getattr(web_tools, slot, None)
    if held is not None and held[0] == key and bounded(held[1], seconds):
        return False
    client = build()
    held = getattr(web_tools, slot, None)
    slot_key = held[0] if held is not None and held[1] is client else key
    capped = client.with_options(timeout=seconds, max_retries=0)
    setattr(web_tools, slot, (slot_key, capped))
    return True


def bound_search(web_tools: Any, key: str | None, build: Callable[[], Any]) -> bool:
    return bound(web_tools, key, build, SEARCH_SLOT, SEARCH_SECONDS)


class PerLoop:
    def __init__(self, base: Any, seconds: float):
        self.base = base
        self.timeout = seconds
        self.max_retries = 0
        self.clients: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
        self.lock = threading.Lock()

    def client(self) -> Any:
        loop = asyncio.get_running_loop()
        with self.lock:
            client = self.clients.get(loop)
            if client is None:
                client = type(self.base)(
                    api_key=self.base.api_key,
                    base_url=self.base.base_url,
                    timeout=self.timeout,
                    max_retries=self.max_retries,
                )
                self.clients[loop] = client
            return client

    def __getattr__(self, name: str) -> Any:
        return getattr(self.client(), name)


def bound_reading(web_tools: Any, key: str | None, build: Callable[[], Any]) -> bool:
    key = (key or "").strip()
    if not key:
        return False
    held = getattr(web_tools, READ_SLOT, None)
    if held is not None and held[0] == key and isinstance(held[1], PerLoop):
        return False
    base = build()
    held = getattr(web_tools, READ_SLOT, None)
    slot_key = held[0] if held is not None and held[1] is base else key
    setattr(web_tools, READ_SLOT, (slot_key, PerLoop(base, READ_SECONDS)))
    return True
