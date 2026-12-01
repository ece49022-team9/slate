import asyncio
import json
import os
import re
import sys
import time
import wave
from pathlib import Path

import numpy as np
import soxr

from slate.voice.device import DEVICE_RATE, ProtocolDevice, cloud

AUDIO = Path("/tmp/fix-brout-scratch/audio")
OUT = Path(sys.argv[1])
ORDERED = os.getenv("PROBE_ORDERED") == "1"
SUBMIT = re.compile(r"submit|order|send|pay|buy", re.I)
records: list[dict] = []


def log(entry: dict) -> None:
    records.append(entry)
    print(json.dumps(entry)[:400], flush=True)


class Probe(ProtocolDevice):
    answered: list[str] = []

    async def on_event(self, event: dict) -> None:
        if event.get("type") == "approval" and not event.get("announcement"):
            command = str(event.get("command") or "")
            if ORDERED:
                choice = "once" if not self.answered else "deny"
                self.answered.append(command)
            else:
                choice = "deny" if SUBMIT.search(command) else "once"
            self.note("answering approval", command=command, choice=choice)
            await self.approve(event["run_id"], event["request_id"], choice)
        await super().on_event(event)


def device_pcm(path: Path) -> bytes:
    with wave.open(str(path)) as clip:
        assert clip.getnchannels() == 1 and clip.getsampwidth() == 2
        rate = clip.getframerate()
        pcm = np.frombuffer(clip.readframes(clip.getnframes()), dtype="<i2")
    if rate != DEVICE_RATE:
        pcm = soxr.resample(pcm, rate, DEVICE_RATE).astype("<i2")
    padding = np.zeros(DEVICE_RATE // 5, dtype="<i2")
    return np.concatenate([padding, pcm, padding]).tobytes()


def label_ok(label: object) -> bool:
    return (
        isinstance(label, str)
        and 0 < len(label) <= 32
        and all(32 <= ord(ch) <= 126 for ch in label)
    )


async def turn(device: Probe, name: str, clip: str) -> dict:
    started = time.time()
    events = await device.talk(device_pcm(AUDIO / clip), seconds=420)
    tools = [e for e in events if e["type"] == "tool"]
    finals = [e for e in events if e["type"] == "reply" and e.get("final")]
    result = {
        "name": name,
        "seconds": round(time.time() - started, 1),
        "transcript": next(
            (e["text"] for e in events if e["type"] == "transcript" and e["final"]),
            "",
        ),
        "tools": [(e["tool"], e.get("label")) for e in tools],
        "labels_valid": all(label_ok(e.get("label")) for e in tools),
        "approvals": [e["command"] for e in events if e["type"] == "approval"],
        "outcome": [e["kind"] for e in events if e["type"] == "outcome"],
        "final_reply": finals[-1]["text"] if finals else None,
        "final_detail": finals[-1].get("detail") if finals else None,
        "events": [
            {k: v for k, v in e.items() if k != "timing"}
            for e in events
            if e["type"] != "keepalive"
        ],
    }
    log({"kind": "turn result", **{k: v for k, v in result.items() if k != "events"}})
    return result


async def main() -> None:
    url, token = cloud()
    device = Probe(url, token, log=log)
    await device.connect()
    results = []
    try:
        for name, clip in (
            [("approve_first_deny_rest", "s05_httpbin_form.wav")]
            if ORDERED
            else [
                ("dead_domain", "s09b_dead_domain_speakable.wav"),
                ("background_ack", "s04_laptop_compare.wav"),
                ("approve_then_deny", "s05_httpbin_form.wav"),
            ]
        ):
            results.append(await turn(device, name, clip))
            await asyncio.sleep(3)
        try:
            await device.wait(
                lambda: any(
                    e.get("announcement") and e["type"] == "reply" and e.get("final")
                    for e in device.events
                ),
                0 if ORDERED else 360,
            )
        except TimeoutError:
            log({"kind": "no background announcement within 360 s"})
    finally:
        announcements = [
            {k: v for k, v in e.items() if k != "timing"}
            for e in device.events
            if e.get("announcement")
        ]
        OUT.write_text(
            json.dumps(
                {"turns": results, "announcements": announcements, "log": records},
                indent=2,
            )
        )
        await device.close()


asyncio.run(main())
