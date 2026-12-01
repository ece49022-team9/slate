import argparse
import asyncio
import hashlib
import json
import secrets
import ssl
import statistics
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from slate.access.devices import OWNER_COOKIE
from slate.stack import APP, SETTINGS
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

CHANGE = {"X-Slate-Request": "1"}
HELLO = json.dumps({"type": "hello", "rate": 16000, "codec": "pcm", "mcu": "probe"})


@dataclass
class Expect:
    status: int = 101
    frames: list[dict] = field(default_factory=list)
    code: int | None = None
    reason: str | None = None
    glance: bool = False


@dataclass
class Outcome:
    case: str
    status: int | None = None
    subprotocol: str | None = None
    frames: list = field(default_factory=list)
    code: int | None = None
    reason: str | None = None
    error: str | None = None
    elapsed_ms: int = 0
    passed: bool = False


def verifier(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def hardware_id() -> str:
    return secrets.token_hex(6)


async def attempt(
    case: str,
    socket_url: str,
    expect: Expect,
    headers: dict | None = None,
    subprotocols: list[str] | None = None,
    origin: str | None = None,
    send: list[str | bytes] | None = None,
    stay_s: float = 0.0,
    compression: str | None = None,
) -> Outcome:
    outcome = Outcome(case)
    started = time.monotonic()
    try:
        async with connect(
            socket_url,
            additional_headers=headers or {},
            subprotocols=subprotocols,
            origin=origin,
            open_timeout=20,
            close_timeout=10,
            compression=compression,
            proxy=None,
            ssl=ssl.create_default_context() if socket_url.startswith("wss:") else None,
        ) as socket:
            outcome.status = socket.response.status_code
            outcome.subprotocol = socket.subprotocol
            for message in send or []:
                await socket.send(message)
            deadline = time.monotonic() + (stay_s or 10)
            while True:
                remaining = deadline - time.monotonic()
                try:
                    message = await asyncio.wait_for(
                        socket.recv(), max(remaining, 0.05)
                    )
                except TimeoutError:
                    if stay_s:
                        await socket.close(1000, "probe done")
                        outcome.code = socket.close_code
                        outcome.reason = socket.close_reason
                    else:
                        outcome.error = "no close within the deadline"
                    break
                if isinstance(message, bytes):
                    outcome.frames.append({"binary": len(message)})
                else:
                    outcome.frames.append(json.loads(message))
    except InvalidStatus as error:
        outcome.status = error.response.status_code
        outcome.error = error.response.body.decode(errors="replace")[:200]
    except ConnectionClosed as error:
        if error.rcvd is not None:
            outcome.code = error.rcvd.code
            outcome.reason = error.rcvd.reason
        elif error.sent is not None:
            outcome.code = error.sent.code
            outcome.reason = error.sent.reason
        else:
            outcome.error = "closed without a close frame"
    except Exception as error:
        outcome.error = f"{type(error).__name__}: {error}"
    outcome.elapsed_ms = round((time.monotonic() - started) * 1000)
    expected_frames = [
        frame for frame in outcome.frames if frame.get("type") != "glance"
    ]
    outcome.passed = (
        outcome.status == expect.status
        and expected_frames == expect.frames
        and outcome.code == expect.code
        and (expect.reason is None or outcome.reason == expect.reason)
        and (not expect.glance or len(expected_frames) < len(outcome.frames))
    )
    return outcome


class Owner:
    def __init__(self, base: str, owner_key: str) -> None:
        self.client = httpx.AsyncClient(base_url=base, timeout=30)
        self.owner_key = owner_key

    async def sign_in(self) -> None:
        invited = await self.client.post(
            "/api/owner/invites",
            headers={"Authorization": f"Bearer {self.owner_key}"},
        )
        invited.raise_for_status()
        code = invited.json()["link"].split("#invite=", 1)[1]
        signed = await self.client.post(
            "/api/owner/session", json={"invite": code}, headers=CHANGE
        )
        signed.raise_for_status()

    async def link(self, hardware: str, replace: bool = False) -> tuple[str, str]:
        token = secrets.token_urlsafe(32)
        response = await self.client.post(
            "/api/devices",
            json={
                "verifier": verifier(token),
                "hardware_id": hardware,
                "name": "Refusal probe",
                "replace": replace,
            },
            headers=CHANGE,
        )
        response.raise_for_status()
        return token, response.json()["id"]

    async def relink(self, hardware: str, token: str) -> str:
        response = await self.client.post(
            "/api/devices",
            json={
                "verifier": verifier(token),
                "hardware_id": hardware,
                "name": "Refusal probe",
                "replace": True,
            },
            headers=CHANGE,
        )
        response.raise_for_status()
        return response.json()["id"]

    async def forget(self, device_id: str) -> None:
        response = await self.client.delete(f"/api/devices/{device_id}", headers=CHANGE)
        if response.status_code not in (204, 404):
            response.raise_for_status()

    async def close(self) -> None:
        await self.client.aclose()


def socket_address(base: str) -> str:
    parts = urlsplit(base)
    scheme = "wss" if parts.scheme == "https" else "ws"
    return f"{scheme}://{parts.netloc}/api/device/socket"


async def removed_while_streaming(
    case: str, address: str, owner: Owner, compression: str | None
) -> Outcome:
    outcome = Outcome(case)
    token, device_id = await owner.link(hardware_id())
    started = time.monotonic()
    try:
        async with connect(
            address,
            additional_headers={"Authorization": f"Bearer {token}"},
            compression=compression,
            proxy=None,
            open_timeout=20,
        ) as socket:
            outcome.status = socket.response.status_code
            await socket.send(HELLO)

            async def microphone() -> None:
                while True:
                    await socket.send(b"\x00" * 640)
                    await asyncio.sleep(0.02)

            streaming = asyncio.create_task(microphone())
            await asyncio.sleep(1)
            removal = asyncio.create_task(owner.forget(device_id))
            try:
                while True:
                    message = await asyncio.wait_for(socket.recv(), 15)
                    if isinstance(message, str):
                        outcome.frames.append(json.loads(message))
            finally:
                streaming.cancel()
                await removal
    except ConnectionClosed as error:
        if error.rcvd is not None:
            outcome.code = error.rcvd.code
            outcome.reason = error.rcvd.reason
        else:
            outcome.error = "closed without a close frame"
    except Exception as error:
        outcome.error = f"{type(error).__name__}: {error}"
    outcome.elapsed_ms = round((time.monotonic() - started) * 1000)
    texts = [frame for frame in outcome.frames if frame.get("type") != "glance"]
    outcome.passed = (
        outcome.status == 101
        and texts == [{"type": "revoked"}]
        and (outcome.code, outcome.reason) == (4401, "Device removed")
    )
    return outcome


async def repeated_relink(case: str, address: str, owner: Owner) -> Outcome:
    outcome = Outcome(case)
    hardware = hardware_id()
    await owner.link(hardware)
    token = secrets.token_urlsafe(32)
    started = time.monotonic()
    device_id = await owner.relink(hardware, token)
    try:
        async with connect(
            address,
            additional_headers={"Authorization": f"Bearer {token}"},
            compression=None,
            proxy=None,
            open_timeout=20,
        ) as socket:
            outcome.status = socket.response.status_code
            await socket.send(HELLO)
            await asyncio.sleep(1)
            await owner.relink(hardware, token)
            await socket.send(json.dumps({"type": "approve"}))
            while True:
                frame = json.loads(await asyncio.wait_for(socket.recv(), 10))
                outcome.frames.append(frame)
                if frame.get("type") == "error":
                    break
            await socket.close(1000, "probe done")
            outcome.code = socket.close_code
    except ConnectionClosed as error:
        received = error.rcvd
        outcome.code = received.code if received else None
        outcome.reason = received.reason if received else None
    except Exception as error:
        outcome.error = f"{type(error).__name__}: {error}"
    finally:
        await owner.forget(device_id)
    outcome.elapsed_ms = round((time.monotonic() - started) * 1000)
    outcome.passed = (
        outcome.status == 101
        and outcome.code == 1000
        and any(frame.get("type") == "error" for frame in outcome.frames)
    )
    return outcome


async def relinked_while_connected(
    case: str, address: str, owner: Owner, compression: str | None
) -> Outcome:
    outcome = Outcome(case)
    hardware = hardware_id()
    old, device_id = await owner.link(hardware)
    started = time.monotonic()
    try:
        async with connect(
            address,
            additional_headers={"Authorization": f"Bearer {old}"},
            compression=compression,
            proxy=None,
            open_timeout=20,
        ) as socket:
            outcome.status = socket.response.status_code
            await socket.send(HELLO)
            await asyncio.sleep(1)
            await owner.relink(hardware, secrets.token_urlsafe(32))
            while True:
                message = await asyncio.wait_for(socket.recv(), 15)
                if isinstance(message, str):
                    outcome.frames.append(json.loads(message))
    except ConnectionClosed as error:
        received = error.rcvd
        outcome.code = received.code if received else None
        outcome.reason = received.reason if received else None
    except Exception as error:
        outcome.error = f"{type(error).__name__}: {error}"
    finally:
        await owner.forget(device_id)
    outcome.elapsed_ms = round((time.monotonic() - started) * 1000)
    texts = [frame for frame in outcome.frames if frame.get("type") != "glance"]
    outcome.passed = (
        outcome.status == 101
        and texts == [{"type": "revoked"}]
        and (outcome.code, outcome.reason) == (4401, "Linked again")
    )
    return outcome


def refusal(reason: str) -> Expect:
    return Expect(code=4403, reason=reason)


async def suite(
    label: str, base: str, owner: Owner | None, compression: str | None
) -> list[Outcome]:
    address = socket_address(base)
    host = urlsplit(base).netloc
    outcomes: list[Outcome] = []

    async def probe(case: str, expect: Expect, **options) -> None:
        outcomes.append(
            await attempt(
                f"{label}: {case}", address, expect, compression=compression, **options
            )
        )

    def bearer(token: str) -> dict:
        return {"Authorization": f"Bearer {token}"}

    await probe("missing token", refusal("Missing device token"))
    await probe(
        "wrong token",
        refusal("Unknown device token"),
        headers=bearer(secrets.token_urlsafe(32)),
    )
    await probe(
        "oversized token", refusal("Unknown device token"), headers=bearer("x" * 300)
    )
    await probe(
        "browser subprotocol with a wrong token",
        refusal("Unknown device token"),
        subprotocols=["slate", secrets.token_urlsafe(32)],
    )
    await probe(
        "browser from a foreign origin",
        refusal("Missing device token"),
        origin="https://evil.example",
    )
    if owner is None:
        return outcomes
    removed_frames = [{"type": "revoked"}]
    removed, removed_id = await owner.link(hardware_id())
    await owner.forget(removed_id)
    await probe(
        "removed device",
        Expect(frames=removed_frames, code=4401, reason="Device removed"),
        headers=bearer(removed),
    )
    hardware = hardware_id()
    old, relinked_id = await owner.link(hardware)
    current, _ = await owner.link(hardware, replace=True)
    await probe(
        "token replaced by a relink",
        Expect(frames=removed_frames, code=4401, reason="Device removed"),
        headers=bearer(old),
    )
    await probe(
        "browser subprotocol for a removed device",
        Expect(frames=removed_frames, code=4401, reason="Device removed"),
        subprotocols=["slate", removed],
    )
    for case, message in (
        ("hello of the wrong type", json.dumps({"type": "start"})),
        ("hello that is not JSON", "hello"),
        ("binary frame before hello", b"\x00" * 320),
    ):
        await probe(
            case,
            Expect(code=4400, reason="Send hello first"),
            headers=bearer(current),
            send=[message],
        )
    await probe(
        "linked device with a good hello",
        Expect(code=1000, glance=True),
        headers=bearer(current),
        send=[HELLO],
        stay_s=3,
    )
    await probe(
        "browser subprotocol for a linked device",
        Expect(code=1000, glance=True),
        subprotocols=["slate", current],
        origin=f"https://{host}",
        send=[HELLO],
        stay_s=3,
    )
    await owner.forget(relinked_id)
    if compression is None:
        outcomes.append(
            await repeated_relink(
                f"{label}: repeated relink keeps the new token's session",
                address,
                owner,
            )
        )
    outcomes.append(
        await relinked_while_connected(
            f"{label}: device relinked while connected",
            address,
            owner,
            compression,
        )
    )
    outcomes.append(
        await removed_while_streaming(
            f"{label}: device removed while streaming audio",
            address,
            owner,
            compression,
        )
    )
    return outcomes


async def round_trips(base: str, owner: Owner, count: int) -> dict:
    token, device_id = await owner.link(hardware_id())
    timings: list[float] = []
    audio_frames = 0
    opened = time.monotonic()
    ended: dict = {}
    try:
        async with connect(
            socket_address(base),
            additional_headers={"Authorization": f"Bearer {token}"},
            compression=None,
            proxy=None,
            open_timeout=20,
        ) as socket:
            await socket.send(HELLO)
            await asyncio.wait_for(socket.recv(), 10)
            try:
                for _ in range(count):
                    for _ in range(5):
                        await socket.send(b"\x00" * 640)
                        audio_frames += 1
                    started = time.perf_counter()
                    await socket.send(json.dumps({"type": "approve"}))
                    while True:
                        reply = json.loads(await asyncio.wait_for(socket.recv(), 10))
                        if reply.get("type") == "error":
                            break
                    timings.append((time.perf_counter() - started) * 1000)
                await socket.close(1000, "probe done")
                ended = {"close_code": socket.close_code}
            except (ConnectionClosed, TimeoutError) as error:
                ended = {"dropped": f"{type(error).__name__}: {error}"}
    finally:
        await owner.forget(device_id)
    timings.sort()
    return {
        "count": len(timings),
        "asked": count,
        "seconds": round(time.monotonic() - opened, 1),
        "audio_frames_sent": audio_frames,
        "p50_ms": round(statistics.median(timings), 1) if timings else None,
        "p95_ms": round(timings[max(int(len(timings) * 0.95) - 1, 0)], 1)
        if timings
        else None,
        "max_ms": round(timings[-1], 1) if timings else None,
        **ended,
    }


SIGNED_OUT_REASON = "Open your Slate setup link to sign in"


async def owner_events(
    case: str,
    base: str,
    cookie: str | None,
    compression: str | None,
    action=None,
    wait_s: float = 10,
) -> Outcome:
    outcome = Outcome(case)
    host = urlsplit(base).netloc
    address = socket_address(base).replace("/api/device/socket", "/api/events")
    headers = {"Cookie": f"{OWNER_COOKIE}={cookie}"} if cookie else {}
    started = time.monotonic()
    try:
        async with connect(
            address,
            additional_headers=headers,
            origin=f"https://{host}",
            compression=compression,
            proxy=None,
            open_timeout=20,
        ) as socket:
            outcome.status = socket.response.status_code
            if action is not None:
                await asyncio.sleep(0.5)
                await action()
            deadline = time.monotonic() + wait_s
            while True:
                remaining = deadline - time.monotonic()
                try:
                    message = await asyncio.wait_for(
                        socket.recv(), max(remaining, 0.05)
                    )
                except TimeoutError:
                    await socket.close(1000, "probe done")
                    outcome.code = socket.close_code
                    outcome.reason = socket.close_reason
                    break
                outcome.frames.append(json.loads(message))
    except ConnectionClosed as error:
        received = error.rcvd
        outcome.code = received.code if received else None
        outcome.reason = received.reason if received else None
    except Exception as error:
        outcome.error = f"{type(error).__name__}: {error}"
    outcome.elapsed_ms = round((time.monotonic() - started) * 1000)
    return outcome


async def events_suite(
    label: str, base: str, owner: Owner, compression: str | None
) -> list[Outcome]:
    signed_out = await owner_events(
        f"{label}: events socket without an owner session",
        base,
        None,
        compression,
    )
    signed_out.passed = (
        signed_out.status == 101
        and signed_out.frames == [{"type": "signed_out"}]
        and (signed_out.code, signed_out.reason) == (4401, SIGNED_OUT_REASON)
    )
    cookie = owner.client.cookies.get(OWNER_COOKIE)
    device: dict = {}

    async def link_and_rename() -> None:
        token, device_id = await owner.link(hardware_id())
        device["id"] = device_id
        renamed = await owner.client.patch(
            f"/api/devices/{device_id}", json={"name": "Renamed probe"}, headers=CHANGE
        )
        renamed.raise_for_status()

    live = await owner_events(
        f"{label}: events socket delivers live device updates",
        base,
        cookie,
        compression,
        action=link_and_rename,
        wait_s=5,
    )
    if device:
        await owner.forget(device["id"])
    updates = [frame for frame in live.frames if frame.get("type") == "devices"]
    live.passed = live.status == 101 and len(updates) >= 2 and live.code == 1000
    leaving = Owner(base, owner.owner_key)
    try:
        await leaving.sign_in()
        leaving_cookie = leaving.client.cookies.get(OWNER_COOKIE)

        async def sign_out() -> None:
            response = await leaving.client.delete("/api/owner/session", headers=CHANGE)
            response.raise_for_status()

        ended = await owner_events(
            f"{label}: events socket after its owner signs out",
            base,
            leaving_cookie,
            compression,
            action=sign_out,
            wait_s=40,
        )
    finally:
        await leaving.close()
    ended.passed = (
        ended.status == 101
        and ended.frames[-1:] == [{"type": "signed_out"}]
        and (ended.code, ended.reason) == (4401, SIGNED_OUT_REASON)
    )
    return [signed_out, live, ended]


async def run(arguments: argparse.Namespace) -> tuple[list[Outcome], dict | None]:
    settings = json.loads(SETTINGS.read_text())
    base = settings["url"].rstrip("/")
    owner = None if APP == "slate" else Owner(base, settings["owner_key"])
    latency = None
    try:
        if owner is not None:
            await owner.sign_in()
        outcomes = []
        if not arguments.only_round_trips:
            outcomes = await suite("device", base, owner, None)
            outcomes += await suite("browser", base, owner, "deflate")
            outcomes += await events_suite("device", base, owner, None)
            outcomes += await events_suite("browser", base, owner, "deflate")
        if owner is not None and arguments.round_trips:
            latency = await round_trips(base, owner, arguments.round_trips)
    finally:
        if owner is not None:
            await owner.close()
    return outcomes, latency


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Record how refused device sockets end"
    )
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--round-trips", type=int, default=0)
    parser.add_argument("--only-round-trips", action="store_true")
    arguments = parser.parse_args()
    outcomes, latency = asyncio.run(run(arguments))
    record = {
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
        "app": APP,
        "outcomes": [asdict(outcome) for outcome in outcomes],
        "round_trips": latency,
    }
    arguments.out.parent.mkdir(parents=True, exist_ok=True)
    arguments.out.write_text(json.dumps(record, indent=2) + "\n")
    for outcome in outcomes:
        mark = "PASS" if outcome.passed else "FAIL"
        print(
            f"{mark} {outcome.case}: status={outcome.status} code={outcome.code} "
            f"reason={outcome.reason!r} frames={outcome.frames} "
            f"error={outcome.error!r} {outcome.elapsed_ms} ms"
        )
    if latency is not None:
        print(f"round trips through the relay: {latency}")
    complete = latency is None or latency["count"] == latency["asked"]
    sys.exit(0 if complete and all(outcome.passed for outcome in outcomes) else 1)


if __name__ == "__main__":
    main()
