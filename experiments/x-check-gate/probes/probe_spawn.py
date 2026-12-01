import asyncio, sys, time
sys.path.insert(0, "tests")
import test_code_mode as t
from slate.agent.code_mode import SandboxExecutor
async def main():
    s = t.LocalSandbox()
    times = []
    for _ in range(8):
        start = time.monotonic()
        r = await s.spawn()
        await r.send({"code": "6 * 7", "url": "http://127.0.0.1:9", "scope": "x", "max_calls": 1})
        m = await r.receive()
        times.append(round(time.monotonic() - start, 3))
        await r.close()
    print("cold spawn+run seconds:", times, m.get("type"))
asyncio.run(main())
