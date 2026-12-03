import hmac
import logging
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, model_validator

from slate.access.devices import (
    DeviceError,
    SessionBindingError,
    verify_session_binding,
)
from slate.access.routes import Owner, save_home
from slate.agent.agent import agent_key
from slate.home import QUERY_LIMIT, PlaceError
from slate.tasks.ledger import Ledger, LedgerError, MootError
from slate.tasks.records import REQUEST_LIMIT, SUMMARY_LIMIT, TITLE_LIMIT, Approval
from slate.tasks.service import RECENT_KEPT, Tasks
from slate.visuals.saved_screens import valid_id
from slate.voice.routes import require_current
from slate.voice.session import tool_fields
from slate.weather import Weather, WeatherError, for_agent

logger = logging.getLogger("slate.tasks.api")
router = APIRouter(tags=["tasks"])
bearer = HTTPBearer(auto_error=False)


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TaskRequest(Body):
    title: str = Field(min_length=1, max_length=TITLE_LIMIT)
    request: str = Field(min_length=1, max_length=REQUEST_LIMIT)
    read_only: bool


class ScheduleRequest(TaskRequest):
    at: datetime | None = None
    in_seconds: int | None = Field(default=None, ge=0, le=366 * 86400)
    every_seconds: int | None = Field(default=None, ge=60, le=366 * 86400)

    @model_validator(mode="after")
    def one_time(self) -> "ScheduleRequest":
        if (self.at is None) == (self.in_seconds is None):
            raise ValueError("Give exactly one of at or in_seconds")
        if self.at is not None and self.at.tzinfo is None:
            raise ValueError("at needs a time zone, such as 2026-12-01T09:00:00-05:00")
        return self


class OutcomeReport(Body):
    status: Literal["finished", "failed"]
    summary: str = Field(min_length=1, max_length=SUMMARY_LIMIT)
    evidence: str = Field(default="", max_length=1000)


NO_HOME = (
    "No place was named and this Slate has no home yet. Ask the user which city, "
    "then save it with set_home_location."
)


class WeatherRequest(Body):
    place: str = Field(default="", max_length=120)
    unit: Literal["fahrenheit", "celsius"] | None = None


class HomeRequest(Body):
    place: str = Field(min_length=1, max_length=QUERY_LIMIT)


class GuardDecision(Body):
    tool: str = Field(min_length=1, max_length=200)
    label: str = Field(default="", max_length=200)
    url: str = Field(default="", max_length=500)
    decision: Literal["asked", "passed", "blocked"]
    reason: str = Field(default="", max_length=300)
    session_id: str = Field(default="", max_length=128)
    task_id: str = Field(default="", max_length=128)
    checked: bool = True
    at: float


class ApprovalChoice(Body):
    run_id: str = Field(min_length=1, max_length=256)
    choice: Literal["once", "deny"]


async def waiting(ledger: Ledger, approval: Approval) -> dict:
    task = await ledger.task(approval.task_id) if approval.task_id else None
    return {
        **approval.model_dump(
            mode="json",
            include={
                "request_id",
                "run_id",
                "command",
                "created_at",
                "task_id",
                "turn_id",
            },
        ),
        "title": task.title if task else None,
    }


def tasks(request: Request) -> Tasks:
    return request.app.state.tasks


def weather(request: Request) -> Weather:
    return request.app.state.weather


def scope(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> str:
    if credentials is None:
        raise HTTPException(401, "Send the turn scope as a bearer token")
    token = credentials.credentials
    entry = request.app.state.tasks.scope(token)
    if entry is not None:
        try:
            verify_session_binding(
                request,
                bound_device_id=entry.device_id,
                bound_session_id=entry.session_id,
            )
        except SessionBindingError as error:
            logger.warning(
                "Rejected scoped request on %s (%s): %s",
                request.url.path,
                error.code,
                error,
            )
            raise HTTPException(403, str(error)) from error
    return token


def hermes(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> None:
    try:
        expected = agent_key()
    except OSError as error:
        logger.error("slate.tasks: no agent key to check the guard with: %r", error)
        raise HTTPException(503, "Slate has no agent key") from error
    given = credentials.credentials if credentials else ""
    if not hmac.compare_digest(given.encode(), expected.encode()):
        logger.warning("slate.tasks: refused a guard decision without the agent key")
        raise HTTPException(401, "Send the agent key as a bearer token")


Service = Annotated[Tasks, Depends(tasks)]
Scoped = Annotated[str, Depends(scope)]


@router.post("/tasks")
async def start_task(body: TaskRequest, service: Service, token: Scoped) -> dict:
    try:
        task = await service.accept(token, body.title, body.request, body.read_only)
    except LedgerError as error:
        raise HTTPException(409, str(error)) from error
    return {
        "task_id": task.id,
        "state": task.state,
        "note": "Accepted and saved. Slate tells the user it started and reports "
        "the result when it ends, so do not repeat either.",
    }


@router.post("/schedules")
async def schedule_task(body: ScheduleRequest, service: Service, token: Scoped) -> dict:
    now = service.clock()
    at = body.at.timestamp() if body.at is not None else now + (body.in_seconds or 0)
    try:
        job = await service.schedule(
            token, body.title, body.request, body.read_only, at, body.every_seconds
        )
    except LedgerError as error:
        raise HTTPException(409, str(error)) from error
    return {
        "job_id": job.id,
        "next_at": datetime.fromtimestamp(job.next_at).astimezone().isoformat(),
        "note": "Scheduled. Slate tells the user, so do not repeat it.",
    }


@router.post("/outcome")
async def report_outcome(body: OutcomeReport, service: Service, token: Scoped) -> dict:
    try:
        service.report(token, body.status, body.summary, body.evidence)
    except LedgerError as error:
        raise HTTPException(409, str(error)) from error
    return {
        "recorded": True,
        "note": "Slate checks the evidence against your tool results before "
        "telling the user.",
    }


@router.post("/weather")
async def look_up_weather(
    body: WeatherRequest,
    service: Service,
    token: Scoped,
    forecasts: Annotated[Weather, Depends(weather)],
) -> dict:
    entry = service.scope(token)
    if entry is None:
        raise HTTPException(409, "This turn or task has ended")
    try:
        if body.place.strip():
            forecast = await forecasts.lookup(body.place, body.unit or "fahrenheit")
        else:
            home = entry.place or await service.home()
            if home is None:
                raise HTTPException(422, NO_HOME)
            forecast = await forecasts.at_home(home, body.unit)
    except WeatherError as error:
        raise HTTPException(422, str(error)) from error
    try:
        await service.weather(token, forecast)
    except LedgerError as error:
        raise HTTPException(409, str(error)) from error
    return for_agent(forecast)


@router.post("/home")
async def set_home(
    body: HomeRequest, request: Request, service: Service, token: Scoped
) -> dict:
    try:
        entry = service.require_home_turn(token)
    except LedgerError as error:
        raise HTTPException(409, str(error)) from error
    try:
        place = await request.app.state.places.best(body.place)
    except PlaceError as error:
        raise HTTPException(error.status, str(error)) from error
    if service.scope(token) is not entry:
        logger.warning(
            "slate.tasks: turn %s ended while %s was looked up; home not changed",
            entry.turn_id,
            place.label,
        )
        raise HTTPException(
            409, "This turn ended before the place was found, so nothing was saved"
        )
    try:
        await save_home(request.app.state, entry.device_id, place)
    except DeviceError as error:
        logger.warning(
            "slate.tasks: turn %s could not move Slate %s: %s",
            entry.turn_id,
            entry.device_id,
            error,
        )
        raise HTTPException(error.status, str(error)) from error
    entry.place = place
    logger.info(
        "slate.tasks: turn %s moved its Slate to %s", entry.turn_id, place.label
    )
    return {
        "saved": place.label,
        "time_zone": place.time_zone,
        "note": f"Saved. Slate's home is now {place.label}. Tell the user in a few "
        "words, and if that is not the place they meant, ask which one.",
    }


@router.post("/guard/decisions", dependencies=[Depends(hermes)])
async def guard_decision(body: GuardDecision, service: Service) -> dict:
    entry = await service.guarded(body.model_dump())
    return {"recorded": True, "task_id": entry["task_id"], "turn_id": entry["turn_id"]}


def step_label(tool: str) -> str:
    return tool_fields(tool).get("label", "Using a tool")


@router.get("/tasks/status")
async def task_status(service: Service, token: Scoped) -> dict:
    try:
        status = await service.status(token, step_label)
    except LedgerError as error:
        raise HTTPException(409, str(error)) from error
    return {
        **status,
        "note": "These are Slate's own records. Answer only from them: a running "
        "task is not done yet, a task waiting for approval needs the user's OK, "
        "only a finished outcome means it worked, and unverified means Slate "
        "could not confirm it worked.",
    }


@router.get("/tasks")
async def list_tasks(request: Request, service: Service) -> dict:
    await require_current(request)
    return await service.snapshot()


@router.post("/approvals/{request_id}")
async def decide(
    request_id: str, body: ApprovalChoice, request: Request, service: Service
) -> dict:
    await require_current(request)
    try:
        approval = await service.decide(request_id, body.run_id, body.choice, "console")
    except MootError as error:
        raise HTTPException(
            409, {"moot": True, "state": error.state, "message": str(error)}
        ) from error
    except LedgerError as error:
        raise HTTPException(409, str(error)) from error
    except Exception as error:
        logger.warning("Approval %s did not reach the agent: %r", request_id, error)
        raise HTTPException(502, "The agent did not take the approval") from error
    return approval.model_dump(mode="json")


@router.get("/owner/tasks", dependencies=[Owner])
async def owner_tasks(request: Request, service: Service) -> dict:
    web_config = getattr(request.app.state, "web_config", None)
    limit = (
        web_config["tasks"]["recent_history_limit"]
        if isinstance(web_config, dict)
        else RECENT_KEPT
    )
    return await service.recent_history(limit)


@router.get("/owner/tasks/{task_id}/screen.png", dependencies=[Owner])
async def owner_task_screen(task_id: str, service: Service) -> Response:
    if not valid_id(task_id):
        raise HTTPException(404, "No screen for this task")
    png = await service.screen_for_task(task_id)
    if png is None:
        raise HTTPException(404, "No screen for this task")
    return Response(
        png,
        media_type="image/png",
        headers={"Cache-Control": "private, max-age=3600"},
    )


@router.get("/owner/approvals", dependencies=[Owner])
async def owner_approvals(service: Service) -> dict:
    found = await service.ledger.pending_approvals()
    found.sort(key=lambda approval: (approval.created_at, approval.request_id))
    return {
        "approvals": [await waiting(service.ledger, approval) for approval in found]
    }


@router.post("/owner/approvals/{request_id}", dependencies=[Owner])
async def owner_decide(request_id: str, body: ApprovalChoice, service: Service) -> dict:
    try:
        approval = await service.decide(request_id, body.run_id, body.choice, "web")
    except MootError as error:
        logger.info("slate.tasks.api: web answer to %s was moot: %s", request_id, error)
        raise HTTPException(409, str(error)) from error
    except LedgerError as error:
        raise HTTPException(409, str(error)) from error
    except Exception as error:
        logger.warning("Web approval %s did not reach the agent: %r", request_id, error)
        raise HTTPException(
            502, "Slate couldn't pass your answer on. Try again."
        ) from error
    return {"request_id": approval.request_id, "state": approval.state}
