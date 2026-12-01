import argparse
import asyncio
import json
import logging
import sys
import webbrowser
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

import httpx
import uvicorn
import websockets
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from slate.browser.board import BoardBridge, now_ms
from slate.browser.modal import live
from slate.stack import STT_APP, TTS_APP
from slate.voice.device import cloud

logger = logging.getLogger("slate.browser.view")
HERE = Path(__file__).parent
PORT = 9224
POLL_SECONDS = 0.5
ENGINES = {
    "moshi": ("Kyutai", STT_APP),
    "scribe": ("Scribe", None),
    "csm": ("CSM", TTS_APP),
    "gemini": ("Gemini", None),
}
SPEECH_SECONDS = 20


@dataclass
class Machine:
    base: str
    token: str | None

    def headers(self) -> dict:
        return {"Authorization": f"Bearer {self.token}"} if self.token else {}

    def socket(self, path: str) -> str:
        url = self.base.replace("https://", "wss://").replace("http://", "ws://") + path
        joiner = "&" if "?" in path else "?"
        return url + f"{joiner}_modal_connect_token={self.token}" if self.token else url


class Wifi(BaseModel):
    ssid: str
    password: str
    identity: str = ""
    anonymous_identity: str = ""


def span(marks: dict, start: str, end: str) -> int | None:
    begin, finish = marks.get(start), marks.get(end)
    if begin is None or finish is None:
        return None
    return round((finish - begin) / 1_000_000)


def server_timing(report: dict) -> dict | None:
    marks = (report.get("timing") or {}).get("server", {}).get("marks_ns", {})
    if "end_requested" not in marks:
        return None
    return {
        "transcript_ms": span(marks, "end_requested", "transcript_published"),
        "reply_text_ms": span(marks, "end_requested", "reply_text_published"),
        "first_audio_ms": span(marks, "end_requested", "tts_first_audio"),
        "playout_done_ms": span(marks, "end_requested", "reply_playout_done"),
    }


def engine_of(engines: dict | None, role: str) -> tuple[str | None, str | None]:
    if engines is None or not isinstance(engines.get(role), str):
        return None, None
    key = engines[role]
    return ENGINES.get(key, (key.capitalize(), None))


def speech_status(engines: dict | None, counts: dict[str, int] | None) -> dict:
    status = {}
    for role in ("stt", "tts"):
        name, app = engine_of(engines, role)
        if name is None:
            state = "unreported"
        elif app is None:
            state = "hosted"
        elif counts is None:
            state = "unknown"
        else:
            state = "warm" if counts.get(app) else "cold"
        status[role] = {"engine": name, "app": app, "state": state}
    status["checked_at"] = now_ms()
    return status


def warmable_apps(engines: dict | None) -> list[str]:
    return [app for role in ("stt", "tts") if (app := engine_of(engines, role)[1])]


async def speech_containers(apps: list[str]) -> dict[str, int]:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "modal",
        "container",
        "list",
        "--json",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(SPEECH_SECONDS):
            stdout, stderr = await process.communicate()
    except TimeoutError:
        process.kill()
        await process.wait()
        raise
    if process.returncode != 0:
        raise RuntimeError(stderr.decode(errors="replace").strip()[-200:])
    containers = json.loads(stdout)
    return {
        app: sum(1 for each in containers if each.get("app_name") == app)
        for app in apps
    }


async def find(url: str | None) -> Machine:
    if url:
        return Machine(url.rstrip("/"), None)
    parts = urlsplit((await live())["cdp_url"])
    return Machine(
        f"https://{parts.netloc}", parse_qs(parts.query)["_modal_connect_token"][0]
    )


class Viewer:
    def __init__(
        self, url: str | None = None, board: BoardBridge | None = None
    ) -> None:
        self.url = url
        self.board = board or BoardBridge()
        self.board.on_change = self.broadcast
        self.board.on_turn_done = self.report_turn
        self.board.screen_wanted = lambda: bool(self.viewers)
        self.speech = speech_status(None, None)
        self.seen_reports: set[str] | None = None
        self.machine: Machine | None = None
        self.viewers: set[WebSocket] = set()
        self.state = {
            "page": None,
            "actions": [],
            "errors": [],
            "held": False,
            "online": False,
        }
        self.version: int | None = None
        self.stills: dict[int, bytes] = {}

    def payload(self) -> dict:
        return {**self.state, "board": self.board.snapshot(), "speech": self.speech}

    async def service(self, path: str) -> dict:
        url, token = cloud()
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.get(
                url.rstrip("/") + path,
                headers={"Authorization": f"Bearer {token}"},
            )
        response.raise_for_status()
        return response.json()

    async def watch_speech(self) -> None:
        warned: set[str] = set()

        def warn(what: str, error: Exception) -> None:
            if what not in warned:
                logger.warning("slate.browser.view: could not %s: %s", what, error)
                warned.add(what)

        while True:
            engines = None
            try:
                engines = await self.service("/api/voice/engines")
                warned.discard("read the service's speech engines")
            except Exception as error:
                warn("read the service's speech engines", error)
            counts: dict[str, int] | None = {}
            apps = warmable_apps(engines)
            if apps:
                try:
                    counts = await speech_containers(apps)
                    warned.discard("list speech containers")
                except Exception as error:
                    warn("list speech containers", error)
                    counts = None
            self.speech = speech_status(engines, counts)
            if self.seen_reports is None:
                try:
                    self.seen_reports = set(await self.service("/api/voice/reports"))
                except Exception as error:
                    warn("read voice reports", error)
            await self.broadcast()
            await asyncio.sleep(SPEECH_SECONDS)

    async def report_turn(self, turn: dict) -> None:
        try:
            reports = await self.service("/api/voice/reports")
        except Exception as error:
            logger.warning(
                "slate.browser.view: could not read voice reports: %s", error
            )
            return
        seen = self.seen_reports or set()
        fresh = [
            report
            for key, report in reports.items()
            if key not in seen
            and isinstance(report, dict)
            and "timing" in report
            and report.get("transcript", "").strip() == (turn["transcript"] or "")
        ]
        self.seen_reports = seen | set(reports)
        if not turn["reply_audio_at"]:
            return
        if not fresh:
            logger.warning(
                "slate.browser.view: no new voice report matched turn %s",
                turn["number"],
            )
            return
        timing = server_timing(fresh[-1])
        if timing is None or self.board.turn is not turn:
            return
        turn["server"] = timing
        await self.broadcast()

    async def broadcast(self) -> None:
        text = json.dumps(self.payload())
        for viewer in list(self.viewers):
            try:
                await viewer.send_text(text)
            except Exception:
                self.viewers.discard(viewer)

    async def follow(self) -> None:
        while True:
            try:
                self.machine = await find(self.url)
                async with httpx.AsyncClient(
                    headers=self.machine.headers(), timeout=10
                ) as client:
                    while True:
                        await self.poll(client)
                        await asyncio.sleep(POLL_SECONDS)
            except Exception:
                logger.exception("slate.browser.view: lost the browser machine")
            self.machine = None
            self.version = None
            await self.publish({"page": None, "online": False})
            await asyncio.sleep(3)

    async def poll(self, client: httpx.AsyncClient) -> None:
        params = {"version": self.version} if self.version is not None else {}
        response = await client.get(self.machine.base + "/live", params=params)
        response.raise_for_status()
        state = response.json()
        if state["version"] == self.version and self.state["online"]:
            return
        self.version = state["version"]
        update = {"online": True}
        if "actions" in state:
            update |= {key: state[key] for key in ("page", "actions", "errors", "held")}
        await self.publish(update)

    async def publish(self, update: dict) -> None:
        self.state |= update
        await self.broadcast()

    async def still(self, number: int) -> bytes | None:
        if number in self.stills:
            return self.stills[number]
        if not self.machine:
            return None
        async with httpx.AsyncClient(
            headers=self.machine.headers(), timeout=10
        ) as client:
            response = await client.get(f"{self.machine.base}/stills/{number}")
        if response.status_code != 200:
            logger.warning(
                "slate.browser.view: still %s answered %s", number, response.status_code
            )
            return None
        self.stills[number] = response.content
        return response.content

    async def screen(self, socket: WebSocket) -> None:
        if not self.machine:
            await socket.close(code=1013)
            return
        async with websockets.connect(
            self.machine.socket("/screen"), max_size=None
        ) as upstream:

            async def down() -> None:
                async for message in upstream:
                    if isinstance(message, bytes):
                        await socket.send_bytes(message)
                    else:
                        await socket.send_text(message)

            async def up() -> None:
                while True:
                    message = await socket.receive()
                    if message["type"] == "websocket.disconnect":
                        return
                    await upstream.send(
                        message.get("bytes") or message.get("text") or ""
                    )

            pumps = [asyncio.create_task(down()), asyncio.create_task(up())]
            await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
            for pump in pumps:
                pump.cancel()

    async def hold(self, socket: WebSocket) -> None:
        if not self.machine:
            await socket.close(code=1013)
            return
        mode = quote(socket.query_params.get("mode", "auto"))
        async with websockets.connect(
            self.machine.socket(f"/hold?mode={mode}")
        ) as upstream:
            await upstream.recv()
            await socket.send_text("held")
            logger.info("slate.browser.view: you have the browser")
            waits = [
                asyncio.create_task(upstream.wait_closed()),
                asyncio.create_task(until_closed(socket)),
            ]
            await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
            for wait in waits:
                wait.cancel()
        logger.info("slate.browser.view: handed the browser back")


async def until_closed(socket: WebSocket) -> None:
    while (await socket.receive())["type"] != "websocket.disconnect":
        pass


def board_action(action) -> dict:
    try:
        return action()
    except RuntimeError as error:
        raise HTTPException(409, str(error)) from error


def create(viewer: Viewer) -> FastAPI:
    app = FastAPI()
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    @app.get("/")
    async def index() -> HTMLResponse:
        return HTMLResponse((HERE / "view.html").read_text())

    @app.get("/stills/{number}")
    async def still(number: int) -> Response:
        picture = await viewer.still(number)
        if picture is None:
            return Response(status_code=404)
        return Response(picture, media_type="image/jpeg")

    @app.get("/board/screen.png")
    async def board_screen() -> Response:
        picture = viewer.board.screen_image()
        if picture is None:
            return Response(status_code=404)
        return Response(
            picture, media_type="image/png", headers={"Cache-Control": "no-store"}
        )

    @app.post("/board/ptt/start")
    async def ptt_start() -> dict:
        return board_action(viewer.board.ptt_start)

    @app.post("/board/ptt/stop")
    async def ptt_stop() -> dict:
        return board_action(viewer.board.ptt_stop)

    @app.post("/board/ptt/cancel")
    async def ptt_cancel() -> dict:
        return board_action(viewer.board.ptt_cancel)

    @app.post("/board/live/start")
    async def live_start() -> dict:
        return board_action(viewer.board.live_start)

    @app.post("/board/live/stop")
    async def live_stop() -> dict:
        return board_action(viewer.board.live_stop)

    @app.post("/board/clear")
    async def clear() -> dict:
        return viewer.board.clear_messages()

    @app.post("/board/display/clear")
    async def clear_display() -> dict:
        return board_action(viewer.board.clear_display)

    @app.post("/board/speaker/test")
    async def speaker_test() -> dict:
        return board_action(viewer.board.speaker_test)

    @app.post("/board/wifi")
    async def wifi(settings: Wifi) -> dict:
        try:
            return board_action(
                lambda: viewer.board.join_wifi(
                    settings.ssid,
                    settings.password,
                    settings.identity,
                    settings.anonymous_identity,
                )
            )
        except ValueError as error:
            raise HTTPException(400, str(error)) from error

    @app.websocket("/state")
    async def state(socket: WebSocket) -> None:
        await socket.accept()
        viewer.viewers.add(socket)
        await socket.send_text(json.dumps(viewer.payload()))
        try:
            while True:
                await socket.receive_text()
        except WebSocketDisconnect:
            pass
        finally:
            viewer.viewers.discard(socket)

    @app.websocket("/screen")
    async def screen(socket: WebSocket) -> None:
        await socket.accept()
        try:
            await viewer.screen(socket)
        except (OSError, websockets.ConnectionClosed) as error:
            logger.warning("slate.browser.view: the screen stream ended: %r", error)

    @app.websocket("/hold")
    async def hold(socket: WebSocket) -> None:
        await socket.accept()
        try:
            await viewer.hold(socket)
        except (OSError, websockets.ConnectionClosed) as error:
            logger.warning("slate.browser.view: the hold ended: %r", error)
        with suppress(RuntimeError, WebSocketDisconnect):
            await socket.close()

    return app


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--url", help="a browser machine's proxy, such as http://127.0.0.1:9222"
    )
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--serial-port", help="ESP32 USB serial port")
    parser.add_argument("--no-open", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    board = BoardBridge(port=args.serial_port)
    viewer = Viewer(args.url, board)
    config = uvicorn.Config(
        create(viewer), host="127.0.0.1", port=args.port, log_level="warning"
    )
    url = f"http://127.0.0.1:{args.port}"
    print(f"slate.browser.view: Slate UI running at {url}")
    if not args.no_open:
        webbrowser.open(url)
    await asyncio.gather(
        uvicorn.Server(config).serve(),
        viewer.follow(),
        board.follow(),
        board.watch_health(),
        board.watch_screen(),
        viewer.watch_speech(),
    )


if __name__ == "__main__":
    asyncio.run(main())
