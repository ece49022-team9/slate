import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal, Protocol
from uuid import uuid4

from slate.tasks import speech
from slate.tasks.judge import RunTrace, clipped, judge
from slate.tasks.ledger import Ledger, LedgerError
from slate.tasks.records import Approval, Job, Outcome, Task
from slate.tasks.store import MemoryStore, Store

logger = logging.getLogger("slate.tasks")
TICK_SECONDS = 1.0
RETRY_SECONDS = 30.0
CONNECTION_TRIES = 1
HEARTBEAT_SECONDS = 5.0
RECOVER_SECONDS = 15.0
TOUCH_SECONDS = 6 * 3600.0
WRITE_RETRY_SECONDS = 30.0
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
    "change anything outside Slate. Slate refuses any such step."
)
MAY_ACT = (
    "Sending messages and spending money stop for the user's approval on their "
    "own; if the approval is declined or expires, report failed."
)


class Agent(Protocol):
    run_id: str | None

    async def run(self, message: str, progress: Any = None, **kwargs: Any) -> str: ...

    async def approve(self, run_id: str, request_id: str, choice: str) -> None: ...

    async def recover(self) -> None:
        alive = await self.ledger.live_boots() | {self.ledger.boot}
        for approval in await self.ledger.pending_approvals():
            if approval.boot not in alive:
                await self.ledger.close_approval(
                    approval.request_id, "cancelled", "restart"
                )
        for task in await self.ledger.recover():
            self.launch(task)
        for task in await self.ledger.unfinished():
            if task.boot == self.ledger.boot and task.id not in self.running:
                self.launch(task)
        self.kick()

    async def lease_loop(self) -> None:
        beat = recovered = touched = asyncio.get_running_loop().time()
        while True:
            await asyncio.sleep(HEARTBEAT_SECONDS)
            now = asyncio.get_running_loop().time()
            try:
                await self.ledger.heartbeat()
                beat = now
                if now - recovered >= RECOVER_SECONDS:
                    recovered = now
                    await self.recover()
                if now - touched >= TOUCH_SECONDS:
                    touched = now
                    count = await self.ledger.touch()
                    logger.info("slate.tasks: kept %d ledger records fresh", count)
            except Exception:
                logger.exception(
                    "slate.tasks: lease tick failed; last heartbeat %.0f s ago",
                    now - beat,
                )

    async def close(self) -> None: ...


class Listener(Protocol):
    closed: bool

    async def deliver(self, item: "Delivery") -> str: ...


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
        return self.task_id or self.delivery_id


@dataclass
class Scope:
    kind: Literal["turn", "task"]
    trace: RunTrace
    notice: Notice | None = None
    turn_id: str | None = None
    task_id: str | None = None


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
        self.connection: Connection | None = None
        self.started = False

    @classmethod
    def in_memory(cls, agent_factory: Callable[[], Agent]) -> "Tasks":
        return cls(Ledger(MemoryStore()), agent_factory)

    @classmethod
    def from_store(cls, store: Store, agent_factory: Callable[[], Agent]) -> "Tasks":
        return cls(Ledger(store), agent_factory)

    @property
    def active(self) -> int:
        return len(self.running)

    async def start(self) -> None:
        if self.started:
            return
        self.started = True
        await self.ledger.heartbeat()
        await self.recover()
        self.loops = [
            asyncio.create_task(self.schedule_loop()),
            asyncio.create_task(self.expiry_loop()),
            asyncio.create_task(self.delivery_loop()),
            asyncio.create_task(self.lease_loop()),
        ]
        logger.info("slate.tasks: started on boot %s", self.ledger.boot)
        self.kick()

    async def recover(self) -> None:
        alive = await self.ledger.live_boots() | {self.ledger.boot}
        for approval in await self.ledger.pending_approvals():
            if approval.boot not in alive:
                await self.ledger.close_approval(
                    approval.request_id, "cancelled", "restart"
                )
        for task in await self.ledger.recover():
            self.launch(task)
        for task in await self.ledger.unfinished():
            if task.boot == self.ledger.boot and task.id not in self.running:
                self.launch(task)
        self.kick()

    async def lease_loop(self) -> None:
        beat = recovered = touched = asyncio.get_running_loop().time()
        while True:
            await asyncio.sleep(HEARTBEAT_SECONDS)
            now = asyncio.get_running_loop().time()
            try:
                await self.ledger.heartbeat()
                beat = now
                if now - recovered >= RECOVER_SECONDS:
                    recovered = now
                    await self.recover()
                if now - touched >= TOUCH_SECONDS:
                    touched = now
                    count = await self.ledger.touch()
                    logger.info("slate.tasks: kept %d ledger records fresh", count)
            except Exception:
                logger.exception(
                    "slate.tasks: lease tick failed; last heartbeat %.0f s ago",
                    now - beat,
                )

    async def close(self) -> None:
        work = [*self.loops, *self.running.values()]
        for task in work:
            task.cancel()
        await asyncio.gather(*work, return_exceptions=True)
        self.loops.clear()
        self.running.clear()

    def kick(self) -> None:
        self.wake.set()

    def connect(self, listener: Listener) -> None:
        self.connection = Connection(listener)
        logger.info("slate.tasks: a device connected; replaying unspoken results")
        self.kick()

    def disconnect(self, listener: Listener) -> None:
        if self.connection is not None and self.connection.listener is listener:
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
            for request_id, live in list(self.live.items()):
                if live.task_id == task.id:
                    self.live.pop(request_id, None)
                    await self.ledger.close_approval(
                        request_id, "cancelled", "run ended"
                    )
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
            await self.requested(event, agent, trace, notice, task_id, turn_id)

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
        trace.approval_opened(request_id, approval.command)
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
        self, request_id: str, run_id: str, choice: str, by: str
    ) -> Approval:
        live = self.live.get(request_id)
        if live is None:
            approval = await self.ledger.approval(request_id)
            state = approval.state if approval else "unknown"
            raise LedgerError(f"No approval is waiting for that request ({state})")
        await self.ledger.check(request_id, run_id, choice)
        state = "approved" if choice == "once" else "denied"
        self.live.pop(request_id, None)
        live.trace.approval_closed(request_id, state)
        try:
            await live.agent.approve(run_id, request_id, choice)
        except Exception:
            logger.exception("slate.tasks: Hermes refused approval %s", request_id)
            live.trace.reopen(request_id, "cancelled")
            await self.ledger.close_approval(request_id, "cancelled", "agent refused")
            raise
        approval = await self.ledger.close_approval(request_id, state, by)
        if approval is None:
            approval = await self.ledger.approval(request_id)
        if live.notice is not None:
            await live.notice("decided", {"approval": approval})
        return approval

    async def release(self, trace: RunTrace) -> None:
        for request_id, live in list(self.live.items()):
            if live.trace is trace:
                self.live.pop(request_id, None)
                await self.ledger.close_approval(request_id, "cancelled", "turn ended")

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

    async def expire(self) -> list[Approval]:
        expired = await self.ledger.expire_due()
        for approval in expired:
            live = self.live.pop(approval.request_id, None)
            logger.info("slate.tasks: approval %s expired", approval.request_id)
            if live is None:
                continue
            live.trace.approval_closed(approval.request_id, "expired")
            await self.tell_hermes(
                live.agent, approval.run_id, approval.request_id, "deny"
            )
            if live.notice is not None:
                await live.notice("expired", {"approval": approval})
        return expired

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

    async def expiry_loop(self) -> None:
        while True:
            try:
                await self.expire()
            except Exception:
                logger.exception("slate.tasks: approval expiry tick failed")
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
        items = []
        for approval in await self.ledger.pending_approvals():
            if approval.task_id and approval.request_id in self.live:
                task = await self.ledger.task(approval.task_id)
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
                            "expires_in": max(
                                0, round(approval.expires_at - self.clock())
                            ),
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
        while (connection := self.connection) is not None:
            if connection.listener.closed:
                self.connection = None
                return
            items = [
                item
                for item in await self.pending_deliveries()
                if connection.tries.get(item.key, 0) < CONNECTION_TRIES
            ]
            if not items:
                return
            item = items[0]
            connection.tries[item.key] = CONNECTION_TRIES
            logger.info("slate.tasks: delivering %s", item.delivery_id)
            result = await connection.listener.deliver(item)
            logger.info("slate.tasks: delivery %s ended %s", item.delivery_id, result)
            if result in ("busy", "closed"):
                connection.tries.pop(item.key, None)
                return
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
            if result == "cancelled":
                connection.tries.pop(item.key, None)
                return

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
        }
