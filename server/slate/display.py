import argparse
import asyncio
import os
import re
import struct
from array import array
from collections.abc import Iterable
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

import anyio
import uvicorn
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel

from slate.board import BOARD, check, load
from slate.breadboard import Breadboard, breadboard, build_image, tone

ENVIRONMENTS = {"oled": "sim", "tft": "sim-tft"}
STATE_COUNT = 7
PANELS = {"oled": "1.5 in SSD1351 OLED", "tft": "2.0 in ST7789 TFT"}


class Keys(BaseModel):
    text: str


class Simulator:
    def __init__(self, panel: str):
        self.panel = panel
        self.bench: Breadboard | None = None
        self.stack: AsyncExitStack | None = None
        self.lock = asyncio.Lock()
        self.status = "starting"
        self.error = ""
        self.task: asyncio.Task | None = None
        self.listeners: set[asyncio.Queue[bytes]] = set()

    async def start(self, panel: str, build: bool = True) -> None:
        async with self.lock:
            await self.stop()
            self.panel = panel
            self.error = ""
            try:
                if build:
                    self.status = f"building the {PANELS[panel]} image"
                    await asyncio.to_thread(build_image, ENVIRONMENTS[panel])
                self.status = f"booting the {PANELS[panel]} image"
                stack = AsyncExitStack()
                self.bench = await stack.enter_async_context(
                    breadboard(realtime=True, panel=panel)
                )
                self.bench.speaker_listeners = self.listeners
                self.stack = stack
                self.status = "running"
            except Exception as error:
                self.status = "stopped"
                self.error = (
                    f"slate.display: could not start the {panel} image: {error}"
                )
                print(self.error, flush=True)

    async def stop(self) -> None:
        stack, self.stack, self.bench = self.stack, None, None
        if stack is not None:
            await stack.aclose()

    def switch(self, panel: str) -> None:
        self.status = f"switching to the {PANELS[panel]}"
        self.task = asyncio.create_task(self.start(panel))


@asynccontextmanager
async def lifespan(app: FastAPI):
    simulator = Simulator(os.environ.get("SLATE_PANEL", "oled"))
    app.state.simulator = simulator
    await simulator.start(simulator.panel, build=False)
    try:
        yield
    finally:
        await simulator.stop()


app = FastAPI(lifespan=lifespan)


def running(request: Request) -> Breadboard:
    bench = request.app.state.simulator.bench
    if bench is None:
        raise HTTPException(503, request.app.state.simulator.status)
    return bench


@app.get("/")
async def index():
    return FileResponse(Path(__file__).with_suffix(".html"))


@app.get("/board")
async def board(request: Request):
    board, parts = load(BOARD.with_name("board-prototype.toml"))
    mcu = parts["mcu"][board["mcu"]]
    panel = request.app.state.simulator.panel
    return {
        "mcu": {"id": board["mcu"], "name": mcu["name"]},
        "supply_v": board["supply_v"],
        "panel": panel,
        "panels": PANELS,
        "devices": [
            {
                "name": name,
                "part": parts["part"][device["part"]]["name"],
                "pins": device["pins"],
                "settings": {
                    key: value
                    for key, value in device.items()
                    if key not in ("part", "pins")
                },
            }
            for name, device in board["device"].items()
            if name not in PANELS or name == panel
        ],
        "problems": [
            {"level": p.level, "device": p.device, "message": p.message}
            for p in check(board, parts)
            if p.device not in PANELS or p.device == panel
        ],
    }


@app.get("/status")
async def status(request: Request):
    simulator = request.app.state.simulator
    bench = simulator.bench
    if bench is None:
        return {
            "now": 0,
            "state": None,
            "fps": 0,
            "levels": {},
            "toggles": {},
            "spi_bytes": 0,
            "audio_bytes": 0,
            "lines": [simulator.status, simulator.error],
            "panel": simulator.panel,
            "simulator": simulator.status,
            "issues": {},
        }
    frames = list(bench.panel.frames)[-20:]
    fps = (
        (len(frames) - 1) / ((frames[-1].ns - frames[0].ns) / 1e9)
        if len(frames) > 1
        else 0
    )
    if simulator.panel == "tft":
        reports = [line for line in bench.link.lines if line.startswith("slate.oled:")]
        found = re.search(r"\(([\d.]+) fps\)", reports[-1]) if reports else None
        fps = float(found.group(1)) if found else 0
    return {
        "now": bench.now,
        "state": bench.link.state(),
        "fps": round(fps, 1),
        "levels": bench.levels,
        "toggles": bench.toggles,
        "spi_bytes": bench.spi_bytes,
        "audio_bytes": bench.audio_bytes,
        "lines": bench.link.lines[-60:],
        "panel": simulator.panel,
        "simulator": simulator.status,
        "issues": dict(getattr(bench.panel, "issue_counts", {})),
    }


@app.get("/frame")
async def frame(request: Request):
    bench = request.app.state.simulator.bench
    if bench is None:
        return Response(status_code=204, headers={"Cache-Control": "no-store"})
    model = bench.panel
    if hasattr(model, "glass"):
        frame = model.frames[-1].view if model.frames else model.glass()
        body = frame.astype("<u2").tobytes()
    elif model.frames:
        pixels = model.frames[-1].pixels
        body = struct.pack(f"<{len(pixels)}H", *pixels)
    else:
        return Response(status_code=204, headers={"Cache-Control": "no-store"})
    state = bench.link.state()
    header = struct.pack(
        "<HHII",
        model.width,
        model.height,
        0xFF if state is None else state,
        model.count,
    )
    return Response(
        header + body,
        media_type="application/octet-stream",
        headers={"Cache-Control": "no-store"},
    )


@app.post("/state/{state}")
async def state(state: int, request: Request):
    if not 0 <= state < STATE_COUNT:
        raise HTTPException(400, "Unknown display state")
    running(request).link.type(str(state))
    return {"state": state}


@app.post("/serial")
async def serial(keys: Keys, request: Request):
    running(request).link.type(keys.text)
    return {"sent": keys.text}


@app.post("/panel/{panel}")
async def panel(panel: str, request: Request):
    if panel not in PANELS:
        raise HTTPException(400, "Unknown panel")
    simulator = request.app.state.simulator
    if simulator.lock.locked():
        raise HTTPException(409, simulator.status)
    simulator.switch(panel)
    return {"panel": panel, "status": simulator.status}


@app.post("/tone")
async def play_tone(request: Request):
    board, _ = load(BOARD.with_name("board-prototype.toml"))
    rate = board["device"]["mic"]["sample_hz"]
    bench = running(request)
    bench.feed(mic_slot_pcm(tone(440, 8000, 1.5, rate), bench.slot))
    return {"tone": 440}


def mic_slot_pcm(samples: Iterable[int], slot: int) -> bytes:
    mono = array("h", samples)
    both = array("h", [0]) * (len(mono) * 2)
    both[slot::2] = mono
    return both.tobytes()


@app.websocket("/mic")
async def microphone(socket: WebSocket):
    await socket.accept()
    try:
        while True:
            data = await socket.receive_bytes()
            bench = socket.app.state.simulator.bench
            if bench is None:
                continue
            bench.feed(mic_slot_pcm(array("h", data), bench.slot))
    except WebSocketDisconnect:
        return


@app.post("/speaker-test")
async def speaker_test(request: Request):
    bench = running(request)
    if getattr(bench, "speaker_testing", False):
        raise HTTPException(409, "A speaker test is already running")
    bench.speaker_testing = True
    queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=128)
    bench.speaker_listeners.add(queue)
    pcm = bytearray()
    started = False
    try:
        bench.link.type("t")
        # Capture the finite firmware test before playing it. QEMU may advance
        # more slowly than wall time; a live 100 ms buffer cannot cover that.
        async with asyncio.timeout(45):
            while len(pcm) < 80_000:
                packet = await queue.get()
                if not started:
                    first = next(
                        (i for i in range(0, len(packet), 4) if any(packet[i : i + 4])),
                        None,
                    )
                    if first is None:
                        continue
                    # Preserve the zero sample immediately before the sine starts.
                    packet = packet[max(0, first - 4) :]
                    started = True
                pcm.extend(packet)
        return Response(
            bytes(pcm[:80_000]),
            media_type="application/octet-stream",
            headers={"Cache-Control": "no-store"},
        )
    except TimeoutError:
        raise HTTPException(
            504, "Timed out waiting for firmware speaker audio"
        ) from None
    finally:
        bench.speaker_listeners.discard(queue)
        bench.speaker_testing = False


@app.get("/speaker-worklet.js")
async def speaker_worklet():
    return FileResponse(
        Path(__file__).with_name("speaker-worklet.js"),
        media_type="text/javascript",
    )


@app.websocket("/speaker")
async def speaker(socket: WebSocket):
    await socket.accept()
    listeners = socket.app.state.simulator.listeners
    queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=8)
    listeners.add(queue)

    async def send():
        while True:
            payload = await queue.get()
            async with asyncio.timeout(1):
                await socket.send_bytes(payload)

    async def receive():
        while True:
            await socket.receive_bytes()

    tasks = [asyncio.create_task(send()), asyncio.create_task(receive())]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    except (WebSocketDisconnect, ConnectionError, TimeoutError):
        pass
    finally:
        listeners.discard(queue)
        for task in tasks:
            task.cancel()
        with anyio.CancelScope(shield=True):
            await asyncio.gather(*tasks, return_exceptions=True)
            try:
                await socket.close()
            except RuntimeError:
                pass


def main():
    parser = argparse.ArgumentParser(prog="slate.display")
    parser.add_argument("--panel", choices=sorted(PANELS), default="oled")
    args = parser.parse_args()
    build_image(ENVIRONMENTS[args.panel])
    os.environ["SLATE_PANEL"] = args.panel
    uvicorn.run(app, host="127.0.0.1", port=8010)


if __name__ == "__main__":
    main()
