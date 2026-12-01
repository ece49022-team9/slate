import logging

from tools import delegate_tool_dispatch

logger = logging.getLogger("slate.delegation")


def joined(origin_wake_sid: str, origin_session_history_delivery: bool = False) -> None:
    return None


def register(ctx) -> None:
    delegate_tool_dispatch._resolve_async_wake_sid = joined
    logger.info("slate.delegation: delegate_task joins its subagents inside the run")
