import asyncio
import json
import sys
import time
import wave
from pathlib import Path

import httpx
import numpy as np
import soxr

from slate.voice.device import DEVICE_RATE, ProtocolDevice, cloud

AUDIO = Path("/tmp/fix-deleg-scratch/audio")
OUT = Path(sys.argv[1])
PHASE = sys.argv[2] if len(sys.argv) > 2 else "all"
STATUS_CLIP = sys.argv[3] if len(sys.argv) > 3 else "s1_headphones.wav"
STATUS_NAME = STATUS_CLIP.removesuffix(".wav")
records: list[dict] = []


def log(entry: dict) -> None:
    records.append(entry)
    print(json.dumps(entry)[:600], flush=True)


def device_pcm(path: Path) -> bytes:
    with wave.open(str(path)) as clip:
        rate = clip.getframerate()
        pcm = np.frombuffer(clip.readframes(clip.getnframes()), dtype="<i2")
    if rate != DEVICE_RATE:
        pcm = soxr.resample(pcm, rate, DEVICE_RATE).astype("<i2")
    padding = np.zeros(DEVICE_RATE // 5, dtype="<i2")
    return np.concatenate([padding, pcm, padding]).tobytes()


def strip(event: dict) -> dict:
    return {k: v for k, v in event.items() if k != "timing"}


async def turn(device: ProtocolDevice, name: str, clip: str) -> dict:
    started = time.time()
    events = await device.talk(device_pcm(AUDIO / clip), seconds=420)
    replies = [e for e in events if e["type"] == "reply"]
    audio = [e for e in events if e["type"] in ("reply", "tool")]
    result = {
        "name": name,
        "clip": clip,
        "seconds": round(time.time() - started, 1),
        "first_reply_seconds": round(replies[0]["received_at"] - started, 1)
        if replies
        else None,
        "transcript": next(
            (e["text"] for e in events if e["type"] == "transcript" and e["final"]),
            "",
        ),
        "tools": [(e["tool"], e.get("label")) for e in events if e["type"] == "tool"],
        "outcome": [e["kind"] for e in events if e["type"] == "outcome"],
        "replies": [(e.get("final"), e.get("text")) for e in replies],
        "events_seen": len(audio),
    }
    log({"kind": "turn result", **result})
    return {**result, "events": [strip(e) for e in events if e["type"] != "keepalive"]}


async def ledger(url: str, token: str) -> dict:
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.get(
            url.rstrip("/") + "/api/tasks",
            headers={"Authorization": f"Bearer {token}"},
        )
        response.raise_for_status()
        return response.json()


def brief(task: dict) -> dict:
    outcome = task.get("outcome") or {}
    return {
        "id": task["id"],
        "title": task["title"],
        "state": task["state"],
        "outcome": outcome.get("kind"),
        "summary": outcome.get("summary"),
        "spoken_at": task.get("spoken_at"),
        "delivery_attempts": task.get("delivery_attempts"),
        "seconds": round(task["updated_at"] - task["created_at"], 1),
    }


async def wait_for(check, seconds: float, every: float = 5.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        found = await check()
        if found:
            return found
        await asyncio.sleep(every)
    return None


async def status_phase(url: str, token: str, results: dict) -> None:
    device = ProtocolDevice(url, token, log=log)
    await device.connect()
    try:
        before = {task["id"] for task in (await ledger(url, token))["tasks"]}
        results["sites"] = await turn(device, STATUS_NAME, STATUS_CLIP)
        started = [
            task
            for task in (await ledger(url, token))["tasks"]
            if task["id"] not in before
        ]
        log({"kind": "tasks started", "tasks": [brief(t) for t in started]})
        await asyncio.sleep(2)
        results["how_going"] = await turn(device, "how_is_it_going", "s4_how_going.wav")
        results["ledger_at_status"] = [
            brief(t)
            for t in (await ledger(url, token))["tasks"]
            if t["id"] not in before
        ]

        async def announced():
            return [
                e
                for e in device.events
                if e.get("announcement") and e["type"] == "reply" and e.get("final")
            ]

        if started:
            found = await wait_for(announced, 900, 2)
            log({"kind": "announcement", "found": bool(found)})
            await asyncio.sleep(3)
        results["announcements"] = [
            strip(e) for e in device.events if e.get("announcement")
        ]
        results["heard"] = [
            {
                "delivery_id": h.delivery_id,
                "replay": h.replay,
                "outcome": h.kind,
                "text": h.text,
                "played_at": h.played_at,
            }
            for h in device.heard.values()
        ]
        results["ledger_after"] = [
            brief(t)
            for t in (await ledger(url, token))["tasks"]
            if t["id"] not in before
        ]
    finally:
        await device.close()


async def disconnect_phase(url: str, token: str, results: dict) -> None:
    device = ProtocolDevice(url, token, log=log)
    await device.connect()
    before = {task["id"] for task in (await ledger(url, token))["tasks"]}
    results["trip"] = await turn(device, "chicago_trip", "s2_chicago_trip.wav")
    mine = [
        t for t in (await ledger(url, token))["tasks"] if t["id"] not in before
    ]
    log({"kind": "tasks started", "tasks": [brief(t) for t in mine]})
    await device.drop()
    results["dropped_with"] = [brief(t) for t in mine]

    async def finished():
        tasks = [
            t for t in (await ledger(url, token))["tasks"] if t["id"] not in before
        ]
        if tasks and all(t["state"] not in ("accepted", "running") for t in tasks):
            return tasks
        return None

    done = await wait_for(finished, 1200, 10)
    results["finished_offline"] = [brief(t) for t in done or []]
    log({"kind": "finished offline", "tasks": results["finished_offline"]})
    again = ProtocolDevice(url, token, log=log)
    await again.connect()
    try:

        async def spoken():
            tasks = [
                t
                for t in (await ledger(url, token))["tasks"]
                if t["id"] not in before
            ]
            return tasks if tasks and all(t.get("spoken_at") for t in tasks) else None

        said = await wait_for(spoken, 240, 3)
        results["replayed"] = [
            {
                "delivery_id": h.delivery_id,
                "replay": h.replay,
                "outcome": h.kind,
                "text": h.text,
                "played_at": h.played_at,
            }
            for h in again.heard.values()
        ]
        results["ledger_after_reconnect"] = [brief(t) for t in said or []]
    finally:
        await again.close()


async def main() -> None:
    url, token = cloud()
    results: dict = {}
    try:
        if PHASE in ("all", "status"):
            await status_phase(url, token, results)
        if PHASE in ("all", "disconnect"):
            await disconnect_phase(url, token, results)
    finally:
        OUT.write_text(json.dumps({"results": results, "log": records}, indent=2))


asyncio.run(main())
