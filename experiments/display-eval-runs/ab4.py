import asyncio, json, statistics, subprocess, sys
import httpx
from slate.agent.agent import Agent, INSTRUCTIONS, SCREEN
from slate.device import agent_context
from slate.voice.device import CLOUD

OLD = subprocess.check_output(["git", "show", "2732e03:server/slate/agent/agent.py"], text=True)
ns = {}
exec(compile(OLD.split("class Agent")[0], "old", "exec"), ns)
OLD_INSTRUCTIONS = ns["INSTRUCTIONS"]
OLD_CONTEXT = ("This turn controls a Slate device. Its opaque scope is {s}. Use the slate-device MCP SDK to control it when requested. Only report device changes after a successful acknowledgment. Device text is printable ASCII, at most 64 characters. Orb color is #RRGGBB and radius is 10 through 45 pixels. Empty text clears the screen. A new voice turn restores the default orb. The scope expires when this turn ends.")
QUESTIONS = ["What is twenty percent of eighty six dollars?", "How many ounces are in two and a half pounds?", "What is seventeen times twenty three?", "What is thirty seven celsius in fahrenheit?"]
Q0 = ["What's seventeen times twenty three?", "How tall is Mount Everest?", "Hi, how are you doing?", "What do I need to make pancakes?", "How many days until Christmas?", "Tell me a joke.", "What's thirty seven celsius in fahrenheit?", "Why is the sky blue?"]

async def one(instructions, context, q):
    s = json.loads(CLOUD.read_text())
    agent = Agent(client=httpx.AsyncClient(base_url=s["agent_url"], headers={"Authorization": "Bearer " + s["agent_key"]}, timeout=httpx.Timeout(30, read=60)), instructions=instructions)
    text = await agent.run(q, device_context=context.format(s="0" * 32) if "{s}" in context else context)
    t = agent.timings
    await agent.close()
    return (t["first_text"] - t["admitted"]) / 1e6, (t["completed"] - t["admitted"]) / 1e6, text

COMPACT = (
    "Slate also has a small screen. Without being asked, when the answer has a "
    "number, price, time, date, temperature, code, spelling, address, short list, "
    "steps, ingredients, directions, a comparison, or something you saved to or "
    "found in memory, add after your spoken sentences a line with only --- and a "
    "screen block that Slate shows but never says, with the detail rather than "
    "your spoken words, in plain ASCII. Write it straight off without counting "
    "letters; Slate trims it: value: the key figure, with optional label: and "
    "sub: lines of a few words, or up to three short lines of - lead | title | "
    "sub, lead being an amount or step number, or note: one short line. Skip it "
    "for chat, jokes, feelings, explanations, yes or no answers and one-name "
    "answers, and after schedule_task, start_background_task, get_weather or an "
    "approval, which get their own card."
)
NEW_INSTRUCTIONS = INSTRUCTIONS.replace(SCREEN, COMPACT)

async def main():
    rows = {"old": [], "new": []}
    for rep in range(int(sys.argv[1])):
        for q in QUESTIONS:
            for arm in (("old", "new") if rep % 2 == 0 else ("new", "old")):
                ins, ctx = (OLD_INSTRUCTIONS, OLD_CONTEXT) if arm == "old" else (NEW_INSTRUCTIONS, agent_context("0" * 32))
                try:
                    first, total, text = await one(ins, ctx, q)
                except Exception as e:
                    print(arm, q, "failed", repr(e)); continue
                rows[arm].append((q, first, total))
                print(arm, f"{first:.0f}", f"{total:.0f}", q, repr(text[-60:]), flush=True)
    out = {arm: {"first_text_median_ms": round(statistics.median([r[1] for r in v])), "complete_median_ms": round(statistics.median([r[2] for r in v])), "n": len(v)} for arm, v in rows.items()}
    print(json.dumps(out))
    json.dump(rows, open(".local/display-eval/agent-ab-loose.json", "w"))

asyncio.run(main())
