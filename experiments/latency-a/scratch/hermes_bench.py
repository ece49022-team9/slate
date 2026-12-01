import asyncio
import json
import sys
import time
from datetime import UTC, datetime

import httpx

sys.path.insert(0, "server")
from slate.agent.agent import INSTRUCTIONS
from slate.stack import SETTINGS
import os
if os.getenv("BENCH_INSTRUCTIONS"):
    INSTRUCTIONS = open(os.environ["BENCH_INSTRUCTIONS"]).read().strip()

settings = json.loads(SETTINGS.read_text())
URL = settings["agent_url"]
KEY = settings["agent_key"]
OUT = open(sys.argv[1], "a")
CONFIGS = json.loads(sys.argv[2])
PROMPTS = json.loads(sys.argv[3])
RUNS = int(sys.argv[4])
MODEL = sys.argv[5] if len(sys.argv) > 5 else "gpt-6.1-sol"


async def one(client, config, prompt):
    session = (await client.post("/api/sessions", json={"title": "lat bench " + str(time.time_ns())})).json()["session"]["id"]
    payload = {
        "input": prompt,
        "session_id": session,
        "instructions": INSTRUCTIONS + "\n\nCurrent date and time: " + datetime.now(UTC).isoformat(),
        "provider": "openai-codex",
        "model": MODEL,
    }
    if config:
        payload["model_options"] = config
    start = time.monotonic()
    run = (await client.post("/v1/runs", json=payload)).json()["run_id"]
    marks = {}
    tools = []
    text = ""
    async with client.stream("GET", f"/v1/runs/{run}/events", headers={"Last-Event-ID": "-1"}) as response:
        data = []
        kind = ""
        async for line in response.aiter_lines():
            if line.startswith("event:"):
                kind = line[6:].strip()
            elif line.startswith("data:"):
                data.append(line[5:].strip())
            elif not line and data:
                event = json.loads("\n".join(data))
                data.clear()
                k = kind or event.get("event", "")
                kind = ""
                t = round((time.monotonic() - start) * 1000)
                if k == "tool.started":
                    tools.append([event.get("tool"), t])
                if k == "message.interim":
                    marks.setdefault("interim", t)
                    marks["interim_text"] = event.get("text")
                if k == "message.delta" and isinstance(event.get("delta"), str) and event["delta"].strip():
                    marks.setdefault("first_text", t)
                    text += event["delta"]
                if k in ("run.completed", "run.failed", "run.cancelled"):
                    marks["done"] = t
                    break
    result = (await client.get(f"/v1/runs/{run}")).json()
    entry = {"config": config, "model": MODEL, "prompt": prompt, "tools": tools, **marks, "output": (result.get("output") or "")[:200], "status": result.get("status"), "runtime": result.get("runtime"), "usage": result.get("usage")}
    OUT.write(json.dumps(entry) + "\n")
    OUT.flush()
    print(json.dumps(entry)[:400], flush=True)


async def main():
    async with httpx.AsyncClient(base_url=URL, headers={"Authorization": "Bearer " + KEY}, timeout=httpx.Timeout(60, read=120)) as client:
        for _ in range(RUNS):
            for config in CONFIGS:
                for prompt in PROMPTS:
                    try:
                        await one(client, config, prompt)
                    except Exception as error:
                        print("failed", config, prompt, repr(error), flush=True)


asyncio.run(main())
