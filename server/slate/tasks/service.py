import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal, Protocol
from uuid import uuid4

from slate.tasks import speech
from slate.tasks.judge import RunTrace, clipped, judge
from slate.tasks.ledger import MOOT_WHY, Ledger, LedgerError, MootError
from slate.tasks.records import Approval, Job, Outcome, Task
from slate.tasks.store import MemoryStore, Store

logger = logging.getLogger("slate.tasks")
GATED_TOOL = re.compile(r"<([\w.-]+)>")
TICK_SECONDS = 1.0
RETRY_SECONDS = 30.0
CONNECTION_TRIES = 1
HEARTBEAT_SECONDS = 5.0
RECOVER_SECONDS = 15.0
TOUCH_SECONDS = 6 * 3600.0
WRITE_RETRY_SECONDS = 30.0
HOME_WRITE_SECONDS = 2.0
APPROVE_SECONDS = 10.0
CLEAR_SECONDS = 5.0
TOKEN_HOME = "token"
NOTES_KEPT = 5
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
    "finish, report failed and say why in the summary. Then end with the same "
    "summary as your final answer. Write plain sentences with no markdown, links "
    "or web addresses."
)
READ_ONLY = (
    "This task is read-only: do not send messages, spend money, book, post or "
    "change anything outside Slate. Slate refuses the terminal, code execution, "
    "and browser clicks or form submits outside web search and Wikipedia "
    "articles, so research with web search, web pages you open, and reading."
)
MAY_ACT = (
    "The terminal, code execution, browser clicks and form submits, sending "
    "messages and spending money all stop for the user's approval on their own "
    "and wait for it; if an approval is declined, report failed."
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


@dataclass
class Delivery:
    delivery_id: str
    text: str
    screen: str
    kind: str | None
    task_id: str | None = None
    replay: bool = False
    approval: dict | None = None
    home: str | None = None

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


@dataclass
class Live:
    agent: Agent
    trace: RunTrace
    notice: Notice | None
    task_id: str | None


@dataclass
class Connection:
    listener: Listener
    tries: dict[str, int] = field(default_factory=dict)
    clearing: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def device_id(self) -> str | None:
        return getattr(self.listener, "device_id", None)


@dataclass
class Clear:
    home: str | None
    sent_to: set[str | None] = field(default_factory=set)


def slot_home(device_id: str | None) -> str:
    return TOKEN_HOME if device_id is None else device_id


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


def when_text(at: float, now: float) -> str:
    seconds = max(0, at - now)
    if seconds <= 90:
        return f"in about {round(seconds)} seconds"
    if seconds < 90 * 60:
        return f"in about {round(seconds / 60)} minutes"
    return "at " + datetime.fromtimestamp(at, UTC).strftime("%H:%M UTC on %b %d")


class Tasks:
    def __init__(
        self,
        ledger: Ledger,
        agent_factory: Callable[[], Agent],
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.ledger = ledger
        self.agent_factory = agent_factory
        self.clock = clock
        self.scopes: dict[str, Scope] = {}
        self.live: dict[str, Live] = {}
        self.running: dict[str, asyncio.Task] = {}
        self.loops: list[asyncio.Task] = []
        self.wake = asyncio.Event()
        self.connections: dict[str | None, Connection] = {}
        self.started = False
        self.notes: list[Delivery] = []
        self.clears: dict[str, Clear] = {}
        self.homes: dict[str, str | None] = {}
        self.retired: dict[str, bool] = {}
        self.asked: dict[str, str] = {}
        self.inflight: set[str] = set()
        self.workers: dict[str | None, asyncio.Task] = {}
        self.again: set[str | None] = set()
        self.writes: set[asyncio.Task] = set()
        self.removed: Callable[[str], Awaitable[bool]] = never_removed
        self.running_homes: dict[str, str | None] = {}
        self.recovered_at = float("-inf")
        self.touched_at = float("-inf")

    @classmethod
    def in_memory(cls, agent_factory: Callable[[], Agent]) -> "Tasks":
        return cls(Ledger(MemoryStore()), agent_factory)

    @classmethod
    def from_store(cls, store: Store, agent_factory: Callable[[], Agent]) -> "Tasks":
        return cls(Ledger(store), agent_factory)

    @property
    def active(self) -> int:
        return len(self.running)

    def active_for(self, device_id: str | None) -> int:
        return sum(
            1
            for task_id in self.running
            if self.running_homes.get(task_id) in (None, slot_home(device_id))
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

    def connect(self, listener: Listener) -> None:
        device_id = getattr(listener, "device_id", None)
        if listener.closed:
            logger.warning(
                "slate.tasks: ignored a closed connection for device %s", device_id
            )
            return
        self.connections.pop(device_id, None)
        self.connections[device_id] = Connection(listener)
        logger.info(
            "slate.tasks: device %s connected; replaying its unspoken results",
            device_id or "with the device token",
        )
        self.kick()

    def disconnect(self, listener: Listener) -> None:
        for device_id, connection in list(self.connections.items()):
            if connection.listener is listener:
                del self.connections[device_id]
                self.kick()

    def open_connections(self) -> list[Connection]:
        for device_id, connection in list(self.connections.items()):
            if connection.listener.closed:
                del self.connections[device_id]
        return list(self.connections.values())

    def route(self, home: str | None) -> Connection | None:
        connections = [
            connection
            for connection in self.open_connections()
            if not self.retired.get(connection.device_id or "")
        ]
        if home == TOKEN_HOME:
            return self.connections.get(None)
        if home is not None and not self.retired.get(home):
            return self.connections.get(home)
        if None in self.connections:
            return self.connections[None]
        return connections[-1] if connections else None

    async def home_of(self, key: str) -> str | None:
        if key not in self.homes:
            found = await self.ledger.home(key)
            self.homes.setdefault(key, found)
        return self.homes[key]

    async def live_home(self, home: str | None) -> str | None:
        if home is None or home == TOKEN_HOME:
            return home
        if not self.retired.get(home) and await self.removed(home):
            self.retired[home] = True
        return None if self.retired.get(home) else home

    async def task_home(self, task: Task) -> str | None:
        home = await self.home_of(f"task/{task.id}")
        if home is None and task.job_id is not None:
            home = await self.home_of(f"job/{task.job_id}")
        return await self.live_home(home)

    async def approval_home(self, approval: Approval) -> str | None:
        if approval.task_id is not None:
            task = await self.ledger.task(approval.task_id)
            home = await self.task_home(task) if task is not None else None
        else:
            home = await self.live_home(
                await self.home_of(f"approval/{approval.request_id}")
            )
        return home or self.asked.get(approval.request_id)

    def set_home(self, key: str, device_id: str | None) -> None:
        home = slot_home(device_id)
        self.homes[key] = home
        write = asyncio.create_task(self.write_home(key, home))
        self.writes.add(write)
        write.add_done_callback(self.writes.discard)

    async def write_home(self, key: str, home: str) -> None:
        try:
            await self.ledger.set_home(key, home)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "slate.tasks: could not save that %s belongs to %s; after a restart "
                "it goes to whichever device is connected",
                key,
                home,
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
        self.set_home(f"task/{task.id}", entry.device_id)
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
        self.set_home(f"job/{job.id}", entry.device_id)
        entry.trace.scheduled.append(job.id)
        self.kick()
        if entry.notice is not None:
            text = speech.scheduled(job.title, when_text(job.next_at, self.clock()))
            await entry.notice("scheduled", {"job": job, "text": text})
        return job

    def report(self, token: str, status: str, summary: str, evidence: str) -> None:
        entry = self.scopes.get(token)
        if entry is None:
            raise LedgerError("This turn or task has ended")
        entry.trace.claim(status, summary, evidence)

    def require_turn(self, token: str) -> Scope:
        entry = self.scopes.get(token)
        if entry is None:
            raise LedgerError("This turn has ended")
        if entry.kind != "turn":
            raise LedgerError("Background tasks cannot start or schedule other tasks")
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
            self.running_homes[task.id] = await self.task_home(task)
        except Exception:
            logger.exception(
                "slate.tasks: could not read which device %s is for", task_id
            )
            self.running_homes[task.id] = None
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
        try:
            try:
                answer = await agent.run(self.message(task, token), progress)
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
            self.close_scope(token)
            self.running_homes.pop(task.id, None)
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
        device_id: str | None = None,
    ) -> None:
        kind = event.get("type")
        if kind == "tool.started":
            trace.tool_started(str(event.get("tool") or ""))
        elif kind == "tool.completed":
            trace.tool_completed(
                str(event.get("tool") or ""),
                str(event.get("preview") or ""),
                bool(event.get("error")),
            )
        elif kind == "approval.request":
            await self.requested(
                event, agent, trace, notice, task_id, turn_id, device_id
            )

    async def requested(
        self,
        event: dict,
        agent: Agent,
        trace: RunTrace,
        notice: Notice | None,
        task_id: str | None,
        turn_id: str | None,
        device_id: str | None = None,
    ) -> Approval | None:
        request_id = str(event.get("request_id") or "")
        run_id = str(event.get("run_id") or agent.run_id or "")
        if not request_id or not run_id:
            logger.warning("slate.tasks: approval request without ids: %s", event)
            return None
        if task_id is None:
            self.set_home(f"approval/{request_id}", device_id)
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
        home: str | None = None,
    ) -> Approval:
        live = self.live.get(request_id)
        if live is None:
            approval = await self.ledger.approval(request_id)
            state = approval.state if approval else "unknown"
            error = MootError(state, MOOT_WHY.get(state, "nothing was waiting for it"))
            await self.moot(request_id, run_id, choice, by, error, home)
            raise error
        try:
            await self.ledger.claim_decision(request_id, run_id, choice, by)
        except MootError as error:
            await self.moot(request_id, run_id, choice, by, error, home)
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
            raise
        approval = await self.ledger.close_approval(
            request_id, state, by, start=("deciding",)
        )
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
        home: str | None = None,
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
                home=home,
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
        if request_id not in self.clears:
            self.clears[request_id] = Clear(await self.approval_home(closed))
        await self.send_clears(self.clear_targets(self.clears[request_id]))

    def clear_targets(self, clear: Clear) -> list[Connection]:
        if clear.home is not None and not self.retired.get(clear.home):
            connection = self.route(clear.home)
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
                if clear.home is not None or not self.clear_targets(clear):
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
                home = await self.task_home(task) if task is not None else None
                home = home or self.asked.get(approval.request_id)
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
                        home=home,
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
                    home=await self.task_home(task),
                )
            )
        return items

    async def deliver_all(self) -> None:
        await asyncio.gather(
            *(self.deliver_to(connection) for connection in self.open_connections())
        )

    async def deliver_to(self, connection: Connection) -> None:
        await self.send_clears_to(connection)
        while not connection.listener.closed:
            if self.connections.get(connection.device_id) is not connection:
                return
            items = [
                item
                for item in await self.pending_deliveries()
                if connection.tries.get(item.key, 0) < CONNECTION_TRIES
                and self.route(item.home) is connection
            ]
            if not items:
                return
            item = items[0]
            if item.key in self.inflight:
                return
            self.inflight.add(item.key)
            try:
                if not await self.still_pending(item):
                    continue
                connection.tries[item.key] = CONNECTION_TRIES
                result = await self.deliver_one(connection, item)
            finally:
                self.inflight.discard(item.key)
            if result in ("busy", "closed", "cancelled"):
                return

    async def still_pending(self, item: Delivery) -> bool:
        if item.approval is not None:
            return item.approval["request_id"] in self.live
        if item.task_id is None:
            return item in self.notes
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
            self.asked[item.approval["request_id"]] = slot_home(connection.device_id)
        if result in ("busy", "closed"):
            connection.tries.pop(item.key, None)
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
        if result == "cancelled":
            connection.tries.pop(item.key, None)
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
