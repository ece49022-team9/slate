import asyncio
import json
import os
import sys
import time
from contextlib import AsyncExitStack
from pathlib import Path

import httpx

from slate.breadboard import breadboard
from slate.voice.firmware import speak_turn, stereo_pcm

config = json.loads(Path(sys.argv[1]).read_text())
out = Path(sys.argv[2])
out.mkdir(parents=True, exist_ok=True)
clips = Path(__file__).parent / "clips"
url = config["url"]
started = time.time()
events: list[dict] = []
online_rows: list[dict] = []


def stamp() -> str:
    return time.strftime("%H:%M:%S")


def note(what: str, **detail) -> None:
    row = {"at": stamp(), "t": round(time.time() - started, 1), "what": what, **detail}
    events.append(row)
    print(json.dumps(row), flush=True)


class Slate:
    def __init__(self, name: str) -> None:
        self.name = name
        self.entry = config["devices"][name]
        self.stack: AsyncExitStack | None = None
        self.bench = None
        self.boots = 0
        self.lines: list[str] = []

    async def start(self) -> None:
        os.environ["SLATE_CLOUD_URL"] = url
        os.environ["SLATE_DEVICE_TOKEN"] = self.entry["token"]
        self.stack = AsyncExitStack()
        self.bench = await self.stack.enter_async_context(breadboard(realtime=True))
        self.boots += 1
        await self.bench.link.wait_for("slate.cloud: connected", 120)
        note("connected", device=self.name, boot=self.boots)

    async def stop(self) -> None:
        self.save()
        await self.stack.aclose()
        self.bench = None
        note("powered off", device=self.name)

    def save(self) -> None:
        if self.bench is not None:
            self.lines += [f"[boot {self.boots}] {line}" for line in self.bench.link.lines]
            self.bench.link.lines.clear()
        (out / f"serial-{self.name}.log").write_text("\n".join(self.lines) + "\n")

    def seen(self) -> list[str]:
        current = list(self.bench.link.lines) if self.bench else []
        return self.lines + current

    async def turn(self, clip: str) -> dict:
        before = len(self.seen())
        begin = time.monotonic()
        stereo = stereo_pcm(clips / f"{clip}.wav", self.bench.slot)
        try:
            result = await speak_turn(self.bench.link, "left", self.bench.play(stereo))
        except TimeoutError:
            note("turn lost, trying again", device=self.name, clip=clip)
            await self.bench.link.wait_for("slate.cloud: connected", 120)
            result = await speak_turn(self.bench.link, "left", self.bench.play(stereo))
        await asyncio.sleep(2)
        new = self.seen()[before:]
        row = {
            "device": self.name,
            "clip": clip,
            "transcript": result.transcript,
            "reply": result.reply,
            "reply_audio_bytes": result.reply_audio_bytes,
            "seconds": round(time.monotonic() - begin, 1),
            "commands": [line for line in new if line.startswith("slate.device:")],
            "outcomes": [line for line in new if line.startswith("slate.outcome:")],
        }
        note("turn", **row)
        return row


def disconnects(slate: Slate) -> list[str]:
    return [line for line in slate.seen() if "slate.cloud: disconnected" in line or "Replaced" in line]


async def announced(slate: "Slate", seconds: float) -> list[str]:
    deadline = time.time() + seconds
    while time.time() < deadline:
        found = [line for line in slate.seen() if line.startswith("slate.reply: Background task done")]
        if found:
            await asyncio.sleep(20)
            note("background result spoken", device=slate.name, line=found[0][:160])
            return found
        await asyncio.sleep(2)
    note("no background result", device=slate.name)
    return []


async def watch(stop: asyncio.Event) -> None:
    names = {entry["device_id"]: name for name, entry in config["devices"].items()}
    async with httpx.AsyncClient(base_url=url, cookies={"slate_owner": config["owner_cookie"]}, timeout=30) as client:
        while not stop.is_set():
            try:
                listed = (await client.get("/api/devices")).json()
                row = {"at": stamp(), "t": round(time.time() - started, 1)}
                row.update({names.get(d["id"], d["id"]): d["online"] for d in listed})
                online_rows.append(row)
            except Exception as error:
                online_rows.append({"at": stamp(), "error": repr(error)})
            try:
                await asyncio.wait_for(stop.wait(), 5)
            except TimeoutError:
                pass


async def main() -> None:

    a, b = Slate("a"), Slate("b")
    stop = asyncio.Event()
    watcher = asyncio.create_task(watch(stop))
    report: dict = {"turns": []}
    try:
        await a.start()
        await b.start()
        both_from = time.time()
        report["a_replay_on_boot"] = await announced(a, 120)
        report["turns"].append(await a.turn("orb-red"))
        report["turns"].append(await b.turn("orb-blue"))
        report["turns"].append(await a.turn("seven-plus-five"))
        report["turns"].append(await b.turn("capital"))
        report["turns"].append(await b.turn("background"))
        if os.environ.get("PROBE_TALK_OVER"):
            mark = len(b.seen())
            deadline = time.time() + 240
            while time.time() < deadline and not any(
                line.startswith("slate.state: 4") for line in b.seen()[mark:]
            ):
                await asyncio.sleep(0.5)
            note("announcement started on b; talking over it")
            report["turns"].append(await b.turn("capital"))
        report["b_background_spoken"] = await announced(b, 300)
        a_before_drop = disconnects(a)
        await b.stop()
        await asyncio.sleep(20)
        await b.start()
        report["turns"].append(await b.turn("seven-plus-five"))
        report["turns"].append(await a.turn("orb-blue"))
        hold = float(os.environ.get("PROBE_HOLD", "420")) - (time.time() - both_from)
        note("holding both online", seconds=round(max(0, hold)))
        await asyncio.sleep(max(0, hold))
        report["a_disconnects_before_drop"] = a_before_drop
        report["a_disconnects"] = disconnects(a)
        report["b_disconnects"] = disconnects(b)
        report["a_background_replies"] = [line for line in a.seen() if "Background task done" in line]
        report["b_background_replies"] = [line for line in b.seen() if "Background task done" in line]
        report["a_serial_lines"] = len(a.seen())
        report["b_serial_lines"] = len(b.seen())
    finally:
        stop.set()
        await watcher
        for slate in (a, b):
            if slate.bench is not None:
                await slate.stop()
            slate.save()
        report["online"] = online_rows
        report["events"] = events
        report["seconds"] = round(time.time() - started)
        (out / "report.json").write_text(json.dumps(report, indent=1))
        print("wrote", out / "report.json")


if __name__ == "__main__":
    asyncio.run(main())
