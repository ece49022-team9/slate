import asyncio
import json
import random
import sys
import time
from datetime import UTC, datetime

import httpx

sys.path.insert(0, "server")
from slate.stack import SETTINGS

settings = json.loads(SETTINGS.read_text())
OUT = open(sys.argv[1], "a")
ARM = sys.argv[2]
INSTRUCTIONS = open(sys.argv[3]).read().strip()
ROUNDS = int(sys.argv[4])

rng = random.Random()


def prompts():
    a, b = rng.randint(11, 49), rng.randint(3, 9)
    pin = rng.randint(1000, 9999)
    day = rng.randint(2, 27)
    month = rng.choice(["March", "April", "June", "October"])
    friend = rng.choice(["Priya", "Marcus", "Elena", "Tomas", "Aiko"])
    city = rng.choice(["Boston", "Denver", "Austin", "Seattle", "Miami"])
    return [
        ("quick", f"What is {a} times {b}?", str(a * b)),
        ("quick", "What's the capital of Australia?", "canberra"),
        ("quick", "How many minutes are in three hours?", "180"),
        ("store", f"Please remember that my locker combination is {pin}.", str(pin)),
        ("store", f"Remember that {friend}'s birthday is {month} {day}.", str(day)),
        ("lookup", f"What's the weather in {city} right now?", "degree"),
        ("lookup", "Who won the most recent Super Bowl?", "seahawks"),
        ("clarify", "Set a reminder.", "?"),
    ]


async def one(client, kind, prompt, expect):
    session = (await client.post("/api/sessions", json={"title": f"quality {time.time_ns()}"})).json()["session"]["id"]
    payload = {
        "input": prompt,
        "session_id": session,
        "instructions": INSTRUCTIONS + "\n\nCurrent date and time: " + datetime.now(UTC).isoformat(),
        "provider": "openai-codex",
        "model": "gpt-6.1-sol",
    }
    start = time.monotonic()
    run = (await client.post("/v1/runs", json=payload)).json()["run_id"]
    marks, tools, interims = {}, [], []
    async with client.stream("GET", f"/v1/runs/{run}/events", headers={"Last-Event-ID": "-1"}) as response:
        data, event_type = [], ""
        async for line in response.aiter_lines():
            if line.startswith("event:"):
                event_type = line[6:].strip()
            elif line.startswith("data:"):
                data.append(line[5:].strip())
            elif not line and data:
                event = json.loads("\n".join(data))
                data.clear()
                kind_ = event_type or event.get("event", "")
                event_type = ""
                at = round((time.monotonic() - start) * 1000)
                if kind_ == "tool.started":
                    tools.append(event.get("tool"))
                    marks.setdefault("first_tool", at)
                if kind_ == "message.interim":
                    interims.append([at, event.get("text")])
                if kind_ == "message.delta" and str(event.get("delta") or "").strip():
                    marks.setdefault("first_text", at)
                if kind_.startswith("run.") and kind_ != "run.started":
                    marks["done"] = at
                    break
    result = (await client.get(f"/v1/runs/{run}")).json()
    output = result.get("output") or ""
    heard_first = min([i[0] for i in interims if tools] + [marks.get("first_text", marks.get("done", 0))])
    entry = {
        "arm": ARM,
        "kind": kind,
        "prompt": prompt,
        "expect": expect,
        "output": output,
        "interims": interims,
        "tools": tools,
        "correct": expect.lower() in output.lower(),
        "used_memory": "memory" in tools,
        "report_outcome": any("report_outcome" in t for t in tools),
        "first_heard_ms": heard_first,
        **marks,
    }
    OUT.write(json.dumps(entry) + "\n")
    OUT.flush()
    print(ARM, kind, entry["correct"], heard_first, marks.get("first_text"), tools, [i[1] for i in interims], output[:80], flush=True)


async def main():
    async with httpx.AsyncClient(base_url=settings["agent_url"], headers={"Authorization": "Bearer " + settings["agent_key"]}, timeout=httpx.Timeout(60, read=180)) as client:
        for _ in range(ROUNDS):
            for kind, prompt, expect in prompts():
                try:
                    await one(client, kind, prompt, expect)
                except Exception as error:
                    print("failed", kind, prompt, repr(error), flush=True)


asyncio.run(main())
