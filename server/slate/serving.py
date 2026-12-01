import asyncio
import logging
import signal
from types import FrameType

import uvicorn

from slate import stopping

PORT = 8000
OPTIONS = {"ws_ping_interval": 20.0, "ws_per_message_deflate": False}
logger = logging.getLogger("slate.serving")


class Server(uvicorn.Server):
    loop: asyncio.AbstractEventLoop | None = None

    async def serve(self, sockets=None) -> None:
        self.loop = asyncio.get_running_loop()
        await super().serve(sockets)

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        loop = self.loop
        if stopping.active() or loop is None or loop.is_closed():
            super().handle_exit(sig, frame)
            return
        stopping.begin()
        logger.warning(
            "slate.serving: %s received; telling devices before shutting down",
            signal.Signals(sig).name,
        )
        loop.call_soon_threadsafe(self.stop_then_exit, sig, frame)

    def stop_then_exit(self, sig: int, frame: FrameType | None) -> None:
        task = asyncio.ensure_future(stopping.stop())
        task.add_done_callback(lambda _: super(Server, self).handle_exit(sig, frame))


def main() -> None:
    config = uvicorn.Config("slate.app:app", host="0.0.0.0", port=PORT, **OPTIONS)
    Server(config).run()


if __name__ == "__main__":
    main()
