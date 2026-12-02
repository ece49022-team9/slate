import json
import logging
from urllib.parse import urlsplit

from fastapi import (
    APIRouter,
    HTTPException,
    Request,
    WebSocket,
)
from fastapi.requests import HTTPConnection
from pydantic import ValidationError

from slate.access.devices import OWNER_COOKIE, Principal, digest
from slate.voice.client import STT, TTS
from slate.voice.session import Hello

logger = logging.getLogger("slate.voice.api")
router = APIRouter(tags=["voice"])
BROWSER_PROTOCOL = "slate"
REMOVED = 4401
REFUSED = 4403
BAD_HELLO = 4400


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
    if request.app.state.voice.session(found.device_id) is None:
        raise HTTPException(
            403, "Only the owner, the operator or the connected Slate can do this"
        )
    return found


async def require_device(request: Request) -> Principal:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    found = await principal(request, token if scheme.lower() == "bearer" else "")
    if found is None:
        raise HTTPException(401, "Send the device token as a bearer token")
    return found


@router.get("/voice/engines")
async def engines(request: Request) -> dict[str, str]:
    await require_device(request)
    return {"stt": STT, "tts": TTS}


@router.get("/voice/reports")
async def reports(request: Request, device_id: str | None = None) -> dict[str, dict]:
    found = await require_current(request)
    voice = request.app.state.voice
    if found.kind == "device":
        session = voice.session(found.device_id)
    elif device_id is not None:
        session = voice.session(device_id)
    else:
        session = voice.newest()
    if session is None:
        return {}
    found = dict(session.reports)
    if session.call is not None:
        found[session.call.id] = session.call.report()
    return found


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
    if found.device_id is not None and await socket.app.state.devices.revoked(token):
        await tell_removed(socket)
        return
    session = await socket.app.state.voice.connect(socket, hello, found.device_id)
    session.verifier = digest(token) if found.device_id is not None else None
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
    try:
        await session.serve()
    finally:
        if found.device_id is not None:
            await socket.app.state.devices.seen(found.device_id)
            logger.info("Device %s went offline; last seen now", found.device_id)
