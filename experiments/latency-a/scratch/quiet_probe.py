import asyncio
import json
import sys
import time

sys.path.insert(0, "scripts")
from ledger_probe import spoken
from slate.voice.device import ProtocolDevice, cloud

OUT = open(sys.argv[1], "a")
BUSY_SECONDS = float(sys.argv[2]) if len(sys.argv) > 2 else 120


def log(kind, **fields):
    entry = {"at": time.time(), "kind": kind, **fields}
    OUT.write(json.dumps(entry) + "\n")
    OUT.flush()
    print(kind, json.dumps(fields)[:300], flush=True)


async def main():
    url, token = cloud()
    device = ProtocolDevice(url, token, played=True, approve=False, log=lambda e: log("device", **{("what" if k == "kind" else k): v for k, v in e.items() if k != "at"}))
    await device.connect()
    ask = spoken("In the background, look up the population of Fort Wayne, Indiana. This is read only.")
    events = await device.talk(ask, 300)
    log("asked", reply=next((e.get("text") for e in reversed(events) if e["type"] == "reply"), ""))
    quick = spoken("What is two plus two?")
    started = time.time()
    turns = 0
    while time.time() - started < BUSY_SECONDS:
        await device.talk(quick, 120)
        turns += 1
        await asyncio.sleep(0.5)
    busy_deliveries = sorted({e.get("delivery_id") for e in device.events if e.get("delivery_id") and e.get("announcement")})
    log("busy phase over", turns=turns, seconds=round(time.time() - started), deliveries_started=busy_deliveries)
    quiet_started = time.time()

    def heard():
        return [h for h in device.heard.values() if h.final_at and h.played_at]

    try:
        found = await device.wait(heard, 120)
        for h in found:
            log("announced and played", delivery_id=h.delivery_id, text=h.text[:120], seconds_after_quiet=round(h.final_at - quiet_started, 1))
    except TimeoutError:
        log("no announcement within 120 s of quiet")
    all_deliveries = sorted({e.get("delivery_id") for e in device.events if e.get("delivery_id")})
    log("done", deliveries=all_deliveries)
    await device.close()


asyncio.run(main())
