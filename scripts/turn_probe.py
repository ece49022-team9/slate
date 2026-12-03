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


async def probe(clip: dict, origin: str) -> dict:
    url, token = cloud()
    pcm = clip["pcm"]
    levels = hop_levels(pcm.astype(np.float64), FRAME)
    machine = Machine()
    machine.seed_floor(floor_of(pcm))
    machine.event(Event.WAKE, 0)
    turn_id = f"probe{uuid4().hex[:12]}"
    marks: dict[str, float] = {}
    events: list[list] = []
    ended = asyncio.Event()
    finished = asyncio.Event()
    final: dict = {}
    async with websockets.connect(
        socket_url(url),
        additional_headers={"Authorization": f"Bearer {token}"},
        compression=None,
        max_size=None,
        open_timeout=300,
    ) as socket:
        await socket.send(json.dumps({"type": "hello", "rate": 24000, "profile": True}))
        await socket.send(
            json.dumps({"type": "start", "turn_id": turn_id, "origin": origin})
        )
        while json.loads(await socket.recv()).get("type") != "turn":
            pass
        begin = time.monotonic()

        def now() -> float:
            return round(time.monotonic() - begin, 4)

        async def receive() -> None:
            async for message in socket:
                if isinstance(message, bytes):
                    marks.setdefault("reply_first_audio", now())
                    continue
                event = json.loads(message)
                kind = event.get("type")
                events.append(
                    [now(), {k: v for k, v in event.items() if k != "timing"}]
                )
                if kind == "endpoint" and not ended.is_set():
                    hint = (
                        Event.HINT_DONE
                        if event["state"] == "done"
                        else Event.HINT_PENDING
                    )
                    machine.event(hint, int(now() * 1000))
                    marks.setdefault(f"endpoint_{event['state']}_first", now())
                elif kind == "transcript" and event.get("final"):
                    marks["transcript_final"] = now()
                elif kind == "reply" and event.get("final"):
                    marks["reply_final"] = now()
                    final.update(event)
                    finished.set()
                    return
                elif kind in ("cancelled", "error"):
                    marks[kind] = now()
                    final.update(event)
                    finished.set()
                    return

        async def send() -> None:
            data = pcm.tobytes()
            for index, level in enumerate(levels):
                await asyncio.sleep(max(0, begin + (index + 1) / 50 - time.monotonic()))
                await socket.send(data[index * FRAME * 2 : (index + 1) * FRAME * 2])
                machine.audio(level, (index + 1) * 20)
                machine.tick((index + 1) * 20)
                if machine.state != State.LISTENING:
                    break
            marks["end_sent"] = now()
            ended.set()
            await socket.send(json.dumps({"type": "end", "turn_id": turn_id}))

        receiver = asyncio.create_task(receive())
        await send()
        async with asyncio.timeout(180):
            await finished.wait()
        receiver.cancel()
    speech_end = clip["speech_end"]
    relative = {
        name: round((value - speech_end) * 1000) for name, value in marks.items()
    }
    return {
        "app": APP,
        "clip": clip["id"],
        "origin": origin,
        "turn_id": turn_id,
        "speech_end_s": round(speech_end, 3),
        "ms_after_speech_end": relative,
        "final": final,
        "endpoint_frames": [e for e in events if e[1].get("type") == "endpoint"],
        "events": len(events),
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
    parser.add_argument("--origin", default="button")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    made = {clip["id"]: clip for clip in clips(args.clips, read(args.noise))}
    result = asyncio.run(probe(made[args.clip], args.origin))
    text = json.dumps(result, indent=1)
    print(text)
    if args.out:
        args.out.write_text(text + "\n")


if __name__ == "__main__":
    main()
