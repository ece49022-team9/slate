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

from slate.access.events import EventBus
from slate.home import Homes, Place
from slate.tasks import speech
from slate.tasks.judge import RunTrace, clipped, judge
from slate.tasks.ledger import MOOT_WHY, Ledger, LedgerError, MootError
from slate.tasks.records import Approval, Job, Outcome, Task
from slate.tasks.store import MemoryStore, Store
from slate.time_zone import default_zone
from slate.weather import Forecast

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
HOME_WRITE_SECONDS = 2.0
APPROVE_SECONDS = 10.0
CLEAR_SECONDS = 5.0
TOKEN_OWNER = "token"
NOTES_KEPT = 5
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
    device_id: str | None

    async def deliver(self, item: "Delivery") -> str: ...

    async def clear(self, request_id: str) -> bool: ...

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
    owner: str | None = None

    @property
    def key(self) -> str:
        return self.task_id or self.delivery_id


@dataclass
class Scope:
    kind: Literal["turn", "task"]
    trace: RunTrace
    notice: Notice | None = None
    turn_id: str | None = None
    task_id: str | None = None
    device_id: str | None = None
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
    clearing: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def device_id(self) -> str | None:
        return getattr(self.listener, "device_id", None)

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
class Clear:
    owner: str | None
    sent_to: set[str | None] = field(default_factory=set)


def slot_owner(device_id: str | None) -> str:
    return TOKEN_OWNER if device_id is None else device_id


async def never_removed(device_id: str) -> bool:
    return False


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
    ) -> None:
        self.ledger = ledger
        self.events = events
        self.agent_factory = agent_factory
        self.clock = clock
        self.homes = homes
        self.scopes: dict[str, Scope] = {}
        self.live: dict[str, Live] = {}
        self.activity: dict[str, Activity] = {}
        self.running: dict[str, asyncio.Task] = {}
        self.loops: list[asyncio.Task] = []
        self.wake = asyncio.Event()
        self.connections: dict[str | None, Connection] = {}
        self.started = False
        self.notes: list[Delivery] = []
        self.clears: dict[str, Clear] = {}
        self.owners: dict[str, str | None] = {}
        self.retired: dict[str, bool] = {}
        self.asked: dict[str, str] = {}
        self.inflight: set[str] = set()
        self.workers: dict[str | None, asyncio.Task] = {}
        self.again: set[str | None] = set()
        self.waiting: set[str | None] = set()
        self.writes: set[asyncio.Task] = set()
        self.removed: Callable[[str], Awaitable[bool]] = never_removed
        self.running_owners: dict[str, str | None] = {}
        self.recovered_at = float("-inf")
        self.touched_at = float("-inf")
        self.sessions: dict[str, tuple[str | None, str | None]] = {}

    @classmethod
    def in_memory(cls, agent_factory: Callable[[], Agent]) -> "Tasks":
        return cls(Ledger(MemoryStore()), agent_factory)

    @classmethod
    def from_store(
        cls,
        store: Store,
        agent_factory: Callable[[], Agent],
        homes: Homes | None = None,
        audits: Store | None = None,
        events: EventBus | None = None,
    ) -> "Tasks":
        return cls(
            Ledger(store, audits=audits), agent_factory, homes=homes, events=events
        )

    async def home(self, owner: str | None) -> Place | None:
        if self.homes is None:
            return None
        if owner is None:
            connection = self.route(None)
            device_id = connection.device_id if connection is not None else None
        else:
            device_id = None if owner == TOKEN_OWNER else owner
        try:
            return await self.homes(device_id)
        except Exception:
            logger.exception("slate.tasks: could not read the home of %s", device_id)
            return None

    @property
    def active(self) -> int:
        return len(self.running)

    def active_for(self, device_id: str | None) -> int:
        return sum(
            1
            for task_id in self.running
            if self.running_owners.get(task_id) in (None, slot_owner(device_id))
        )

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
                await self.cancel_approval(
                    approval.request_id, "restart", start=("pending", "deciding")
                )
        for task in await self.ledger.recover():
            self.launch(task)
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
        for connection in self.connections.values():
            connection.rest()
        if self.writes:
            await asyncio.wait(set(self.writes), timeout=HOME_WRITE_SECONDS)
        work = [
            *self.loops,
            *self.running.values(),
            *self.workers.values(),
            *self.writes,
        ]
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

    def connect(self, listener: Listener) -> None:
        device_id = getattr(listener, "device_id", None)
        if listener.closed:
            logger.warning(
                "slate.tasks: ignored a closed connection for device %s", device_id
            )
            return
        replaced = self.connections.pop(device_id, None)
        if replaced is not None:
            replaced.rest()
        self.connections[device_id] = Connection(listener)
        logger.info(
            "slate.tasks: device %s connected; replaying its unspoken results",
            device_id or "with the device token",
        )
        self.kick()

    def disconnect(self, listener: Listener) -> None:
        for device_id, connection in list(self.connections.items()):
            if connection.listener is listener:
                connection.rest()
                del self.connections[device_id]
                self.kick()

    def open_connections(self) -> list[Connection]:
        for device_id, connection in list(self.connections.items()):
            if connection.listener.closed:
                connection.rest()
                del self.connections[device_id]
        return list(self.connections.values())

    def route(self, owner: str | None) -> Connection | None:
        connections = [
            connection
            for connection in self.open_connections()
            if not self.retired.get(connection.device_id or "")
        ]
        if owner == TOKEN_OWNER:
            return self.connections.get(None)
        if owner is not None and not self.retired.get(owner):
            return self.connections.get(owner)
        if None in self.connections:
            return self.connections[None]
        return connections[-1] if connections else None

    async def owner_of(self, key: str) -> str | None:
        if key not in self.owners:
            found = await self.ledger.owner(key)
            self.owners.setdefault(key, found)
        return self.owners[key]

    async def live_owner(self, owner: str | None) -> str | None:
        if owner is None or owner == TOKEN_OWNER:
            return owner
        if not self.retired.get(owner) and await self.removed(owner):
            self.retired[owner] = True
        return None if self.retired.get(owner) else owner

    async def task_owner(self, task: Task) -> str | None:
        owner = await self.owner_of(f"task/{task.id}")
        if owner is None and task.job_id is not None:
            owner = await self.owner_of(f"job/{task.job_id}")
        return await self.live_owner(owner)

    async def approval_owner(self, approval: Approval) -> str | None:
        if approval.task_id is not None:
            task = await self.ledger.task(approval.task_id)
            owner = await self.task_owner(task) if task is not None else None
        else:
            owner = await self.live_owner(
                await self.owner_of(f"approval/{approval.request_id}")
            )
        return owner or self.asked.get(approval.request_id)

    def set_owner(self, key: str, device_id: str | None) -> None:
        self.record_owner(key, slot_owner(device_id))

    def record_owner(self, key: str, owner: str) -> None:
        self.owners[key] = owner
        write = asyncio.create_task(self.write_owner(key, owner))
        self.writes.add(write)
        write.add_done_callback(self.writes.discard)

    async def write_owner(self, key: str, owner: str) -> None:
        try:
            await self.ledger.set_owner(key, owner)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "slate.tasks: could not save that %s belongs to %s; after a restart "
                "it goes to whichever device is connected",
                key,
                owner,
            )

    def retire(self, device_id: str) -> None:
        self.retired[device_id] = True
        logger.info(
            "slate.tasks: device %s was removed; its work goes elsewhere", device_id
        )
        self.kick()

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
        task = await self.ledger.accept(
            title=title,
            request=request,
            read_only=read_only,
            turn_id=entry.turn_id,
            key=f"{token}:{title}:{request}",
        )
        if task.id in entry.trace.accepted:
            return task
        self.set_owner(f"task/{task.id}", entry.device_id)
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
        self.set_owner(f"job/{job.id}", entry.device_id)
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

    async def weather(self, token: str, forecast: Forecast) -> None:
        entry = self.scopes.get(token)
        if entry is None:
            raise LedgerError("This turn or task has ended")
        entry.weather.append(forecast)
        if entry.notice is not None and entry.kind == "turn":
            await entry.notice("weather", {"forecasts": list(entry.weather)})

    async def visual(self, token: str, card: dict, bitmap: object | None) -> bool:
        entry = self.scopes.get(token)
        if entry is None:
            raise LedgerError("This turn or task has ended")
        entry.visuals.append(card)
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
        worker = asyncio.create_task(self.execute(task.id))
        self.running[task.id] = worker
        worker.add_done_callback(
            lambda done, task_id=task.id: self.finished(task_id, done)
        )

    def finished(self, task_id: str, worker: asyncio.Task) -> None:
        if self.running.get(task_id) is worker:
            del self.running[task_id]
        if not worker.cancelled() and (error := worker.exception()):
            logger.error("slate.tasks: worker for %s crashed", task_id, exc_info=error)

    async def execute(self, task_id: str) -> None:
        task = await self.ledger.begin(task_id)
        try:
            self.running_owners[task.id] = await self.task_owner(task)
        except Exception:
            logger.exception(
                "slate.tasks: could not read which device %s is for", task_id
            )
            self.running_owners[task.id] = None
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
                    place=await self.home(self.running_owners.get(task.id)),
                    audience="task",
                )
                status, error = "completed", ""
            except asyncio.CancelledError:
                raise
            except Exception as failure:
                logger.exception("slate.tasks: agent run for %s failed", task.id)
                answer, status, error = "", "failed", str(failure)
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
            self.running_owners.pop(task.id, None)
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
        owner: str | None = None,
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
            await self.requested(event, agent, trace, notice, task_id, turn_id, owner)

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
        owner: str | None = None,
    ) -> Approval | None:
        request_id = str(event.get("request_id") or "")
        run_id = str(event.get("run_id") or agent.run_id or "")
        if not request_id or not run_id:
            logger.warning("slate.tasks: approval request without ids: %s", event)
            return None
        if task_id is None and owner is not None:
            self.record_owner(f"approval/{request_id}", owner)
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

    async def decide(
        self,
        request_id: str,
        run_id: str,
        choice: str,
        by: str,
        owner: str | None = None,
    ) -> Approval:
        live = self.live.get(request_id)
        if live is None:
            approval = await self.ledger.approval(request_id)
            state = approval.state if approval else "unknown"
            error = MootError(state, MOOT_WHY.get(state, "nothing was waiting for it"))
            await self.moot(request_id, run_id, choice, by, error, owner)
            raise error
        try:
            await self.ledger.claim_decision(request_id, run_id, choice, by)
        except MootError as error:
            await self.moot(request_id, run_id, choice, by, error, owner)
            raise
        state = "approved" if choice == "once" else "denied"
        self.live.pop(request_id, None)
        live.trace.approval_closed(request_id, state)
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

    async def moot(
        self,
        request_id: str,
        run_id: str,
        choice: str,
        by: str,
        error: MootError,
        owner: str | None = None,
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
                owner=owner,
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
        closed = await self.ledger.close_approval(
            request_id, "cancelled", by, start=start
        )
        if closed is None:
            return
        self.approvals_changed()
        await self.clear_on_device(request_id)

    async def clear_on_device(self, request_id: str) -> None:
        if request_id not in self.clears:
            approval = await self.ledger.approval(request_id)
            owner = await self.approval_owner(approval) if approval else None
            self.clears[request_id] = Clear(owner)
        await self.send_clears(self.clear_targets(self.clears[request_id]))

    def clear_targets(self, clear: Clear) -> list[Connection]:
        if clear.owner is not None and not self.retired.get(clear.owner):
            connection = self.route(clear.owner)
            return [connection] if connection is not None else []
        return [
            connection
            for connection in self.open_connections()
            if connection.device_id not in clear.sent_to
        ]

    async def send_clears(self, connections: list[Connection]) -> None:
        for connection in connections:
            await self.send_clears_to(connection)

    async def send_clears_to(self, connection: Connection) -> None:
        async with connection.clearing:
            for request_id, clear in list(self.clears.items()):
                if self.clears.get(request_id) is not clear:
                    continue
                if all(
                    target is not connection for target in self.clear_targets(clear)
                ):
                    continue
                if connection.listener.closed:
                    return
                try:
                    async with asyncio.timeout(CLEAR_SECONDS):
                        sent = await connection.listener.clear(request_id)
                except TimeoutError:
                    sent = False
                if not sent:
                    logger.warning(
                        "slate.tasks: could not clear approval %s on device %s; it "
                        "waits for the next connection",
                        request_id,
                        connection.device_id,
                    )
                    return
                logger.info(
                    "slate.tasks: cleared approval %s on device %s",
                    request_id,
                    connection.device_id,
                )
                clear.sent_to.add(connection.device_id)
                if clear.owner is not None or not self.clear_targets(clear):
                    self.clears.pop(request_id, None)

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
            for connection in self.open_connections():
                self.start_worker(connection.device_id)

    def start_worker(self, slot: str | None) -> None:
        worker = self.workers.get(slot)
        if worker is not None and not worker.done():
            self.again.add(slot)
            return
        if slot not in self.connections:
            return
        worker = asyncio.create_task(self.delivery_pass(slot))
        self.workers[slot] = worker
        worker.add_done_callback(lambda done, slot=slot: self.pass_ended(slot, done))

    def pass_ended(self, slot: str | None, worker: asyncio.Task) -> None:
        if self.workers.get(slot) is worker:
            del self.workers[slot]
        if slot in self.again:
            self.again.discard(slot)
            self.start_worker(slot)

    async def delivery_pass(self, slot: str | None) -> None:
        connection = self.connections.get(slot)
        if connection is None:
            return
        try:
            await self.deliver_to(connection)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("slate.tasks: delivery pass failed for device %s", slot)

    async def pending_deliveries(self) -> list[Delivery]:
        items = list(self.notes)
        for approval in await self.ledger.pending_approvals():
            if approval.task_id and approval.request_id in self.live:
                task = await self.ledger.task(approval.task_id)
                owner = await self.task_owner(task) if task is not None else None
                owner = owner or self.asked.get(approval.request_id)
                items.append(
                    Delivery(
                        delivery_id="a" + approval.request_id,
                        text=speech.approval_question(approval, task and task.title),
                        screen="OK needed: " + approval.command,
                        kind=None,
                        approval={
                            "run_id": approval.run_id,
                            "request_id": approval.request_id,
                            "command": approval.command,
                        },
                        owner=owner,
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
                    owner=await self.task_owner(task),
                )
            )
        return items

    async def deliver_all(self) -> None:
        await asyncio.gather(
            *(self.deliver_to(connection) for connection in self.open_connections())
        )

    async def deliver_to(self, connection: Connection) -> None:
        await self.send_clears_to(connection)
        settled: set[str] = set()
        while not connection.listener.closed:
            if self.connections.get(connection.device_id) is not connection:
                return
            waiting = [
                item
                for item in await self.pending_deliveries()
                if connection.tries.get(item.key, 0) < CONNECTION_TRIES
                and self.route(item.owner) is connection
                and item.key not in settled
            ]
            holds = {item.key: connection.held(item) for item in waiting}
            items = [item for item in waiting if not holds[item.key]]
            if any(holds.values()):
                self.wake_after(
                    connection, min(hold for hold in holds.values() if hold)
                )
            if any(item.key in self.inflight for item in items):
                self.waiting.add(connection.device_id)
            items = [item for item in items if item.key not in self.inflight]
            if not items:
                return
            item = items[0]
            self.inflight.add(item.key)
            try:
                if not await self.still_pending(item):
                    settled.add(item.key)
                    continue
                connection.tries[item.key] = CONNECTION_TRIES
                result = await self.deliver_one(connection, item)
            finally:
                self.inflight.discard(item.key)
                self.wake_waiting(connection.device_id)
            if result in ("busy", "closed", "cancelled", "dismissed"):
                return

    async def talked_over(
        self, connection: Connection, item: Delivery, result: str
    ) -> None:
        connection.tries.pop(item.key, None)
        connection.talked_over[item.key] = connection.talked_over.get(item.key, 0) + 1
        if result == "dismissed" and item in self.notes:
            self.notes.remove(item)
            logger.info("slate.tasks: %s was dismissed; dropped the note", item.key)
            return
        if item.task_id is not None:
            task = await self.ledger.note_delivery(item.task_id, result)
            if task is not None and task.given_up_at is not None:
                logger.error(
                    "slate.tasks: gave up speaking %s after %d deliveries the user "
                    "dismissed or did not confirm; it stays in the ledger unspoken",
                    item.task_id,
                    task.unconfirmed,
                )
                return
        wait = connection.held(item) or QUIET_SECONDS
        logger.info(
            "slate.tasks: %s was talked over %d times on device %s; it waits for "
            "%.0f s of quiet",
            item.key,
            connection.talked_over[item.key],
            connection.device_id,
            wait,
        )
        self.wake_after(connection, wait)

    def wake_after(self, connection: Connection, seconds: float) -> None:
        if (
            self.connections.get(connection.device_id) is not connection
            or connection.listener.closed
        ):
            return
        connection.rest()
        connection.waking = asyncio.get_running_loop().call_later(
            seconds, self.wake.set
        )

    def wake_waiting(self, slot: str | None) -> None:
        waiting, self.waiting = self.waiting - {slot}, self.waiting & {slot}
        for other in waiting:
            self.start_worker(other)

    async def still_pending(self, item: Delivery) -> bool:
        if item.task_id is None:
            return True
        task = await self.ledger.task(item.task_id)
        return (
            task is not None
            and task.spoken_at is None
            and task.given_up_at is None
            and item.delivery_id == f"{task.delivery_id}-{task.delivery_attempts + 1}"
        )

    async def deliver_one(self, connection: Connection, item: Delivery) -> str:
        logger.info(
            "slate.tasks: delivering %s to device %s",
            item.delivery_id,
            connection.device_id,
        )
        result = await connection.listener.deliver(item)
        logger.info("slate.tasks: delivery %s ended %s", item.delivery_id, result)
        if item.approval is not None and result in (
            "played",
            "unconfirmed",
            "said in call",
        ):
            self.asked[item.approval["request_id"]] = slot_owner(connection.device_id)
        if result in ("busy", "closed"):
            connection.tries.pop(item.key, None)
            return result
        if result in ("cancelled", "dismissed"):
            await self.talked_over(connection, item, result)
            return result
        if item in self.notes:
            self.notes.remove(item)
        if item.task_id is None:
            return result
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
        return result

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
