import asyncio
import logging
from collections.abc import Awaitable, Callable

logger = logging.getLogger("slate.stopping")
HOOK_SECONDS = 2.0
Hook = Callable[[], Awaitable[None]]
hooks: list[Hook] = []
state = {"stopping": False}


def active() -> bool:
    return state["stopping"]


def begin() -> None:
    if not state["stopping"]:
        logger.warning("slate.stopping: the server is stopping; open work is kept")
    state["stopping"] = True


def reset() -> None:
    state["stopping"] = False
    hooks.clear()


def on_stop(hook: Hook) -> Callable[[], None]:
    hooks.append(hook)

    def remove() -> None:
        if hook in hooks:
            hooks.remove(hook)

    return remove


async def stop(seconds: float = HOOK_SECONDS) -> None:
    begin()
    work = [asyncio.ensure_future(hook()) for hook in list(hooks)]
    if not work:
        return
    done, pending = await asyncio.wait(work, timeout=seconds)
    for task in pending:
        task.cancel()
    for task in done:
        if not task.cancelled() and task.exception() is not None:
            logger.error(
                "slate.stopping: a stop hook failed", exc_info=task.exception()
            )
    if pending:
        logger.error(
            "slate.stopping: %d stop hooks ran past %.1f s and were cut off",
            len(pending),
            seconds,
        )
