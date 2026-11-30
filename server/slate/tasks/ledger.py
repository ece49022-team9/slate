import asyncio
import hashlib
import logging
import time
from collections.abc import Callable
from uuid import uuid4

from slate.tasks.records import (
    TERMINAL,
    Approval,
    Event,
    Job,
    Outcome,
    Task,
    delivery_id,
    occurrence_id,
)
from slate.tasks.store import Store

logger = logging.getLogger("slate.tasks.ledger")
APPROVAL_SECONDS = 120
RERUNS = 2
DELIVERY_TRIES = 8
LEASE_SECONDS = 30
HISTORY = 40
FIRED_KEPT = 20


class LedgerError(ValueError):
    pass


class Ledger:
    def __init__(
        self,
        store: Store,
        *,
        boot: str | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        self.boot = boot or uuid4().hex
        self.clock = clock
        self.lock = asyncio.Lock()

    async def task(self, task_id: str) -> Task | None:
        value = await self.store.get(f"task/{task_id}")
        return Task.model_validate(value) if value is not None else None

    async def tasks(self) -> list[Task]:
        found = [
            Task.model_validate(value) for _, value in await self.store.items("task/")
        ]
        return sorted(found, key=lambda task: (task.created_at, task.id))

    async def save(self, task: Task, event: str, detail: str = "") -> Task:
        now = self.clock()
        task.updated_at = now
        task.history = [*task.history, Event(at=now, event=event, detail=detail[:300])][
            -HISTORY:
        ]
        await self.store.put(f"task/{task.id}", task.model_dump(mode="json"))
        logger.info("slate.tasks.ledger: task %s %s %s", task.id, event, detail[:120])
        return task

    async def create(self, task: Task) -> bool:
        stored = await self.store.put_new(
            f"task/{task.id}", task.model_dump(mode="json")
        )
        if stored:
            return True
        existing = await self.task(task.id)
        return existing is not None and existing.claim == task.claim

    async def accept(
        self,
        *,
        title: str,
        request: str,
        read_only: bool,
        turn_id: str | None = None,
        key: str | None = None,
    ) -> Task:
        now = self.clock()
        task_id = "t" + (digest(key) if key else uuid4().hex)
        task = Task(
            id=task_id,
            kind="background",
            title=title.strip() or "Background task",
            request=request.strip(),
            read_only=read_only,
            created_at=now,
            updated_at=now,
            claim=uuid4().hex,
            boot=self.boot,
            turn_id=turn_id,
            delivery_id=delivery_id(task_id),
            history=[Event(at=now, event="accepted", detail=title[:300])],
        )
        async with self.lock:
            if not await self.create(task):
                existing = await self.task(task_id)
                if existing is None:
                    raise LedgerError(f"Task {task_id} could not be saved")
                logger.info(
                    "slate.tasks.ledger: %s was already accepted; kept it", task_id
                )
                return existing
        logger.info("slate.tasks.ledger: accepted %s %r", task_id, task.title)
        return task

    async def begin(self, task_id: str) -> Task:
        async with self.lock:
            task = await self.require(task_id)
            if task.terminal:
                raise LedgerError(f"Task {task_id} already ended as {task.state}")
            task.state = "running"
            task.boot = self.boot
            task.attempts += 1
            return await self.save(task, "running", f"attempt {task.attempts}")

    async def attach_run(self, task_id: str, run_id: str) -> None:
        async with self.lock:
            task = await self.require(task_id)
            if task.terminal:
                return
            task.run_id = run_id
            await self.save(task, "run", run_id)

    async def finish(self, task_id: str, outcome: Outcome) -> Task:
        async with self.lock:
            task = await self.require(task_id)
            if task.terminal:
                logger.warning(
                    "slate.tasks.ledger: %s already ended as %s; kept it",
                    task_id,
                    task.state,
                )
                return task
            task.state = outcome.kind
            task.outcome = outcome
            return await self.save(task, outcome.kind, outcome.reason or "")

    async def mark_spoken(self, task_id: str, receipt: str) -> Task | None:
        async with self.lock:
            task = await self.task(task_id)
            if task is None or not task.terminal:
                return None
            if not receipt.startswith(task.delivery_id + "-"):
                return None
            if task.spoken_at is not None:
                return task
            task.spoken_at = self.clock()
            return await self.save(task, "spoken", receipt)

    async def note_delivery(self, task_id: str, result: str) -> Task | None:
        async with self.lock:
            task = await self.task(task_id)
            if task is None or task.spoken_at is not None:
                return task
            task.delivery_attempts += 1
            if result != "cancelled":
                task.unconfirmed += 1
            if task.unconfirmed >= DELIVERY_TRIES:
                task.given_up_at = self.clock()
            return await self.save(
                task, "delivery", f"{task.delivery_attempts} {result}"
            )

    async def unspoken(self) -> list[Task]:
        return [
            task
            for task in await self.tasks()
            if task.terminal and task.spoken_at is None and task.given_up_at is None
        ]

    async def unfinished(self) -> list[Task]:
        return [task for task in await self.tasks() if not task.terminal]

    async def heartbeat(self) -> None:
        await self.store.put(f"boot/{self.boot}", {"seen": self.clock()})

    async def live_boots(self) -> set[str]:
        now = self.clock()
        return {
            key.removeprefix("boot/")
            for key, value in await self.store.items("boot/")
            if now - value.get("seen", 0) < LEASE_SECONDS
        }

    async def acted(self, task_id: str) -> bool:
        return any(
            approval.task_id == task_id and approval.state == "approved"
            for approval in await self.approvals()
        )

    async def recover(self) -> list[Task]:
        rerun = []
        alive = await self.live_boots() | {self.boot}
        for task in await self.unfinished():
            if task.boot in alive:
                continue
            async with self.lock:
                task = await self.require(task.id)
                if task.terminal or task.boot in alive:
                    continue
                if (
                    task.read_only
                    and task.state == "running"
                    and task.attempts > RERUNS
                ):
                    task.state = "interrupted"
                    task.outcome = Outcome(
                        kind="interrupted",
                        summary="It was interrupted too many times to finish.",
                        reason="restart",
                    )
                    await self.save(task, "interrupted", "too many restarts")
                elif task.read_only:
                    task.interruptions += task.state == "running"
                    task.boot = self.boot
                    rerun.append(
                        await self.save(task, "rerun", "read-only after restart")
                    )
                else:
                    partly = await self.acted(task.id)
                    task.state = "interrupted"
                    task.outcome = Outcome(
                        kind="interrupted",
                        summary=(
                            "The server restarted after it was allowed to act, so "
                            "part of it may already have happened. Check before "
                            "trying again."
                            if partly
                            else "The server restarted before it finished, and "
                            "Slate does not repeat actions on its own."
                        ),
                        reason="restart_after_action" if partly else "restart",
                    )
                    await self.save(task, "interrupted", "server restart")
        return rerun

    async def require(self, task_id: str) -> Task:
        task = await self.task(task_id)
        if task is None:
            raise LedgerError(f"No task {task_id}")
        return task

    async def schedule(
        self,
        *,
        title: str,
        request: str,
        read_only: bool,
        at: float,
        every_seconds: int | None = None,
        key: str | None = None,
    ) -> Job:
        job = Job(
            id="s" + (digest(key) if key else uuid4().hex),
            title=title.strip() or "Scheduled task",
            request=request.strip(),
            read_only=read_only,
            created_at=self.clock(),
            next_at=at,
            every_seconds=every_seconds,
        )
        if not await self.store.put_new(f"job/{job.id}", job.model_dump(mode="json")):
            existing = await self.store.get(f"job/{job.id}")
            if existing is None:
                raise LedgerError(f"Job {job.id} could not be saved")
            logger.info("slate.tasks.ledger: %s was already scheduled", job.id)
            return Job.model_validate(existing)
        logger.info(
            "slate.tasks.ledger: scheduled %s %r at %.0f every %s",
            job.id,
            job.title,
            at,
            every_seconds,
        )
        return job

    async def jobs(self) -> list[Job]:
        return [
            Job.model_validate(value) for _, value in await self.store.items("job/")
        ]

    async def fire_due(self) -> list[Task]:
        now = self.clock()
        fired = []
        for job in await self.jobs():
            if not job.enabled or job.next_at > now:
                continue
            async with self.lock:
                value = await self.store.get(f"job/{job.id}")
                if value is None:
                    continue
                job = Job.model_validate(value)
                if not job.enabled or job.next_at > now:
                    continue
                due = job.next_at
                task_id = occurrence_id(job.id, due)
                task = Task(
                    id=task_id,
                    kind="scheduled",
                    title=job.title,
                    request=job.request,
                    read_only=job.read_only,
                    created_at=now,
                    updated_at=now,
                    claim=uuid4().hex,
                    boot=self.boot,
                    job_id=job.id,
                    due_at=due,
                    delivery_id=delivery_id(task_id),
                    history=[Event(at=now, event="accepted", detail=f"due {due:.0f}")],
                )
                created = await self.create(task)
                if job.every_seconds:
                    skipped = max(0, int((now - due) // job.every_seconds))
                    job.next_at = due + (skipped + 1) * job.every_seconds
                else:
                    job.enabled = False
                job.fired = [*job.fired, task_id][-FIRED_KEPT:]
                await self.store.put(f"job/{job.id}", job.model_dump(mode="json"))
            existing = None if created else await self.task(task_id)
            if created:
                logger.info("slate.tasks.ledger: job %s fired as %s", job.id, task_id)
                fired.append(task)
            elif (
                existing is not None
                and existing.state == "accepted"
                and existing.boot == self.boot
            ):
                logger.warning(
                    "slate.tasks.ledger: occurrence %s was saved but never started",
                    task_id,
                )
                fired.append(existing)
            else:
                logger.warning(
                    "slate.tasks.ledger: job %s occurrence %.0f already fired as %s",
                    job.id,
                    due,
                    task_id,
                )
        return fired

    async def next_due(self) -> float | None:
        due = [job.next_at for job in await self.jobs() if job.enabled]
        return min(due) if due else None

    async def approval(self, request_id: str) -> Approval | None:
        value = await self.store.get(f"approval/{request_id}")
        return Approval.model_validate(value) if value is not None else None

    async def approvals(self) -> list[Approval]:
        return [
            Approval.model_validate(value)
            for _, value in await self.store.items("approval/")
        ]

    async def open_approval(
        self,
        *,
        request_id: str,
        run_id: str,
        command: str,
        task_id: str | None = None,
        turn_id: str | None = None,
    ) -> Approval:
        now = self.clock()
        approval = Approval(
            request_id=request_id,
            run_id=run_id,
            command=command[:300],
            created_at=now,
            expires_at=now + APPROVAL_SECONDS,
            task_id=task_id,
            turn_id=turn_id,
            boot=self.boot,
        )
        async with self.lock:
            if not await self.store.put_new(
                f"approval/{request_id}", approval.model_dump(mode="json")
            ):
                existing = await self.approval(request_id)
                if existing is None:
                    raise LedgerError(f"Approval {request_id} vanished")
                return existing
        logger.info(
            "slate.tasks.ledger: approval %s opened for run %s: %s",
            request_id,
            run_id,
            command[:120],
        )
        return approval

    async def check(self, request_id: str, run_id: str, choice: str) -> Approval:
        if choice not in ("once", "deny"):
            raise LedgerError("Choose once or deny for this exact approval request")
        approval = await self.approval(request_id)
        if approval is None or approval.run_id != run_id:
            raise LedgerError("No such approval request for this run")
        if approval.state != "pending":
            raise LedgerError(f"This approval request is already {approval.state}")
        if self.clock() >= approval.expires_at:
            raise LedgerError("This approval request expired")
        return approval

    async def touch(self) -> int:
        touched = 0
        for key, value in await self.store.items("job/"):
            if value.get("enabled"):
                await self.store.put(key, value)
                touched += 1
        for task in await self.tasks():
            if not task.terminal or task.spoken_at is None:
                await self.store.put(f"task/{task.id}", task.model_dump(mode="json"))
                touched += 1
        return touched

    async def decide(
        self, request_id: str, run_id: str, choice: str, by: str
    ) -> Approval:
        if choice not in ("once", "deny"):
            raise LedgerError("Choose once or deny for this exact approval request")
        async with self.lock:
            approval = await self.approval(request_id)
            if approval is None or approval.run_id != run_id:
                raise LedgerError("No such approval request for this run")
            if approval.state != "pending":
                raise LedgerError(f"This approval request is already {approval.state}")
            now = self.clock()
            if now >= approval.expires_at:
                approval.state = "expired"
                approval.decided_at = now
                approval.decided_by = "expiry"
                await self.store.put(
                    f"approval/{request_id}", approval.model_dump(mode="json")
                )
                raise LedgerError("This approval request expired")
            approval.state = "approved" if choice == "once" else "denied"
            approval.decided_at = now
            approval.decided_by = by
            await self.store.put(
                f"approval/{request_id}", approval.model_dump(mode="json")
            )
        logger.info(
            "slate.tasks.ledger: approval %s %s by %s", request_id, approval.state, by
        )
        return approval

    async def close_approval(
        self, request_id: str, state: str, by: str
    ) -> Approval | None:
        async with self.lock:
            approval = await self.approval(request_id)
            if approval is None or approval.state != "pending":
                return None
            approval.state = state
            approval.decided_at = self.clock()
            approval.decided_by = by
            await self.store.put(
                f"approval/{request_id}", approval.model_dump(mode="json")
            )
        logger.info("slate.tasks.ledger: approval %s %s by %s", request_id, state, by)
        return approval

    async def expire_due(self) -> list[Approval]:
        now = self.clock()
        expired = []
        for approval in await self.approvals():
            if approval.state == "pending" and now >= approval.expires_at:
                closed = await self.close_approval(
                    approval.request_id, "expired", "expiry"
                )
                if closed is not None:
                    expired.append(closed)
        return expired

    async def pending_approvals(self) -> list[Approval]:
        now = self.clock()
        return [
            approval
            for approval in await self.approvals()
            if approval.state == "pending" and now < approval.expires_at
        ]


def digest(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:32]


def is_terminal(state: str) -> bool:
    return state in TERMINAL
