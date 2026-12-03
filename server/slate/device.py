import asyncio
import hmac
import json
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from slate.access.devices import SessionBindingError, verify_session_binding
from slate.link import Link

logger = logging.getLogger("slate.device")
router = APIRouter(prefix="/device", tags=["device"])

Operation = Literal["set_orb", "show_text", "get_status"]
ErrorCode = Literal["turn_expired", "invalid_params", "unsupported"]
OutcomeKind = Literal["completed", "unsuccessful", "unable_to_continue", "interrupted"]
OPERATIONS: tuple[str, ...] = ("set_orb", "show_text", "get_status")
REQUEST_ID = re.compile(r"[0-9a-f]{32}")
SCREEN_TEXT_MAX = 64
DELIVERY_ID_MAX = 64
PLAYED_MEMORY = 16
DETAIL_WORKING = 4 * SCREEN_TEXT_MAX
DETAIL_REPLACEMENTS = {
    "\u00a0": " ",
    "\u2010": "-",
    "\u2011": "-",
    "\u2012": "-",
    "\u2013": "-",
    "\u2014": "-",
    "\u2018": "'",
    "\u2019": "'",
    "\u201c": '"',
    "\u201d": '"',
    "\u2026": "...",
    "\u2022": "-",
}
HTTP_STATUS: dict[str, int] = {
    "turn_expired": 409,
    "invalid_params": 422,
    "unsupported": 400,
}
REJECTION_DETAIL: dict[str, str] = {
    "turn_expired": "The device says this turn has ended",
    "invalid_params": "The device rejected the command's values",
    "unsupported": "The device does not support this command",
}


class DeviceModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class OrbRequest(DeviceModel):
    color: str = Field(pattern=r"^#[0-9a-fA-F]{6}$")
    radius: float = Field(ge=10, le=45, allow_inf_nan=False)


class TextRequest(DeviceModel):
    text: str = Field(max_length=SCREEN_TEXT_MAX, pattern=r"^[\x20-\x7e]*$")


class NoArguments(DeviceModel):
    pass


ARGUMENTS: dict[str, type[DeviceModel]] = {
    "set_orb": OrbRequest,
    "show_text": TextRequest,
    "get_status": NoArguments,
}


class DeviceCommand(DeviceModel):
    request_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    turn_id: str
    operation: Operation
    arguments: dict


class DeviceStatus(DeviceModel):
    request_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    ok: Literal[True] = True
    operation: Operation
    revision: int = Field(ge=0)
    state: int = Field(ge=0, le=6)
    color: str = Field(pattern=r"^#[0-9a-fA-F]{6}$")
    radius: float = Field(ge=10, le=45, allow_inf_nan=False)
    text: str = Field(max_length=SCREEN_TEXT_MAX, pattern=r"^[\x20-\x7e]*$")
    custom: bool


class RejectionError(DeviceModel):
    code: ErrorCode


class DeviceRejection(DeviceModel):
    request_id: str
    ok: Literal[False]
    error: RejectionError


class Played(DeviceModel):
    type: Literal["played"]
    delivery_id: str = Field(min_length=1, max_length=DELIVERY_ID_MAX)


class Outcome(DeviceModel):
    type: Literal["outcome"] = "outcome"
    turn_id: str = Field(min_length=1)
    kind: OutcomeKind


class Approve(DeviceModel):
    type: Literal["approve"]
    run_id: str = Field(min_length=1, max_length=64, pattern=r"^[!-~]+$")
    request_id: str = Field(min_length=1, max_length=64, pattern=r"^[!-~]+$")
    choice: Literal["once", "deny"]
    turn_id: str | None = None


class ApprovalCleared(DeviceModel):
    type: Literal["approval_cleared"] = "approval_cleared"
    request_id: str = Field(min_length=1, max_length=64, pattern=r"^[!-~]+$")
    reason: str | None = Field(default=None, max_length=32)


class DeviceRejected(Exception):
    def __init__(self, code: ErrorCode) -> None:
        super().__init__(REJECTION_DETAIL[code])
        self.code = code


def command_error(message: Any, active_turn: str) -> ErrorCode | None:
    if not isinstance(message, dict):
        return "turn_expired"
    turn = message.get("turn_id")
    if not active_turn or not isinstance(turn, str) or turn != active_turn:
        return "turn_expired"
    request_id = message.get("request_id")
    if not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id):
        return "invalid_params"
    operation = message.get("operation")
    if not isinstance(operation, str) or operation not in OPERATIONS:
        return "unsupported"
    arguments = message.get("arguments")
    if not isinstance(arguments, dict):
        return "invalid_params"
    try:
        ARGUMENTS[operation].model_validate(arguments)
    except ValidationError:
        return "invalid_params"
    return None


def rejection(request_id: Any, code: ErrorCode) -> dict:
    return {
        "type": "receipt",
        "request_id": request_id
        if isinstance(request_id, str) and REQUEST_ID.fullmatch(request_id)
        else "",
        "ok": False,
        "error": {"code": code},
    }


def outcome_message(turn_id: str, kind: OutcomeKind) -> dict:
    return Outcome(turn_id=turn_id, kind=kind).model_dump()


def screen_detail(text: str) -> str:
    clean: list[str] = []
    for character in text.split("\x00", 1)[0]:
        if len(clean) >= DETAIL_WORKING:
            break
        if " " <= character <= "~":
            piece = character
        elif character in "\n\r\t":
            piece = " "
        else:
            piece = DETAIL_REPLACEMENTS.get(character, "")
        for part in piece:
            if len(clean) >= DETAIL_WORKING:
                break
            if part == " " and (not clean or clean[-1] == " "):
                continue
            clean.append(part)
    shown = "".join(clean).rstrip(" ")
    if len(shown) <= SCREEN_TEXT_MAX:
        return shown
    sentence = 0
    for index in range(1, min(len(shown), SCREEN_TEXT_MAX + 1)):
        if shown[index - 1] in ".!?" and shown[index] == " ":
            sentence = index
    if sentence >= SCREEN_TEXT_MAX // 2:
        return shown[:sentence].rstrip(" ")
    cut = SCREEN_TEXT_MAX - 3
    while cut and shown[cut] != " ":
        cut -= 1
    if not cut:
        cut = SCREEN_TEXT_MAX - 3
    while cut and shown[cut - 1] == " ":
        cut -= 1
    return shown[:cut] + "..."


def agent_context(scope: str) -> str:
    return (
        f"This turn controls a Slate device. Its opaque scope is {scope}. "
        "Show answers through the screen block after --- in your final answer, "
        "which needs no tool call. Use the slate-device MCP SDK only when the "
        "user asks to change the orb or to show exact text right now. "
        "Only report device changes after a successful acknowledgment. "
        "Device text is printable ASCII, at most 64 characters. "
        "Orb color is #RRGGBB and radius is 10 through 45 pixels. "
        "Empty text clears the screen. A new voice turn restores the default orb. "
        "The scope expires when this turn ends."
    )


class DeviceSDK:
    def __init__(
        self,
        scope: str,
        turn_id: str,
        execute: Callable[[DeviceCommand], Awaitable[dict]],
        active: Callable[[], bool],
    ) -> None:
        self.scope = scope
        self.turn_id = turn_id
        self.execute = execute
        self.active = active

    async def command(self, operation: Operation, arguments: dict) -> DeviceStatus:
        if not self.active():
            raise ValueError("This device turn has ended")
        command = DeviceCommand(
            request_id=uuid4().hex,
            turn_id=self.turn_id,
            operation=operation,
            arguments=arguments,
        )
        raw = dict(await self.execute(command))
        raw.pop("type", None)
        if raw.get("ok") is False or "error" in raw:
            try:
                refused = DeviceRejection.model_validate(raw)
            except ValidationError as error:
                raise RuntimeError(
                    f"Device sent a malformed rejection: {raw}"
                ) from error
            if refused.request_id != command.request_id:
                raise RuntimeError("Device rejection does not match the command")
            logger.warning(
                "Device rejected %s: turn=%s request=%s code=%s",
                operation,
                self.turn_id,
                command.request_id,
                refused.error.code,
            )
            raise DeviceRejected(refused.error.code)
        receipt = DeviceStatus.model_validate(raw)
        if not self.active():
            raise ValueError("This device turn has ended")
        if (receipt.request_id, receipt.operation) != (
            command.request_id,
            command.operation,
        ):
            raise RuntimeError("Device acknowledgment does not match the command")
        logger.info(
            "Acknowledged %s: turn=%s request=%s revision=%s",
            operation,
            self.turn_id,
            receipt.request_id,
            receipt.revision,
        )
        return receipt

    async def set_orb(self, request: OrbRequest) -> DeviceStatus:
        return await self.command("set_orb", request.model_dump())

    async def show_text(self, request: TextRequest) -> DeviceStatus:
        return await self.command("show_text", request.model_dump())

    async def get_status(self) -> DeviceStatus:
        return await self.command("get_status", {})


class FirmwareDevice:
    def __init__(self, link: Link, active_turn: Callable[[], str]) -> None:
        self.link = link
        self.active_turn = active_turn
        self.lock = asyncio.Lock()

    async def execute(self, command: DeviceCommand) -> dict:
        async with self.lock:
            if command.turn_id != self.active_turn():
                raise ValueError("This device turn has ended")
            if command.operation == "set_orb":
                request = OrbRequest.model_validate(command.arguments)
                wire = f"orb {request.color[1:]} {request.radius:g}"
            elif command.operation == "show_text":
                request = TextRequest.model_validate(command.arguments)
                wire = "text " + request.text.encode("ascii").hex()
            else:
                NoArguments.model_validate(command.arguments)
                wire = "status"
            prefix = f"slate.device:{command.request_id} "
            waiting = asyncio.create_task(self.link.wait_for(prefix, seconds=5))
            try:
                await asyncio.sleep(0)
                if command.turn_id != self.active_turn():
                    raise ValueError("This device turn has ended")
                self.link.type(f"@{command.request_id} {wire}\n")
                async with asyncio.timeout(6):
                    line = await waiting
            finally:
                waiting.cancel()
                await asyncio.gather(waiting, return_exceptions=True)
            receipt = json.loads(line.split(prefix, 1)[1])
            if receipt.get("ok") is True:
                receipt["text"] = bytes.fromhex(receipt.pop("text_hex")).decode("ascii")
                for health in ("network", "cloud", "rssi"):
                    receipt.pop(health, None)
            return receipt


bearer = HTTPBearer(auto_error=False)


def scoped_device(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> DeviceSDK:
    if credentials is None:
        raise HTTPException(401, "Send the turn scope as a bearer token")
    scope = credentials.credentials
    session = request.app.state.voice.current
    if (
        session is None
        or session.closed
        or session.turn is None
        or not hmac.compare_digest(session.turn.scope.encode(), scope.encode())
    ):
        raise HTTPException(409, "This device turn has ended")
    try:
        verify_session_binding(
            request,
            bound_device_id=session.device_id,
            bound_session_id=session.id,
        )
    except SessionBindingError as error:
        logger.warning(
            "Rejected scoped device command on %s (%s): %s",
            request.url.path,
            error.code,
            error,
        )
        raise HTTPException(403, str(error)) from error
    return session.device_sdk(session.turn)


Scoped = Annotated[DeviceSDK, Depends(scoped_device)]


async def receipt(work: Awaitable[DeviceStatus]) -> DeviceStatus:
    try:
        return await work
    except DeviceRejected as error:
        raise HTTPException(HTTP_STATUS[error.code], str(error)) from error
    except ValueError as error:
        raise HTTPException(409, str(error)) from error
    except (RuntimeError, TimeoutError) as error:
        logger.warning("Device unavailable: %s", error)
        raise HTTPException(503, "Device did not acknowledge the command") from error


@router.post("/set_orb", response_model=DeviceStatus)
async def set_orb(body: OrbRequest, device: Scoped):
    return await receipt(device.set_orb(body))


@router.post("/show_text", response_model=DeviceStatus)
async def show_text(body: TextRequest, device: Scoped):
    return await receipt(device.show_text(body))


@router.get("/status", response_model=DeviceStatus)
async def get_status(device: Scoped):
    return await receipt(device.get_status())
