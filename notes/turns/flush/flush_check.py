import asyncio
import json
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
from slate.voice.client import Pause, moshi_stream

RATE = 16_000
FRAME = RATE // 50
LEAD_S = 0.5
TRAIL_S = (0.3,)
FLUSHES = (0.25, 0.5, 0.75, 1.0)


def load(path: Path) -> np.ndarray:
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-ac", "1", "-ar", str(RATE), "-f", "s16le", "-"],
        capture_output=True,
        check=True,
    ).stdout
    return np.frombuffer(raw, dtype="<i2")


def speech_end(pcm: np.ndarray) -> int:
    hop = RATE // 100
    levels = [
        20 * np.log10(np.sqrt(np.mean(pcm[i : i + hop].astype(float) ** 2)) + 1e-9) - 90.3
        for i in range(0, len(pcm) - hop, hop)
    ]
    loud = [i for i, level in enumerate(levels) if level > max(levels) - 40]
    return (loud[-1] + 1) * hop


async def run(pcm: np.ndarray, flush: float) -> dict:
    data = pcm.tobytes()
    stop = len(data) - len(data) % (FRAME * 2)
    begin = time.monotonic()
    ended = 0.0

    async def audio():
        nonlocal ended
        for index, offset in enumerate(range(0, stop, FRAME * 2)):
            await asyncio.sleep(max(0, begin + (index + 1) / 50 - time.monotonic()))
            yield data[offset : offset + FRAME * 2]
        ended = time.monotonic() - begin

    text = ""
    async for piece in moshi_stream(audio(), pauses=True, flush_seconds=flush):
        if not isinstance(piece, Pause):
            text += piece
    return {"text": text.strip(), "finalize_ms": round((time.monotonic() - begin - ended) * 1000)}


async def main() -> None:
    folder = Path(sys.argv[1])
    rows = []
    for clip in sorted(folder.glob("*.mp3")):
        pcm = load(clip)
        end = speech_end(pcm)
        for trail in TRAIL_S:
            lead = np.random.default_rng(7).normal(0, 20, int(LEAD_S * RATE)).astype("<i2")
            cut = np.concatenate([lead, pcm[: end + int(trail * RATE)]])
            for flush in FLUSHES:
                result = await run(cut, flush)
                row = {"clip": clip.stem, "trail_s": trail, "flush_s": flush, **result}
                print(json.dumps(row), flush=True)
                rows.append(row)
    (folder / "flush_check.json").write_text(json.dumps(rows, indent=1) + "\n")


asyncio.run(main())
