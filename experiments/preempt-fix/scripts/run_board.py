import asyncio
import json
import os
import struct
import subprocess
import sys
import time
import wave
from pathlib import Path

from slate.breadboard import breadboard
from slate.st7789 import png, rgb888

HERE = Path(__file__).parent
CLIPS = HERE / "clips"
SHOTS = HERE / "board"
SETTINGS = json.loads(Path(sys.argv[1]).read_text())
APP = sys.argv[2]
MODAL = [
    "env",
    "-u",
    "MODAL_TOKEN_ID",
    "-u",
    "MODAL_TOKEN_SECRET",
    *[
        f"-u{name}"
        for name in (
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "ALL_PROXY",
            "http_proxy",
            "https_proxy",
            "all_proxy",
        )
    ],
    "MODAL_PROFILE=sudarshan-1",
    "uv",
    "run",
    "modal",
]
events: list[dict] = []
started = time.monotonic()


def note(kind: str, **fields) -> None:
    entry = {"t": round(time.monotonic() - started, 2), "kind": kind, **fields}
    events.append(entry)
    print(json.dumps(entry)[:300], flush=True)


def clip(name: str) -> list[int]:
    with wave.open(str(CLIPS / f"{name}.wav")) as source:
        data = source.readframes(source.getnframes())
    return list(struct.unpack(f"<{len(data) // 2}h", data))


class Ear:
    def __init__(self, bench) -> None:
        self.queue: asyncio.Queue[bytes] = asyncio.Queue()
        bench.speaker_listeners.add(self.queue)
        self.pcm = bytearray()

    def take(self) -> bytes:
        while not self.queue.empty():
            self.pcm += self.queue.get_nowait()
        out, self.pcm = bytes(self.pcm), bytearray()
        return out


def save_audio(name: str, stereo: bytes) -> None:
    frames = list(struct.iter_unpack("<hh", stereo[: len(stereo) // 4 * 4]))
    mono = struct.pack(f"<{len(frames)}h", *(left for left, _ in frames))
    with wave.open(str(SHOTS / f"{name}.wav"), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(16000)
        out.writeframes(mono)
    note("audio", name=name, seconds=round(len(frames) / 16000, 1))


def shot(bench, name: str) -> None:
    model = bench.oled
    view = model.frames[-1].view if model.frames else model.glass()
    (SHOTS / f"{name}.png").write_bytes(png(rgb888(view)))
    note("screenshot", name=name)


def lines_since(bench, mark: int) -> list[str]:
    return bench.link.lines[mark:]


async def wait_line(bench, text: str, seconds: float, mark: int = 0) -> str:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        for line in bench.link.lines[mark:]:
            if text in line:
                return line
        await asyncio.sleep(0.2)
    raise TimeoutError(f"no serial line with {text!r} in {seconds}s")


async def quiet(bench, seconds: float = 8.0, limit: float = 240.0) -> None:
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        mark = len(bench.link.lines)
        await asyncio.sleep(seconds)
        fresh = bench.link.lines[mark:]
        if not any("slate.turn:" in line or "slate.reply" in line for line in fresh):
            states = [
                line for line in bench.link.lines if line.startswith("slate.state: ")
            ]
            if not states or states[-1] in ("slate.state: 0",):
                return
    raise TimeoutError("the board never went quiet")


async def say(bench, name: str) -> None:
    await quiet(bench)
    bench.link.type("1")
    await asyncio.sleep(0.4)
    await bench.speak([0] * 3200 + clip(name) + [0] * 9600)
    bench.link.type("3")
    note("said", clip=name)


def container() -> str:
    for attempt in range(5):
        done = subprocess.run(
            [*MODAL, "container", "list", "--json"], capture_output=True, text=True
        )
        try:
            found = json.loads(done.stdout)
        except ValueError:
            note("container list failed", attempt=attempt, error=done.stderr[-200:])
            continue
        for entry in found:
            if entry.get("app_name") == APP:
                return entry["container_id"]
    raise RuntimeError(f"no running container for {APP}")


def restart() -> None:
    target = container()
    note("container stop", container=target)
    for attempt in range(5):
        done = subprocess.run(
            [*MODAL, "container", "stop", "-y", target], capture_output=True, text=True
        )
        if done.returncode == 0:
            return
        note("container stop failed", attempt=attempt, error=done.stderr[-200:])
    raise RuntimeError("could not stop the container")


async def after_restart(bench, ear, name: str, mark: int) -> None:
    await wait_line(bench, "slate.outcome: interrupted", 120, mark)
    await asyncio.sleep(0.6)
    shot(bench, f"{name}-2-restarting")
    await wait_line(bench, "slate.cloud: disconnected", 120, mark)
    await asyncio.sleep(2)
    shot(bench, f"{name}-3-offline")
    await wait_line(bench, "slate.cloud: connected", 300, mark)
    note("reconnected")
    back = len(bench.link.lines)
    reply = await wait_line(bench, "slate.reply: Your request was interrupted", 180, back)
    note("announcement", line=reply)
    told = len(bench.link.lines)
    await wait_line(bench, "REPLY_DONE", 120, told)
    await asyncio.sleep(1.0)
    shot(bench, f"{name}-4-interrupted-told")
    save_audio(f"{name}-after-restart", ear.take())


async def voice(bench, ear) -> None:
    mark = len(bench.link.lines)
    await say(bench, "chart_request")
    await wait_line(bench, "slate.approval: pending", 240, mark)
    await wait_line(bench, "SPEAKING -> APPROVAL", 90, mark)
    await asyncio.sleep(1.2)
    shot(bench, "voice-1-window")
    ear.take()
    mark = len(bench.link.lines)
    quiet_tv = [round(sample * 0.05) for sample in clip("tv")]
    await bench.speak(quiet_tv)
    note("tv played quietly", gain=0.05)
    await asyncio.sleep(9)
    shot(bench, "voice-2-after-tv")
    tv_lines = [
        line
        for line in bench.link.lines[mark:]
        if "origin" in line or "slate.reply" in line or "slate.approval" in line
    ]
    note("after tv", lines=tv_lines[-6:])
    mark = len(bench.link.lines)
    await say(bench, "chart_request")
    await wait_line(bench, "slate.approval: pending", 240, mark)
    await wait_line(bench, "SPEAKING -> APPROVAL", 90, mark)
    await asyncio.sleep(1.2)
    shot(bench, "voice-3-window")
    ear.take()
    mark = len(bench.link.lines)
    await bench.speak(clip("yes_casual") + [0] * 6400)
    note("said in the window", clip="yes_casual")
    await wait_line(bench, "slate.reply: Okay, going ahead", 60, mark)
    await asyncio.sleep(3)
    shot(bench, "voice-4-approved")
    save_audio("voice-approved", ear.take())
    note(
        "answer turn",
        lines=[
            line
            for line in bench.link.lines[mark:]
            if "origin" in line or "slate.turn:" in line or "slate.approval" in line
        ][-10:],
    )
    (HERE / "board-serial.log").write_text("\n".join(bench.link.lines))


async def main() -> None:
    SHOTS.mkdir(exist_ok=True)
    os.environ["SLATE_CLOUD_URL"] = SETTINGS["url"]
    os.environ["SLATE_DEVICE_TOKEN"] = SETTINGS["device_token"]
    async with breadboard(realtime=True, panel="tft") as bench:
        ear = Ear(bench)
        await wait_line(bench, "slate.cloud: connected", 120)
        await quiet(bench)
        shot(bench, "0-idle")
        ear.take()

        if os.environ.get("VOICE_ONLY"):
            await voice(bench, ear)
            return
        mark = len(bench.link.lines)
        await say(bench, "chart_request")
        await wait_line(bench, "slate.approval: pending", 240, mark)
        await wait_line(bench, "slate.reply: ", 60, mark)
        await asyncio.sleep(4)
        shot(bench, "approval-1-card")
        save_audio("approval-question", ear.take())
        mark = len(bench.link.lines)
        restart()
        await after_restart(bench, ear, "approval", mark)

        await asyncio.sleep(5)
        mark = len(bench.link.lines)
        await say(bench, "weather_request")
        await wait_line(bench, "slate.transcript: ", 60, mark)
        await asyncio.sleep(1.5)
        shot(bench, "turn-1-thinking")
        mark = len(bench.link.lines)
        restart()
        await after_restart(bench, ear, "turn", mark)

        await voice(bench, ear)
        (HERE / "board-serial.log").write_text("\n".join(bench.link.lines))
    (HERE / "board-run.json").write_text(json.dumps(events, indent=1))


asyncio.run(main())
