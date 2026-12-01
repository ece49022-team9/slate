import argparse
import asyncio
import base64
import json
import subprocess
import time
import wave
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import websockets
from PIL import Image
from slate.board import ROOT
from slate.screen.cards import verdict
from slate.screen.draw import rgb888
from slate.screen.fixtures import BASE
from slate.screen.screens import render
from slate.voice.device import socket_url

RATE = 16_000
FRAME = RATE * 2 // 50
REQUESTS = [
    "How's Apple stock doing this week?",
    "What's the score of the Arsenal game?",
    "Draw me a pixel art cat.",
    "How is the S and P 500 doing today?",
    "How did the Lakers do last night?",
    "Show me the Premier League table.",
    "What does a red panda look like?",
    "Show me the album cover of Abbey Road.",
    "How's bitcoin doing this month?",
    "How are Nvidia, Microsoft and Tesla doing today?",
    "What are today's Champions League games?",
    "Draw a tiny rocket that blasts off.",
    "Show me a map of downtown Chicago.",
    "Just show me Ethereum's price as one big number.",
]


def spoken(text: str, folder: Path, index: int) -> bytes:
    path = folder / f"request-{index:02d}.wav"
    subprocess.run(
        ["say", "-o", str(path), "--data-format=LEI16@16000", text], check=True
    )
    with wave.open(str(path)) as audio:
        return audio.readframes(audio.getnframes())


async def turn(url: str, token: str, text: str, pcm: bytes, index: int) -> dict:
    turn_id = f"viz-probe-{index:02d}-{int(time.time())}"
    frames: list[dict] = []
    marks: dict[str, float] = {}
    async with websockets.connect(
        socket_url(url),
        additional_headers={"Authorization": f"Bearer {token}"},
        compression=None,
        max_size=None,
        open_timeout=90,
    ) as socket:
        await socket.send(json.dumps({"type": "hello", "rate": RATE, "cards": 2}))
        await socket.send(
            json.dumps({"type": "start", "turn_id": turn_id, "origin": "button"})
        )
        silence = b"\0" * FRAME
        for offset in range(0, len(pcm), FRAME):
            await socket.send(pcm[offset : offset + FRAME].ljust(FRAME, b"\0"))
            await asyncio.sleep(0.02)
        for _ in range(25):
            await socket.send(silence)
            await asyncio.sleep(0.02)
        await socket.send(json.dumps({"type": "end", "turn_id": turn_id}))
        marks["end"] = time.monotonic()
        async with asyncio.timeout(120):
            while True:
                message = await socket.recv()
                if isinstance(message, bytes):
                    marks.setdefault("first_audio", time.monotonic())
                    continue
                frame = json.loads(message)
                frames.append(frame)
                kind = frame.get("type")
                if kind in ("card", "bitmap"):
                    marks.setdefault(f"first_{kind}", time.monotonic())
                if kind == "reply" and frame.get("delivery_id") and frame.get("final"):
                    await socket.send(
                        json.dumps(
                            {"type": "played", "delivery_id": frame["delivery_id"]}
                        )
                    )
                if kind == "reply" and frame.get("final"):
                    break
                if kind in ("error", "cancelled"):
                    break
    since = {
        key: round(value - marks["end"], 2)
        for key, value in marks.items()
        if key != "end"
    }
    return {"turn_id": turn_id, "frames": frames, "seconds_after_end": since}


def scene_card(card: dict, chunks: list[dict]) -> dict:
    shown = {"kind": card["kind"], **card["data"]}
    if chunks:
        shown["blob"] = b"".join(base64.b64decode(part["data"]) for part in chunks)
    return shown


def summarize(text: str, result: dict, folder: Path, index: int) -> dict:
    frames = result["frames"]
    cards = [f for f in frames if f.get("type") == "card"]
    chunks = [f for f in frames if f.get("type") == "bitmap"]
    tools = [f.get("tool") for f in frames if f.get("type") == "tool"]
    transcript = next(
        (f["text"] for f in frames if f.get("type") == "transcript" and f.get("final")),
        "",
    )
    reply = next(
        (
            f["text"]
            for f in reversed(frames)
            if f.get("type") == "reply" and f.get("final")
        ),
        "",
    )
    entry = {
        "request": text,
        "transcript": transcript,
        "tools": tools,
        "reply": reply,
        "cards": [c["kind"] for c in cards],
        "valid": all(verdict(c) == "show" for c in cards + chunks),
        "seconds_after_end": result["seconds_after_end"],
    }
    if cards:
        card = cards[-1]
        mine = [
            c for c in chunks if c["id"] == card["data"].get("bitmap", {}).get("id")
        ]
        local = datetime.now().astimezone()
        epoch = int(local.timestamp() + local.utcoffset().total_seconds())
        scene = replace(BASE, epoch=epoch, state=4, level=300, content="card")
        pixels = render(replace(scene, card=scene_card(card, mine))).pixels()
        path = folder / f"screen-{index:02d}.png"
        Image.fromarray(rgb888(pixels)).save(path)
        entry["screen"] = str(path)
        entry["card"] = card["data"]
    return entry


def contact_sheet(entries: list[dict], path: Path) -> None:
    shown = [e for e in entries if "screen" in e]
    if not shown:
        return
    images = [np.asarray(Image.open(e["screen"])) for e in shown]
    columns = 4
    gap = 8
    rows = (len(images) + columns - 1) // columns
    sheet = np.full(
        (rows * (320 + gap) + gap, columns * (240 + gap) + gap, 3), 28, np.uint8
    )
    for i, image in enumerate(images):
        y = gap + (i // columns) * (320 + gap)
        x = gap + (i % columns) * (240 + gap)
        sheet[y : y + 320, x : x + 240] = image
    Image.fromarray(sheet).resize(
        (sheet.shape[1] * 2, sheet.shape[0] * 2), Image.NEAREST
    ).save(path)


async def main() -> None:
    parser = argparse.ArgumentParser(description="Real voice turns that draw visuals")
    parser.add_argument("--app", required=True)
    parser.add_argument("--out", type=Path, default=ROOT / ".local/viz-probe")
    parser.add_argument("--only", type=int, nargs="*")
    args = parser.parse_args()
    settings = json.loads((ROOT / ".local" / f"{args.app}.json").read_text())
    url, token = settings["url"], settings["device_token"]
    args.out.mkdir(parents=True, exist_ok=True)
    entries = []
    for index, text in enumerate(REQUESTS):
        if args.only and index not in args.only:
            continue
        pcm = spoken(text, args.out, index)
        try:
            result = await turn(url, token, text, pcm, index)
        except (TimeoutError, OSError, websockets.WebSocketException) as error:
            entries.append({"request": text, "error": repr(error)})
            print(f"slate.probe.visuals: {text!r} failed: {error!r}")
            continue
        entry = summarize(text, result, args.out, index)
        entries.append(entry)
        print(json.dumps({k: v for k, v in entry.items() if k != "card"}))
    stamp = datetime.now(UTC).isoformat(timespec="seconds")
    (args.out / "turns.json").write_text(
        json.dumps({"app": args.app, "at": stamp, "turns": entries}, indent=2) + "\n"
    )
    contact_sheet(entries, args.out / "contact-sheet.png")


if __name__ == "__main__":
    asyncio.run(main())
