import asyncio, json, sys
from pathlib import Path
from slate.voice.device import ProtocolDevice
S = json.loads(Path(sys.argv[1]).read_text())
async def main():
    d = ProtocolDevice(S["url"], S["device_token"])
    await d.connect()
    def found():
        return any(e["type"] == "reply" and e.get("final") and "Place Order" in e.get("text", "") for e in d.events)
    try:
        await d.wait(found, 240)
    finally:
        for e in d.events:
            if e["type"] in ("reply", "outcome") and (e.get("final") or e["type"] == "outcome"):
                print(json.dumps({k: e.get(k) for k in ("type", "kind", "text", "delivery_id")}))
        await asyncio.sleep(2)
        await d.close()
asyncio.run(main())
