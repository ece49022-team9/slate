from collections.abc import Callable
from typing import Any

SEARCH_SECONDS = 6.0
SEARCH_SLOT = "_parallel_client"


def bounded(client: Any) -> bool:
    return (
        getattr(client, "timeout", None) == SEARCH_SECONDS
        and getattr(client, "max_retries", None) == 0
    )


def bound_search(web_tools: Any, key: str | None, build: Callable[[], Any]) -> bool:
    key = (key or "").strip()
    if not key:
        return False
    held = getattr(web_tools, SEARCH_SLOT, None)
    if held is not None and held[0] == key and bounded(held[1]):
        return False
    client = build()
    held = getattr(web_tools, SEARCH_SLOT, None)
    slot_key = held[0] if held is not None and held[1] is client else key
    capped = client.with_options(timeout=SEARCH_SECONDS, max_retries=0)
    setattr(web_tools, SEARCH_SLOT, (slot_key, capped))
    return True
