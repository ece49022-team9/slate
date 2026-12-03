import argparse
import asyncio
import json
import os
import time
from pathlib import Path
from uuid import uuid4

import numpy as np
import websockets
from eot_measure import FRAME, clips, floor_of, hop_levels, read
from slate.stack import APP
from slate.turns import Event, Machine, State
from slate.voice.device import cloud, socket_url

BUSY_AFTER_RESULT_S = 3.0


def state(resting: bool) -> str:
    return json.dumps({"type": "device_state", "resting": resting, "muted": False})


async def probe(clip: dict, wait_s: float) -> dict:
    url, token = cloud()
    pcm = clip["pcm"]
    levels = hop_levels(pcm.astype(np.float64), FRAME)
    machine = Machine()
    machine.seed_floor(floor_of(pcm))
    machine.event(Event.WAKE, 0)
    turn_id = f"handoff{uuid4().hex[:12]}"
    marks: dict[str, float] = {}
    log: list[list] = []
    counts: list[list] = []
    replies: list[dict] = []
    turn_over = asyncio.Event()
    result_saved = asyncio.Event()
    announced = asyncio.Event()
    async with websockets.connect(
        socket_url(url),
        additional_headers={"Authorization": f"Bearer {token}"},
        compression=None,
        max_size=None,
        open_timeout=300,
    ) as socket:
        await socket.send(json.dumps({"type": "hello", "rate": 24000}))
        begin = time.monotonic()

        def now() -> float:
            return round(time.monotonic() - begin, 3)

        async def receive() -> None:
            async for message in socket:
                if isinstance(message, bytes):
                    key = "announce_first_audio" if turn_over.is_set() else "turn_audio"
                    marks.setdefault(key, now())
                    continue
                event = json.loads(message)
                kind = event.get("type")
                log.append([now(), {k: v for k, v in event.items() if k != "timing"}])
                if kind == "tasks":
                    counts.append([now(), event["running"]])
                    if event["running"] == 0 and turn_over.is_set():
                        marks.setdefault("tasks_zero", now())
                        result_saved.set()
                elif kind == "endpoint" and "end_sent" not in marks:
                    hint = (
                        Event.HINT_DONE
                        if event["state"] == "done"
                        else Event.HINT_PENDING
                    )
                    machine.event(hint, int((now() - marks["audio_start"]) * 1000))
                elif kind == "transcript" and event.get("final"):
                    marks["transcript_final"] = now()
                elif kind == "reply" and event.get("final"):
                    replies.append(event)
                    if event.get("announcement"):
                        marks["announce_final"] = now()
                        await socket.send(
                            json.dumps(
                                {"type": "played", "delivery_id": event["delivery_id"]}
                            )
                        )
                        announced.set()
                    else:
                        marks["turn_final"] = now()
                        turn_over.set()
                elif kind == "reply" and event.get("announcement"):
                    marks.setdefault("announce_first_frame", now())
                    if "rested" not in marks:
                        marks["announced_while_busy"] = now()
                elif kind in ("cancelled", "error"):
                    marks[kind] = now()
                    turn_over.set()

        receiver = asyncio.create_task(receive())
        await socket.send(state(True))
        await asyncio.sleep(1.0)
        await socket.send(state(False))
        await socket.send(
            json.dumps({"type": "start", "turn_id": turn_id, "origin": "button"})
        )
        await asyncio.sleep(0.3)
        marks["audio_start"] = now()
        data = pcm.tobytes()
        start = time.monotonic()
        for index, level in enumerate(levels):
            await asyncio.sleep(max(0, start + (index + 1) / 50 - time.monotonic()))
            await socket.send(data[index * FRAME * 2 : (index + 1) * FRAME * 2])
            machine.audio(level, (index + 1) * 20)
            machine.tick((index + 1) * 20)
            if machine.state != State.LISTENING:
                break
        marks["end_sent"] = now()
        await socket.send(json.dumps({"type": "end", "turn_id": turn_id}))
        async with asyncio.timeout(120):
            await turn_over.wait()
        async with asyncio.timeout(wait_s):
            await result_saved.wait()
        await asyncio.sleep(BUSY_AFTER_RESULT_S)
        marks["rested"] = now()
        await socket.send(state(True))
        async with asyncio.timeout(120):
            await announced.wait()
        await asyncio.sleep(2.0)
        receiver.cancel()
    final = marks.get("transcript_final", 0)
    return {
        "app": APP,
        "clip": clip["id"],
        "turn_id": turn_id,
        "seconds_from_start": marks,
        "seconds_after_final_transcript": {
            name: round(value - final, 3) for name, value in marks.items()
        },
        "turn_reply": next((r for r in replies if not r.get("announcement")), None),
        "announcement": next((r for r in replies if r.get("announcement")), None),
        "tasks_frames": counts,
        "frames": log,
    }


def main() -> None:
    if os.environ.get("SLATE_APP", "slate") == "slate":
        raise SystemExit(
            "slate.probe: refusing to run against the live slate app; "
            "set SLATE_APP to an experiment app such as slate-turns-exp"
        )
    parser = argparse.ArgumentParser()
    parser.add_argument("--clips", type=Path, required=True)
    parser.add_argument("--noise", type=Path, required=True)
    parser.add_argument("--clip", required=True)
    parser.add_argument("--wait", type=float, default=300)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    made = {clip["id"]: clip for clip in clips(args.clips, read(args.noise))}
    result = asyncio.run(probe(made[args.clip], args.wait))
    text = json.dumps(result, indent=1)
    print(text)
    if args.out:
        args.out.write_text(text + "\n")


if __name__ == "__main__":
    main()
