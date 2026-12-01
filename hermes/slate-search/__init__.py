import logging
import os

from plugins.web.parallel import provider as parallel_search
from tools import web_tools

from .cap import SEARCH_SECONDS, bound_search

logger = logging.getLogger("slate.search")


def cap(tool_name: str, args: dict | None = None, **_) -> None:
    if tool_name != "web_search":
        return None
    try:
        key = os.getenv("PARALLEL_API_KEY")
        if bound_search(web_tools, key, parallel_search._get_sync_client):
            logger.info(
                "slate.search: capped Parallel search at %.0f s with no retries",
                SEARCH_SECONDS,
            )
    except Exception:
        logger.exception("slate.search: could not cap Parallel search")
    return None


def register(ctx) -> None:
    ctx.register_hook("pre_tool_call", cap)
