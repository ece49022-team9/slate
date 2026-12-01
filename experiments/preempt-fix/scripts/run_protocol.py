import asyncio
import json
import sys
import time
import wave
from pathlib import Path
from uuid import uuid4

from slate.voice.device import ProtocolDevice

HERE = Path(__file__).parent
CLIPS = HERE / "clips"
SETTINGS = json.loads((Path(sys.argv[1])).read_text())
OUT = HERE / "protocol-run.json"
log: list[dict] = []


def pcm(name: str) -> bytes:
    with wave.open(str(CLIPS / f"{name}.wav")) as clip:
        return clip.readframes(clip.getnframes())


def note(entry: dict) -> None:
    log.append(entry)
    print(json.dumps(entry)[:400], flush=True)


async def talk(device: ProtocolDevice, name: str, origin: str | None) -> list[dict]:
    turn_id = uuid4().hex[:16]
    device.active = turn_id
    start = len(device.events)
    message = {"type": "start", "turn_id": turn_id}
    if origin:
        message["origin"] = origin
    await device.socket.send(json.dumps(message))
    audio = b"\0\0" * 4800 + pcm(name) + b"\0\0" * 8000
    frame = 640
    began = time.monotonic()
    for offset in range(0, len(audio), frame):
        await device.socket.send(audio[offset : offset + frame])
        await asyncio.sleep(max(0, began + offset / 32000 - time.monotonic()))
    await device.socket.send(json.dumps({"type": "end", "turn_id": turn_id}))

    def ended():
        return any(
            e.get("turn_id") == turn_id
            and (e["type"] in ("error", "cancelled") or (e["type"] == "reply" and e.get("final")))
            for e in device.events[start:]
        )

    await device.wait(ended, 240)
    events = [e for e in device.events[start:] if e.get("turn_id") == turn_id or e["type"].startswith("approval")]
    final = next((e for e in reversed(events) if e["type"] == "reply" and e.get("final")), {})
    note(
        {
            "kind": "turn",
            "clip": name,
            "origin": origin,
            "transcript": next((e["text"] for e in events if e["type"] == "transcript" and e.get("final")), ""),
            "reply": final.get("text"),
            "answer_for": final.get("answer_for"),
            "delivery_id": final.get("delivery_id"),
            "outcome": next((e["kind"] for e in events if e["type"] == "outcome"), None),
            "approvals": [
                {k: e.get(k) for k in ("type", "request_id", "command", "voice")}
                for e in events
                if e["type"].startswith("approval")
            ],
        }
    )
    await asyncio.sleep(2.5)
    return events


async def ask(device: ProtocolDevice) -> dict:
    for attempt in range(3):
        events = await talk(device, "chart_request", "button")
        final = next((e for e in reversed(events) if e["type"] == "reply" and e.get("final")), {})
        if final.get("answer_for"):
            return final
        note({"kind": "no approval yet", "attempt": attempt})
    raise RuntimeError("the agent never asked for an OK")


async def main() -> None:
    device = ProtocolDevice(SETTINGS["url"], SETTINGS["device_token"], log=note)
    await device.connect()
    try:
        first = await ask(device)
        await talk(device, "unclear", "approval")
        await talk(device, "tv", "approval")
        await talk(device, "yes_casual", "approval")
        second = await ask(device)
        await talk(device, "confirm", "approval")
        third = await ask(device)
        await talk(device, "no", "approval")
        note({"kind": "asked", "requests": [first["answer_for"], second["answer_for"], third["answer_for"]]})
    finally:
        OUT.write_text(json.dumps(log, indent=1))
        await device.close()


asyncio.run(main())
