import argparse
import asyncio
import json
import logging

from websockets.asyncio.server import ServerConnection, serve

from slate.bluetooth import COMMAND, STATUS
from slate.breadboard import breadboard

logger = logging.getLogger("slate.setup_bridge")
LINE_MAX = 767


def passkey_after(bench, after: int):
    async def read() -> int:
        async with bench.timeout(20):
            while True:
                for entry in bench.link.lines[after:]:
                    if entry.startswith("slate.ble: passkey "):
                        return int(entry.rsplit(" ", 1)[1])
                await bench.sleep(0.02)

    return read


class Bridge:
    def __init__(self, bench, passkey_delay: float = 0.05) -> None:
        self.bench = bench
        self.phone = bench.bluetooth
        self.passkey_delay = passkey_delay
        self.lock = asyncio.Lock()

    async def advertising(self) -> None:
        async with self.bench.timeout(120):
            while not self.phone.advertising:
                await self.bench.sleep(0.05)

    async def serve(self, socket: ServerConnection) -> None:
        async with self.lock:
            await self.session(socket)

    async def session(self, socket: ServerConnection) -> None:
        phone = self.phone
        if phone.connected:
            phone.disconnect()
        await self.advertising()
        seen = len(self.bench.link.lines)
        phone.connect()
        mtu = await phone.exchange_mtu()
        handles = await phone.discover()
        reader = passkey_after(self.bench, seen)

        async def code() -> int:
            value = await reader()
            await socket.send(json.dumps({"type": "passkey", "code": f"{value:06d}"}))
            if self.passkey_delay > 0:
                await asyncio.sleep(self.passkey_delay)
            return value

        await phone.pair(code)
        await phone.subscribe(handles[STATUS])
        name = next(
            (
                line.split("slate.ble: advertising ", 1)[1].strip()
                for line in reversed(self.bench.link.lines)
                if line.startswith("slate.ble: advertising ")
            ),
            "Slate",
        )
        await socket.send(json.dumps({"type": "paired", "name": name}))
        logger.info("slate.setup_bridge: paired %s at MTU %d", name, mtu)
        pending = bytearray()

        async def notifications() -> None:
            while True:
                handle, value = await phone.notifications.get()
                if handle != handles[STATUS]:
                    continue
                pending.extend(value)
                while b"\n" in pending:
                    line, _, rest = bytes(pending).partition(b"\n")
                    pending[:] = rest
                    if line:
                        await socket.send(
                            json.dumps({"type": "line", "line": line.decode()})
                        )

        async def disconnected() -> None:
            while phone.connected:
                await asyncio.sleep(0.1)
            await socket.send(
                json.dumps({"type": "closed", "reason": "Slate ended Bluetooth setup"})
            )
            await socket.close()

        relay = asyncio.create_task(notifications())
        watch = asyncio.create_task(disconnected())
        try:
            async for message in socket:
                event = json.loads(message)
                if event.get("type") != "line":
                    continue
                data = (event["line"] + "\n").encode()
                if len(data) > LINE_MAX + 1:
                    continue
                for offset in range(0, len(data), mtu - 3):
                    await phone.write(handles[COMMAND], data[offset : offset + mtu - 3])
        finally:
            relay.cancel()
            watch.cancel()
            await asyncio.gather(relay, watch, return_exceptions=True)
            if phone.connected:
                phone.disconnect()


async def run(port: int, environment: str, passkey_delay: float = 0.05) -> None:
    async with breadboard(
        realtime=True, provision_cloud=False, environment=environment
    ) as bench:
        bridge = Bridge(bench, passkey_delay=passkey_delay)
        async with serve(bridge.serve, "127.0.0.1", port, compression=None):
            print(f"slate.setup_bridge: ws://127.0.0.1:{port}", flush=True)
            await asyncio.Future()


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--environment", default="sim")
    parser.add_argument("--passkey-delay", type=float, default=0.05)
    args = parser.parse_args()
    asyncio.run(run(args.port, args.environment, args.passkey_delay))


if __name__ == "__main__":
    main()
