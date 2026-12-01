import asyncio
import json
import sys

import websockets


async def main(port: str, token: str, seconds: str) -> None:
    async with websockets.connect(
        f"ws://127.0.0.1:{port}/api/device/socket",
        additional_headers={"Authorization": f"Bearer {token}"},
    ) as socket:
        await socket.send(json.dumps({"type": "hello", "rate": 16000}))
        print("device online", flush=True)
        try:
            async with asyncio.timeout(float(seconds)):
                async for frame in socket:
                    print("frame", frame if isinstance(frame, str) else len(frame), flush=True)
        except TimeoutError:
            pass
    print("device offline", flush=True)


asyncio.run(main(*sys.argv[1:4]))
