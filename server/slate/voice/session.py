import asyncio
import hmac
import json
import logging
import os
import re
import time
from collections.abc import Callable, Coroutine
from contextlib import aclosing
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import uuid4

import numpy as np
import soxr
from fastapi import WebSocket, WebSocketDisconnect
from openai import APIError
from opuslib_next import Decoder, OpusError
from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from slate.access.events import EventBus, ObservableLatest
from slate.agent import create_agent, create_task_agent
from slate.device import (
    DeviceCommand,
    DeviceRejected,
    DeviceSDK,
    TextRequest,
    agent_context,
)
from slate.home import Homes, Place, live_zone, situation
from slate.plain_text import PlainStream, for_display, for_speech
from slate.screen.cards import frame_limit, verdict
from slate.screen.compose import compose, schedule_card, task_card
from slate.tasks import speech
from slate.tasks.judge import RunTrace, judge, shortfall
from slate.tasks.ledger import LedgerError, MootError
from slate.tasks.service import Delivery, Scope, Tasks, slot_owner
from slate.time_zone import device_time_zone
from slate.visuals.preview import PICTURES as PREVIEWS
from slate.voice.audio import SAMPLE_BYTES, SAMPLE_RATE
from slate.voice.client import (
    WARM_IDLE_SECONDS,
    keep_warm,
    speak_stream,
    speech_backends,
    transcribe_stream,
)
from slate.voice.live import BACKEND_CONTEXT, LiveCall, Progress
from slate.voice.reply import Sentences
from slate.voice.turn import Turn
from slate.weather import Forecast, Weather, WeatherError, glance, weather_card

logger = logging.getLogger("slate.voice.session")
SPOKEN_END = "\n---"
REPLY_FRAME_BYTES = SAMPLE_RATE * SAMPLE_BYTES // 50
REPLY_LEAD_SECONDS = 1.0
CALL_LEAD_SECONDS = 0.2
CALL_RATES = (16_000, 24_000)
OPUS_RATES = (8_000, 12_000, 16_000, 24_000, 48_000)
OPUS_MAX_MS = 120
OFFER_LIMIT = 20_000
RECEIPT_SECONDS = 5
HANGUP_SECONDS = 5
KEPT_REPORTS = 50
DEVICE_FRAME_LIMIT = 8000
KEEPALIVE_SECONDS = 30
LINK_KEEPALIVE_SECONDS = 5
TURN_ID = re.compile(r"[0-9A-Za-z-]{1,64}")
DELIVERY_ID = re.compile(r"[0-9A-Za-z-]{1,80}")
PLAYED_GRACE_SECONDS = 15
REPLACED_CLOSE_SECONDS = 5
TIME_ZONE_GLANCE_SECONDS = 60
GLANCE_SECONDS = 1800
GLANCE_REFRESH_SECONDS = 900
READ_TOOLS = (
    "web_search",
    "web_extract",
    "read_file",
    "search_files",
    "browser_navigate",
    "browser_snapshot",
    "browser_vision",
    "browser_get_images",
    "browser_console",
    "browser_scroll",
    "browser_back",
    "browser_wait",
    "vision_analyze",
    "session_search",
    "skills_list",
    "skill_view",
    "todo_list",
    "memory",
    "memory_search",
    "memory_read",
    "memory_save",
    "memory_forget",
    "run_python",
    "execute_device_code",
    "device_set_orb",
    "device_show_text",
    "device_get_status",
    "device_reset_orb",
    "report_outcome",
    "get_weather",
    "show_stock",
    "show_stocks",
    "show_score",
    "show_scores",
    "show_standings",
    "show_chart",
    "show_pixel_art",
    "show_picture",
    "delegate_task",
    "list_tasks",
)
VISUAL_CARDS = 2
VISUAL_LABELS = {
    "show_stocks": "Getting prices",
    "show_stock": "Getting prices",
    "show_scores": "Checking the scores",
    "show_score": "Checking the score",
    "show_standings": "Checking the table",
    "show_chart": "Drawing a chart",
    "show_pixel_art": "Drawing",
    "show_picture": "Finding a picture",
}
TOOL_LABELS = (
    *VISUAL_LABELS.items(),
    ("get_weather", "Checking the forecast"),
    ("web_search", "Searching the web"),
    ("web_extract", "Reading a webpage"),
    ("browser_navigate", "Opening a webpage"),
    ("browser_back", "Going back a page"),
    ("browser_snapshot", "Reading the page"),
    ("browser_vision", "Looking at the page"),
    ("browser_get_images", "Looking at the page"),
    ("browser_click", "Clicking on the page"),
    ("browser_type", "Typing on the page"),
    ("browser_press", "Pressing a key on the page"),
    ("browser_scroll", "Scrolling the page"),
    ("browser_wait", "Waiting for the page"),
    ("browser_vault", "Checking saved logins"),
    ("browser_", "Browsing a webpage"),
    ("vision_analyze", "Looking at the picture"),
    ("session_search", "Checking past chats"),
    ("memory", "Using my memory"),
    ("run_python", "Working it out"),
    ("execute_code", "Working it out"),
    ("execute_device_code", "Updating the screen"),
    ("device_get_status", "Checking the device"),
    ("device_", "Updating the screen"),
    ("terminal", "Running a command"),
    ("process", "Running a command"),
    ("start_background_task", "Starting it in the background"),
    ("schedule_task", "Scheduling it"),
    ("delegate_task", "Working on parts in parallel"),
    ("list_tasks", "Checking on your tasks"),
    ("report_outcome", "Checking it worked"),
    ("set_home_location", "Saving your home"),
    ("send_message", "Getting a message ready"),
    ("skill_view", "Reading my notes"),
    ("skills_list", "Reading my notes"),
    ("read_file", "Reading a file"),
    ("search_files", "Searching files"),
    ("write_file", "Writing a file"),
    ("patch", "Editing a file"),
    ("todo", "Planning the steps"),
    ("clarify", "Asking you a question"),
)
WORKING_LABEL = "Working on it"
TRIVIAL = ("", "ok", "okay", "done", "sure", "got it", "all set")
PROFILE = os.getenv("SLATE_PROFILE") == "1"


class Hello(BaseModel):
    model_config = ConfigDict(extra="ignore")
    type: Literal["hello"]
    rate: int = Field(default=16_000, ge=8_000, le=48_000)
    speaker_rate: int = Field(default=SAMPLE_RATE, ge=8_000, le=48_000)
    speaker_buffer_ms: int | None = Field(default=None, ge=40, le=60_000)
    codec: Literal["pcm", "opus"] = "pcm"
    profile: StrictBool = False
    keepalive: StrictBool = False
    mcu: str | None = Field(default=None, max_length=32)
    cards: int = Field(default=1, ge=1, le=99)

    @model_validator(mode="after")
    def opus_rate(self) -> "Hello":
        if self.codec == "opus" and self.rate not in OPUS_RATES:
            raise ValueError(f"Opus audio must use one of {OPUS_RATES} Hz")
        return self


def spoken_part(text: str, final: bool) -> tuple[str, bool]:
    before, marker, _ = text.partition(SPOKEN_END)
    if marker:
        return before, True
    if not final:
        for size in range(len(SPOKEN_END), 0, -1):
            if text.endswith(SPOKEN_END[:size]):
                return text[:-size], False
    return text, False


def reads_only(tool: str) -> bool:
    return tool.endswith(READ_TOOLS)


def tool_fields(tool: str) -> dict:
    name = tool.rsplit("__", 1)[-1].rsplit(".", 1)[-1]
    for prefix, label in TOOL_LABELS:
        if name.startswith(prefix) or name.endswith(prefix):
            return {"label": label}
    return {"label": WORKING_LABEL}


def unheld_kind(trace: RunTrace) -> str:
    outcome = shortfall(trace)
    if outcome is None:
        return "completed"
    logger.info(
        "Turn ended %s (%s): %s", outcome.display, outcome.reason, outcome.summary
    )
    return outcome.display


def pieces(text: str) -> list[str]:
    return Sentences().feed(PlainStream("speech").feed(text, final=True), final=True)


class VoiceSession:
    def __init__(
        self,
        socket: WebSocket,
        hello: Hello,
        tasks: Tasks | None = None,
        latest: dict[str | None, tuple[str, dict]] | None = None,
        device_id: str | None = None,
        homes: Homes | None = None,
        weather: Weather | None = None,
    ) -> None:
        self.socket = socket
        self.homes = homes
        self.weather = weather
        self.glanced: tuple[Place, float] | None = None
        self.latest = latest if latest is not None else {}
        self.tasks = tasks or Tasks.in_memory(create_task_agent)
        self.playouts: dict[str, asyncio.Future] = {}
        self.board = hello.mcu is not None
        self.visuals = hello.cards >= VISUAL_CARDS
        self.pictures = 0
        self.link_keepalive = hello.keepalive
        self.profile = hello.profile or PROFILE
        self.send_timing = hello.profile
        self.reports: dict[str, dict] = {}
        self.id = uuid4().hex
        self.device_id = device_id
        self.verifier: str | None = None
        self.agent = create_agent()
        self.rate = hello.rate
        self.speaker_rate = hello.speaker_rate
        held = (hello.speaker_buffer_ms or 0) * 0.75 / 1000
        self.reply_lead = min(REPLY_LEAD_SECONDS, held or REPLY_LEAD_SECONDS)
        self.call_lead = min(CALL_LEAD_SECONDS, held or CALL_LEAD_SECONDS)
        self.decoder = Decoder(hello.rate, 1) if hello.codec == "opus" else None
        self.resampler = (
            None
            if hello.rate == SAMPLE_RATE
            else soxr.ResampleStream(hello.rate, SAMPLE_RATE, 1, dtype="int16")
        )
        self.speaker = (
            None
            if hello.speaker_rate == SAMPLE_RATE
            else soxr.ResampleStream(SAMPLE_RATE, hello.speaker_rate, 1, dtype="int16")
        )
        self.closed = False
        self.close_done = asyncio.Event()
        self.send_lock = asyncio.Lock()
        self.spawned: set[asyncio.Task] = set()
        self.receipts: dict[str, asyncio.Future] = {}
        self.turn: Turn | None = None
        self.turn_task: asyncio.Task | None = None
        self.turn_lock = asyncio.Lock()
        self.call: LiveCall | None = None
        self.call_task: asyncio.Task | None = None
        self.hanging_up: LiveCall | None = None
        self.call_input: soxr.ResampleStream | None = None
        self.call_output: soxr.ResampleStream | None = None
        self.playhead = 0.0
        self.last_turn = time.monotonic()
        self.dismissed = False

    async def place(self) -> Place | None:
        if self.homes is None:
            return None
        try:
            return await self.homes(self.device_id)
        except Exception:
            logger.exception("Could not read the home of device %s", self.device_id)
            return None

    def speech_wanted(self) -> bool:
        return time.monotonic() - self.last_turn < WARM_IDLE_SECONDS

    def quiet_seconds(self) -> float:
        if self.turn is not None or self.call is not None:
            return 0.0
        return time.monotonic() - self.last_turn

    def spawn(self, work: Coroutine[Any, Any, None]) -> asyncio.Task:
        task = asyncio.create_task(work)
        self.spawned.add(task)
        task.add_done_callback(self.task_finished)
        return task

    def task_finished(self, task: asyncio.Task) -> None:
        self.spawned.discard(task)
        if not task.cancelled() and (error := task.exception()):
            logger.error("Session task failed", exc_info=error)

    async def serve(self) -> None:
        if self.closed:
            logger.info("Device %s was replaced before it started", self.id)
            return
        for name, backend in speech_backends().items():
            self.spawn(keep_warm(name, backend, self.speech_wanted))
        self.tasks.connect(self)
        if self.board:
            self.spawn(self.keep_glance())
        if self.link_keepalive:
            self.spawn(self.send_link_keepalives())
        try:
            while True:
                message = await self.socket.receive()
                if message["type"] == "websocket.disconnect":
                    logger.info("Device %s disconnected", self.id)
                    return
                if message.get("bytes") is not None:
                    await self.audio(message["bytes"])
                elif message.get("text") is not None:
                    await self.control(json.loads(message["text"]))
        except WebSocketDisconnect:
            logger.info("Device %s disconnected", self.id)
        finally:
            await self.close()

    async def audio(self, pcm: bytes) -> None:
        if self.decoder is not None:
            try:
                pcm = self.decoder.decode(pcm, self.rate * OPUS_MAX_MS // 1000)
            except OpusError as error:
                logger.warning(
                    "slate.voice.opus: dropped a %s-byte packet from device %s: %s",
                    len(pcm),
                    self.id,
                    error,
                )
                return
        call = self.call
        if call is not None:
            if call.session_id:
                return
            if len(pcm) % SAMPLE_BYTES:
                logger.warning("Dropped partial samples in live call %s", call.id)
                return
            if self.call_input is not None:
                pcm = self.call_input.resample_chunk(
                    np.frombuffer(pcm, dtype="<i2")
                ).tobytes()
            if pcm:
                call.push(pcm)
            return
        turn = self.turn
        if turn is None or not turn.receiving or turn.announcement:
            return
        if self.resampler is not None:
            if len(pcm) % SAMPLE_BYTES:
                await self.abort("Audio must contain complete 16-bit samples")
                return
            pcm = self.resampler.resample_chunk(
                np.frombuffer(pcm, dtype="<i2")
            ).tobytes()
            if not pcm:
                return
        try:
            turn.push(pcm)
        except ValueError as error:
            logger.warning("Rejected microphone audio for turn %s: %s", turn.id, error)
            await self.abort(str(error))

    async def control(self, message: dict) -> None:
        kind = message.get("type")
        if kind == "start":
            await self.start_turn(device_turn(message))
        elif kind == "end":
            await self.end_turn(device_turn(message))
        elif kind == "cancel":
            self.last_turn = time.monotonic()
            self.dismissed = self.turn is not None and self.turn.announcement
            await self.abort()
        elif kind == "live":
            await self.live(message.get("sdp"))
        elif kind == "hangup":
            await self.end_call()
        elif kind == "receipt":
            waiter = self.receipts.pop(str(message.get("request_id")), None)
            if waiter is None or waiter.done():
                logger.warning("Ignored unexpected device receipt %s", message)
            else:
                waiter.set_result(message)
        elif kind == "approve":
            await self.approve(message)
        elif kind == "played":
            self.played(message.get("delivery_id"))
        else:
            logger.warning("Ignored unknown device message type %r", kind)

    async def send(self, event: dict) -> None:
        if self.closed:
            return
        async with self.send_lock:
            await self.socket.send_text(
                json.dumps(event) if self.send_timing else fitted(event)
            )

    async def send_audio(self, pcm: bytes) -> None:
        if self.closed or not pcm:
            return
        async with self.send_lock:
            await self.socket.send_bytes(pcm)

    def for_speaker(self, pcm: bytes, last: bool = False) -> bytes:
        if self.speaker is None:
            return pcm
        out = self.speaker.resample_chunk(np.frombuffer(pcm, dtype="<i2"), last=last)
        if last:
            self.speaker.clear()
        return out.tobytes()

    async def start_turn(self, turn_id: str | None = None) -> None:
        self.last_turn = time.monotonic()
        async with self.turn_lock:
            if self.call is not None and self.call is not self.hanging_up:
                logger.warning("Device %s asked to talk during a live call", self.id)
                if turn_id:
                    await self.send(
                        {
                            "type": "cancelled",
                            "turn_id": turn_id,
                            "message": "A live call is still running",
                        }
                    )
                return
            if self.call is not None:
                logger.info("Device %s talked while its call hung up", self.id)
                await self.stop_call()
            await self._abort()
            turn = Turn(id=turn_id)
            self.turn = turn
            if self.resampler is not None:
                self.resampler.clear()
            if self.speaker is not None:
                self.speaker.clear()
            await self.send({"type": "turn", "turn_id": turn.id})
            self.turn_task = self.spawn(self.transcribe(turn))
            self.spawn(self.keep_alive(turn))

    async def keep_alive(self, turn: Turn) -> None:
        while True:
            await asyncio.sleep(KEEPALIVE_SECONDS)
            if self.closed or self.turn is not turn:
                return
            await self.publish(turn, "keepalive")

    async def send_link_keepalives(self) -> None:
        try:
            while not self.closed:
                await self.send({"type": "keepalive"})
                await asyncio.sleep(LINK_KEEPALIVE_SECONDS)
        except (WebSocketDisconnect, RuntimeError, OSError) as error:
            logger.info(
                "slate.voice.keepalive: stopped for device %s: %r", self.id, error
            )

    async def end_turn(self, turn_id: str | None = None) -> None:
        turn = self.turn
        if turn_id and (turn is None or turn.id != turn_id):
            logger.warning("Device %s ended turn %s, which is gone", self.id, turn_id)
            await self.send(
                {
                    "type": "cancelled",
                    "turn_id": turn_id,
                    "message": "This recording has ended",
                }
            )
            return
        if turn is None or turn.ending or turn.announcement:
            return
        turn.ending = True
        turn.timing.mark("end_requested")
        if self.resampler is not None:
            tail = self.resampler.resample_chunk(np.zeros(0, dtype="<i2"), last=True)
            if tail.size:
                turn.push(tail.tobytes())
        turn.finish()

    async def approve(self, message: dict) -> None:
        try:
            request_id = message["request_id"]
            run_id = message["run_id"]
            choice = message["choice"]
            if not all(isinstance(each, str) for each in (request_id, run_id, choice)):
                raise TypeError("Approvals name the run, the request and the choice")
            await self.tasks.decide(
                request_id, run_id, choice, "device", slot_owner(self.device_id)
            )
        except MootError as error:
            logger.warning("Approval %s was moot: %s", message.get("request_id"), error)
            await self.send(
                {
                    "type": "approval_moot",
                    "request_id": message.get("request_id"),
                    "message": str(error),
                }
            )
        except (LedgerError, KeyError, TypeError) as error:
            logger.warning("Approval rejected: %s", error)
            await self.send(
                {
                    "type": "error",
                    "turn_id": message.get("turn_id"),
                    "message": str(error),
                }
            )
        except Exception:
            logger.exception("Approval %s did not reach the agent", message)
            await self.send(
                {
                    "type": "error",
                    "turn_id": message.get("turn_id"),
                    "message": "The agent did not take the approval",
                }
            )

    async def keep_glance(self) -> None:
        await self.send_glance()
        while not self.closed:
            await asyncio.sleep(GLANCE_REFRESH_SECONDS)
            await self.send_glance(refresh=True)

    async def home_changed(self) -> None:
        if self.board:
            await self.send_glance()
        if self.call is not None:
            place = await self.place()
            self.call.resituate(
                situation(place, datetime.now(UTC), "live"), live_zone(place)
            )

    async def send_glance(self, refresh: bool = False) -> None:
        place = await self.place()
        if refresh and place is None:
            return
        zone = device_time_zone(place.time_zone if place else None)
        forecast = await self.home_weather(place)
        if forecast is None and self.still_glanced(place):
            return
        if forecast is None and zone is None:
            return
        frame = glance(
            forecast,
            zone,
            GLANCE_SECONDS if forecast is not None else TIME_ZONE_GLANCE_SECONDS,
        )
        if frame is None:
            return
        await self.send(frame)
        if forecast is not None and place is not None:
            self.glanced = (place, time.monotonic())
            logger.info(
                "Sent device %s its glance: %s, %s at home in %s",
                self.id,
                forecast.temp,
                forecast.text,
                place.city,
            )
        else:
            self.glanced = None
            logger.info("Sent device %s its time zone %s", self.id, zone)

    async def home_weather(self, place: Place | None) -> Forecast | None:
        if place is None or self.weather is None:
            return None
        try:
            return await self.weather.at_home(place)
        except WeatherError as error:
            logger.warning(
                "No glance weather for device %s at %s: %s", self.id, place.city, error
            )
            return None

    def still_glanced(self, place: Place | None) -> bool:
        if self.glanced is None or place is None:
            return False
        home, at = self.glanced
        return home == place and time.monotonic() - at < GLANCE_SECONDS

    async def clear(self, request_id: str) -> bool:
        if self.closed:
            return False
        try:
            await self.send({"type": "approval_cleared", "request_id": request_id})
        except (WebSocketDisconnect, RuntimeError, OSError) as error:
            logger.warning(
                "Could not clear approval %s on device %s: %r",
                request_id,
                self.id,
                error,
            )
            return False
        return not self.closed

    def played(self, delivery_id: object) -> None:
        if not isinstance(delivery_id, str) or not DELIVERY_ID.fullmatch(delivery_id):
            logger.warning("Ignored a played receipt without a delivery id")
            return
        logger.info("Device %s played %s", self.id, delivery_id)
        waiter = self.playouts.get(delivery_id)
        if waiter is not None and not waiter.done():
            waiter.set_result(True)
            return
        self.spawn(self.tasks.played(delivery_id))

    def turn_notices(
        self,
        turn: Turn,
        say: Callable[[str], Coroutine],
        ask: Callable[[str], Coroutine] | None = None,
    ):
        async def notice(kind: str, detail: dict) -> None:
            if self.turn is not turn:
                return
            if kind in ("accepted", "scheduled"):
                await self.show_card(turn, self.planned_card(turn, kind, detail))
                await say(detail["text"])
            elif kind == "weather":
                await self.show_card(
                    turn, weather_card(turn.screen_id, detail["forecasts"])
                )
            elif kind == "card":
                await self.show_visual(turn, turn.screen_id, detail)
            elif kind == "approval":
                approval = detail["approval"]
                await self.publish(
                    turn,
                    "approval",
                    run_id=approval.run_id,
                    request_id=approval.request_id,
                    command=approval.command,
                )
                await (ask or say)(speech.approval_question(approval))

        return notice

    def planned_card(self, turn: Turn, kind: str, detail: dict) -> dict | None:
        scope = self.tasks.scope(turn.scope)
        where = scope.place.time_zone if scope and scope.place else None
        if kind == "accepted":
            task = detail["task"]
            return task_card(
                turn.screen_id, task.id, task.title, task.created_at, where
            )
        job = detail["job"]
        return schedule_card(
            turn.screen_id,
            job.title,
            job.next_at,
            self.tasks.clock(),
            job.every_seconds,
            where,
        )

    async def show_card(self, turn: Turn, card: dict | None) -> None:
        if card is None or self.closed or self.turn is not turn:
            return
        turn.card = card
        await self.send(card)
        logger.info(
            "Sent device %s a %s card for %s", self.id, card["kind"], card["turn_id"]
        )

    async def show_visual(self, turn: Turn, turn_id: str, detail: dict) -> None:
        card = detail["card"]
        message = {
            "type": "card",
            "turn_id": turn_id,
            "kind": card["kind"],
            "ttl_s": card.get("ttl_s", 120),
            "data": dict(card["data"]),
        }
        chunks: list[dict] = []
        bitmap = detail.get("bitmap")
        if bitmap is not None:
            self.pictures += 1
            name = f"p{self.pictures}"
            message["data"]["bitmap"] = bitmap.meta(name)
            chunks = bitmap.chunks(name, turn_id)
        refused = [
            part
            for part in [*chunks, message]
            if verdict(part) != "show" or len(json.dumps(part)) > frame_limit(part)
        ]
        if refused:
            logger.error(
                "Turn %s built a %s card the board would refuse", turn.id, card["kind"]
            )
            return
        for chunk in chunks:
            if self.closed or self.turn is not turn:
                return
            await self.send(chunk)
        if bitmap is not None:
            PREVIEWS.keep(turn.id, bitmap.blob)
        await self.show_card(turn, message)

    async def show_screen(self, turn: Turn, answer: str) -> str:
        _, marker, block = answer.partition(SPOKEN_END)
        if not marker or turn.card is not None or turn.trace.sensitive:
            return answer
        shown = compose(turn.screen_id, block)
        if shown.card is not None:
            await self.show_card(turn, shown.card)
        elif shown.detail:
            turn.detail = shown.detail
            if self.board and turn.screen_id == turn.id:
                self.spawn(self.show_note(turn, shown.detail))
        if not shown.structured:
            return answer
        return "\n".join(filter(None, [answer.partition(SPOKEN_END)[0], shown.text]))

    async def show_note(self, turn: Turn, text: str) -> None:
        try:
            await self.device_sdk(turn).show_text(TextRequest(text=text))
        except (DeviceRejected, ValueError, RuntimeError, TimeoutError) as error:
            logger.warning(
                "Turn %s note waits for the final reply instead: %s", turn.id, error
            )

    async def publish(self, turn: Turn, event_type: str, /, **fields: Any) -> None:
        if self.closed or self.turn is not turn:
            return
        if turn.announcement:
            fields["announcement"] = True
        await self.send({"type": event_type, "turn_id": turn.id, **fields})

    def device_sdk(self, turn: Turn) -> DeviceSDK:
        async def execute(command: DeviceCommand) -> dict:
            waiter = asyncio.get_running_loop().create_future()
            self.receipts[command.request_id] = waiter
            try:
                await self.send({"type": "command", **command.model_dump()})
                async with asyncio.timeout(RECEIPT_SECONDS):
                    receipt = await waiter
            finally:
                self.receipts.pop(command.request_id, None)
            return receipt

        return DeviceSDK(
            turn.scope,
            turn.id,
            execute,
            lambda: not self.closed and self.turn is turn,
        )

    async def play(self, pcm: bytes, playing: Callable[[], bool]) -> None:
        clock = asyncio.get_running_loop().time
        for offset in range(0, len(pcm), REPLY_FRAME_BYTES):
            if self.closed or not playing():
                return
            chunk = pcm[offset : offset + REPLY_FRAME_BYTES]
            self.playhead = max(self.playhead, clock()) + len(chunk) / (
                SAMPLE_RATE * SAMPLE_BYTES
            )
            await self.send_audio(self.for_speaker(chunk))
            await asyncio.sleep(max(0, self.playhead - clock() - self.reply_lead))

    async def wait_for_playout(self) -> None:
        await asyncio.sleep(max(0, self.playhead - asyncio.get_running_loop().time()))

    async def voice(
        self,
        turn: Turn,
        queue: asyncio.Queue[str | None],
        tts_timing: list,
    ) -> None:
        audio: asyncio.Queue[bytes | None] = asyncio.Queue()

        async def synthesize() -> None:
            while (piece := await queue.get()) is not None:
                timing = {} if self.profile else None
                if timing is not None:
                    tts_timing.append(timing)
                turn.timing.mark("tts_requested")
                async with asyncio.timeout(180):
                    async with aclosing(speak_stream(piece, timings=timing)) as stream:
                        async for pcm in stream:
                            turn.timing.mark("tts_first_audio")
                            await audio.put(pcm)
                            turn.timing.mark("reply_first_enqueue")
            turn.timing.mark("tts_completed")
            await audio.put(None)

        async def playback() -> None:
            while (pcm := await audio.get()) is not None:
                await self.play(pcm, lambda: self.turn is turn)
            if self.turn is turn:
                await self.send_audio(self.for_speaker(b"", last=True))
            await self.wait_for_playout()
            turn.timing.mark("reply_playout_done")

        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(synthesize())
            tasks.create_task(playback())

    def settle(
        self, trace: RunTrace, answer: str, told: list[str]
    ) -> tuple[str, str, str]:
        prose = spoken_part(answer.lstrip(), final=True)[0].strip()
        outcome = judge(trace, status="completed", answer=prose)
        if outcome is not None and trace.sensitive:
            said = speech.turn_result(outcome)
            return said, " ".join([*told, said]), outcome.display
        missed = (trace.tried("start_background_task") and not trace.accepted) or (
            trace.tried("schedule_task") and not trace.scheduled
        )
        if missed and not told:
            said = "I couldn't save that task, so it has not started."
            return said, " ".join([said, answer.strip()]), "unsuccessful"
        if trace.accepted or trace.scheduled:
            extra = "" if prose.rstrip(".!").strip().lower() in TRIVIAL else prose
            shown = " ".join([*told, extra]).strip()
            return extra, shown, "completed"
        return prose, answer, unheld_kind(trace)

    async def respond(self, turn: Turn, text: str, tts_timing: list) -> tuple[str, str]:
        queue: asyncio.Queue[str | None] = asyncio.Queue()
        trace = turn.trace
        told: list[str] = []
        sentences = Sentences()
        speech_text = PlainStream("speech")
        streamed = ""
        spoken = ""
        speaking = True
        held = False
        shown: str | None = None
        preamble: str | None = None
        preambled = False

        async def tell(sentence: str, shown: list[str]) -> None:
            nonlocal held
            held = True
            await self.publish(
                turn,
                "reply",
                text=for_display(" ".join(shown), final=False),
                final=False,
            )
            turn.timing.mark("reply_text_published")
            for piece in pieces(sentence):
                await queue.put(piece)

        async def say(sentence: str) -> None:
            told.append(sentence)
            await tell(sentence, told)

        async def ask(sentence: str) -> None:
            await tell(sentence, [*told, sentence])

        async def stream(text: str, final: bool) -> int:
            nonlocal spoken, speaking
            if not speaking:
                return 0
            visible, ended = spoken_part(text.lstrip(), final)
            done = final or ended
            found = sentences.feed(
                speech_text.feed(visible[len(spoken) :], final=done), final=done
            )
            spoken = visible
            speaking = not ended
            for piece in found:
                await queue.put(piece)
            return len(found)

        def restart() -> None:
            nonlocal sentences, speech_text, streamed, spoken, speaking
            sentences = Sentences()
            speech_text = PlainStream("speech")
            streamed = ""
            spoken = ""
            speaking = True

        notice = self.turn_notices(turn, say, ask)

        async def say_preamble(sentence: str) -> None:
            await self.publish(turn, "reply", text=for_display(sentence), final=False)
            turn.timing.mark("reply_text_published")
            turn.timing.mark("preamble_spoken")
            for piece in pieces(sentence):
                await queue.put(piece)

        async def progress(event: dict) -> None:
            nonlocal streamed, held, shown, preamble, preambled
            if self.turn is not turn:
                return
            await self.tasks.observe(
                event,
                self.agent,
                trace,
                notice,
                None,
                turn.id,
                slot_owner(self.device_id),
            )
            kind = event["type"]
            if kind == "tool.started":
                tool = str(event.get("tool") or "tool")
                await self.publish(turn, "tool", tool=tool, **tool_fields(tool))
                if not reads_only(tool):
                    if not held:
                        logger.info(
                            "Turn %s holds its speech: %s may act", turn.id, tool
                        )
                    held = True
            if trace.decisions or trace.accepted or trace.scheduled:
                held = True
            if (
                kind == "message.interim"
                and not event.get("already_streamed")
                and not streamed.strip()
            ):
                interim = event.get("text")
                if isinstance(interim, str) and interim.strip() and not preambled:
                    preamble = interim.strip()
            elif kind == "tool.started" and preamble:
                if held:
                    logger.info("Turn %s held its preamble before %s", turn.id, tool)
                else:
                    logger.info("Turn %s says its preamble before %s", turn.id, tool)
                    await say_preamble(preamble)
                preamble = None
                preambled = True
            elif kind in ("message.delta", "reply.delta") and preamble:
                logger.info("Turn %s dropped its preamble; the answer is here", turn.id)
                preamble = None
            if kind in ("tool.started", "message.interim"):
                if streamed.strip() and not held:
                    await stream(streamed, final=True)
                    preambled = True
                    logger.info(
                        "Turn %s said %d characters before %s",
                        turn.id,
                        len(streamed),
                        kind,
                    )
                elif streamed.strip():
                    logger.info(
                        "Turn %s held %d characters before %s",
                        turn.id,
                        len(streamed),
                        kind,
                    )
                restart()
            elif kind in ("message.delta", "reply.delta") and not held:
                delta = event.get("delta")
                if not isinstance(delta, str) or not delta:
                    return
                streamed += delta
                if await stream(streamed, final=False) or shown is None:
                    shown = streamed
                    await self.publish(
                        turn,
                        "reply",
                        text=for_display(streamed, final=False),
                        final=False,
                    )
                    turn.timing.mark("reply_text_published")

        async def generate() -> tuple[str, str]:
            nonlocal streamed, shown
            try:
                turn.timing.mark("agent_requested")
                answer = await self.agent.run(
                    text,
                    progress,
                    device_context=agent_context(turn.scope),
                    place=place,
                )
                turn.timing.mark("agent_completed")
                if held:
                    said, display, kind = self.settle(trace, answer, told)
                    if display == answer and kind == "completed":
                        display = await self.show_screen(turn, answer)
                    if said:
                        await self.publish(
                            turn, "reply", text=for_display(display), final=False
                        )
                        turn.timing.mark("reply_text_published")
                        for piece in pieces(said):
                            await queue.put(piece)
                    return display, kind
                final = answer.strip()
                if not final.startswith(streamed.strip()):
                    logger.warning(
                        "Turn %s final answer differs from its streamed text; "
                        "speaking the final answer",
                        turn.id,
                    )
                    restart()
                streamed = final
                if (shown or "").strip() != streamed:
                    shown = streamed
                    await self.publish(
                        turn, "reply", text=for_display(streamed), final=False
                    )
                    turn.timing.mark("reply_text_published")
                await stream(streamed, final=True)
                return await self.show_screen(turn, answer), unheld_kind(trace)
            finally:
                await queue.put(None)

        place = await self.place()
        self.tasks.open_scope(
            turn.scope,
            Scope(
                kind="turn",
                trace=trace,
                notice=notice,
                turn_id=turn.id,
                device_id=self.device_id,
                place=place,
                screen=self.visuals,
            ),
        )
        try:
            async with asyncio.TaskGroup() as tasks:
                reply = tasks.create_task(generate())
                tasks.create_task(self.voice(turn, queue, tts_timing))
        finally:
            self.tasks.close_scope(turn.scope)
            await self.tasks.release(trace)
        return reply.result()

    async def transcribe(self, turn: Turn) -> None:
        text = ""
        stage = "transcription"
        stt_timing = {} if self.profile else None
        tts_timing = []
        try:
            logger.info("Transcription started for turn %s", turn.id)
            turn.timing.mark("stt_requested")
            async with asyncio.timeout(180):
                async with aclosing(
                    transcribe_stream(turn.chunks(), timings=stt_timing)
                ) as stream:
                    async for piece in stream:
                        turn.timing.mark("stt_first_text")
                        text += piece
                        await self.publish(
                            turn, "transcript", text=text.strip(), final=False
                        )
            turn.timing.mark("stt_completed")
            logger.info("Transcription finished for turn %s", turn.id)
            await self.publish(turn, "transcript", text=text.strip(), final=True)
            turn.timing.mark("transcript_published")
            if not text.strip():
                await self.publish(turn, "cancelled", message="Nothing was heard")
            else:
                stage = "assistant response"
                reply, kind = await self.respond(turn, text.strip(), tts_timing)
                logger.info("Speech played for turn %s", turn.id)
                timing = {
                    "server": turn.timing.snapshot(),
                    "agent": self.agent.timings,
                    "agent_runtime": self.agent.last_run.get("runtime"),
                    "agent_usage": self.agent.last_run.get("usage"),
                    "stt": stt_timing,
                    "tts": {"segments": tts_timing},
                }
                report = {"transcript": text.strip(), "reply": reply, "timing": timing}
                if turn.card is not None:
                    report["card"] = turn.card
                self.remember(turn.id, report)
                fields = {"timing": timing} if self.send_timing else {}
                if turn.detail:
                    fields["detail"] = turn.detail
                await self.publish(turn, "outcome", kind=kind)
                await self.publish(
                    turn, "reply", text=for_display(reply), final=True, **fields
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("%s failed for turn %s", stage, turn.id)
            await self.publish(turn, "outcome", kind="unsuccessful")
            await self.publish(
                turn,
                "error",
                stage=stage,
                message=f"{stage.capitalize()} failed. Try another recording.",
            )
        finally:
            turn.finish()
            if self.turn is turn:
                self.turn = None
            self.last_turn = time.monotonic()
            self.tasks.kick()

    async def live(self, offer: object) -> None:
        if offer is not None and (
            not isinstance(offer, str) or not 0 < len(offer) <= OFFER_LIMIT
        ):
            logger.warning("Device %s sent an invalid WebRTC offer", self.id)
            await self.send(
                {"type": "live", "state": "ended", "error": "Invalid WebRTC offer"}
            )
            return
        try:
            await self.start_call(offer)
        except APIError as error:
            logger.warning("OpenAI refused a call for device %s: %s", self.id, error)
            await self.send(
                {
                    "type": "live",
                    "state": "ended",
                    "error": "OpenAI couldn't start the call. Try again.",
                }
            )

    async def start_call(self, offer: str | None = None) -> LiveCall | None:
        self.last_turn = time.monotonic()
        async with self.turn_lock:
            if self.call is not None:
                logger.warning("Device %s asked for a live call during one", self.id)
                return None
            await self._abort()
            rate = self.rate if self.rate in CALL_RATES else SAMPLE_RATE
            voice: asyncio.Queue[bytes] = asyncio.Queue()
            place = await self.place()
            call = LiveCall(
                situation=situation(place, datetime.now(UTC), "live"),
                zone=live_zone(place),
                delegate=self.handoff,
                approve=self.live_approve,
                speak=voice.put_nowait,
                send=self.send,
                background=lambda: self.tasks.active_for(self.device_id),
                rate=rate,
            )
            if offer is not None:
                answer = await call.open(offer)
                await self.send(
                    {
                        "type": "live",
                        "state": "answer",
                        "call_id": call.id,
                        "sdp": answer,
                    }
                )
            self.call_input = (
                None
                if rate == self.rate
                else soxr.ResampleStream(self.rate, rate, 1, dtype="int16")
            )
            self.call_output = (
                None
                if rate == self.speaker_rate
                else soxr.ResampleStream(rate, self.speaker_rate, 1, dtype="int16")
            )
            self.call = call
            self.call_task = self.spawn(self.converse(call, voice))
        logger.info(
            "Live call %s started for device %s over %s at %s Hz",
            call.id,
            self.id,
            call.transport,
            rate,
        )
        return call

    async def end_call(self) -> None:
        call = self.call
        if call is None:
            return
        self.hanging_up = call
        call.hang_up()
        self.spawn(self.drop_call(call))

    async def stop_call(self) -> None:
        call, task = self.call, self.call_task
        if call is None:
            return
        call.hang_up()
        if task is not None:
            try:
                async with asyncio.timeout(HANGUP_SECONDS):
                    await asyncio.shield(task)
            except TimeoutError:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def drop_call(self, call: LiveCall) -> None:
        await asyncio.sleep(HANGUP_SECONDS)
        if self.call is call and self.call_task is not None:
            logger.warning(
                "GPT-Live did not close call %s within %ss; dropping it",
                call.id,
                HANGUP_SECONDS,
            )
            self.call_task.cancel()

    async def converse(self, call: LiveCall, voice: asyncio.Queue[bytes]) -> None:
        player = None if call.session_id else self.spawn(self.speak_call(call, voice))
        error = None
        try:
            await call.run()
        except asyncio.CancelledError:
            error = "The live call stopped responding."
            raise
        except Exception:
            logger.exception("Live call %s failed", call.id)
            error = "The live call failed. Try again."
        finally:
            if player is not None:
                player.cancel()
            if self.call is call:
                self.call = None
                self.call_task = None
                self.playhead = 0.0
            ended = {
                "type": "live",
                "state": "ended",
                "call_id": call.id,
                "seconds": round(call.seconds, 1),
            }
            if error:
                ended["error"] = error
            report = call.report()
            self.remember(call.id, report)
            if self.send_timing:
                ended["report"] = report
            await self.send(ended)
            logger.info("Live call %s ended after %.1fs", call.id, call.seconds)
            self.last_turn = time.monotonic()
            self.tasks.kick()

    async def speak_call(self, call: LiveCall, voice: asyncio.Queue[bytes]) -> None:
        clock = asyncio.get_running_loop().time
        frame = call.rate * SAMPLE_BYTES // 50
        while True:
            pcm = await voice.get()
            for offset in range(0, len(pcm), frame):
                if self.closed or self.call is not call:
                    return
                piece = pcm[offset : offset + frame]
                self.playhead = max(self.playhead, clock()) + len(piece) / (
                    call.rate * SAMPLE_BYTES
                )
                if self.call_output is not None:
                    piece = self.call_output.resample_chunk(
                        np.frombuffer(piece, dtype="<i2")
                    ).tobytes()
                await self.send_audio(piece)
                await asyncio.sleep(max(0, self.playhead - clock() - self.call_lead))

    def remember(self, key: str, report: dict) -> None:
        self.reports[key] = report
        if "transcript" in report:
            self.latest[self.device_id] = (key, report)
        while len(self.reports) > KEPT_REPORTS:
            self.reports.pop(next(iter(self.reports)))

    async def live_approve(self, run_id: str, request_id: str, choice: str) -> None:
        await self.tasks.decide(
            request_id, run_id, choice, "live call", slot_owner(self.device_id)
        )

    async def handoff(self, request: str, progress: Progress) -> tuple[str, dict]:
        turn = Turn()
        turn.finish()
        if self.call is not None:
            turn.screen_id = self.call.id
        self.turn = turn
        trace = turn.trace
        told: list[str] = []

        async def say(sentence: str) -> None:
            told.append(sentence)
            if (call := self.call) is not None:
                call.say(sentence)

        spoken_notice = self.turn_notices(turn, say)

        async def notice(kind: str, detail: dict) -> None:
            if kind != "approval":
                await spoken_notice(kind, detail)
                return
            approval = detail["approval"]
            await self.publish(
                turn,
                "approval",
                run_id=approval.run_id,
                request_id=approval.request_id,
                command=approval.command,
            )

        async def relay(event: dict) -> None:
            if self.turn is turn:
                await self.tasks.observe(
                    event,
                    self.agent,
                    trace,
                    notice,
                    None,
                    turn.id,
                    slot_owner(self.device_id),
                )
                if event["type"] == "tool.started":
                    tool = str(event.get("tool") or "tool")
                    await self.publish(turn, "tool", tool=tool, **tool_fields(tool))
            await progress(event)

        place = await self.place()
        self.tasks.open_scope(
            turn.scope,
            Scope(
                kind="turn",
                trace=trace,
                notice=notice,
                turn_id=turn.id,
                device_id=self.device_id,
                place=place,
                screen=self.visuals,
            ),
        )
        try:
            await self.publish(turn, "tool", tool="slate agent")
            reply = await self.agent.run(
                request,
                relay,
                device_context=agent_context(turn.scope),
                place=place,
            )
            await self.show_screen(turn, reply)
        finally:
            self.tasks.close_scope(turn.scope)
            await self.tasks.release(trace)
            if self.turn is turn:
                self.turn = None
        details = {
            "usage": self.agent.last_run.get("usage"),
            "agent": self.agent.timings,
            "runtime": self.agent.last_run.get("runtime"),
        }
        said, _, _ = self.settle(trace, reply, told)
        if not said and told:
            said = "Done."
        if turn.card is not None:
            self.remember(
                turn.id,
                {
                    "transcript": request.removeprefix(BACKEND_CONTEXT).strip(),
                    "reply": for_display(said),
                    "card": turn.card,
                },
            )
        return for_speech(said), details

    async def deliver(self, item: Delivery) -> str:
        async with self.turn_lock:
            if self.closed:
                return "closed"
            if self.call is not None and item.approval is not None:
                self.call.say(item.text)
                return "said in call"
            if self.turn is not None or self.call is not None:
                return "busy"
            turn = Turn(announcement=True)
            turn.finish()
            self.turn = turn
            self.dismissed = False
            work = self.turn_task = self.spawn(self.announce(turn, item))
        await asyncio.wait({work})
        if work.cancelled():
            return "dismissed" if self.dismissed else "cancelled"
        if work.exception() is not None:
            return "failed"
        return work.result()

    async def announce(self, turn: Turn, item: Delivery) -> str:
        waiter = asyncio.get_running_loop().create_future()
        self.playouts[item.delivery_id] = waiter
        queue: asyncio.Queue[str | None] = asyncio.Queue()
        try:
            marks = {"delivery_id": item.delivery_id}
            if item.replay:
                marks["replay"] = True
            await self.publish(
                turn,
                "reply",
                text=for_display(item.screen, final=False),
                final=False,
                **marks,
            )
            if item.approval is not None:
                await self.publish(turn, "approval", **item.approval)
            for piece in pieces(item.text):
                await queue.put(piece)
            await queue.put(None)
            await self.voice(turn, queue, [])
            if item.kind is not None:
                await self.publish(turn, "outcome", kind=item.kind, **marks)
            await self.publish(
                turn,
                "reply",
                text=for_display(item.screen),
                final=True,
                **marks,
            )
            if self.turn is not turn:
                return "cancelled"
            wait = PLAYED_GRACE_SECONDS + max(
                0, self.playhead - asyncio.get_running_loop().time()
            )
            try:
                async with asyncio.timeout(wait):
                    await waiter
            except TimeoutError:
                logger.warning(
                    "Device %s sent no played receipt for %s within %.0f s",
                    self.id,
                    item.delivery_id,
                    wait,
                )
                return "unconfirmed"
            return "played"
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "Delivery %s failed for device %s", item.delivery_id, self.id
            )
            await self.publish(
                turn, "error", message="Slate could not read out a task result"
            )
            return "failed"
        finally:
            if self.playouts.get(item.delivery_id) is waiter:
                del self.playouts[item.delivery_id]
            if self.turn is turn:
                self.turn = None
                self.turn_task = None

    async def abort(self, message: str | None = None) -> None:
        async with self.turn_lock:
            await self._abort(message)

    async def _abort(self, message: str | None = None) -> None:
        turn = self.turn
        task = self.turn_task
        self.turn = None
        self.turn_task = None
        self.playhead = 0.0
        if turn is None:
            return
        turn.finish()
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await self.send(
            {
                "type": "cancelled",
                "turn_id": turn.id,
                **({"message": message} if message else {}),
            }
        )

    async def close(self) -> None:
        if self.closed:
            await self.close_done.wait()
            return
        self.closed = True
        self.tasks.disconnect(self)
        if self.turn:
            self.turn.finish()
            self.turn = None
        for waiter in self.playouts.values():
            waiter.cancel()
        for waiter in self.receipts.values():
            waiter.cancel()
        tasks = [task for task in self.spawned if task is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        try:
            try:
                await asyncio.gather(*tasks, return_exceptions=True)
            finally:
                await self.agent.close()
        finally:
            self.close_done.set()
            events = getattr(self.latest, "events", None)
            if events is not None and self.device_id is not None:
                events.publish(
                    {"type": "device", "device_id": self.device_id, "online": False}
                )


def device_turn(message: dict) -> str | None:
    turn_id = message.get("turn_id")
    if isinstance(turn_id, str) and TURN_ID.fullmatch(turn_id):
        return turn_id
    return None


def fitted(event: dict) -> str:
    data = json.dumps(event)
    if len(data) > DEVICE_FRAME_LIMIT and "timing" in event:
        event = {key: value for key, value in event.items() if key != "timing"}
        data = json.dumps(event)
    while len(data) > DEVICE_FRAME_LIMIT and event.get("text"):
        text = event["text"]
        keep = max(0, len(text) * DEVICE_FRAME_LIMIT // len(data) - 1)
        event = {**event, "text": text[:keep]}
        data = json.dumps(event)
    return data


class VoiceSessions:
    def __init__(
        self,
        tasks: Tasks | None = None,
        events: EventBus | None = None,
        homes: Homes | None = None,
        weather: Weather | None = None,
    ) -> None:
        self.latest: dict[str | None, tuple[str, dict]] = ObservableLatest(events)
        self.sessions: dict[str | None, VoiceSession] = {}
        self.locks: dict[str | None, asyncio.Lock] = {}
        self.closing: set[asyncio.Task] = set()
        self.tasks = tasks or Tasks.in_memory(create_task_agent)
        self.homes = homes
        self.weather = weather

    def session(self, device_id: str | None) -> VoiceSession | None:
        session = self.sessions.get(device_id)
        if session is None or session.closed:
            return None
        return session

    def open(self) -> list[VoiceSession]:
        for device_id, session in list(self.sessions.items()):
            if session.closed:
                del self.sessions[device_id]
        return list(self.sessions.values())

    def newest(self) -> VoiceSession | None:
        found = self.open()
        return found[-1] if found else None

    def by_scope(self, scope: str) -> VoiceSession | None:
        found = None
        for session in self.open():
            turn = session.turn
            if turn is not None and hmac.compare_digest(
                turn.scope.encode(), scope.encode()
            ):
                found = session
        return found

    async def connect(
        self, socket: WebSocket, hello: Hello, device_id: str | None = None
    ) -> VoiceSession:
        lock = self.locks.setdefault(device_id, asyncio.Lock())
        async with lock:
            previous = self.sessions.pop(device_id, None)
            session = VoiceSession(
                socket,
                hello,
                self.tasks,
                self.latest,
                device_id,
                self.homes,
                self.weather,
            )
            self.sessions[device_id] = session
            if previous is not None and not previous.closed:
                logger.warning("Device %s replaced by a new connection", previous.id)
                await previous.close()
                await self.close_socket(previous)
            return session

    async def close_socket(self, previous: VoiceSession) -> None:
        closing = asyncio.create_task(
            previous.socket.close(4000, "Replaced by a new connection")
        )
        self.closing.add(closing)
        closing.add_done_callback(self.socket_closed)
        done, _ = await asyncio.wait({closing}, timeout=REPLACED_CLOSE_SECONDS)
        if not done:
            logger.warning(
                "Device %s socket did not close within %ss; the new connection "
                "goes ahead",
                previous.id,
                REPLACED_CLOSE_SECONDS,
            )

    def socket_closed(self, closing: asyncio.Task) -> None:
        self.closing.discard(closing)
        if closing.cancelled():
            return
        error = closing.exception()
        if isinstance(error, (WebSocketDisconnect, RuntimeError)):
            logger.info("Replaced device socket was already gone: %r", error)
        elif error is not None:
            logger.error("Replaced device socket failed to close", exc_info=error)

    async def close(self) -> None:
        for session in list(self.sessions.values()):
            await session.close()
        if self.closing:
            await asyncio.wait(self.closing, timeout=REPLACED_CLOSE_SECONDS)
