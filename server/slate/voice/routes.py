import json
import logging
from urllib.parse import urlsplit

from fastapi import (
    APIRouter,
    HTTPException,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.requests import HTTPConnection
from pydantic import ValidationError

from slate.access.devices import OWNER_COOKIE, Principal
from slate.voice.client import STT, TTS
from slate.voice.session import Hello

logger = logging.getLogger("slate.voice.api")
router = APIRouter(tags=["voice"])
BROWSER_PROTOCOL = "slate"


def credential(socket: WebSocket) -> tuple[str, str | None]:
    scheme, _, token = socket.headers.get("authorization", "").partition(" ")
    if scheme.lower() == "bearer" and token:
        return token, None
    offered = [
        part.strip()
        for part in socket.headers.get("sec-websocket-protocol", "").split(",")
    ]
    if len(offered) == 2 and offered[0] == BROWSER_PROTOCOL:
        return offered[1], BROWSER_PROTOCOL
    return "", None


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


@router.websocket("/device/socket")
async def device_socket(socket: WebSocket) -> None:
    token, protocol = credential(socket)
    found = await principal(socket, token)
    if found is None and await socket.app.state.devices.revoked(token):
        logger.warning("Told a removed device to forget its token")
        await socket.accept(subprotocol=protocol)
        await socket.send_text(json.dumps({"type": "revoked"}))
        await socket.close(4401, "Device removed")
        return
    if found is None:
        logger.warning("Rejected device socket: missing, wrong or removed device token")
        await socket.close(4401, "Unauthorized device")
        return
    await socket.accept(subprotocol=protocol)
    try:
        hello = Hello.model_validate_json(await socket.receive_text())
    except WebSocketDisconnect:
        logger.info("Device socket closed before hello")
        return
    except (ValidationError, ValueError) as error:
        logger.warning("Rejected device socket: invalid hello: %s", error)
        await socket.close(4400, "Send hello first")
        return
    session = await socket.app.state.voice.connect(socket, hello)
    session.device_id = found.device_id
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
