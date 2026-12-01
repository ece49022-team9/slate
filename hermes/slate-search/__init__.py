import logging
import os

from plugins.web.parallel import provider as parallel_search
from tools import web_tools

from .cap import READ_SECONDS, SEARCH_SECONDS, bound_reading, bound_search

logger = logging.getLogger("slate.search")


def cap_clients() -> None:
    key = os.getenv("PARALLEL_API_KEY")
    try:
        if bound_search(web_tools, key, parallel_search._get_sync_client):
            logger.info(
                "slate.search: capped Parallel search at %.0f s with no retries",
                SEARCH_SECONDS,
            )
        if bound_reading(web_tools, key, parallel_search._get_async_client):
            logger.info(
                "slate.search: capped Parallel page reading at %.0f s with no retries",
                READ_SECONDS,
            )
    except Exception:
        logger.exception("slate.search: could not cap Parallel")


def cap(tool_name: str, args: dict | None = None, **_) -> None:
    if tool_name in ("web_search", "web_extract"):
        cap_clients()
    return None


def register(ctx) -> None:
    cap_clients()
    ctx.register_hook("pre_tool_call", cap)
