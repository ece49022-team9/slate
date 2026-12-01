import asyncio
import hashlib
import json
import os
import re
import secrets
import sys
import time
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

import slate
from slate.app import app
from slate.voice.audio import SAMPLE_RATE

LEGACY = "legacy-device-token-for-the-differential"
CHANGE = {"X-Slate-Request": "1"}
HEX = re.compile(r"(?<=\bdt)[0-9a-f]{12,64}\b|\b[0-9a-f]{12,64}\b")


class TurnAgent:
    timings = {}
    last_run = {}
    script: list[str] = []
    places: list = []

    async def run(self, message, progress, *, device_context, **kwargs):
        scope = device_context.split("opaque scope is ", 1)[1].split(".", 1)[0]
        action = TurnAgent.script.pop(0)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://slate"
        ) as client:
            if action == "command":
                response = await client.post(
                    "/api/device/set_orb",
                    json={"color": "#112233", "radius": 30},
                    headers={"Authorization": f"Bearer {scope}"},
                )
                await progress({"type": "reply.delta", "delta": f"Orb {response.status_code}."})
                return f"Orb {response.status_code}."
            if action == "task":
                response = await client.post(
                    "/api/tasks",
                    json={"title": "Fibonacci", "request": "30th", "read_only": True},
                    headers={"Authorization": f"Bearer {scope}"},
                )
                response.raise_for_status()
                return "OK."
        if action == "preamble":
            TurnAgent.places.append(kwargs.get("place") and kwargs["place"].city)
            await progress({"type": "message.interim", "text": "Let me look that up."})
            await progress({"type": "tool.started", "tool": "web_search"})
            await progress({"type": "tool.completed", "tool": "web_search", "preview": "sunny"})
            await progress({"type": "reply.delta", "delta": "It is sunny."})
            return "It is sunny."
        await progress({"type": "reply.delta", "delta": "Twelve."})
        return "Twelve."

    async def approve(self, *_):
        pass

    async def close(self):
        pass


class TaskAgent:
    run_id = None

    async def run(self, message, progress=None, **_):
        return "The 30th Fibonacci number is 832040."

    async def approve(self, *_):
        pass

    async def close(self):
        pass


async def transcribe(audio, *, timings):
    async for _ in audio:
        pass
    yield "What is seven plus five?"


async def speak(text, *, timings):
    yield b"\x40\x10" * (SAMPLE_RATE // 50)


def normal(event):
    if isinstance(event, dict):
        return {HEX.sub("<id>", key): normal(value) for key, value in sorted(event.items())}
    if isinstance(event, list):
        return [normal(value) for value in event]
    if isinstance(event, str):
        return HEX.sub("<id>", event)
    if isinstance(event, float):
        return "<number>"
    return event


def frames_until(socket, done, receipts=True, played=True):
    seen, audio = [], 0
    while True:
        message = socket.receive()
        if message.get("bytes") is not None:
            audio += len(message["bytes"])
            continue
        if message.get("text") is None:
            seen.append({"closed": message.get("code")})
            return seen, audio
        event = json.loads(message["text"])
        seen.append(normal(event))
        if event["type"] == "command" and receipts:
            socket.send_text(json.dumps({
                "type": "receipt", "request_id": event["request_id"], "ok": True,
                "operation": "set_orb", "revision": 1, "state": 4, "color": "#112233",
                "radius": 30.0, "text": "", "custom": True,
            }))
        if event["type"] == "reply" and event.get("final") and event.get("delivery_id") and played:
            socket.send_text(json.dumps({"type": "played", "delivery_id": event["delivery_id"]}))
        if done(event):
            return seen, audio


def final(event):
    return event["type"] == "reply" and event.get("final")


def turn(socket, turn_id):
    socket.send_text(json.dumps({"type": "start", "turn_id": turn_id}))
    socket.send_bytes(b"\x01\x00" * 640)
    socket.send_text(json.dumps({"type": "end", "turn_id": turn_id}))


def scenario(kind: str) -> dict:
    record = {"steps": []}

    def step(name, value):
        record["steps"].append({"step": name, "value": value})

    with (
        patch.dict(os.environ, {"SLATE_DEVICE_TOKEN": LEGACY, "SLATE_DEVICES": "memory", "SLATE_PUBLIC_URL": "", "SLATE_LEDGER": "memory"}),
        patch("slate.voice.session.speech_backends", return_value={}),
        patch("slate.voice.session.create_agent", side_effect=lambda: TurnAgent()),
        patch("slate.app.create_task_agent", side_effect=lambda: TaskAgent()),
        patch("slate.voice.session.transcribe_stream", transcribe),
        patch("slate.voice.session.speak_stream", speak),
        patch("slate.voice.session.PLAYED_GRACE_SECONDS", 0.3),
        TestClient(app, base_url="https://slate.test") as client,
    ):
        invite = asyncio.run(client.app.state.devices.invite())
        assert client.post("/api/owner/session", json={"invite": invite}, headers=CHANGE).status_code == 204
        device_id = None
        if kind == "linked":
            token = secrets.token_urlsafe(32)
            linked = client.post("/api/devices", headers=CHANGE, json={
                "verifier": hashlib.sha256(token.encode()).hexdigest(),
                "hardware_id": "0123456789ab", "name": "Kitchen"})
            device_id = linked.json()["id"]
        else:
            token = LEGACY
        headers = {"Authorization": f"Bearer {token}"}
        hello = json.dumps({"type": "hello", "rate": 16000, "mcu": "esp32s3"})
        TurnAgent.script = ["command", "chat", "task"]
        TurnAgent.places = []
        with client.websocket_connect("/api/device/socket", headers=headers) as first:
            first.send_text(hello)
            started = time.monotonic()
            turn(first, "turn-1")
            step("command turn", frames_until(first, final))
            step("command turn under 2 s", time.monotonic() - started < 2)
            turn(first, "turn-2")
            step("chat turn", frames_until(first, final))
            turn(first, "turn-3")
            step("task turn", frames_until(first, final))
            step("announcement unplayed", frames_until(first, final, played=False))
            TurnAgent.script = ["task"]
            turn(first, "turn-3b")
            step("second task turn", frames_until(first, final))
            talked = []
            while True:
                message = first.receive()
                if message.get("text") is None:
                    continue
                event = normal(json.loads(message["text"]))
                talked.append(event)
                if event.get("type") == "reply" and event.get("delivery_id"):
                    break
            TurnAgent.script = ["chat"]
            turn(first, "turn-3c")
            talked_turn, _ = frames_until(first, final)
            step("announcement talked over", [talked, talked_turn])
            reports = client.get("/api/voice/reports", headers=headers)
            step("reports", (reports.status_code, sorted(normal(reports.json()).keys()) if reports.status_code == 200 else reports.json()))
            if device_id:
                step("online", client.get(f"/api/devices/{device_id}").json()["online"])
            with client.websocket_connect("/api/device/socket", headers=headers) as second:
                second.send_text(hello)
                step("old socket after reconnect", frames_until(first, lambda e: False))
                step("replay on reconnect", frames_until(second, final))
                if device_id:
                    step("online after reconnect", client.get(f"/api/devices/{device_id}").json()["online"])
                status = client.get("/api/device/status", headers=headers)
                step("device token is not a turn scope", status.status_code)
                TurnAgent.script = ["chat"]
                turn(second, "turn-4")
                step("turn after reconnect", frames_until(second, final))
                if device_id:
                    saved = client.put(
                        f"/api/devices/{device_id}/home",
                        headers=CHANGE,
                        json={"city": "West Lafayette", "region": "Indiana", "country": "United States", "latitude": 40.4259, "longitude": -86.9081},
                    )
                    step("home saved while online", (saved.status_code, saved.json().get("online")))
                    step("glance after home saved", frames_until(second, lambda e: e["type"] == "glance"))
                TurnAgent.script = ["preamble"]
                turn(second, "turn-5")
                step("preamble turn", frames_until(second, final))
                step("place given to the agent", list(TurnAgent.places))
            if device_id:
                step("online after both closed", client.get(f"/api/devices/{device_id}").json()["online"])
        tasks = client.get("/api/tasks", headers={})
        step("tasks without auth", tasks.status_code)
    return record


def main() -> None:
    out = Path(sys.argv[1])
    found = {"slate": str(Path(slate.__file__).parent)}
    for kind in ("legacy", "linked"):
        found[kind] = scenario(kind)
    out.write_text(json.dumps(found, indent=1))
    print(f"wrote {out} from {found['slate']}")


main()
