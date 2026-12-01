import asyncio
import hmac
import json
import logging
import os
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from slate.access.devices import OWNER_COOKIE, DeviceError, Devices
from slate.access.eduroam import EduroamError
from slate.home import Place, PlaceError, Spot
from slate.visuals.preview import PICTURES, screen_png

logger = logging.getLogger("slate.access.api")
router = APIRouter(tags=["devices"])
SESSION_SECONDS = 365 * 86400
REQUEST_HEADER = "x-slate-request"


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SignIn(Body):
    invite: str = Field(min_length=1, max_length=256)


class Register(Body):
    verifier: str = Field(min_length=64, max_length=64)
    hardware_id: str = Field(min_length=12, max_length=12)
    name: str = Field(min_length=1, max_length=32)
    replace: bool = False


class Rename(Body):
    name: str = Field(min_length=1, max_length=32)


class RedeemClaim(Body):
    code: str = Field(min_length=16, max_length=128)
    verifier: str = Field(min_length=64, max_length=64)
    hardware_id: str = Field(min_length=12, max_length=12)
    name: str = Field(min_length=1, max_length=32)


def devices(request: Request) -> Devices:
    return request.app.state.devices


Registry = Annotated[Devices, Depends(devices)]


def failed(error: DeviceError) -> HTTPException:
    return HTTPException(error.status, str(error))


async def require_owner(request: Request, registry: Registry) -> None:
    if (
        request.method not in ("GET", "HEAD")
        and request.headers.get(REQUEST_HEADER) != "1"
    ):
        raise HTTPException(403, "Send X-Slate-Request: 1 with changes")
    if not await registry.owner(request.cookies.get(OWNER_COOKIE)):
        raise HTTPException(401, "Open your Slate setup link to sign in")


Owner = Depends(require_owner)


def service_url(request: Request) -> str:
    configured = os.getenv("SLATE_PUBLIC_URL", "").rstrip("/")
    if configured:
        return configured
    scheme = request.headers.get("x-forwarded-proto", request.url.scheme)
    return f"{scheme}://{request.headers.get('host', request.url.netloc)}"


def session_of(request: Request, device_id: str):
    session = request.app.state.voice.current
    if (
        session is not None
        and not session.closed
        and getattr(session, "device_id", None) == device_id
    ):
        return session
    return None


async def save_home(state, device_id: str | None, place: Place) -> dict:
    if device_id is None:
        device = await state.devices.set_bench_home(place)
    else:
        device = await state.devices.set_home(device_id, place)
    session = state.voice.current
    online = (
        session is not None
        and not session.closed
        and getattr(session, "device_id", None) == device_id
    )
    if online:
        try:
            await session.send_glance()
        except Exception:
            logger.exception("slate.access: could not send %s its new time", device_id)
    events = getattr(state, "events", None)
    if events is not None:
        events.publish({"type": "devices"})
    return {**device, "online": online}


def place_failed(error: PlaceError) -> HTTPException:
    return HTTPException(error.status, str(error))


@router.post("/owner/invites")
async def invite(request: Request, registry: Registry) -> dict:
    expected = os.environ.get("SLATE_OWNER_KEY", "")
    scheme, _, key = request.headers.get("authorization", "").partition(" ")
    if (
        not expected
        or scheme.lower() != "bearer"
        or not hmac.compare_digest(key.encode(), expected.encode())
    ):
        raise HTTPException(401, "Send the operator key as a bearer token")
    code = await registry.invite()
    return {"link": f"{service_url(request)}/#invite={code}"}


@router.post("/owner/session", status_code=204, response_class=Response)
async def sign_in(body: SignIn, request: Request, registry: Registry) -> Response:
    if request.headers.get(REQUEST_HEADER) != "1":
        raise HTTPException(403, "Send X-Slate-Request: 1 with changes")
    try:
        session = await registry.sign_in(body.invite)
    except DeviceError as error:
        raise failed(error) from error
    response = Response(status_code=204)
    response.set_cookie(
        OWNER_COOKIE,
        session,
        max_age=SESSION_SECONDS,
        httponly=True,
        secure=service_url(request).startswith("https://"),
        samesite="strict",
        path="/api",
    )
    return response


@router.get("/owner")
async def whoami(request: Request, registry: Registry) -> dict:
    return {"signed_in": await registry.owner(request.cookies.get(OWNER_COOKIE))}


async def build_bootstrap(request: Request, registry: Devices) -> dict:
    signed_in = await registry.owner(request.cookies.get(OWNER_COOKIE))
    if not signed_in:
        return {"signed_in": False}
    found = await registry.list()
    for device in found:
        device["online"] = session_of(request, device["id"]) is not None
    return {
        "signed_in": True,
        "origin": service_url(request),
        "devices": found,
    }


def publish_event(request: Request, event: dict) -> None:
    events = getattr(request.app.state, "events", None)
    if events is not None:
        events.publish(event)


@router.get("/events", dependencies=[Owner])
async def event_stream(request: Request) -> StreamingResponse:
    events = getattr(request.app.state, "events", None)

    async def generate():
        yield ": connected\n\n"
        if events is None:
            return
        async with events.subscribe() as queue:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=25.0)
                    yield f"data: {json.dumps(event, separators=(',', ':'))}\n\n"
                except TimeoutError:
                    yield ": ping\n\n"

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "private, no-cache, no-transform",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/bootstrap")
async def bootstrap(request: Request, response: Response, registry: Registry) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    return await build_bootstrap(request, registry)


@router.delete("/owner/session", status_code=204, response_class=Response)
async def sign_out(request: Request, registry: Registry) -> Response:
    session = request.cookies.get(OWNER_COOKIE)
    if session:
        await registry.sign_out(session)
    response = Response(status_code=204)
    response.delete_cookie(OWNER_COOKIE, path="/api")
    return response


@router.get("/service", dependencies=[Owner])
async def service(request: Request) -> dict:
    return {"origin": service_url(request)}


@router.post("/devices", dependencies=[Owner])
async def register(body: Register, request: Request, registry: Registry) -> dict:
    try:
        device_id = await registry.register(
            body.verifier, body.hardware_id, body.name, body.replace
        )
    except DeviceError as error:
        raise failed(error) from error
    if body.replace:
        stale = session_of(request, device_id)
        if stale is not None:
            await stale.socket.close(4401, "Linked again")
            await stale.close()
    device = await registry.device(device_id)
    publish_event(request, {"type": "devices"})
    return {**device, "online": session_of(request, device_id) is not None}


@router.post("/devices/claims", dependencies=[Owner])
async def create_claim(request: Request, registry: Registry) -> dict:
    claim_id, code, expires_at = await registry.create_claim()
    origin = service_url(request)
    return {
        "id": claim_id,
        "code": code,
        "origin": origin,
        "bundle": f"{origin}#{code}",
        "expires_at": expires_at,
    }


@router.get("/devices/claims/{claim_id}", dependencies=[Owner])
async def get_claim(claim_id: str, request: Request, registry: Registry) -> dict:
    found = await registry.claim_status(claim_id)
    if found is None:
        raise HTTPException(404, "No such setup code")
    device_id = found.pop("device_id", None)
    if device_id:
        device = await registry.device(device_id)
        if device is not None:
            found["device"] = {
                **device,
                "online": session_of(request, device_id) is not None,
            }
    return found


@router.post("/devices/claims/{claim_id}/confirm", dependencies=[Owner])
async def confirm_claim(claim_id: str, request: Request, registry: Registry) -> dict:
    try:
        device_id = await registry.confirm_claim(claim_id)
    except DeviceError as error:
        raise failed(error) from error
    stale = session_of(request, device_id)
    if stale is not None:
        await stale.socket.close(4401, "Linked again")
        await stale.close()
    device = await registry.device(device_id)
    publish_event(request, {"type": "claim", "id": claim_id, "status": "claimed"})
    publish_event(request, {"type": "devices"})
    return {**device, "online": session_of(request, device_id) is not None}


@router.delete("/devices/claims/{claim_id}", status_code=204, dependencies=[Owner])
async def cancel_claim(claim_id: str, request: Request, registry: Registry) -> Response:
    try:
        await registry.cancel_claim(claim_id)
    except DeviceError as error:
        raise failed(error) from error
    publish_event(request, {"type": "claim", "id": claim_id, "status": "cancelled"})
    return Response(status_code=204)


@router.post("/devices/claim")
async def redeem_claim(
    body: RedeemClaim, request: Request, response: Response, registry: Registry
) -> dict:
    try:
        result = await registry.redeem_claim(
            body.code, body.verifier, body.hardware_id, body.name
        )
    except DeviceError as error:
        raise failed(error) from error
    if result["status"] == "needs_replace":
        response.status_code = 202
    publish_event(request, {"type": "claim", "status": result["status"]})
    if result["status"] == "claimed":
        publish_event(request, {"type": "devices"})
    return result


@router.get("/devices/{device_id}", dependencies=[Owner])
async def one_device(device_id: str, request: Request, registry: Registry) -> dict:
    device = await registry.device(device_id)
    if device is None:
        raise HTTPException(404, "No such Slate")
    return {**device, "online": session_of(request, device_id) is not None}


@router.get("/devices", dependencies=[Owner])
async def list_devices(request: Request, registry: Registry) -> list[dict]:
    found = await registry.list()
    for device in found:
        device["online"] = session_of(request, device["id"]) is not None
    return found


@router.patch("/devices/{device_id}", dependencies=[Owner])
async def rename(
    device_id: str, body: Rename, request: Request, registry: Registry
) -> dict:
    try:
        updated = await registry.rename(device_id, body.name)
    except DeviceError as error:
        raise failed(error) from error
    publish_event(request, {"type": "devices"})
    return updated


@router.delete("/devices/{device_id}", status_code=204, dependencies=[Owner])
async def forget(device_id: str, request: Request, registry: Registry) -> Response:
    try:
        await registry.revoke(device_id)
    except DeviceError as error:
        raise failed(error) from error
    session = session_of(request, device_id)
    if session is not None:
        await session.send({"type": "revoked"})
        await session.socket.close(4401, "Device removed")
        await session.close()
    publish_event(request, {"type": "devices"})
    return Response(status_code=204)


@router.put("/devices/{device_id}/home", dependencies=[Owner])
async def set_home(
    device_id: str, body: Spot, request: Request, registry: Registry
) -> dict:
    if await registry.device(device_id) is None:
        raise HTTPException(404, "No such Slate")
    try:
        place = body.place()
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    return await save_home(request.app.state, device_id, place)


@router.get("/bench/home", dependencies=[Owner])
async def bench_home(registry: Registry) -> dict:
    found = await registry.bench_home()
    return {"home": found.model_dump() if found else None}


@router.put("/bench/home", dependencies=[Owner])
async def set_bench_home(body: Spot, request: Request) -> dict:
    try:
        place = body.place()
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    return await save_home(request.app.state, None, place)


@router.get("/places", dependencies=[Owner])
async def search_places(request: Request, q: str = "") -> dict:
    try:
        found = await request.app.state.places.search(q)
    except PlaceError as error:
        raise place_failed(error) from error
    return {"places": [place.model_dump() for place in found]}


@router.get("/places/near", dependencies=[Owner])
async def place_near(request: Request, latitude: float, longitude: float) -> dict:
    try:
        found = await request.app.state.places.near(latitude, longitude)
    except PlaceError as error:
        raise place_failed(error) from error
    return found.model_dump()


@router.post("/devices/{device_id}/setup", status_code=202, dependencies=[Owner])
async def reopen_setup(device_id: str, request: Request, registry: Registry) -> dict:
    if await registry.device(device_id) is None:
        raise HTTPException(404, "No such Slate")
    session = session_of(request, device_id)
    if session is None:
        raise HTTPException(409, "Slate is offline")
    await session.send({"type": "setup"})
    logger.info("slate.access: asked %s to open Bluetooth setup", device_id)
    return {"state": "opening"}


@router.get("/devices/{device_id}/turn", dependencies=[Owner])
async def latest_turn(device_id: str, request: Request, registry: Registry) -> dict:
    if await registry.device(device_id) is None:
        raise HTTPException(404, "No such Slate")
    online = session_of(request, device_id) is not None
    latest = request.app.state.voice.latest.get(device_id)
    if latest is None:
        return {"online": online}
    turn_id, report = latest
    return {
        "online": online,
        "turn_id": turn_id,
        "transcript": report["transcript"],
        "reply": report.get("reply", ""),
        **({"card": report["card"]} if "card" in report else {}),
    }


@router.get("/devices/{device_id}/turn/screen.png", dependencies=[Owner])
async def latest_screen(device_id: str, request: Request, registry: Registry):
    if await registry.device(device_id) is None:
        raise HTTPException(404, "No such Slate")
    latest = request.app.state.voice.latest.get(device_id)
    if latest is None or "card" not in latest[1]:
        raise HTTPException(404, "The last answer had no screen")
    turn_id, report = latest
    png = await asyncio.to_thread(screen_png, report["card"], PICTURES.blob(turn_id))
    if png is None:
        raise HTTPException(404, "The last answer's screen can't be drawn here")
    return Response(png, media_type="image/png", headers={"Cache-Control": "no-store"})


@router.get("/wifi/eduroam", dependencies=[Owner])
async def eduroam(
    request: Request, realm: str = "", institution: str = "", search: str = ""
) -> dict:
    directory = request.app.state.eduroam
    try:
        if search:
            return {"institutions": await directory.search(search)}
        if institution:
            return await directory.settings(institution)
        return await directory.lookup(realm)
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    except EduroamError as error:
        raise HTTPException(503, str(error)) from error
