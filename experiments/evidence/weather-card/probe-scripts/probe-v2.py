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
MODE = sys.argv[2]
ENVIRONMENT = sys.argv[3]
TURNS = [
    ("ptt-home", "What's the weather like today?"),
    ("ptt-seattle", "What's the weather in Seattle right now?"),
    ("ptt-not-weather", "What is seven plus five?"),
]
LIVE = [
    ("live-chicago", "What's the weather in Chicago right now?"),
    ("live-home", "And how is the weather here?"),
]
if MODE == "webturn":
    TURNS = [("ptt-home-final", "What's the weather like today?")]
    LIVE = []
if MODE == "livehome":
    LIVE = [("live-home-alone", "What is the weather like outside today?")]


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


async def wait_any(bench, start: int, texts: list[str], seconds: float) -> str | None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        for line in bench.link.lines[start:]:
            if any(text in line for text in texts):
                return line
        await asyncio.sleep(0.25)
    return None


def record(results, entry) -> None:
    results.append(entry)
    print(json.dumps(entry, indent=1), flush=True)
    (OUT / f"probe-{MODE}.json").write_text(json.dumps(results, indent=1))


async def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    results = []
    async with breadboard(realtime=True, panel="tft", environment=ENVIRONMENT) as bench:
        await bench.link.wait_for("slate.cloud: connected", 300)
        glanced = await wait_any(bench, 0, ["slate.display: glance"], 30)
        await asyncio.sleep(3)
        if MODE != "live":
            shot(bench, f"{MODE}-idle-glance")
        record(
            results,
            {"turn": f"{MODE}-idle", "glance_line": glanced, "serial": bench.link.lines[:]},
        )
        if MODE == "nohome":
            await asyncio.sleep(70)
            shot(bench, f"{MODE}-idle-after-70s")
            return
        for name, text in TURNS if MODE in ("home", "webturn") else []:
            start = len(bench.link.lines)
            stereo = stereo_pcm(wav(name, text), bench.slot)
            turn = await speak_turn(bench.link, "left", bench.play(stereo))
            card = await wait_any(bench, start, ["slate.display: card"], 3)
            shot(bench, f"{name}-answer")
            await asyncio.sleep(4)
            shot(bench, f"{name}-after")
            record(
                results,
                {
                    "turn": name,
                    "asked": text,
                    "heard": turn.transcript,
                    "reply": turn.reply,
                    "card_line": card,
                    "serial": bench.link.lines[start:],
                },
            )
            await asyncio.sleep(2)
        if not LIVE:
            return
        start = len(bench.link.lines)
        bench.link.type("l")
        await asyncio.sleep(0.5)
        bench.link.type("c")
        started = await wait_any(bench, start, ["slate.live: started"], 60)
        await asyncio.sleep(8)
        for name, text in LIVE:
            mark = len(bench.link.lines)
            await bench.play(stereo_pcm(wav(name, text), bench.slot))
            card = await wait_any(bench, mark, ["slate.display: card", "dropped a card"], 150)
            await asyncio.sleep(2)
            shot(bench, f"{name}-card")
            await asyncio.sleep(12)
            shot(bench, f"{name}-after")
            record(
                results,
                {
                    "turn": name,
                    "asked": text,
                    "started": started,
                    "card_line": card,
                    "serial": bench.link.lines[mark:],
                },
            )
        bench.link.type("c")
        ended = await wait_any(bench, start, ["slate.live: ended"], 20)
        record(results, {"turn": "live-ended", "ended": ended})


asyncio.run(main())
