import hashlib
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

OutcomeKind = Literal["finished", "failed", "interrupted", "unverified"]
TaskState = Literal[
    "accepted", "running", "finished", "failed", "interrupted", "unverified"
]
TrackedTaskState = Literal["pending", "successful", "failed", "unverified"]
ApprovalState = Literal[
    "pending", "deciding", "approved", "denied", "expired", "cancelled"
]
DisplayKind = Literal["completed", "unsuccessful", "unable_to_continue", "interrupted"]
TurnRecordState = Literal["running", "answered", "cancelled", "handed_off", "reported"]
AnswerVia = Literal["voice", "button", "web", "console"]
TERMINAL: tuple[str, ...] = ("finished", "failed", "interrupted", "unverified")
UNVERIFIED_REASONS: tuple[str, ...] = (
    "restart_after_action",
    "turn_restart_after_action",
)
UNABLE = (
    "approval_denied",
    "approval_expired",
    "approval_denied_partway",
    "approval_expired_partway",
    "needs_input",
)
TITLE_LIMIT = 80
REQUEST_LIMIT = 4000
SUMMARY_LIMIT = 600


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Outcome(Record):
    kind: OutcomeKind
    summary: str = Field(default="", max_length=SUMMARY_LIMIT)
    reason: str | None = None
    evidence: str | None = None

    @property
    def display(self) -> DisplayKind:
        if self.kind == "finished":
            return "completed"
        if self.kind == "interrupted":
            return "interrupted"
        if self.reason in UNABLE:
            return "unable_to_continue"
        return "unsuccessful"


class Event(Record):
    at: float
    event: str
    detail: str = ""


class Task(Record):
    id: str
    kind: Literal["background", "scheduled"]
    title: str = Field(max_length=TITLE_LIMIT)
    request: str = Field(max_length=REQUEST_LIMIT)
    read_only: bool
    state: TaskState = "accepted"
    created_at: float
    updated_at: float
    claim: str
    boot: str
    turn_id: str | None = None
    job_id: str | None = None
    due_at: float | None = None
    attempts: int = 0
    interruptions: int = 0
    run_id: str | None = None
    outcome: Outcome | None = None
    delivery_id: str
    delivery_attempts: int = 0
    unconfirmed: int = 0
    spoken_at: float | None = None
    given_up_at: float | None = None
    has_screen: bool = False
    history: list[Event] = Field(default_factory=list)

    @property
    def terminal(self) -> bool:
        return self.state in TERMINAL

    @property
    def status(self) -> TrackedTaskState:
        return tracked_state(self.state, self.outcome)


def tracked_state(state: TaskState, outcome: Outcome | None = None) -> TrackedTaskState:
    if state in ("accepted", "running"):
        return "pending"
    if state == "finished":
        return "successful"
    if state == "unverified":
        return "unverified"
    if (
        state == "interrupted"
        and outcome is not None
        and outcome.reason in UNVERIFIED_REASONS
    ):
        return "unverified"
    return "failed"


class Job(Record):
    id: str
    title: str = Field(max_length=TITLE_LIMIT)
    request: str = Field(max_length=REQUEST_LIMIT)
    read_only: bool
    created_at: float
    next_at: float
    every_seconds: int | None = Field(default=None, ge=60)
    enabled: bool = True
    fired: list[str] = Field(default_factory=list)


class Approval(Record):
    request_id: str
    run_id: str
    command: str
    created_at: float
    expires_at: float | None = None
    state: ApprovalState = "pending"
    task_id: str | None = None
    turn_id: str | None = None
    decided_at: float | None = None
    decided_by: str | None = None
    boot: str = ""


def delivery_id(task_id: str) -> str:
    return "d" + task_id


def occurrence_id(job_id: str, due_at: float) -> str:
    key = f"job:{job_id}:{int(due_at)}"
    return "j" + hashlib.sha256(key.encode()).hexdigest()[:31]


class Moot(Record):
    id: str
    request_id: str
    run_id: str
    choice: str
    by: str
    at: float
    state: str
    why: str
    command: str = ""
    task_id: str | None = None
    turn_id: str | None = None


class TurnRecord(Record):
    id: str
    turn_id: str | None = None
    device_id: str | None = None
    title: str = Field(max_length=TITLE_LIMIT)
    request: str = Field(max_length=REQUEST_LIMIT)
    boot: str
    started_at: float
    state: TurnRecordState = "running"
    ended_at: float | None = None
    approval: str | None = None
    command: str = ""
    acted: bool = False
    task_id: str | None = None
    has_screen: bool = False


class ApprovalAnswer(Record):
    request_id: str
    run_id: str
    choice: Literal["once", "deny"]
    via: AnswerVia
    at: float
    words: str = Field(default="", max_length=400)
    judged_by: Literal["phrase", "model"] | None = None
    confidence: float | None = None
