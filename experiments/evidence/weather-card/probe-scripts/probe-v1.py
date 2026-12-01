import asyncio
import json
import subprocess
import sys
import time
from pathlib import Path

from slate.breadboard import breadboard
from slate.st7789 import png, rgb888
from slate.voice.firmware import speak_turn, stereo_pcm

OUT = Path(sys.argv[1])
TURNS = [
    ("ptt-san-francisco", "What's the weather in San Francisco right now?"),
    ("ptt-west-lafayette", "What's the weather like in West Lafayette, Indiana?"),
    ("ptt-paris", "How is the weather in Paris, France today?"),
    ("ptt-tokyo", "What is the weather in Tokyo?"),
    ("ptt-not-weather", "What is seven plus five?"),
]
LIVE = [("live-chicago", "What's the weather in Chicago right now?")]
if len(sys.argv) > 2 and sys.argv[2] == "short":
    TURNS = [("web-boston", "What's the weather in Boston?")]
    LIVE = []


def wav(name: str, text: str) -> Path:
    aiff = OUT / f"{name}.aiff"
    path = OUT / f"{name}.wav"
    if not path.exists():
        subprocess.run(["say", "-v", "Samantha", "-o", str(aiff), text], check=True)
        subprocess.run(
            ["afconvert", "-f", "WAVE", "-d", "LEI16@16000", str(aiff), str(path)],
            check=True,
        )
        aiff.unlink()
    return path


def shot(bench, name: str) -> None:
    model = bench.panel
    view = model.frames[-1].view if model.frames else model.glass()
    (OUT / f"{name}.png").write_bytes(png(rgb888(view)))


def lines_since(bench, start: int) -> list[str]:
    return list(bench.link.lines[start:])


async def wait_any(bench, start: int, texts: list[str], seconds: float) -> str | None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        for line in bench.link.lines[start:]:
            if any(text in line for text in texts):
                return line
        await asyncio.sleep(0.25)
    return None


async def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    results = []
    async with breadboard(realtime=True, panel="tft", environment="sim-tft-probe") as bench:
        await bench.link.wait_for("slate.cloud: connected", 120)
        await asyncio.sleep(3)
        for name, text in TURNS:
            start = len(bench.link.lines)
            began = time.monotonic()
            stereo = stereo_pcm(wav(name, text), bench.slot)
            turn = await speak_turn(bench.link, "left", bench.play(stereo))
            card = await wait_any(
                bench, start, ["slate.display: card", "dropped a"], 3
            )
            shot(bench, f"{name}-answer")
            await asyncio.sleep(4)
            shot(bench, f"{name}-after")
            results.append(
                {
                    "turn": name,
                    "asked": text,
                    "heard": turn.transcript,
                    "reply": turn.reply,
                    "card_line": card,
                    "seconds": round(time.monotonic() - began, 1),
                    "serial": lines_since(bench, start),
                }
            )
            print(json.dumps(results[-1], indent=1), flush=True)
            await asyncio.sleep(2)
        for name, text in LIVE:
            start = len(bench.link.lines)
            bench.link.type("l")
            await asyncio.sleep(0.5)
            bench.link.type("c")
            started = await wait_any(bench, start, ["slate.live: started"], 60)
            await asyncio.sleep(6)
            stereo = stereo_pcm(wav(name, text), bench.slot)
            await bench.play(stereo)
            card = await wait_any(
                bench, start, ["slate.display: card", "dropped a card"], 150
            )
            await asyncio.sleep(1.5)
            shot(bench, f"{name}-card")
            await asyncio.sleep(8)
            shot(bench, f"{name}-after")
            bench.link.type("c")
            ended = await wait_any(bench, start, ["slate.live: ended"], 20)
            results.append(
                {
                    "turn": name,
                    "asked": text,
                    "started": started,
                    "card_line": card,
                    "ended": ended,
                    "serial": lines_since(bench, start),
                }
            )
            print(json.dumps(results[-1], indent=1), flush=True)
    (OUT / "probe.json").write_text(json.dumps(results, indent=1))


asyncio.run(main())
