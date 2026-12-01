import argparse
import asyncio
import json
import logging
import struct
from contextlib import suppress

from websockets.asyncio.server import ServerConnection, serve

from slate.breadboard import Breadboard, breadboard, build_image, tone
from slate.screen.fixtures import SCENES
from slate.screen.host import scene_input

logger = logging.getLogger("slate.bench_bridge")
PORT = 9225
MIC_CHUNK_SECONDS = 0.25


def fixture_line(name: str) -> str:
    data = scene_input(SCENES[name])
    data.pop("op", None)
    data.pop("frame", None)
    data["name"] = name
    if data.get("outcome", {}).get("kind") == "none":
        data.pop("outcome", None)
    elif "outcome" in data:
        data["outcome"] = {
            key: value for key, value in data["outcome"].items() if value
        }
    for key in list(data):
        if (
            key != "link"
            and data[key] in ("", False, None, 0)
            and key not in ("battery",)
        ):
            data.pop(key)
    return "%" + json.dumps(data, separators=(",", ":")) + "\n"


class BenchBridge:
    def __init__(self, bench: Breadboard) -> None:
        self.bench = bench
        self.clients: set[ServerConnection] = set()
        self.queues: dict[ServerConnection, asyncio.Queue[bytes]] = {}
        self._original_feed = bench.link.feed
        bench.link.feed = self._on_uart_bytes

    def _on_uart_bytes(self, data: bytes) -> None:
        self._original_feed(data)
        if not data or not self.queues:
            return
        payload = bytes(data)
        for queue in list(self.queues.values()):
            if queue.full():
                with suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
            with suppress(asyncio.QueueFull):
                queue.put_nowait(payload)

    async def pump_mic(self) -> None:
        samples = tone(440, 2200, MIC_CHUNK_SECONDS, self.bench.rate)
        stereo = [0, 0] * len(samples)
        stereo[self.bench.slot :: 2] = samples
        chunk = struct.pack(f"<{len(stereo)}h", *stereo)
        while True:
            if len(self.bench.audio) < len(chunk) * 2:
                self.bench.feed(chunk)
            await asyncio.sleep(MIC_CHUNK_SECONDS / 2)

    async def serve(self, socket: ServerConnection) -> None:
        queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=256)
        self.clients.add(socket)
        self.queues[socket] = queue
        logger.info(
            "slate.bench_bridge: client connected (%d total)", len(self.clients)
        )
        await socket.send(
            json.dumps(
                {
                    "type": "sim_info",
                    "environment": "sim-tft",
                    "panel": "tft",
                    "scenes": list(SCENES),
                }
            )
        )
        boot_lines = self.bench.link.lines[-100:]
        if boot_lines:
            await socket.send(("\r\n".join(boot_lines) + "\r\n").encode())

        async def sender() -> None:
            while True:
                chunk = await queue.get()
                await socket.send(chunk)

        async def receiver() -> None:
            async for message in socket:
                if isinstance(message, bytes):
                    self.bench.uart.extend(message)
                elif isinstance(message, str):
                    self.handle_control(message)

        tasks = [asyncio.create_task(sender()), asyncio.create_task(receiver())]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self.clients.discard(socket)
            self.queues.pop(socket, None)
            logger.info("slate.bench_bridge: client disconnected")

    def handle_control(self, text: str) -> None:
        try:
            message = json.loads(text)
        except json.JSONDecodeError:
            return
        if not isinstance(message, dict):
            return
        kind = message.get("type")
        if kind == "sim_fixture":
            name = str(message.get("name") or "")
            if name in SCENES:
                self.bench.uart.extend(fixture_line(name).encode())
        elif kind == "sim_cut_cloud":
            self.bench.uart.extend(b"!setup\n")


async def run(host: str, port: int, connect_cloud: bool, build: bool) -> None:
    if build:
        build_image("sim-tft")
    async with breadboard(
        realtime=True,
        connect_cloud=connect_cloud,
        provision_cloud=connect_cloud,
        panel="tft",
        environment="sim-tft",
    ) as bench:
        bridge = BenchBridge(bench)
        mic_task = asyncio.create_task(bridge.pump_mic())
        try:
            async with serve(bridge.serve, host, port, compression=None):
                print(
                    f"slate.bench_bridge: listening on ws://{host}:{port}",
                    flush=True,
                )
                await asyncio.Future()
        finally:
            mic_task.cancel()
            await asyncio.gather(mic_task, return_exceptions=True)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Bridge the QEMU sim-tft serial stream to the browser judge bench"
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--cloud", action="store_true")
    parser.add_argument("--build", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run(args.host, args.port, args.cloud, args.build))


if __name__ == "__main__":
    main()
