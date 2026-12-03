import asyncio
import json
import logging
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import websockets
from fastapi import APIRouter, Request, Response, WebSocket, WebSocketDisconnect

from slate.access.routes import Owner, owner_socket, sign_out_socket
from slate.agent.runtime import BROWSER

logger = logging.getLogger("slate.browser.routes")
router = APIRouter(prefix="/browser")
POLL_SECONDS = 1.0
IDLE_POLL_SECONDS = 3.0
ACTIVE_SECONDS = 90
FAILURE_PAUSE_SECONDS = 5
HOLD_MODES = ("auto", "resume", "brief", "look", "refuse")
SCREEN_ENDED = 1013


@dataclass(frozen=True)
class Machine:
    base: str
    token: str

    def headers(self) -> dict:
        return {"Authorization": f"Bearer {self.token}"}

    def socket(self, path: str) -> str:
        url = self.base.replace("https://", "wss://").replace("http://", "ws://")
        joiner = "&" if "?" in path else "?"
        return f"{url}{path}{joiner}_modal_connect_token={self.token}"


def machine_from(state: Path) -> Machine | None:
    if not state.exists():
        return None
    try:
        parts = urlsplit(json.loads(state.read_text())["cdp_url"])
        token = parse_qs(parts.query)["_modal_connect_token"][0]
    except (OSError, ValueError, KeyError, IndexError) as error:
        logger.warning("slate.browser.routes: unreadable browser state: %r", error)
        return None
    scheme = "http" if parts.scheme in ("ws", "http") else "https"
    return Machine(f"{scheme}://{parts.netloc}", token)


def last_action_at(actions: list[dict]) -> float:
    agent = [
        each for each in actions if each.get("kind") not in ("take over", "hand back")
    ]
    return max((each.get("at") or 0 for each in agent), default=0) / 1000


def summary(state: dict, now: float) -> dict:
    held = bool(state.get("held"))
    online = bool(state.get("online"))
    recent = now - last_action_at(state.get("actions") or []) < ACTIVE_SECONDS
    page = state.get("page") or None
    return {
        "type": "browser",
        "online": online,
        "active": online and (held or recent),
        "held": held,
        "page": {"title": page.get("title", ""), "url": page.get("url", "")}
        if page
        else None,
    }


class LiveBrowser:
    def __init__(self, state: Path = BROWSER, events=None) -> None:
        self.state_path = state
        self.events = events
        self.machine: Machine | None = None
        self.client: httpx.AsyncClient | None = None
        self.state: dict = {
            "version": None,
            "page": None,
            "actions": [],
            "errors": [],
            "held": False,
            "online": False,
        }
        self.changed = asyncio.Event()
        self.watchers = 0
        self.task: asyncio.Task | None = None
        self.last_summary: dict | None = None
        self.stills: dict[int, bytes] = {}
        self.on_hold: list = []

    async def start(self) -> None:
        self.client = httpx.AsyncClient(timeout=10)
        self.task = asyncio.create_task(self.follow())

    async def close(self) -> None:
        if self.task:
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task
        if self.client:
            await self.client.aclose()

    def find(self) -> Machine | None:
        found = machine_from(self.state_path)
        if found != self.machine:
            self.machine = found
            self.stills.clear()
            self.state["version"] = None
        return found

    async def follow(self) -> None:
        warned = False
        while True:
            try:
                await self.poll()
                warned = False
            except Exception as error:
                if not warned:
                    logger.warning(
                        "slate.browser.routes: lost the browser machine: %r", error
                    )
                    warned = True
                self.machine = None
                self.update({"online": False, "version": None})
                await asyncio.sleep(FAILURE_PAUSE_SECONDS)
                continue
            busy = self.watchers or (self.last_summary or {}).get("active")
            await asyncio.sleep(POLL_SECONDS if busy else IDLE_POLL_SECONDS)

    async def poll(self) -> None:
        machine = self.find()
        if machine is None:
            self.update(
                {
                    "online": False,
                    "page": None,
                    "actions": [],
                    "errors": [],
                    "held": False,
                    "version": None,
                }
            )
            return
        params = (
            {"version": self.state["version"]}
            if self.state["version"] is not None
            else {}
        )
        response = await self.client.get(
            machine.base + "/live", params=params, headers=machine.headers()
        )
        response.raise_for_status()
        fresh = response.json()
        if "actions" not in fresh:
            self.update({"online": True})
            return
        self.update(
            {
                key: fresh[key]
                for key in ("version", "page", "actions", "errors", "held")
            }
            | {"online": True}
        )

    def update(self, change: dict) -> None:
        before = self.state
        self.state = {**before, **change}
        if self.state != before:
            self.changed.set()
            self.changed = asyncio.Event()
        now_summary = summary(self.state, time.time())
        if now_summary != self.last_summary:
            if (
                self.last_summary is not None
                and now_summary["held"] != self.last_summary["held"]
            ):
                for listener in list(self.on_hold):
                    listener(now_summary["held"])
            self.last_summary = now_summary
            if self.events is not None:
                self.events.publish(now_summary)

    def view(self) -> dict:
        return {**self.state, **summary(self.state, time.time())}

    async def wait_for_change(self, seen: int | None, seconds: float) -> dict:
        if self.state.get("version") == seen and seen is not None:
            changed = self.changed
            with suppress(TimeoutError):
                await asyncio.wait_for(changed.wait(), seconds)
        return self.view()

    async def still(self, number: int) -> bytes | None:
        if number in self.stills:
            return self.stills[number]
        machine = self.machine or self.find()
        if machine is None or self.client is None:
            return None
        response = await self.client.get(
            f"{machine.base}/stills/{number}", headers=machine.headers()
        )
        if response.status_code != 200:
            logger.warning(
                "slate.browser.routes: still %s answered %s",
                number,
                response.status_code,
            )
            return None
        self.stills[number] = response.content
        return response.content


def live_browser(request: Request) -> LiveBrowser:
    return request.app.state.browser


async def pump_down(upstream, socket: WebSocket) -> None:
    async for message in upstream:
        if isinstance(message, bytes):
            await socket.send_bytes(message)
        else:
            await socket.send_text(message)


async def pump_up(socket: WebSocket, upstream) -> None:
    while True:
        message = await socket.receive()
        if message["type"] == "websocket.disconnect":
            return
        data = message.get("bytes")
        await upstream.send(data if data is not None else message.get("text") or "")


async def until_closed(socket: WebSocket) -> None:
    while (await socket.receive())["type"] != "websocket.disconnect":
        pass


async def first_done(*work) -> None:
    tasks = [asyncio.ensure_future(each) for each in work]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(BaseException):
                await task


@router.get("/live", dependencies=[Owner])
async def live(request: Request, version: int | None = None, wait: float = 0) -> dict:
    browser = live_browser(request)
    browser.watchers += 1
    try:
        return await browser.wait_for_change(version, min(max(wait, 0), 25))
    finally:
        browser.watchers -= 1


@router.get("/stills/{number}", dependencies=[Owner])
async def still(request: Request, number: int) -> Response:
    picture = await live_browser(request).still(number)
    if picture is None:
        return Response(status_code=404)
    return Response(
        picture,
        media_type="image/jpeg",
        headers={"Cache-Control": "private, max-age=3600"},
    )


@router.websocket("/screen")
async def screen(socket: WebSocket) -> None:
    await socket.accept()
    if not await owner_socket(socket):
        await sign_out_socket(socket)
        return
    browser: LiveBrowser = socket.app.state.browser
    machine = browser.machine or browser.find()
    if machine is None:
        await socket.close(SCREEN_ENDED, "The agent's browser is not running")
        return
    browser.watchers += 1
    logger.info("slate.browser.routes: an owner is watching the browser")
    try:
        async with websockets.connect(
            machine.socket("/screen"), max_size=None, open_timeout=15
        ) as upstream:
            await first_done(pump_down(upstream, socket), pump_up(socket, upstream))
    except (
        OSError,
        websockets.ConnectionClosed,
        websockets.InvalidStatus,
        TimeoutError,
    ) as error:
        logger.warning("slate.browser.routes: the screen stream ended: %r", error)
    finally:
        browser.watchers -= 1
    with suppress(RuntimeError, WebSocketDisconnect):
        await socket.close(SCREEN_ENDED)


@router.websocket("/hold")
async def hold(socket: WebSocket) -> None:
    await socket.accept()
    if not await owner_socket(socket):
        await sign_out_socket(socket)
        return
    mode = socket.query_params.get("mode", "auto")
    if mode not in HOLD_MODES:
        await socket.close(1008, "Unknown hold mode")
        return
    browser: LiveBrowser = socket.app.state.browser
    machine = browser.machine or browser.find()
    if machine is None:
        await socket.close(SCREEN_ENDED, "The agent's browser is not running")
        return
    try:
        async with websockets.connect(
            machine.socket(f"/hold?mode={mode}"), open_timeout=15
        ) as upstream:
            if await upstream.recv() != "held":
                raise RuntimeError("the browser did not confirm the hold")
            await socket.send_text("held")
            logger.info("slate.browser.routes: the owner took over the browser")
            await first_done(upstream.wait_closed(), until_closed(socket))
    except (
        OSError,
        RuntimeError,
        websockets.ConnectionClosed,
        websockets.InvalidStatus,
        TimeoutError,
    ) as error:
        logger.warning("slate.browser.routes: the hold ended: %r", error)
    logger.info("slate.browser.routes: the owner handed the browser back")
    with suppress(RuntimeError, WebSocketDisconnect):
        await socket.close()
