import asyncio
import hashlib
import json
import os
import secrets
import sys
from unittest.mock import patch

os.environ["SLATE_DEVICES"] = "memory"
os.environ["SLATE_DEVICE_TOKEN"] = "bench-local-token"
os.environ["SLATE_PUBLIC_URL"] = ""
os.environ.pop("SLATE_TASKS_DICT", None)

patch("slate.voice.session.speech_backends", return_value={}).start()


class QuietAgent:
    timings: dict = {}
    last_run: dict = {}
    run_id = None

    async def run(self, message, progress=None, **_):
        return "Hello."

    async def approve(self, run_id, request_id, choice):
        print(f"fake agent got {choice} for {request_id}", flush=True)

    async def close(self):
        pass


patch("slate.voice.session.create_agent", return_value=QuietAgent()).start()

import uvicorn  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402
from slate.app import app  # noqa: E402
from slate.tasks.judge import RunTrace  # noqa: E402

failing: set[str] = set()
tokens: dict[str, str] = {}


@app.middleware("http")
async def debug(request, call_next):
    path = request.url.path
    state = request.app.state
    if path in failing:
        return JSONResponse({"detail": "Internal Server Error"}, status_code=500)
    if path == "/debug/invite":
        return JSONResponse({"invite": await state.devices.invite()})
    if path == "/debug/device":
        token = secrets.token_urlsafe(32)
        name = request.query_params.get("name", "Slate-334A")
        device_id = await state.devices.register(
            hashlib.sha256(token.encode()).hexdigest(), secrets.token_hex(6), name
        )
        tokens[device_id] = token
        state.events.publish({"type": "devices"})
        return JSONResponse({"id": device_id, "token": token})
    if path == "/debug/approval":
        params = request.query_params
        agent = QuietAgent()
        agent.run_id = params.get("run", "run-local")
        task_id = None
        if params.get("title"):
            task = await state.tasks.ledger.accept(
                title=params["title"], request="r", read_only=False
            )
            task_id = task.id
        await state.tasks.requested(
            {
                "type": "approval.request",
                "run_id": agent.run_id,
                "request_id": params.get("id", "q1"),
                "command": params.get("command", "Send an email to Maria"),
            },
            agent,
            RunTrace(),
            None,
            task_id,
            None if task_id else "t1",
        )
        return JSONResponse({"ok": True})
    if path == "/debug/fail":
        target = request.query_params["path"]
        if request.query_params.get("off"):
            failing.discard(target)
        else:
            failing.add(target)
        return JSONResponse({"failing": sorted(failing)})
    return await call_next(request)


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[1]), log_level="info")
