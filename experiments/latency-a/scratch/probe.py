import asyncio
import json
import os
import random
import sys
import time

import httpx

sys.path.insert(0, "scripts")
from ledger_probe import spoken
from slate.voice.device import ProtocolDevice, cloud

OUT = sys.argv[1]
WHICH = sys.argv[2].split(",")
RUNS = int(sys.argv[3]) if len(sys.argv) > 3 else 5
LABEL = os.getenv("PROBE_LABEL", "")
log = open(OUT, "a")

THINGS = ["bike lock code", "gym locker number", "storage unit number", "mailbox number", "luggage lock code", "garage code", "office door code", "bank PIN hint"]
NAMES = ["Patel", "Okafor", "Lindqvist", "Moreau", "Tanaka", "Haddad", "Novak", "Reyes"]
rng = random.Random()
ITEMS = []
for index, thing in enumerate(rng.sample(THINGS, len(THINGS))):
    number = rng.randint(1000, 9999)
    ITEMS.append((thing, " ".join(str(number)), str(number)))
MATH = [("seven", "five"), ("eight", "nine"), ("twelve", "four"), ("six", "seven"), ("fifteen", "three")]
CITIES = ["West Lafayette, Indiana", "Chicago", "Denver", "Boston", "Seattle"]


def write(kind, **fields):
    entry = {"at": time.time(), "label": LABEL, "kind": kind, **fields}
    log.write(json.dumps(entry) + "\n")
    log.flush()
    print(kind, json.dumps(fields)[:400], flush=True)


class Timed(ProtocolDevice):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.first_audio = {}
        self.deny = True

    def on_audio(self, pcm):
        if self.active is not None:
            self.first_audio.setdefault(self.active, []).append(time.time())
        super().on_audio(pcm)

    async def on_event(self, event):
        if event.get("type") == "approval" and self.deny:
            asyncio.get_running_loop().create_task(self.later_deny(event))
        await super().on_event(event)

    async def later_deny(self, event):
        await asyncio.sleep(3)
        write("denying", command=event.get("command"))
        await self.approve(event["run_id"], event["request_id"], "deny")


async def turn(device, kind, text, check=None, seconds=300):
    pcm = spoken(text)
    sent = time.time()
    speech_s = len(pcm) / (2 * 16000)
    events = await device.talk(pcm, seconds)
    end = sent + speech_s
    turn_id = next(e["turn_id"] for e in events if e.get("turn_id"))

    def first(pred):
        return next((e["received_at"] for e in events if pred(e)), None)

    ms = lambda t: None if t is None else round((t - end) * 1000)
    reply = next((e["text"] for e in reversed(events) if e["type"] == "reply" and e.get("text")), "")
    result = {
        "type": kind,
        "said": text,
        "transcript": next((e["text"] for e in events if e["type"] == "transcript" and e.get("final")), ""),
        "reply": reply,
        "outcome": next((e.get("kind") for e in events if e["type"] == "outcome"), None),
        "tools": [[e.get("tool"), ms(e["received_at"])] for e in events if e["type"] == "tool"],
        "transcript_ms": ms(first(lambda e: e["type"] == "transcript" and e.get("final"))),
        "first_words_ms": ms(first(lambda e: e["type"] == "reply" and e.get("text"))),
        "first_audio_ms": ms(next((t for t in device.first_audio.get(turn_id, []) if t > end), None)),
        "final_ms": ms(first(lambda e: e["type"] == "reply" and e.get("final"))),
        "approval_ms": ms(first(lambda e: e["type"] == "approval")),
        "replies": [[ms(e["received_at"]), e.get("text", "")[:80], bool(e.get("final"))] for e in events if e["type"] == "reply"],
        "correct": None if check is None else check.lower() in reply.lower(),
        "turn_id": turn_id,
    }
    write("turn", **result)
    return result


async def reports(url, token):
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(url.rstrip("/") + "/api/voice/reports", headers={"Authorization": f"Bearer {token}"})
        return r.json()


async def main():
    url, token = cloud()
    write("start", url=url, which=WHICH, runs=RUNS)
    device = Timed(url, token, played=True, approve=False, log=lambda e: None)
    await device.connect()
    await turn(device, "warmup", "What is two plus two?")
    stored = []
    for run in range(RUNS):
        if "quick" in WHICH:
            a, b = MATH[run % len(MATH)]
            await turn(device, "quick", f"What is {a} plus {b}?")
        if "lookup" in WHICH:
            await turn(device, "lookup", f"What's the weather in {CITIES[run % len(CITIES)]} right now?")
        if "store" in WHICH:
            item = ITEMS[run % len(ITEMS)]
            await turn(device, "store", f"Please remember that my {item[0]} is {item[1]}.")
            stored.append(item)
        if "orb" in WHICH:
            color = ["blue", "green", "purple", "orange", "red"][run % 5]
            await turn(device, "device_action", f"Make the orb {color}.")
        if "approval" in WHICH:
            await turn(device, "approval_action", f"Use the terminal to create a file called note{run}.txt that says hello.")
        if "background" in WHICH:
            topic = ["Texas", "California", "Florida", "Ohio", "Illinois"][run % 5]
            await turn(device, "background", f"In the background, look up the populations of the three largest cities in {topic} and add them up. This is read only.")
        if "schedule" in WHICH:
            what = ["stretch", "drink water", "check the oven", "call mom", "take a break"][run % 5]
            await turn(device, "schedule", f"Remind me in {run + 20} minutes to {what}.")
    if "recall" in WHICH:
        write("reports", reports=await reports(url, token))
        await device.close()
        await asyncio.sleep(3)
        await device.connect()
        recall = stored or ITEMS[:RUNS]
        for item in recall[:RUNS]:
            await turn(device, "recall", f"What is my {item[0]}?", check=item[2])
    write("reports", reports=await reports(url, token))
    await asyncio.sleep(2)
    await device.close()
    write("done")


asyncio.run(main())
