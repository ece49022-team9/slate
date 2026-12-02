import asyncio
import json
import subprocess
import sys
import time
import wave
from pathlib import Path
from uuid import uuid4

import httpx
from slate.voice.device import ProtocolDevice

HERE = Path(__file__).parent
CLIPS = HERE / "clips"
SETTINGS = json.loads(Path(sys.argv[1]).read_text())
APP = sys.argv[2]
OUT = HERE / "probe-run.json"
MODAL = [
    "env",
    "-u", "MODAL_TOKEN_ID", "-u", "MODAL_TOKEN_SECRET",
    "-u", "HTTP_PROXY", "-u", "HTTPS_PROXY", "-u", "ALL_PROXY",
    "-u", "http_proxy", "-u", "https_proxy", "-u", "all_proxy",
    "MODAL_PROFILE=sudarshan-1", "uv", "run", "modal",
]
log: list[dict] = []


def note(entry: dict) -> None:
    entry = {"t": round(time.time(), 1), **entry}
    log.append(entry)
    print(json.dumps(entry)[:500], flush=True)


def pcm(name: str) -> bytes:
    with wave.open(str(CLIPS / f"{name}.wav")) as clip:
        return clip.readframes(clip.getnframes())


async def talk(device: ProtocolDevice, name: str, origin: str | None) -> list[dict]:
    turn_id = uuid4().hex[:16]
    device.active = turn_id
    start = len(device.events)
    message = {"type": "start", "turn_id": turn_id}
    if origin:
        message["origin"] = origin
    await device.socket.send(json.dumps(message))
    audio = b"\0\0" * 4800 + pcm(name) + b"\0\0" * 8000
    began = time.monotonic()
    for offset in range(0, len(audio), 640):
        await device.socket.send(audio[offset : offset + 640])
        await asyncio.sleep(max(0, began + offset / 32000 - time.monotonic()))
    await device.socket.send(json.dumps({"type": "end", "turn_id": turn_id}))

    def ended():
        return any(
            e.get("turn_id") == turn_id
            and (
                e["type"] in ("error", "cancelled")
                or (e["type"] == "reply" and e.get("final"))
            )
            for e in device.events[start:]
        )

    await device.wait(ended, 300)
    events = device.events[start:]
    mine = [e for e in events if e.get("turn_id") == turn_id]
    final = next(
        (e for e in reversed(mine) if e["type"] == "reply" and e.get("final")), {}
    )
    note(
        {
            "kind": "turn",
            "clip": name,
            "origin": origin,
            "transcript": next(
                (e["text"] for e in mine if e["type"] == "transcript" and e.get("final")),
                "",
            ),
            "reply": final.get("text"),
            "answer_for": final.get("answer_for"),
            "outcome": next((e["kind"] for e in mine if e["type"] == "outcome"), None),
            "cleared": [
                e["request_id"] for e in events if e["type"] == "approval_cleared"
            ],
        }
    )
    await asyncio.sleep(2.5)
    return events


async def ask(device: ProtocolDevice) -> str:
    for attempt in range(3):
        events = await talk(device, "order_request", "button")
        final = next(
            (e for e in reversed(events) if e["type"] == "reply" and e.get("final")),
            {},
        )
        if final.get("answer_for"):
            return final["answer_for"]
        note({"kind": "no approval yet", "attempt": attempt})
    raise RuntimeError("the agent never asked for an OK")


async def owner_client() -> httpx.AsyncClient:
    base = SETTINGS["url"]
    client = httpx.AsyncClient(base_url=base, timeout=30)
    invite = await client.post(
        "/api/owner/invites",
        headers={"Authorization": f"Bearer {SETTINGS['owner_key']}"},
    )
    invite.raise_for_status()
    code = invite.json()["link"].split("#invite=")[1]
    signed = await client.post(
        "/api/owner/session", json={"invite": code}, headers={"X-Slate-Request": "1"}
    )
    signed.raise_for_status()
    return client


def container() -> str:
    for _ in range(5):
        done = subprocess.run(
            [*MODAL, "container", "list", "--json"], capture_output=True, text=True
        )
        try:
            for entry in json.loads(done.stdout):
                if entry.get("app_name") == APP:
                    return entry["container_id"]
        except ValueError:
            continue
    raise RuntimeError("no container")


async def reconnect(device: ProtocolDevice) -> None:
    for attempt in range(60):
        try:
            await device.connect()
            note({"kind": "reconnected", "attempt": attempt})
            return
        except Exception as error:
            await asyncio.sleep(3)
            last = error
    raise RuntimeError(f"could not reconnect: {last!r}")


async def main() -> None:
    device = ProtocolDevice(SETTINGS["url"], SETTINGS["device_token"], log=note)
    await device.connect()
    try:
        first = await ask(device)
        await talk(device, "yes", "approval")
        second = await ask(device)
        await talk(device, "no", "approval")
        third = await ask(device)
        client = await owner_client()
        listed = (await client.get("/api/owner/approvals")).json()["approvals"]
        note({"kind": "owner page lists", "approvals": listed})
        run_id = next(a["run_id"] for a in listed if a["request_id"] == third)
        answered = await client.post(
            f"/api/owner/approvals/{third}",
            json={"run_id": run_id, "choice": "once"},
            headers={"X-Slate-Request": "1"},
        )
        note({"kind": "owner answered", "status": answered.status_code})
        await asyncio.sleep(3)
        note(
            {
                "kind": "device after web answer",
                "cleared": [
                    e["request_id"]
                    for e in device.events
                    if e["type"] == "approval_cleared"
                ],
            }
        )
        await client.aclose()
        fourth = await ask(device)
        target = container()
        note({"kind": "container stop", "container": target, "pending": fourth})
        subprocess.run([*MODAL, "container", "stop", "-y", target], check=True)
        stop_seen = time.time()
        await device.wait(lambda: device.socket is None or device.receiver.done(), 120)
        notices = [
            e
            for e in device.events
            if e["type"] == "outcome" and e.get("received_at", 0) >= stop_seen - 5
        ]
        note({"kind": "before the drop", "outcomes": notices})
        await asyncio.sleep(5)
        await reconnect(device)
        start = len(device.events)

        def told():
            return any(
                e["type"] == "reply"
                and e.get("final")
                and "interrupted" in e.get("text", "")
                for e in device.events[start:]
            )

        await device.wait(told, 300)
        note(
            {
                "kind": "after restart",
                "replies": [
                    e.get("text")
                    for e in device.events[start:]
                    if e["type"] == "reply" and e.get("final")
                ],
                "outcomes": [
                    e.get("kind") for e in device.events[start:] if e["type"] == "outcome"
                ],
            }
        )
        note({"kind": "requests", "ids": [first, second, third, fourth]})
    finally:
        OUT.write_text(json.dumps(log, indent=1))
        await device.close()


asyncio.run(main())
