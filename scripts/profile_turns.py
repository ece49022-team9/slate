import argparse
import asyncio
import json
import random
import re
import statistics
import time
from dataclasses import dataclass
from pathlib import Path

from ledger_probe import spoken
from slate.board import ROOT
from slate.stack import APP
from slate.voice.device import ProtocolDevice, cloud

KINDS = (
    "quick",
    "lookup",
    "home_weather",
    "news",
    "store",
    "device_action",
    "approval_action",
    "background",
    "schedule",
    "recall",
)
LIMIT_MS = 10_000
NUMBERS = {
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "twelve": 12,
    "fifteen": 15,
}
SUMS = [
    ("seven", "five"),
    ("eight", "nine"),
    ("twelve", "four"),
    ("six", "seven"),
    ("fifteen", "three"),
]
CITIES = ["West Lafayette, Indiana", "Chicago", "Denver", "Boston", "Seattle"]
COLORS = ["blue", "green", "purple", "orange", "red"]
NEWS = [
    ("Who won the most recent Super Bowl?", "seahawks"),
    ("Who won the most recent Formula One race?", "won"),
    ("What was the final score of the last Indiana Pacers game?", "pacers"),
]
STATES = ["Texas", "California", "Florida", "Ohio", "Illinois"]
CHORES = ["stretch", "drink water", "check the oven", "call mom", "take a break"]
THINGS = [
    "bike lock code",
    "gym locker number",
    "storage unit number",
    "mailbox number",
    "luggage lock code",
    "garage code",
    "office door code",
]


@dataclass
class Ask:
    kind: str
    said: str
    expect: str = ""


def asks(run: int, rng: random.Random) -> list[Ask]:
    a, b = SUMS[run % len(SUMS)]
    thing = THINGS[run % len(THINGS)]
    number = str(rng.randint(1000, 9999))
    return [
        Ask("quick", f"What is {a} plus {b}?", str(NUMBERS[a] + NUMBERS[b])),
        Ask("lookup", f"What's the weather in {CITIES[run % len(CITIES)]} right now?"),
        Ask("home_weather", "What's the weather?"),
        Ask("news", *NEWS[run % len(NEWS)]),
        Ask(
            "store",
            f"Please remember that my {thing} is {' '.join(number)}.",
            number,
        ),
        Ask("device_action", f"Make the orb {COLORS[run % len(COLORS)]}."),
        Ask(
            "approval_action",
            f"Use the terminal to create a file called note{run}.txt that says hello.",
        ),
        Ask(
            "background",
            "In the background, look up the populations of the three largest "
            f"cities in {STATES[run % len(STATES)]} and add them up. "
            "This is read only.",
        ),
        Ask(
            "schedule",
            f"Remind me in {run + 20} minutes to {CHORES[run % len(CHORES)]}.",
        ),
    ]


def correct(turn: dict) -> bool:
    reply = turn["reply"].lower()
    kind = turn["kind"]
    if kind in ("quick", "recall", "news"):
        return turn["expect"] in reply
    if kind in ("lookup", "home_weather"):
        return bool(re.search(r"\d+ ?(degrees|°)", reply))
    if kind == "store":
        return turn["outcome"] == "completed" and "memory" in turn["tools"]
    if kind == "device_action":
        color = next(c for c in COLORS if c in turn["said"].lower())
        return (
            color in reply
            and turn["outcome"] == "completed"
            and any(tool.endswith("execute_device_code") for tool in turn["tools"])
        )
    if kind == "approval_action":
        return turn["approval_ms"] is not None
    if kind == "background":
        return "background" in reply and turn["outcome"] == "completed"
    if kind == "schedule":
        return "scheduled" in reply or "remind" in reply
    return False


def spread(values: list[int | None]) -> str:
    known = [value for value in values if value is not None]
    if not known:
        return "none"
    return (
        f"{statistics.median(known) / 1000:.1f} "
        f"({min(known) / 1000:.1f} to {max(known) / 1000:.1f})"
    )


def table(turns: list[dict]) -> str:
    lines = [
        "| Turn type | Runs | Transcript s | Agent first words s | First audio s "
        "| Over 10 s | Correct |",
        "|---|---|---|---|---|---|---|",
    ]
    for kind in KINDS:
        group = [turn for turn in turns if turn["kind"] == kind]
        if not group:
            continue
        audio = [turn["first_audio_ms"] for turn in group]
        over = sum(1 for value in audio if value is None or value > LIMIT_MS)
        good = sum(1 for turn in group if correct(turn))
        lines.append(
            f"| {kind} | {len(group)} | "
            f"{spread([turn['transcript_ms'] for turn in group])} | "
            f"{spread([turn['first_words_ms'] for turn in group])} | "
            f"{spread(audio)} | {over} | {good}/{len(group)} |"
        )
    return "\n".join(lines)


class TimedDevice(ProtocolDevice):
    def __init__(self, url: str, token: str) -> None:
        super().__init__(url, token, played=True, approve=False)
        self.audio_times: dict[str, list[float]] = {}

    def on_audio(self, pcm: bytes) -> None:
        if self.active is not None:
            self.audio_times.setdefault(self.active, []).append(time.time())
        super().on_audio(pcm)

    async def on_event(self, event: dict) -> None:
        if event.get("type") == "approval":
            asyncio.get_running_loop().create_task(self.decline(event))
        await super().on_event(event)

    async def decline(self, event: dict) -> None:
        await asyncio.sleep(3)
        await self.approve(event["run_id"], event["request_id"], "deny")


async def talk(device: TimedDevice, ask: Ask) -> dict:
    pcm = spoken(ask.said)
    sent = time.time()
    events = await device.talk(pcm, 300)
    end = sent + len(pcm) / (2 * 16_000)
    turn_id = next(event["turn_id"] for event in events if event.get("turn_id"))

    def since(found: float | None) -> int | None:
        return None if found is None else round((found - end) * 1000)

    def first(kind: str, final: bool | None = None) -> float | None:
        return next(
            (
                event["received_at"]
                for event in events
                if event["type"] == kind
                and (final is None or bool(event.get("final")) == final)
                and (kind != "reply" or event.get("text"))
            ),
            None,
        )

    audio = next((t for t in device.audio_times.get(turn_id, []) if t > end), None)
    return {
        "kind": ask.kind,
        "said": ask.said,
        "expect": ask.expect,
        "transcript": next(
            (e["text"] for e in events if e["type"] == "transcript" and e["final"]),
            "",
        ),
        "reply": next(
            (e["text"] for e in reversed(events) if e["type"] == "reply"), ""
        ),
        "replies": [
            [since(e["received_at"]), e.get("text", "")]
            for e in events
            if e["type"] == "reply"
        ],
        "outcome": next((e["kind"] for e in events if e["type"] == "outcome"), None),
        "tools": [str(e.get("tool")) for e in events if e["type"] == "tool"],
        "transcript_ms": since(first("transcript", final=True)),
        "first_words_ms": since(first("reply")),
        "first_audio_ms": since(audio),
        "final_ms": since(first("reply", final=True)),
        "approval_ms": since(first("approval")),
        "turn_id": turn_id,
    }


async def profile(kinds: set[str], runs: int, output: Path) -> list[dict]:
    url, token = cloud()
    rng = random.Random()
    device = TimedDevice(url, token)
    await device.connect()
    await talk(device, Ask("warmup", "What is two plus two?"))
    turns: list[dict] = []
    stored: list[Ask] = []

    def keep(turn: dict) -> None:
        turns.append(turn)
        with output.open("a") as log:
            log.write(json.dumps(turn) + "\n")
        print(
            f"{turn['kind']}: transcript {turn['transcript_ms']} ms, first audio "
            f"{turn['first_audio_ms']} ms, {turn['reply'][:60]!r}",
            flush=True,
        )

    for run in range(runs):
        for ask in asks(run, rng):
            if ask.kind in kinds:
                keep(await talk(device, ask))
                if ask.kind == "store":
                    stored.append(ask)
    if "recall" in kinds:
        await device.close()
        await device.connect()
        for ask in stored:
            thing = re.search(r"my (.+) is", ask.said).group(1)
            keep(await talk(device, Ask("recall", f"What is my {thing}?", ask.expect)))
    await device.close()
    return turns


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--kinds", default=",".join(KINDS))
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--output", type=Path, default=ROOT / ".local/turns.jsonl")
    args = parser.parse_args()
    if APP == "slate":
        raise SystemExit("profile_turns: pass APP=<experiment app>; never the live app")
    kinds = set(args.kinds.split(","))
    if unknown := kinds - set(KINDS):
        raise SystemExit(f"profile_turns: unknown turn types {sorted(unknown)}")
    turns = asyncio.run(profile(kinds, args.runs, args.output))
    print(table(turns))


if __name__ == "__main__":
    main()
