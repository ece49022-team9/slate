import asyncio
import hmac
import json
import logging
from typing import Literal
from urllib.parse import urlsplit

from fastapi import (
    APIRouter,
    HTTPException,
    Request,
    WebSocket,
)
from fastapi.requests import HTTPConnection
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from slate.access.devices import (
    OWNER_COOKIE,
    Principal,
    SessionBindingError,
    digest,
    verify_session_binding,
)
from slate.access.routes import Owner, Registry, session_of
from slate.voice.client import STT, TTS
from slate.voice.session import Hello

logger = logging.getLogger("slate.voice.api")
router = APIRouter(tags=["voice"])
BROWSER_PROTOCOL = "slate"
REMOVED = 4401
REFUSED = 4403
BAD_HELLO = 4400


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    volume: int | None = Field(default=None, ge=10, le=100)
    mute: Literal[True] | None = None

    @model_validator(mode="after")
    def something(self) -> "Settings":
        if self.volume is None and self.mute is None:
            raise ValueError("Send volume, mute or both; only the device can unmute")
        return self


def credential(socket: WebSocket) -> tuple[str, str | None]:
    scheme, _, token = socket.headers.get("authorization", "").partition(" ")
    if scheme.lower() == "bearer" and token:
        return token, None
    offered = offered_protocols(socket)
    if len(offered) == 2 and offered[0] == BROWSER_PROTOCOL:
        return offered[1], BROWSER_PROTOCOL
    return "", None


def offered_protocols(socket: WebSocket) -> list[str]:
    return [
        part.strip()
        for part in socket.headers.get("sec-websocket-protocol", "").split(",")
    ]


async def refuse(socket: WebSocket, protocol: str | None, reason: str) -> None:
    if protocol is None and BROWSER_PROTOCOL in offered_protocols(socket):
        protocol = BROWSER_PROTOCOL
    await socket.accept(subprotocol=protocol)
    await socket.close(REFUSED, reason)


async def tell_removed(socket: WebSocket) -> None:
    logger.warning("Told a removed device to forget its token")
    await socket.send_text(json.dumps({"type": "revoked"}))
    await socket.close(REMOVED, "Device removed")


async def principal(connection: HTTPConnection, token: str) -> Principal | None:
    devices = connection.app.state.devices
    found = await devices.authenticate(token)
    if found is not None:
        return found
    session = connection.cookies.get(OWNER_COOKIE)
    origin = connection.headers.get("origin")
    host = connection.headers.get("host", "")
    if origin is not None and urlsplit(origin).netloc != host:
        return None
    if await devices.owner(session):
        return Principal("owner")
    return None


async def require_current(request: Request) -> Principal:
    found = await require_device(request)
    if found.kind in ("owner", "bench"):
        return found
    session = request.app.state.voice.current
    if session is None or session.closed or session.device_id != found.device_id:
        raise HTTPException(
            403, "Only the owner, the operator or the connected Slate can do this"
        )
    return found


async def require_device(request: Request) -> Principal:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    found = await principal(request, token if scheme.lower() == "bearer" else "")
    if found is None:
        raise HTTPException(401, "Send the device token as a bearer token")
    session = request.app.state.voice.current
    if session is not None and session.closed:
        session = None
    if found.kind == "device":
        bound_device_id = found.device_id
        bound_session_id = (
            session.id
            if session is not None and session.device_id == found.device_id
            else None
        )
    else:
        bound_device_id = session.device_id if session is not None else None
        bound_session_id = session.id if session is not None else None
    try:
        verify_session_binding(
            request,
            bound_device_id=bound_device_id,
            bound_session_id=bound_session_id,
        )
    except SessionBindingError as error:
        logger.warning(
            "Rejected device HTTP request on %s (%s): %s",
            request.url.path,
            error.code,
            error,
        )
        raise HTTPException(403, str(error)) from error
    return found


@router.get("/voice/engines")
async def engines(request: Request) -> dict[str, str]:
    await require_device(request)
    return {"stt": STT, "tts": TTS}


@router.get("/voice/reports")
async def reports(request: Request) -> dict[str, dict]:
    await require_current(request)
    session = request.app.state.voice.current
    if session is None:
        return {}
    found = dict(session.reports)
    if session.call is not None:
        found[session.call.id] = session.call.report()
    return found


def device_settings(session) -> dict:
    if session is None:
        return {"online": False, "supported": False}
    supported = session.resting is not None
    return {
        "online": True,
        "supported": supported,
        "volume": session.volume if supported else None,
        "muted": session.muted if supported else None,
    }


@router.get("/devices/{device_id}/settings", dependencies=[Owner])
async def read_settings(device_id: str, request: Request, registry: Registry) -> dict:
    if await registry.device(device_id) is None:
        raise HTTPException(404, "No such Slate")
    return device_settings(session_of(request, device_id))


@router.post("/devices/{device_id}/settings", dependencies=[Owner])
async def change_settings(
    device_id: str, body: Settings, request: Request, registry: Registry
) -> dict:
    if await registry.device(device_id) is None:
        raise HTTPException(404, "No such Slate")
    session = session_of(request, device_id)
    if session is None:
        raise HTTPException(409, "Slate is offline")
    if session.resting is None:
        logger.warning("Slate %s has firmware that cannot take settings", device_id)
        raise HTTPException(409, "This Slate needs a firmware update for settings")
    await session.settings(body.volume, bool(body.mute))
    logger.info(
        "slate.voice: owner set %s volume %s mute %s", device_id, body.volume, body.mute
    )
    return {**device_settings(session), "muted": session.muted or bool(body.mute)}


@router.websocket("/device/socket")
async def device_socket(socket: WebSocket) -> None:
    token, protocol = credential(socket)
    found = await principal(socket, token)
    if found is None and await socket.app.state.devices.revoked(token):
        await socket.accept(subprotocol=protocol)
        await tell_removed(socket)
        return
    if found is None:
        reason = "Unknown device token" if token else "Missing device token"
        logger.warning("Rejected device socket: %s", reason.lower())
        await refuse(socket, protocol, reason)
        return
    try:
        verify_session_binding(
            socket,
            bound_device_id=found.device_id,
            bound_session_id=None,
        )
    except SessionBindingError as error:
        logger.warning("Rejected device socket (%s): %s", error.code, error)
        await refuse(socket, protocol, str(error))
        return
    await socket.accept(subprotocol=protocol)
    message = await socket.receive()
    if message["type"] == "websocket.disconnect":
        logger.info("Device socket closed before hello")
        return
    try:
        if message.get("text") is None:
            raise ValueError("the first frame was not text")
        hello = Hello.model_validate_json(message["text"])
    except (ValidationError, ValueError) as error:
        logger.warning("Rejected device socket: invalid hello: %s", error)
        await socket.close(BAD_HELLO, "Send hello first")
        return
    if hello.device_id is not None and (
        found.device_id is None
        or not hmac.compare_digest(hello.device_id, found.device_id)
    ):
        reason = "Device identity does not match authenticated session"
        logger.warning("Rejected device socket hello: %s", reason)
        await socket.send_text(
            json.dumps(
                {"type": "error", "code": "identity_mismatch", "message": reason}
            )
        )
        await socket.close(REFUSED, reason)
        return
    if hello.session_id is not None:
        reason = "Session identifier does not match authenticated session"
        logger.warning("Rejected device socket hello: %s", reason)
        await socket.send_text(
            json.dumps({"type": "error", "code": "session_mismatch", "message": reason})
        )
        await socket.close(REFUSED, reason)
        return
    if found.device_id is not None and await socket.app.state.devices.revoked(token):
        await tell_removed(socket)
        return
    session = await socket.app.state.voice.connect(
        socket,
        hello,
        device_id=found.device_id,
        verifier=digest(token) if found.device_id is not None else None,
    )
    if found.device_id is not None and await socket.app.state.devices.revoked(token):
        await tell_removed(socket)
        await session.close()
        return
    if found.device_id is not None:
        await socket.app.state.devices.seen(found.device_id)
        events = getattr(socket.app.state, "events", None)
        if events is not None:
            events.publish(
                {"type": "device", "device_id": found.device_id, "online": True}
            )
    logger.info(
        "Device %s connected at %s Hz with %s audio",
        session.id,
        hello.rate,
        hello.codec,
    )

    async def gone() -> None:
        await session.close()
        if found.device_id is not None:
            await socket.app.state.devices.seen(found.device_id)
            logger.info("Device %s went offline; last seen now", found.device_id)

    try:
        await session.serve()
    finally:
        await asyncio.shield(asyncio.ensure_future(gone()))
