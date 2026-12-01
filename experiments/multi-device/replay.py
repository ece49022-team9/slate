import asyncio
import json
import os
import sys
import time
from contextlib import AsyncExitStack
from pathlib import Path

from slate.breadboard import breadboard

config = json.loads(Path(sys.argv[1]).read_text())
out = Path(sys.argv[2])
out.mkdir(parents=True, exist_ok=True)


async def boot(stack: AsyncExitStack, name: str):
    os.environ["SLATE_CLOUD_URL"] = config["url"]
    os.environ["SLATE_DEVICE_TOKEN"] = config["devices"][name]["token"]
    bench = await stack.enter_async_context(breadboard(realtime=True))
    await bench.link.wait_for("slate.cloud: connected", 120)
    print(time.strftime("%H:%M:%S"), name, "connected", flush=True)
    return bench


async def main() -> None:
    async with AsyncExitStack() as stack:
        b = await boot(stack, "b")
        a = await boot(stack, "a")
        deadline = time.time() + 150
        while time.time() < deadline:
            if any(line.startswith("slate.reply: Background task done") for line in a.link.lines):
                break
            await asyncio.sleep(2)
        await asyncio.sleep(25)
        found = {}
        for name, bench in (("a", a), ("b", b)):
            lines = list(bench.link.lines)
            (out / f"serial-{name}.log").write_text("\n".join(lines) + "\n")
            found[name] = {
                "background_replies": [line for line in lines if "Background task done" in line],
                "disconnects": [line for line in lines if "slate.cloud: disconnected" in line],
                "outcomes": [line for line in lines if line.startswith("slate.outcome:")],
            }
        (out / "report.json").write_text(json.dumps(found, indent=1))
        print(json.dumps(found, indent=1))


asyncio.run(main())
