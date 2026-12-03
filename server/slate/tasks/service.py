import asyncio
import logging
import re
import time
import zoneinfo
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal, Protocol
from uuid import uuid4

from slate import stopping
from slate.access.events import EventBus
from slate.home import Homes, Place
from slate.tasks import speech
from slate.tasks.answers import Verdict
from slate.tasks.judge import RunTrace, clipped, judge
from slate.tasks.ledger import MOOT_WHY, Ledger, LedgerError, MootError, digest
from slate.tasks.records import (
    REQUEST_LIMIT,
    TITLE_LIMIT,
    UNVERIFIED_REASONS,
    Approval,
    ApprovalAnswer,
    Job,
    Outcome,
    Task,
    TurnRecord,
)
from slate.tasks.store import MemoryStore, Store
from slate.time_zone import default_zone
from slate.visuals.preview import SCREEN_KINDS, screen_png
from slate.visuals.saved_screens import SavedScreens, valid_id
from slate.weather import Forecast, weather_card

logger = logging.getLogger("slate.tasks")
GATED_TOOL = re.compile(r"<([\w.-]+)>")
TICK_SECONDS = 1.0
ON_DEVICE = ("device", "live call")
RETRY_SECONDS = 30.0
CONNECTION_TRIES = 1
QUIET_SECONDS = 10.0
LONGEST_QUIET_SECONDS = 120.0
HEARTBEAT_SECONDS = 5.0
RECOVER_SECONDS = 15.0
TOUCH_SECONDS = 6 * 3600.0
WRITE_RETRY_SECONDS = 30.0
APPROVE_SECONDS = 10.0
NOTES_KEPT = 5
CHANGED_SECONDS = 30.0
ANSWER_SECONDS = 30.0
VIA = {"device": "button", "voice": "voice", "web": "web"}
SESSIONS_KEPT = 200
RECENT_KEPT = 5
SPOKEN_END = "\n---"
Notice = Callable[[str, dict], Awaitable[None]]
TASK_INSTRUCTIONS = (
    "You are Slate's background worker. Nobody is listening while you work, so "
    "never ask questions; do the task below completely with your tools. When you "
    "are done, call the slate-device report_outcome tool exactly once with the "
    "scope below, status finished or failed, a summary of one or two plain "
    "sentences that Slate reads aloud, and evidence: a short exact quote copied "
    "from a tool result that shows the result, such as a message receipt or a "
    "value you read back. Slate checks that quote against your tool results and "
    "tells the user the task is unconfirmed if it does not match. Read-only work "
    "that needed no tool may leave evidence empty. If you could not "
    "finish, report failed and say why in the summary. When the task has "
    "several independent read-only lookups, run them at once with one "
    "delegate_task call, one goal per lookup with everything it needs, never in "
    "the background, then combine the results. Name every part that failed or "
    "could not be reached in the summary and never present partial results as "
    "complete. Keep the summary under 500 characters. Then end with the same "
    "summary as your final answer. Write plain sentences with no markdown, links "
    "or web addresses."
)
READ_ONLY = (
    "This task is read-only: do not send messages, spend money, book, post or "
    "change anything outside Slate. Slate refuses anything that sends a message, "
    "buys or pays, so research with web search, web pages you open, and reading."
)
MAY_ACT = (
    "Sending messages, buying and paying stop for the user's approval on their "
    "own and wait for it; if an approval is declined, report failed."
)


class Agent(Protocol):
    run_id: str | None

    async def run(self, message: str, progress: Any = None, **kwargs: Any) -> str: ...

    async def approve(self, run_id: str, request_id: str, choice: str) -> None: ...

    async def close(self) -> None: ...


class Listener(Protocol):
    closed: bool

    async def deliver(self, item: "Delivery") -> str: ...

    async def clear(self, request_id: str) -> bool: ...

    def background(self, running: int) -> None: ...

    def quiet_seconds(self) -> float: ...


@dataclass
class Delivery:
    delivery_id: str
    text: str
    screen: str
    kind: str | None
    task_id: str | None = None
    replay: bool = False
    approval: dict | None = None

    @property
    def key(self) -> str:
        if self.approval is not None:
            return "a" + self.approval["request_id"]
        return self.task_id or self.delivery_id


@dataclass
class Scope:
    kind: Literal["turn", "task"]
    trace: RunTrace
    notice: Notice | None = None
    turn_id: str | None = None
    task_id: str | None = None
    device_id: str | None = None
    session_id: str | None = None
    place: Place | None = None
    weather: list[Forecast] = field(default_factory=list)
    screen: bool = False
    visuals: list[dict] = field(default_factory=list)


@dataclass
class Live:
    agent: Agent
    trace: RunTrace
    notice: Notice | None
    task_id: str | None


@dataclass
class Activity:
    started_at: float
    step_at: float
    step: str = ""
    in_flight: int = 0
    tools_run: int = 0
    subagents_started: int = 0
    subagents_finished: int = 0
    subagents_failed: int = 0

    def saw(self, event: dict, at: float) -> None:
        kind = event.get("type")
        if kind == "tool.started":
            self.step = str(event.get("tool") or "tool")
            self.step_at = at
            self.in_flight += 1
        elif kind == "tool.completed":
            self.in_flight = max(0, self.in_flight - 1)
            self.tools_run += 1
            self.step_at = at
        elif kind == "subagent.start":
            self.subagents_started += 1
        elif kind == "subagent.complete":
            self.subagents_finished += 1
            if event.get("status") != "completed":
                self.subagents_failed += 1


@dataclass
class Connection:
    listener: Listener
    tries: dict[str, int] = field(default_factory=dict)
    talked_over: dict[str, int] = field(default_factory=dict)
    waking: asyncio.TimerHandle | None = None

    def held(self, item: "Delivery") -> float:
        times = self.talked_over.get(item.key, 0)
        if not times:
            return 0.0
        if item.approval is not None and getattr(self.listener, "call", None):
            return 0.0
        needed = min(QUIET_SECONDS * 2 ** (times - 1), LONGEST_QUIET_SECONDS)
        return max(0.0, needed - self.listener.quiet_seconds())

    def rest(self) -> None:
        if self.waking is not None:
            self.waking.cancel()
            self.waking = None


@dataclass
class Asked:
    request_id: str
    at: float
    changed: bool = False
    restated: bool = False
    unclear: int = 0
    turns: int = 0


def gated_tool(event: dict) -> str | None:
    match = GATED_TOOL.match(str(event.get("command") or ""))
    return match.group(1) if match else None


def described(event: dict) -> str:
    command = str(event.get("command") or "")
    description = str(event.get("description") or "")
    if description and (not command or command.startswith("<")):
        return description
    return command or description or "Tool permission requested"


def owner(delivery_id: str) -> str | None:
    if not delivery_id.startswith("d"):
        return None
    return delivery_id[1:].partition("-")[0] or None


def spoken(answer: str) -> str:
    return answer.partition(SPOKEN_END)[0].strip()


def carried(trace: RunTrace, answer: str, status: str, error: str) -> Outcome:
    prose = spoken(answer)
    outcome = judge(trace, status=status, answer=prose, error=error)
    if outcome is not None and (
        outcome.kind != "finished"
        or status != "completed"
        or trace.sensitive
        or not prose
    ):
        return outcome
    return Outcome(kind="finished", summary=clipped(prose))


def short_title(request: str) -> str:
    text = " ".join(request.split()).rstrip(".!?")
    if len(text) <= TITLE_LIMIT:
        return text
    return text[: TITLE_LIMIT - 3].rsplit(" ", 1)[0] + "..."


def when_text(at: float, now: float, zone: str | None = None) -> str:
    seconds = max(0, at - now)
    if seconds <= 90:
        return f"in about {round(seconds)} seconds"
    if seconds < 90 * 60:
        return f"in about {round(seconds / 60)} minutes"
    if zone is None:
        return "at " + datetime.fromtimestamp(at, UTC).strftime("%H:%M UTC on %b %d")
    local = datetime.fromtimestamp(at, zoneinfo.ZoneInfo(zone))
    hour = local.hour % 12 or 12
    clock = f"{hour}:{local:%M} {'AM' if local.hour < 12 else 'PM'}"
    today = datetime.fromtimestamp(now, zoneinfo.ZoneInfo(zone)).date()
    days = (local.date() - today).days
    if days == 0:
        return f"at {clock} today"
    if days == 1:
        return f"at {clock} tomorrow"
    return f"at {clock} on {local:%A}, {local:%B} {local.day}"


class Tasks:
    def __init__(
        self,
        ledger: Ledger,
        agent_factory: Callable[[], Agent],
        *,
        clock: Callable[[], float] = time.time,
        homes: Homes | None = None,
        events: EventBus | None = None,
        screens: SavedScreens | None = None,
    ) -> None:
        self.ledger = ledger
        self.events = events
        self.agent_factory = agent_factory
        self.clock = clock
        self.homes = homes
        self.screens = screens if screens is not None else SavedScreens.from_environment()
        self.scopes: dict[str, Scope] = {}
        self.live: dict[str, Live] = {}
        self.activity: dict[str, Activity] = {}
        self.running: dict[str, asyncio.Task] = {}
        self.loops: list[asyncio.Task] = []
        self.wake = asyncio.Event()
        self.connection: Connection | None = None
        self.started = False
        self.notes: list[Delivery] = []
        self.clears: list[str] = []
        self.clearing = asyncio.Lock()
        self.recovered_at = float("-inf")
        self.touched_at = float("-inf")
        self.asked: Asked | None = None
        self.offering: str | None = None
        self.offers: dict[str, int] = {}
        self.withdrawn_at = float("-inf")
        self.sessions: dict[str, tuple[str | None, str | None]] = {}

    @classmethod
    def in_memory(cls, agent_factory: Callable[[], Agent]) -> "Tasks":
        return cls(
            Ledger(MemoryStore()),
            agent_factory,
            screens=SavedScreens.in_memory(),
        )

    @classmethod
    def from_store(
        cls,
        store: Store,
        agent_factory: Callable[[], Agent],
        homes: Homes | None = None,
        audits: Store | None = None,
        events: EventBus | None = None,
        screens: SavedScreens | None = None,
    ) -> "Tasks":
        return cls(
            Ledger(store, audits=audits),
            agent_factory,
            homes=homes,
            events=events,
            screens=screens,
        )

    async def home(self) -> Place | None:
        if self.homes is None:
            return None
        listener = self.connection.listener if self.connection else None
        try:
            return await self.homes(getattr(listener, "device_id", None))
        except Exception:
            logger.exception("slate.tasks: could not read the Slate's home")
            return None

    @property
    def active(self) -> int:
        return len(self.running)

    async def start(self) -> None:
        if self.started:
            return
        self.started = True
        await self.tick()
        self.loops = [
            asyncio.create_task(self.schedule_loop()),
            asyncio.create_task(self.delivery_loop()),
            asyncio.create_task(self.lease_loop()),
        ]
        logger.info("slate.tasks: started on boot %s", self.ledger.boot)
        self.kick()

    async def recover(self) -> None:
        alive = await self.ledger.live_boots() | {self.ledger.boot}
        for approval in await self.ledger.open_approvals():
            if approval.boot not in alive:
                by = "restart" if approval.state == "pending" else "restart mid-answer"
                await self.cancel_approval(
                    approval.request_id, by, start=("pending", "deciding")
                )
        for task in await self.ledger.recover():
            self.launch(task)
        for record in await self.ledger.turns():
            if record.state == "running" and record.boot not in alive:
                await self.report_turn(record, "Slate restarted")
        for task in await self.ledger.unfinished():
            if task.boot != self.ledger.boot or task.id in self.running:
                continue
            if task.read_only or task.state == "accepted":
                self.launch(task)
            else:
                logger.error(
                    "slate.tasks: the worker for %s stopped mid-run; it may have "
                    "acted, so it is reported interrupted and not rerun",
                    task.id,
                )
                await self.ledger.abandon(task.id, "Its worker stopped")
        self.kick()

    async def report_turn(self, record: TurnRecord, cause: str) -> Task | None:
        outcome = speech.interrupted_turn(record, cause)
        try:
            task = await self.ledger.accept(
                title=record.title,
                request=record.request,
                read_only=False,
                turn_id=record.turn_id,
                key=f"turn-report:{record.id}",
            )
            await self.save_outcome(task.id, outcome)
        except Exception:
            logger.exception("slate.tasks: could not report turn %s", record.id)
            return None
        await self.ledger.note_turn(record.id, state="reported", task_id=task.id)
        await self.link_turn_screen(record.id, task.id)
        logger.warning(
            "slate.tasks: turn %s was cut off (%s); %s reports it: %s",
            record.id,
            cause,
            task.id,
            outcome.reason,
        )
        self.kick()
        return task

    async def tick(self) -> None:
        now = self.clock()
        await self.ledger.heartbeat()
        if now - self.recovered_at >= RECOVER_SECONDS:
            await self.recover()
            self.recovered_at = now
        if now - self.touched_at >= TOUCH_SECONDS:
            count = await self.ledger.touch()
            self.touched_at = now
            logger.info("slate.tasks: kept %d ledger records from expiring", count)

    async def lease_loop(self) -> None:
        while True:
            await asyncio.sleep(HEARTBEAT_SECONDS)
            try:
                await self.tick()
            except Exception:
                logger.exception(
                    "slate.tasks: lease tick failed; last touch %.0f s ago",
                    self.clock() - self.touched_at,
                )

    async def close(self) -> None:
        if self.connection is not None:
            self.connection.rest()
        work = [*self.loops, *self.running.values()]
        for task in work:
            task.cancel()
        await asyncio.gather(*work, return_exceptions=True)
        self.loops.clear()
        self.running.clear()

    def kick(self) -> None:
        self.wake.set()

    def approvals_changed(self) -> None:
        if self.events is not None:
            self.events.publish({"type": "approvals"})

    def tasks_changed(self) -> None:
        if self.events is not None:
            self.events.publish({"type": "tasks"})

    def connect(self, listener: Listener) -> None:
        if self.connection is not None:
            self.connection.rest()
        self.connection = Connection(listener)
        logger.info("slate.tasks: a device connected; replaying unspoken results")
        self.tally()
        self.kick()

    def tally(self) -> None:
        connection = self.connection
        if connection is not None and not connection.listener.closed:
            connection.listener.background(self.active)

    def disconnect(self, listener: Listener) -> None:
        if self.connection is not None and self.connection.listener is listener:
            self.connection.rest()
            self.connection = None

    def open_scope(self, scope: str, entry: Scope) -> None:
        self.scopes[scope] = entry

    def close_scope(self, scope: str) -> None:
        self.scopes.pop(scope, None)

    def scope(self, token: str) -> Scope | None:
        return self.scopes.get(token)

    async def accept(
        self, token: str, title: str, request: str, read_only: bool
    ) -> Task:
        entry = self.require_turn(token)
        if entry.task_id is not None:
            logger.warning(
                "slate.tasks: turn %s already moved to the background as %s; "
                "refused a second task %r",
                entry.turn_id,
                entry.task_id,
                title[:80],
            )
            raise LedgerError(
                "This request already moved to the background and this run is that "
                "task, so do the work here and finish with the full answer. Slate "
                "announces it when you are done."
            )
        task = await self.ledger.accept(
            title=title,
            request=request,
            read_only=read_only,
            turn_id=entry.turn_id,
            key=f"{token}:{title}:{request}",
        )
        if task.id in entry.trace.accepted:
            return task
        entry.trace.accepted.append(task.id)
        self.launch(task)
        if entry.notice is not None:
            await entry.notice(
                "accepted", {"task": task, "text": speech.acceptance(task)}
            )
        return task

    async def schedule(
        self,
        token: str,
        title: str,
        request: str,
        read_only: bool,
        at: float,
        every_seconds: int | None,
    ) -> Job:
        entry = self.require_turn(token)
        if at < self.clock() - 60:
            raise LedgerError("That time has already passed")
        job = await self.ledger.schedule(
            title=title,
            request=request,
            read_only=read_only,
            at=at,
            every_seconds=every_seconds,
            key=f"{token}:{title}:{request}:{int(at)}:{every_seconds}",
        )
        if job.id in entry.trace.scheduled:
            return job
        entry.trace.scheduled.append(job.id)
        self.kick()
        if entry.notice is not None:
            zone = entry.place.time_zone if entry.place else default_zone()
            when = when_text(job.next_at, self.clock(), zone)
            text = speech.scheduled(job.title, when)
            await entry.notice("scheduled", {"job": job, "text": text})
        return job

    def report(self, token: str, status: str, summary: str, evidence: str) -> None:
        entry = self.scopes.get(token)
        if entry is None:
            raise LedgerError("This turn or task has ended")
        entry.trace.claim(status, summary, evidence)

    async def save_card_screen(
        self,
        card: dict,
        blob: bytes | None = None,
        *,
        task_id: str | None = None,
        record_id: str | None = None,
    ) -> bool:
        if card.get("kind") not in SCREEN_KINDS:
            return False
        targets = [item for item in (record_id, task_id) if item and valid_id(item)]
        if not targets:
            return False
        png = await asyncio.to_thread(screen_png, card, blob)
        if png is None:
            return False
        saved_any = False
        for target in targets:
            if await asyncio.to_thread(self.screens.save, target, png):
                saved_any = True
        if not saved_any:
            return False
        if task_id and valid_id(task_id):
            try:
                await self.ledger.mark_screen(task_id)
            except Exception:
                logger.warning(
                    "slate.tasks: could not mark screen on task %s", task_id
                )
        if record_id and valid_id(record_id):
            try:
                await self.ledger.note_turn(record_id, has_screen=True)
            except Exception:
                logger.warning(
                    "slate.tasks: could not mark screen on turn %s", record_id
                )
        return True

    async def link_turn_screen(
        self, record_id: str | None, task_id: str | None
    ) -> bool:
        if not record_id or not task_id:
            return False
        if self.screens.has(task_id):
            try:
                await self.ledger.mark_screen(task_id)
            except Exception:
                logger.warning(
                    "slate.tasks: could not mark screen on task %s", task_id
                )
            return True
        if not self.screens.has(record_id):
            return False
        copied = await asyncio.to_thread(self.screens.copy, record_id, task_id)
        if not copied:
            return False
        try:
            await self.ledger.mark_screen(task_id)
        except Exception:
            logger.warning("slate.tasks: could not mark screen on task %s", task_id)
        return True

    async def screen_for_task(self, task_id: str) -> bytes | None:
        if not valid_id(task_id):
            return None
        png = await asyncio.to_thread(self.screens.load, task_id)
        if png is not None:
            return png
        for record in await self.ledger.turns():
            if record.task_id == task_id:
                png = await asyncio.to_thread(self.screens.load, record.id)
                if png is not None:
                    return png
        return None

    async def weather(self, token: str, forecast: Forecast) -> None:
        entry = self.scopes.get(token)
        if entry is None:
            raise LedgerError("This turn or task has ended")
        entry.weather.append(forecast)
        card = weather_card(
            entry.turn_id or entry.task_id or "weather", list(entry.weather)
        )
        if card is not None:
            record_id = f"r{token}" if entry.kind == "turn" else None
            await self.save_card_screen(
                card, task_id=entry.task_id, record_id=record_id
            )
        if entry.notice is not None and entry.kind == "turn":
            await entry.notice("weather", {"forecasts": list(entry.weather)})

    async def visual(self, token: str, card: dict, bitmap: object | None) -> bool:
        entry = self.scopes.get(token)
        if entry is None:
            raise LedgerError("This turn or task has ended")
        entry.visuals.append(card)
        blob = getattr(bitmap, "blob", None) if bitmap is not None else None
        record_id = f"r{token}" if entry.kind == "turn" else None
        await self.save_card_screen(
            card, blob, task_id=entry.task_id, record_id=record_id
        )
        if entry.notice is None or entry.kind != "turn" or not entry.screen:
            logger.info(
                "slate.tasks: kept a %s card off the screen for a %s scope",
                card["kind"],
                entry.kind,
            )
            return False
        await entry.notice("card", {"card": card, "bitmap": bitmap})
        return True

    def require_turn(self, token: str) -> Scope:
        entry = self.scopes.get(token)
        if entry is None:
            raise LedgerError("This turn has ended")
        if entry.kind != "turn":
            raise LedgerError("Background tasks cannot start or schedule other tasks")
        return entry

    def require_home_turn(self, token: str) -> Scope:
        entry = self.scopes.get(token)
        if entry is None:
            raise LedgerError("This turn has ended, so Slate's home was not changed")
        if entry.kind != "turn":
            raise LedgerError(
                "Background tasks cannot change where Slate lives; only the user "
                "can, in a voice turn or on the device page"
            )
        return entry

    def launch(self, task: Task) -> None:
        if task.id in self.running:
            return
        self.track(task.id, asyncio.create_task(self.execute(task.id)))

    def track(self, task_id: str, worker: asyncio.Task) -> None:
        self.running[task_id] = worker
        worker.add_done_callback(
            lambda done, task_id=task_id: self.finished(task_id, done)
        )
        self.tally()

    async def adopt(
        self,
        *,
        request: str,
        turn_id: str | None,
        scope: str,
        trace: RunTrace,
        agent: Agent,
        run: "asyncio.Task[str]",
    ) -> Task:
        key = f"handoff:{scope}"
        task_id = "t" + digest(key)
        saved: asyncio.Future[Task] = asyncio.get_running_loop().create_future()
        entry = self.scopes.get(scope)
        if entry is not None:
            entry.task_id = task_id
        self.track(
            task_id,
            asyncio.create_task(
                self.carry(key, request, turn_id, scope, trace, agent, run, saved)
            ),
        )
        try:
            return await saved
        except BaseException:
            if entry is not None and entry.task_id == task_id:
                entry.task_id = None
            raise

    async def carry(
        self,
        key: str,
        request: str,
        turn_id: str | None,
        scope: str,
        trace: RunTrace,
        agent: Agent,
        run: "asyncio.Task[str]",
        saved: "asyncio.Future[Task]",
    ) -> None:
        try:
            task = await self.ledger.accept(
                title=short_title(request),
                request=request[:REQUEST_LIMIT],
                read_only=False,
                turn_id=turn_id,
                key=key,
            )
            task = await self.ledger.begin(task.id)
        except Exception as error:
            logger.exception("slate.tasks: could not save turn %s as a task", turn_id)
            if not saved.done():
                saved.set_exception(error)
            return
        if saved.cancelled():
            logger.warning(
                "slate.tasks: turn %s was cancelled as it moved to the background; "
                "%s ends unspoken",
                turn_id,
                task.id,
            )
            await self.save_outcome(
                task.id,
                Outcome(
                    kind="interrupted", summary="It was cancelled.", reason="cancel"
                ),
            )
            await self.ledger.mark_spoken(task.id, f"{task.delivery_id}-0")
            return
        saved.set_result(task)
        await self.link_turn_screen(f"r{scope}", task.id)
        prior = self.scopes.get(scope)
        self.open_scope(
            scope,
            Scope(
                kind="turn",
                trace=trace,
                turn_id=turn_id,
                task_id=task.id,
                device_id=prior.device_id if prior is not None else None,
                session_id=prior.session_id if prior is not None else None,
                place=prior.place if prior is not None else None,
                screen=prior.screen if prior is not None else False,
            ),
        )
        logger.info(
            "slate.tasks: %s carries turn %s in the background", task.id, turn_id
        )
        try:
            try:
                answer = await run
                status, error = "completed", ""
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if not run.cancelled() or (current and current.cancelling()):
                    raise
                logger.warning("slate.tasks: the run behind %s was stopped", task.id)
                answer, status, error = (
                    "",
                    "failed",
                    "It was stopped before it finished",
                )
            except Exception as failure:
                logger.exception("slate.tasks: carried run for %s failed", task.id)
                answer, status, error = "", "failed", str(failure)
            if stopping.active():
                logger.warning(
                    "slate.tasks: the run behind %s ended %s while the server "
                    "stops; the next start reports it",
                    task.id,
                    status,
                )
                return
            outcome = carried(trace, answer, status, error)
            await self.save_outcome(task.id, outcome)
            logger.info(
                "slate.tasks: %s ended %s (%s)", task.id, outcome.kind, outcome.reason
            )
            self.kick()
        finally:
            self.close_scope(scope)
            for request_id, live in list(self.live.items()):
                if live.task_id == task.id or live.trace is trace:
                    self.live.pop(request_id, None)
                    await self.cancel_approval(request_id, "run ended")
            await agent.close()

    def finished(self, task_id: str, worker: asyncio.Task) -> None:
        if self.running.get(task_id) is worker:
            del self.running[task_id]
            self.tally()
        if not worker.cancelled() and (error := worker.exception()):
            logger.error("slate.tasks: worker for %s crashed", task_id, exc_info=error)

    async def execute(self, task_id: str) -> None:
        task = await self.ledger.begin(task_id)
        trace = RunTrace(read_only=task.read_only)
        token = uuid4().hex
        self.open_scope(token, Scope(kind="task", trace=trace, task_id=task.id))
        agent = self.agent_factory()
        attached = False

        async def progress(event: dict) -> None:
            nonlocal attached
            if not attached and agent.run_id:
                attached = True
                try:
                    await self.ledger.attach_run(task.id, agent.run_id)
                except Exception:
                    logger.exception("slate.tasks: could not note run for %s", task.id)
            await self.observe(event, agent, trace, None, task.id)

        logger.info(
            "slate.tasks: running %s attempt %d read_only=%s",
            task.id,
            task.attempts,
            task.read_only,
        )
        now = self.clock()
        self.activity[task.id] = Activity(started_at=now, step_at=now)
        try:
            try:
                answer = await agent.run(
                    self.message(task, token),
                    progress,
                    place=await self.home(),
                    audience="task",
                )
                status, error = "completed", ""
            except asyncio.CancelledError:
                raise
            except Exception as failure:
                logger.exception("slate.tasks: agent run for %s failed", task.id)
                answer, status, error = "", "failed", str(failure)
            if stopping.active() and not task.read_only:
                logger.warning(
                    "slate.tasks: %s ended %s while the server stops; the next "
                    "start reports it",
                    task.id,
                    status,
                )
                return
            outcome = judge(trace, status=status, answer=spoken(answer), error=error)
            if outcome is None and not task.read_only:
                outcome = Outcome(
                    kind="unverified",
                    summary=clipped(spoken(answer)),
                    reason="no_report",
                )
            if outcome is None:
                outcome = Outcome(kind="finished", summary=clipped(spoken(answer)))
            await self.save_outcome(task.id, outcome)
            logger.info(
                "slate.tasks: %s ended %s (%s)", task.id, outcome.kind, outcome.reason
            )
            self.kick()
        finally:
            self.activity.pop(task.id, None)
            self.close_scope(token)
            for request_id, live in list(self.live.items()):
                if live.task_id == task.id:
                    self.live.pop(request_id, None)
                    await self.cancel_approval(request_id, "run ended")
            await agent.close()

    async def save_outcome(self, task_id: str, outcome: Outcome) -> None:
        delay = 1.0
        while True:
            try:
                await self.ledger.finish(task_id, outcome)
                self.tasks_changed()
                return
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "slate.tasks: could not save the %s outcome of %s; "
                    "retrying in %.0f s",
                    outcome.kind,
                    task_id,
                    delay,
                )
                await asyncio.sleep(delay)
                delay = min(delay * 2, WRITE_RETRY_SECONDS)

    def message(self, task: Task, token: str) -> str:
        rules = READ_ONLY if task.read_only else MAY_ACT
        return (
            f"{rules}\n\nYour scope for report_outcome is "
            f"{token}.\n\nTask: {task.title}\n\n{task.request}"
        )

    async def observe(
        self,
        event: dict,
        agent: Agent,
        trace: RunTrace,
        notice: Notice | None,
        task_id: str | None,
        turn_id: str | None = None,
    ) -> None:
        session_id = getattr(agent, "session_id", None)
        if session_id:
            self.sessions[session_id] = (task_id, turn_id)
            if len(self.sessions) > SESSIONS_KEPT:
                self.sessions.pop(next(iter(self.sessions)))
        kind = event.get("type")
        if task_id is not None and (activity := self.activity.get(task_id)):
            activity.saw(event, self.clock())
        if kind == "tool.started":
            trace.tool_started(str(event.get("tool") or ""))
        elif kind == "tool.completed":
            trace.tool_completed(
                str(event.get("tool") or ""),
                str(event.get("preview") or ""),
                bool(event.get("error")),
            )
        elif kind == "approval.request":
            await self.requested(event, agent, trace, notice, task_id, turn_id)

    async def guarded(self, decision: dict) -> dict:
        session_id = str(decision.get("session_id") or "")
        task_id, turn_id = self.sessions.get(session_id, (None, None))
        entry = {
            key: decision.get(key)
            for key in ("at", "tool", "label", "url", "decision", "reason", "checked")
        } | {"task_id": task_id, "turn_id": turn_id}
        await self.ledger.audit(session_id, entry)
        logger.info(
            "slate.tasks: guard %s %s on %s for task %s turn %s",
            entry["decision"],
            entry["tool"],
            entry["url"] or "-",
            task_id,
            turn_id,
        )
        return entry

    async def requested(
        self,
        event: dict,
        agent: Agent,
        trace: RunTrace,
        notice: Notice | None,
        task_id: str | None,
        turn_id: str | None,
    ) -> Approval | None:
        request_id = str(event.get("request_id") or "")
        run_id = str(event.get("run_id") or agent.run_id or "")
        if not request_id or not run_id:
            logger.warning("slate.tasks: approval request without ids: %s", event)
            return None
        approval = await self.ledger.open_approval(
            request_id=request_id,
            run_id=run_id,
            command=described(event),
            task_id=task_id,
            turn_id=turn_id,
        )
        trace.approval_opened(request_id, approval.command, gated_tool(event))
        if trace.read_only:
            await self.ledger.close_approval(request_id, "denied", "read_only")
            trace.approval_closed(request_id, "denied")
            await self.tell_hermes(agent, run_id, request_id, "deny")
            logger.info("slate.tasks: refused %s in read-only %s", request_id, task_id)
            return approval
        self.live[request_id] = Live(agent, trace, notice, task_id)
        self.approvals_changed()
        if notice is not None:
            await notice("approval", {"approval": approval})
        else:
            self.kick()
        return approval

    async def attach(self, request_id: str, task_id: str) -> None:
        live = self.live.get(request_id)
        if live is not None:
            self.live[request_id] = Live(live.agent, live.trace, None, task_id)
        await self.ledger.attach_approval(request_id, task_id)

    def offered(self, request_id: str) -> None:
        self.offering = request_id
        self.offers[request_id] = self.offers.get(request_id, 0) + 1
        connection = self.connection
        if connection is not None:
            connection.tries["a" + request_id] = CONNECTION_TRIES

    def put_to_user(self, request_id: str) -> Asked:
        now = self.clock()
        previous = self.asked
        if previous is not None and previous.request_id == request_id:
            previous.at = now
            previous.turns = 0
            return previous
        changed = now - self.withdrawn_at < CHANGED_SECONDS
        self.asked = Asked(request_id=request_id, at=now, changed=changed)
        logger.info(
            "slate.tasks: approval %s was put to the user%s",
            request_id,
            " right after another was withdrawn" if changed else "",
        )
        return self.asked

    async def on_card(self) -> tuple[Approval, Asked | None] | None:
        if not self.live:
            return None
        waiting = [
            approval
            for approval in await self.ledger.pending_approvals()
            if approval.request_id in self.live
        ]
        if not waiting:
            return None
        asked = self.asked
        if asked is not None:
            for approval in waiting:
                if approval.request_id == asked.request_id:
                    return approval, asked
        return min(waiting, key=lambda approval: approval.created_at), None

    async def answer(self, approval: Approval, verdict: Verdict) -> Approval:
        if verdict.choice is None:
            raise LedgerError("Only a clear yes or no answers an approval")
        return await self.decide(
            approval.request_id,
            approval.run_id,
            verdict.choice,
            "voice",
            verdict=verdict,
        )

    def fresh(self, asked: Asked) -> bool:
        return asked.turns <= 1 and self.clock() - asked.at <= ANSWER_SECONDS

    def requeue(self, request_id: str) -> None:
        if self.offering == request_id:
            self.offering = None
        connection = self.connection
        if connection is not None:
            connection.tries.pop("a" + request_id, None)
        if self.asked is not None and self.asked.request_id == request_id:
            self.asked = None
        self.kick()

    def forget_ask(self, request_id: str, answered: bool) -> None:
        if self.offering == request_id:
            self.offering = None
        if self.asked is None or self.asked.request_id != request_id:
            return
        self.asked = None
        if not answered:
            self.withdrawn_at = self.clock()

    async def decide(
        self,
        request_id: str,
        run_id: str,
        choice: str,
        by: str,
        verdict: Verdict | None = None,
    ) -> Approval:
        live = self.live.get(request_id)
        if live is None:
            approval = await self.ledger.approval(request_id)
            state = approval.state if approval else "unknown"
            error = MootError(state, MOOT_WHY.get(state, "nothing was waiting for it"))
            await self.moot(request_id, run_id, choice, by, error)
            raise error
        try:
            await self.ledger.claim_decision(request_id, run_id, choice, by)
        except MootError as error:
            await self.moot(request_id, run_id, choice, by, error)
            raise
        state = "approved" if choice == "once" else "denied"
        self.live.pop(request_id, None)
        self.forget_ask(request_id, True)
        live.trace.approval_closed(request_id, state)
        await self.evidence(request_id, run_id, choice, by, verdict)
        try:
            async with asyncio.timeout(APPROVE_SECONDS):
                await live.agent.approve(run_id, request_id, choice)
        except Exception:
            logger.exception("slate.tasks: Hermes refused approval %s", request_id)
            live.trace.reopen(request_id, "cancelled")
            await self.ledger.close_approval(
                request_id, "cancelled", "agent refused", start=("deciding",)
            )
            self.approvals_changed()
            raise
        approval = await self.ledger.close_approval(
            request_id, state, by, start=("deciding",)
        )
        self.approvals_changed()
        if by not in ON_DEVICE:
            await self.clear_on_device(request_id)
        if approval is None:
            approval = await self.ledger.approval(request_id)
        if live.notice is not None:
            await live.notice("decided", {"approval": approval})
        return approval

    async def evidence(
        self,
        request_id: str,
        run_id: str,
        choice: str,
        by: str,
        verdict: Verdict | None,
    ) -> None:
        try:
            await self.ledger.record_answer(
                ApprovalAnswer(
                    request_id=request_id,
                    run_id=run_id,
                    choice=choice,
                    via=VIA.get(by, "console"),
                    at=self.clock(),
                    words=verdict.words if verdict else "",
                    judged_by=verdict.judged_by if verdict else None,
                    confidence=verdict.confidence if verdict else None,
                )
            )
        except Exception:
            logger.exception(
                "slate.tasks: could not keep the answer to %s as evidence", request_id
            )

    async def moot(
        self, request_id: str, run_id: str, choice: str, by: str, error: MootError
    ) -> None:
        moot = await self.ledger.record_moot(
            request_id=request_id,
            run_id=run_id,
            choice=choice,
            by=by,
            state=error.state,
            why=error.why,
        )
        self.notes.append(
            Delivery(
                delivery_id=moot.id,
                text=speech.moot(moot),
                screen=speech.moot(moot),
                kind=None,
            )
        )
        self.notes = self.notes[-NOTES_KEPT:]
        self.kick()

    async def release(self, trace: RunTrace) -> None:
        for request_id, live in list(self.live.items()):
            if live.trace is trace:
                self.live.pop(request_id, None)
                await self.cancel_approval(request_id, "turn ended")

    async def cancel_approval(
        self, request_id: str, by: str, start: tuple[str, ...] = ("pending",)
    ) -> None:
        if stopping.active() and by in ("run ended", "turn ended"):
            logger.warning(
                "slate.tasks: kept approval %s open while the server stops; the "
                "next start reports it",
                request_id,
            )
            return
        self.forget_ask(request_id, False)
        closed = await self.ledger.close_approval(
            request_id, "cancelled", by, start=start
        )
        if closed is None:
            return
        self.approvals_changed()
        await self.clear_on_device(request_id)

    async def clear_on_device(self, request_id: str) -> None:
        if request_id not in self.clears:
            self.clears.append(request_id)
        await self.flush_clears()

    async def flush_clears(self) -> None:
        async with self.clearing:
            await self.send_clears()

    async def send_clears(self) -> None:
        connection = self.connection
        while self.clears and connection is not None and not connection.listener.closed:
            request_id = self.clears[0]
            if not await connection.listener.clear(request_id):
                logger.warning(
                    "slate.tasks: could not clear approval %s; it waits for the "
                    "next connection",
                    request_id,
                )
                return
            if self.clears and self.clears[0] == request_id:
                self.clears.pop(0)
            logger.info("slate.tasks: cleared approval %s on the device", request_id)

    async def tell_hermes(
        self, agent: Agent, run_id: str, request_id: str, choice: str
    ) -> None:
        try:
            await agent.approve(run_id, request_id, choice)
        except Exception as error:
            logger.warning(
                "slate.tasks: could not send %s for approval %s: %r",
                choice,
                request_id,
                error,
            )

    async def fire(self) -> list[Task]:
        fired = await self.ledger.fire_due()
        for task in fired:
            self.launch(task)
        return fired

    async def schedule_loop(self) -> None:
        while True:
            try:
                await self.fire()
            except Exception:
                logger.exception("slate.tasks: scheduler tick failed")
            await asyncio.sleep(TICK_SECONDS)

    async def delivery_loop(self) -> None:
        while True:
            try:
                async with asyncio.timeout(RETRY_SECONDS):
                    await self.wake.wait()
            except TimeoutError:
                pass
            self.wake.clear()
            try:
                await self.deliver_all()
            except Exception:
                logger.exception("slate.tasks: delivery pass failed")

    async def pending_deliveries(self) -> list[Delivery]:
        items = list(self.notes)
        waiting = sorted(
            (
                approval
                for approval in await self.ledger.pending_approvals()
                if approval.task_id and approval.request_id in self.live
            ),
            key=lambda approval: approval.created_at,
        )
        shown = self.asked.request_id if self.asked is not None else self.offering
        if shown is not None and any(
            approval.request_id == shown for approval in waiting
        ):
            waiting = [approval for approval in waiting if approval.request_id == shown]
        elif shown is not None and shown in self.live:
            waiting = []
        for approval in waiting[:1]:
            offers = self.offers.get(approval.request_id, 0)
            items.append(
                Delivery(
                    delivery_id=f"a{approval.request_id}"
                    + (f"-r{offers}" if offers else ""),
                    text=speech.approval_question(approval),
                    screen=speech.approval_screen(approval),
                    kind=None,
                    approval={
                        "run_id": approval.run_id,
                        "request_id": approval.request_id,
                        "command": approval.command,
                        "voice": True,
                    },
                )
            )
        for task in await self.ledger.unspoken():
            outcome = task.outcome
            if outcome is None:
                continue
            items.append(
                Delivery(
                    delivery_id=f"{task.delivery_id}-{task.delivery_attempts + 1}",
                    text=speech.result(task),
                    screen=speech.result(task),
                    kind=outcome.display,
                    task_id=task.id,
                    replay=task.delivery_attempts > 0,
                )
            )
        return items

    async def deliver_all(self) -> None:
        await self.flush_clears()
        while (connection := self.connection) is not None:
            if connection.listener.closed:
                connection.rest()
                self.connection = None
                return
            waiting = [
                item
                for item in await self.pending_deliveries()
                if connection.tries.get(item.key, 0) < CONNECTION_TRIES
            ]
            holds = {item.key: connection.held(item) for item in waiting}
            items = [item for item in waiting if not holds[item.key]]
            if any(holds.values()):
                self.wake_after(
                    connection, min(hold for hold in holds.values() if hold)
                )
            if not items:
                return
            item = items[0]
            connection.tries[item.key] = CONNECTION_TRIES
            if item.approval is not None:
                request_id = item.approval["request_id"]
                self.offering = request_id
                self.offers[request_id] = self.offers.get(request_id, 0) + 1
            logger.info("slate.tasks: delivering %s", item.delivery_id)
            result = await connection.listener.deliver(item)
            logger.info("slate.tasks: delivery %s ended %s", item.delivery_id, result)
            if item.approval is not None and result == "played":
                self.put_to_user(item.approval["request_id"])
            if result in ("busy", "closed"):
                connection.tries.pop(item.key, None)
                if result == "closed" and item.task_id is not None:
                    await self.ledger.note_delivery(item.task_id, "cancelled")
                return
            if result in ("cancelled", "dismissed"):
                await self.talked_over(connection, item, result)
                return
            if item in self.notes:
                self.notes.remove(item)
            if item.task_id is None:
                continue
            task = await self.ledger.note_delivery(item.task_id, result)
            if result == "played":
                await self.ledger.mark_spoken(item.task_id, item.delivery_id)
            elif task is not None and task.given_up_at is not None:
                logger.error(
                    "slate.tasks: gave up speaking %s after %d deliveries without "
                    "a played receipt; it stays in the ledger unspoken",
                    item.task_id,
                    task.unconfirmed,
                )

    async def talked_over(
        self, connection: Connection, item: Delivery, result: str
    ) -> None:
        if item in self.notes:
            self.notes.remove(item)
            logger.info(
                "slate.tasks: %s was %s; counted as heard and dropped the note",
                item.key,
                "stopped" if result == "dismissed" else "talked over",
            )
            return
        if item.task_id is not None:
            await self.ledger.note_delivery(item.task_id, result)
            await self.ledger.mark_spoken(item.task_id, item.delivery_id)
            logger.info(
                "slate.tasks: %s was %s; counted as heard and never replayed",
                item.task_id,
                "stopped" if result == "dismissed" else "talked over",
            )
            return
        connection.tries.pop(item.key, None)
        connection.talked_over[item.key] = connection.talked_over.get(item.key, 0) + 1
        wait = connection.held(item) or QUIET_SECONDS
        logger.info(
            "slate.tasks: %s was talked over %d times; it waits for %.0f s of quiet",
            item.key,
            connection.talked_over[item.key],
            wait,
        )
        self.wake_after(connection, wait)

    def wake_after(self, connection: Connection, seconds: float) -> None:
        if connection is not self.connection or connection.listener.closed:
            return
        connection.rest()
        connection.waking = asyncio.get_running_loop().call_later(
            seconds, self.wake.set
        )

    async def played(self, delivery_id: str) -> None:
        task_id = owner(delivery_id)
        if task_id is None:
            return
        task = await self.ledger.mark_spoken(task_id, delivery_id)
        if task is None:
            logger.warning("slate.tasks: played receipt for unknown %s", delivery_id)

    async def snapshot(self) -> dict:
        return {
            "boot": self.ledger.boot,
            "tasks": [
                task.model_dump(mode="json") for task in await self.ledger.tasks()
            ],
            "jobs": [job.model_dump(mode="json") for job in await self.ledger.jobs()],
            "approvals": [
                approval.model_dump(mode="json")
                for approval in await self.ledger.approvals()
            ],
            "moot": [
                moot.model_dump(mode="json") for moot in await self.ledger.moots()
            ],
        }

    async def status(self, token: str, label: Callable[[str], str]) -> dict:
        entry = self.require_turn(token)
        now = self.clock()
        zone = entry.place.time_zone if entry.place else default_zone()
        waiting = {
            approval.task_id: approval.command
            for approval in await self.ledger.open_approvals()
            if approval.task_id
        }
        tasks = await self.ledger.tasks()
        running = []
        for task in tasks:
            if task.terminal:
                continue
            activity = self.activity.get(task.id)
            started = activity.started_at if activity else task.created_at
            item = {
                "task_id": task.id,
                "title": task.title,
                "kind": task.kind,
                "state": task.state,
                "elapsed_seconds": round(max(0.0, now - started)),
                "current_step": stepped(activity, label),
                "waiting_for_approval": waiting.get(task.id),
            }
            if activity is not None:
                item["tools_run"] = activity.tools_run
                if activity.subagents_started:
                    item["parallel_parts"] = {
                        "started": activity.subagents_started,
                        "finished": activity.subagents_finished,
                        "failed": activity.subagents_failed,
                    }
            running.append(item)
        recent = []
        for task in sorted(
            (task for task in tasks if task.terminal), key=ended_at, reverse=True
        ):
            if task.outcome is None:
                continue
            recent.append(
                {
                    "task_id": task.id,
                    "title": task.title,
                    "outcome": task.outcome.kind,
                    "summary": task.outcome.summary,
                    "ended_seconds_ago": round(max(0.0, now - ended_at(task))),
                    "told_user": task.spoken_at is not None,
                }
            )
            if len(recent) == RECENT_KEPT:
                break
        jobs = sorted(
            (job for job in await self.ledger.jobs() if job.enabled),
            key=lambda job: job.next_at,
        )
        return {
            "running": running,
            "scheduled": [
                {
                    "job_id": job.id,
                    "title": job.title,
                    "next_run": when_text(job.next_at, now, zone),
                    "repeats_every_seconds": job.every_seconds,
                }
                for job in jobs
            ],
            "recent": recent,
        }

    async def recent_history(self, limit: int = RECENT_KEPT) -> dict:
        all_tasks = await self.ledger.tasks()
        turns = await self.ledger.turns()
        turns_by_task: dict[str, list[str]] = {}
        for record in turns:
            if record.task_id:
                turns_by_task.setdefault(record.task_id, []).append(record.id)
        active = [
            {
                "id": task.id,
                "title": task.title,
                "request": task.request,
                "kind": task.kind,
                "status": task.status,
                "state": task.state,
                "created_at": task.created_at,
                "updated_at": task.updated_at,
            }
            for task in sorted(
                (task for task in all_tasks if not task.terminal),
                key=lambda task: (task.created_at, task.id),
                reverse=True,
            )
        ]
        recent = []
        for task in sorted(
            (task for task in all_tasks if task.terminal and task.outcome is not None),
            key=lambda task: (ended_at(task), task.updated_at, task.id),
            reverse=True,
        ):
            outcome = task.outcome
            if outcome is None:
                continue
            status = task.status
            summary = outcome.summary.strip()
            if not summary:
                summary = (
                    "Completed."
                    if outcome.kind == "finished"
                    else speech.failure(outcome)
                )
            has_screen = self.screens.has(task.id) or any(
                self.screens.has(record_id)
                for record_id in turns_by_task.get(task.id, ())
            )
            recent.append(
                {
                    "id": task.id,
                    "title": task.title,
                    "request": task.request,
                    "kind": task.kind,
                    "status": status,
                    "state": task.state,
                    "summary": summary,
                    "has_screen": has_screen,
                    "verification": {
                        "status": status,
                        "result": verification_result(task),
                        "reason": outcome.reason,
                        "evidence": outcome.evidence,
                    },
                    "created_at": task.created_at,
                    "ended_at": ended_at(task),
                }
            )
            if len(recent) >= limit:
                break
        return {"tasks": recent, "active": active}


def verification_result(task: Task) -> str:
    outcome = task.outcome
    if outcome is None:
        return "Pending execution."
    if outcome.kind == "finished":
        if outcome.evidence:
            return f"Verified against tool output: {outcome.evidence}"
        if task.read_only:
            return "Verified read-only result."
        return "Verified completed."
    if outcome.kind == "unverified":
        if outcome.reason == "no_evidence":
            return (
                "Tool output did not confirm the reported evidence. Outcome unverified."
            )
        if outcome.reason in speech.REASONS:
            reason = speech.REASONS[outcome.reason]
            return f"{reason[0].upper()}{reason[1:]}. Outcome unverified."
        return "Outcome could not be verified."
    if outcome.kind == "interrupted":
        if outcome.reason in UNVERIFIED_REASONS:
            return "Interrupted after action started. Outcome could not be verified."
        if outcome.reason == "approval_restart":
            return "Interrupted while waiting for approval. Nothing was done."
        if outcome.reason == "cancel":
            return "Cancelled before completion."
        return "Interrupted before completion."
    if outcome.reason == "reported_failure":
        return "Task reported failure."
    if outcome.reason in speech.REASONS:
        reason = speech.REASONS[outcome.reason]
        return f"{reason[0].upper()}{reason[1:]}."
    return "Task failed."


def stepped(activity: Activity | None, label: Callable[[str], str]) -> str | None:
    if activity is None:
        return None
    if not activity.step:
        return "Getting started"
    if activity.in_flight:
        return label(activity.step)
    return "Going over what it found"


def ended_at(task: Task) -> float:
    for event in reversed(task.history):
        if event.event == task.state:
            return event.at
    return task.updated_at
