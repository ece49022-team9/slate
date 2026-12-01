import asyncio, json, subprocess, sys, time
sys.path.insert(0, "scripts")
import websockets
from link_probe import FREEZE, containers, run_modal as modal
from slate.voice.device import cloud, socket_url

async def main():
    url, token = cloud()
    socket = await websockets.connect(socket_url(url), additional_headers={"Authorization": f"Bearer {token}"})
    await socket.send(json.dumps({"type": "hello", "rate": 16000}))
    (container,) = containers()
    await asyncio.sleep(5)
    modal("container", "exec", container, "--", "python", "-c", FREEZE)
    cut = time.monotonic()
    print("froze", container, flush=True)
    try:
        async with asyncio.timeout(90):
            async for message in socket:
                print("frame after freeze", message[:80], flush=True)
        print("closed cleanly after", round(time.monotonic() - cut, 1))
    except websockets.ConnectionClosed as closed:
        print("closed", closed.code, "after", round(time.monotonic() - cut, 1))
    except TimeoutError:
        print("still open after 90 s with default 20 s ping and 20 s pong timeout")
    socket.transport.abort()
    modal("container", "stop", "-y", container)
    print("stopped frozen container")

asyncio.run(main())
