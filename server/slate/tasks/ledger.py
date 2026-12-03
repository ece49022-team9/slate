import asyncio
import hashlib
import logging
import time
from collections.abc import Callable
from uuid import uuid4

from slate.tasks import speech
from slate.tasks.records import (
    TERMINAL,
    Approval,
    ApprovalAnswer,
    Event,
    Job,
    Moot,
    Outcome,
    Task,
    TurnRecord,
    delivery_id,
    occurrence_id,
)
from slate.tasks.store import MemoryStore, Store

logger = logging.getLogger("slate.tasks.ledger")
RERUNS = 2
DELIVERY_TRIES = 8
LEASE_SECONDS = 30
UNANSWERED = ("restart", "run ended", "turn ended")
HISTORY = 40
FIRED_KEPT = 20
AUDIT_KEPT = 500
RECENT_TURNS = 4
RECENT_CHARS = 300


class LedgerError(ValueError):
    pass


class MootError(LedgerError):
    def __init__(self, state: str, why: str) -> None:
        super().__init__(f"That approval no longer applies: {why or state}")
        self.state = state
        self.why = why or state


MOOT_WHY = {
    "deciding": "another answer is already being passed on",
    "approved": "it was already approved",
    "denied": "it was already declined",
    "cancelled": "the task or turn it belonged to had already ended",
    "expired": "it had already expired",
}


class Ledger:
    def __init__(
        self,
        store: Store,
        *,
        boot: str | None = None,
        clock: Callable[[], float] = time.time,
        audits: Store | None = None,
    ) -> None:
        self.store = store
        self.boot = boot or uuid4().hex
        self.clock = clock
        self.lock = asyncio.Lock()
        self.audits = audits or MemoryStore()
        self.audit_lock = asyncio.Lock()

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

    async def mark_screen(self, task_id: str) -> Task | None:
        async with self.lock:
            task = await self.task(task_id)
            if task is None or task.has_screen:
                return task
            task = task.model_copy(update={"has_screen": True})
            await self.store.put(f"task/{task.id}", task.model_dump(mode="json"))
        return task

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

    async def keep_recent_turn(self, device_id: str, asked: str, said: str) -> None:
        key = f"recent/{device_id}"
        async with self.lock:
            kept = (await self.store.get(key) or {}).get("turns", [])
            turn = {
                "at": self.clock(),
                "asked": asked.strip()[:RECENT_CHARS],
                "said": said.strip()[:RECENT_CHARS],
            }
            await self.store.put(key, {"turns": [*kept, turn][-RECENT_TURNS:]})

    async def recent_turns(self, device_id: str, since: float) -> list[dict]:
        kept = (await self.store.get(f"recent/{device_id}") or {}).get("turns", [])
        return [turn for turn in kept if turn.get("at", 0) >= since]

    async def unfinished(self) -> list[Task]:
        return [task for task in await self.tasks() if not task.terminal]

    async def heartbeat(self) -> None:
        await self.store.put(f"boot/{self.boot}", {"seen": self.clock()})

    async def live_boots(self) -> set[str]:
        now = self.clock()
        return {
            key.removeprefix("boot/")
            for key, value in await self.store.fresh("boot/")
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
                    await self.halt(task, "Slate restarted")
        return rerun

    async def waiting_on(self, task_id: str) -> Approval | None:
        found = [
            approval
            for approval in await self.approvals()
            if approval.task_id == task_id
        ]
        if not found:
            return None
        last = max(found, key=lambda approval: approval.created_at)
        if last.state == "pending":
            return last
        if last.state == "cancelled" and last.decided_by in UNANSWERED:
            return last
        return None

    async def attach_approval(self, request_id: str, task_id: str) -> None:
        async with self.lock:
            approval = await self.approval(request_id)
            if approval is None or approval.task_id == task_id:
                return
            approval.task_id = task_id
            await self.store.put(
                f"approval/{request_id}", approval.model_dump(mode="json")
            )
        logger.info(
            "slate.tasks.ledger: approval %s belongs to %s", request_id, task_id
        )

    async def halt(self, task: Task, cause: str) -> Task:
        partly = await self.acted(task.id) or any(
            record.task_id == task.id and record.acted for record in await self.turns()
        )
        waiting = None if partly else await self.waiting_on(task.id)
        if waiting is not None:
            task.state = "interrupted"
            task.outcome = speech.interrupted(cause, waiting.command, False)
            return await self.save(task, "interrupted", cause)
        task.state = "interrupted"
        task.outcome = Outcome(
            kind="interrupted",
            summary=(
                f"{cause} after it was allowed to act, so part of it may already "
                "have happened. Check before trying again."
                if partly
                else f"{cause} before it finished, and Slate does not repeat "
                "actions on its own."
            ),
            reason="restart_after_action" if partly else "restart",
        )
        return await self.save(task, "interrupted", cause)

    async def abandon(self, task_id: str, cause: str) -> Task | None:
        async with self.lock:
            task = await self.require(task_id)
            if task.terminal:
                return None
            return await self.halt(task, cause)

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

    async def claim_decision(
        self, request_id: str, run_id: str, choice: str, by: str
    ) -> Approval:
        if choice not in ("once", "deny"):
            raise LedgerError("Choose once or deny for this exact approval request")
        async with self.lock:
            approval = await self.approval(request_id)
            if approval is None or approval.run_id != run_id:
                raise MootError("unknown", "no such approval request for this run")
            if approval.state != "pending":
                raise MootError(approval.state, MOOT_WHY.get(approval.state, ""))
            approval.state = "deciding"
            approval.decided_by = by
            await self.store.put(
                f"approval/{request_id}", approval.model_dump(mode="json")
            )
        logger.info("slate.tasks.ledger: approval %s deciding by %s", request_id, by)
        return approval

    async def touch(self) -> int:
        keys = [
            key for key, value in await self.store.fresh("job/") if value.get("enabled")
        ]
        keys += [
            key
            for key, value in await self.store.fresh("task/")
            if value.get("state") not in TERMINAL or value.get("spoken_at") is None
        ]
        keys += [
            key
            for key, value in await self.store.fresh("approval/")
            if value.get("state") in ("pending", "deciding")
        ]
        keys += [
            key
            for key, value in await self.store.fresh("turn/")
            if value.get("state") == "running"
        ]
        for key in keys:
            await self.store.get(key)
        return len(keys)

    async def close_approval(
        self,
        request_id: str,
        state: str,
        by: str,
        start: tuple[str, ...] = ("pending",),
    ) -> Approval | None:
        async with self.lock:
            approval = await self.approval(request_id)
            if approval is None or approval.state not in start:
                return None
            approval.state = state
            approval.decided_at = self.clock()
            approval.decided_by = by
            await self.store.put(
                f"approval/{request_id}", approval.model_dump(mode="json")
            )
        logger.info("slate.tasks.ledger: approval %s %s by %s", request_id, state, by)
        return approval

    async def record_moot(
        self,
        *,
        request_id: str,
        run_id: str,
        choice: str,
        by: str,
        state: str,
        why: str,
    ) -> Moot:
        approval = await self.approval(request_id)
        moot = Moot(
            id="m" + uuid4().hex,
            request_id=request_id,
            run_id=run_id,
            choice=choice,
            by=by,
            at=self.clock(),
            state=state,
            why=why,
            command=approval.command if approval else "",
            task_id=approval.task_id if approval else None,
            turn_id=approval.turn_id if approval else None,
        )
        await self.store.put(f"moot/{moot.id}", moot.model_dump(mode="json"))
        logger.warning(
            "slate.tasks.ledger: moot answer %s to %s by %s: %s",
            choice,
            request_id,
            by,
            why,
        )
        return moot

    async def moots(self) -> list[Moot]:
        found = [
            Moot.model_validate(value) for _, value in await self.store.items("moot/")
        ]
        return sorted(found, key=lambda moot: moot.at)

    async def open_approvals(self) -> list[Approval]:
        return [
            approval
            for approval in await self.approvals()
            if approval.state in ("pending", "deciding")
        ]

    async def pending_approvals(self) -> list[Approval]:
        return [
            approval
            for approval in await self.approvals()
            if approval.state == "pending"
        ]

    async def open_turn(self, record: TurnRecord) -> TurnRecord:
        record.boot = self.boot
        await self.store.put(f"turn/{record.id}", record.model_dump(mode="json"))
        logger.info(
            "slate.tasks.ledger: turn %s running: %s", record.id, record.title[:80]
        )
        return record

    async def turn(self, record_id: str) -> TurnRecord | None:
        value = await self.store.get(f"turn/{record_id}")
        return TurnRecord.model_validate(value) if value is not None else None

    async def turns(self) -> list[TurnRecord]:
        found = [
            TurnRecord.model_validate(value)
            for _, value in await self.store.items("turn/")
        ]
        return sorted(found, key=lambda record: (record.started_at, record.id))

    async def note_turn(self, record_id: str, **changes) -> TurnRecord | None:
        async with self.lock:
            record = await self.turn(record_id)
            if record is None or record.state != "running":
                return record
            record = record.model_copy(update=changes)
            if record.state != "running":
                record.ended_at = self.clock()
            await self.store.put(f"turn/{record.id}", record.model_dump(mode="json"))
        if record.state != "running":
            logger.info("slate.tasks.ledger: turn %s %s", record.id, record.state)
        return record

    async def record_answer(self, answer: ApprovalAnswer) -> None:
        await self.store.put(
            f"answer/{answer.request_id}", answer.model_dump(mode="json")
        )
        logger.info(
            "slate.tasks.ledger: approval %s answered %s by %s (%s, %s): %r",
            answer.request_id,
            answer.choice,
            answer.via,
            answer.judged_by,
            answer.confidence,
            answer.words[:80],
        )

    async def answer(self, request_id: str) -> ApprovalAnswer | None:
        value = await self.store.get(f"answer/{request_id}")
        return ApprovalAnswer.model_validate(value) if value is not None else None

    async def audit(self, session_id: str, entry: dict) -> None:
        key = f"audit/{session_id or 'unknown'}"
        async with self.audit_lock:
            trail = await self.audits.get(key) or {"session_id": session_id}
            trail["entries"] = [*trail.get("entries", []), entry][-AUDIT_KEPT:]
            trail["updated_at"] = self.clock()
            await self.audits.put(key, trail)

    async def audit_trail(self, session_id: str) -> list[dict]:
        trail = await self.audits.get(f"audit/{session_id or 'unknown'}")
        return list((trail or {}).get("entries", []))


def digest(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:32]


def is_terminal(state: str) -> bool:
    return state in TERMINAL
