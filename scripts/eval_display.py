import argparse
import asyncio
import json
import statistics
import struct
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import websockets
from PIL import Image, ImageDraw, ImageFont
from slate.board import ROOT
from slate.device import screen_detail
from slate.screen.cards import verdict
from slate.screen.compose import zone
from slate.screen.draw import rgb888
from slate.screen.fixtures import BASE
from slate.screen.host import Host
from slate.screen.screens import RESPOND, Outcome
from slate.voice.audio import SAMPLE_BYTES
from slate.voice.client import speak
from slate.voice.device import DEVICE_RATE, Display, cloud, device_pcm, socket_url

CASES = ROOT / "experiments/display_eval.json"
OUT = ROOT / ".local/display-eval"
AUDIBLE = 96
SETTLE_SECONDS = 2.5
TURN_SECONDS = 240
OPEN_SECONDS = 120


def cases() -> list[dict]:
    return json.loads(CASES.read_text())["cases"]


def audio_path(case: dict) -> Path:
    return OUT / "wav" / f"{case['id']}.wav"


async def make_audio(selected: list[dict]) -> None:
    for case in selected:
        path = audio_path(case)
        if path.exists():
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(await speak(case["say"]))
        print(f"slate.display_eval: spoke {case['id']}")


def audible(chunk: bytes) -> bool:
    usable = chunk[: len(chunk) - len(chunk) % 2]
    return any(abs(sample) > AUDIBLE for (sample,) in struct.iter_unpack("<h", usable))


async def run_turn(case: dict, url: str, token: str) -> dict:
    pcm = device_pcm(audio_path(case))
    frame = DEVICE_RATE * SAMPLE_BYTES // 50
    display = Display()
    frames: list[dict] = []
    marks: dict[str, float] = {}
    turn_id = ""
    played: set[str] = set()
    async with websockets.connect(
        socket_url(url),
        additional_headers={"Authorization": f"Bearer {token}"},
        compression=None,
        max_size=None,
        open_timeout=OPEN_SECONDS,
    ) as socket:
        await socket.send(
            json.dumps({"type": "hello", "rate": DEVICE_RATE, "mcu": "esp32s3"})
        )
        await socket.send(json.dumps({"type": "start"}))
        final = asyncio.Event()

        async def receive() -> None:
            nonlocal turn_id
            async for message in socket:
                now = time.monotonic()
                if isinstance(message, bytes):
                    if turn_id and "end" in marks and audible(message):
                        marks.setdefault("first_audible", now)
                    continue
                event = json.loads(message)
                kind = event.get("type")
                if kind == "turn" and not turn_id:
                    turn_id = event["turn_id"]
                    marks["turn"] = now
                    continue
                frames.append({"at": now, **event})
                delivery = event.get("delivery_id")
                if isinstance(delivery, str) and delivery not in played:
                    played.add(delivery)
                    await socket.send(
                        json.dumps({"type": "played", "delivery_id": delivery})
                    )
                if kind == "command":
                    reply = display.apply(event, turn_id)
                    await socket.send(json.dumps(reply))
                elif kind == "approval":
                    await socket.send(
                        json.dumps(
                            {
                                "type": "approve",
                                "run_id": event["run_id"],
                                "request_id": event["request_id"],
                                "choice": "deny",
                                "turn_id": event.get("turn_id"),
                            }
                        )
                    )
                elif event.get("turn_id") == turn_id and (
                    (kind == "reply" and event.get("final"))
                    or kind in ("error", "cancelled")
                ):
                    marks["final"] = now
                    final.set()

        receiver = asyncio.create_task(receive())
        try:
            while not turn_id:
                await asyncio.sleep(0.02)
            started = time.monotonic()
            for index, offset in enumerate(range(0, len(pcm), frame)):
                await socket.send(pcm[offset : offset + frame])
                await asyncio.sleep(
                    max(0, started + (index + 1) / 50 - time.monotonic())
                )
            await socket.send(json.dumps({"type": "end"}))
            marks["end"] = time.monotonic()
            async with asyncio.timeout(TURN_SECONDS):
                await final.wait()
            await asyncio.sleep(SETTLE_SECONDS)
        finally:
            receiver.cancel()
            await asyncio.gather(receiver, return_exceptions=True)
    return summarize(case, turn_id, frames, marks)


def ms(marks: dict, start: str, end: str) -> int | None:
    if start in marks and end in marks:
        return round((marks[end] - marks[start]) * 1000)
    return None


def screen(turn_id: str, frames: list[dict]) -> dict:
    shown: dict = {"source": "none"}
    text_shown = False
    for event in frames:
        kind = event.get("type")
        mine = event.get("turn_id") == turn_id
        if kind == "card" and mine and verdict(event) == "show":
            shown = {"source": event["kind"], "card": event["data"]}
            text_shown = True
        elif kind == "command" and mine and event.get("operation") == "show_text":
            text = event["arguments"].get("text", "")
            shown = {"source": "note", "note": text} if text else {"source": "none"}
            text_shown = True
        elif kind == "approval" and mine:
            shown = {
                "source": "approval",
                "note": screen_detail(event.get("command", "")),
            }
        elif kind == "outcome" and mine and event.get("kind") != "completed":
            shown = {"source": "outcome", "outcome": event.get("kind")}
        elif kind == "reply" and mine and event.get("final") and not text_shown:
            given = event.get("detail")
            if isinstance(given, str):
                shown = (
                    {"source": "note", "note": given} if given else {"source": "none"}
                )
            else:
                echo = screen_detail(event.get("text", ""))
                shown = {"source": "echo", "note": echo} if echo else shown
    return shown


def summarize(case: dict, turn_id: str, frames: list[dict], marks: dict) -> dict:
    transcript = next(
        (
            f.get("text", "")
            for f in frames
            if f.get("type") == "transcript" and f.get("final")
        ),
        "",
    )
    reply = next(
        (
            f.get("text", "")
            for f in reversed(frames)
            if f.get("type") == "reply"
            and f.get("final")
            and f.get("turn_id") == turn_id
        ),
        "",
    )
    tools = [f.get("tool") for f in frames if f.get("type") == "tool"]
    labels = [
        f.get("label") for f in frames if f.get("type") == "tool" and f.get("label")
    ]
    errors = [
        f.get("message") for f in frames if f.get("type") in ("error", "cancelled")
    ]
    kept = [
        {k: v for k, v in f.items() if k not in ("at", "timing")}
        for f in frames
        if f.get("type") not in ("transcript",)
    ]
    return {
        "id": case["id"],
        "group": case["group"],
        "expect": case["expect"],
        "want": case.get("want", []),
        "say": case["say"],
        "at": round(time.time()),
        "turn_id": turn_id,
        "transcript": transcript,
        "reply": reply,
        "tools": tools,
        "labels": labels,
        "errors": errors,
        "screen": screen(turn_id, frames),
        "end_to_first_audio_ms": ms(marks, "end", "first_audible"),
        "end_to_final_ms": ms(marks, "end", "final"),
        "frames": kept,
    }


async def run_all(label: str, selected: list[dict], repeat: int) -> Path:
    await make_audio(selected)
    url, token = cloud()
    folder = OUT / label
    folder.mkdir(parents=True, exist_ok=True)
    results = folder / "results.jsonl"
    done = set()
    if results.exists():
        done = {
            (row["id"], row.get("round", 0))
            for row in map(json.loads, results.read_text().splitlines())
        }
    for round_ in range(repeat):
        for case in selected:
            if (case["id"], round_) in done:
                continue
            try:
                row = await run_turn(case, url, token)
            except Exception as error:
                print(f"slate.display_eval: {case['id']} failed: {error!r}")
                row = {
                    "id": case["id"],
                    "group": case["group"],
                    "expect": case["expect"],
                    "want": case.get("want", []),
                    "say": case["say"],
                    "failed": repr(error),
                    "screen": {"source": "none"},
                }
            row["round"] = round_
            with results.open("a") as handle:
                handle.write(json.dumps(row) + "\n")
            print(
                f"slate.display_eval: {case['id']}: {row['screen']['source']} "
                f"first audio {row.get('end_to_first_audio_ms')} ms | "
                f"{row.get('reply', '')[:90]!r}"
            )
    return results


def load(label: str) -> list[dict]:
    path = OUT / label / "results.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()]


def used(row: dict) -> bool:
    return row["screen"]["source"] not in ("none", "echo")


def right(row: dict) -> bool:
    return row["screen"]["source"] in row.get("want", [])


def score(label: str) -> dict:
    rows = [row for row in load(label) if "failed" not in row]
    show = [row for row in rows if row["expect"] == "show"]
    quiet = [row for row in rows if row["expect"] == "quiet"]
    audio = [
        row["end_to_first_audio_ms"]
        for row in rows
        if row.get("end_to_first_audio_ms") is not None
    ]
    quick = [
        row["end_to_first_audio_ms"]
        for row in rows
        if row.get("end_to_first_audio_ms") is not None and not row.get("tools")
    ]
    groups: dict[str, list[int]] = {}
    for row in show:
        hit = groups.setdefault(row["group"], [0, 0])
        hit[0] += right(row)
        hit[1] += 1
    summary = {
        "label": label,
        "turns": len(rows),
        "failed": len(load(label)) - len(rows),
        "show_cases": len(show),
        "display_use_rate": round(sum(map(used, show)) / max(1, len(show)), 3),
        "right_screen_rate": round(sum(map(right, show)) / max(1, len(show)), 3),
        "quiet_cases": len(quiet),
        "false_use_rate": round(sum(map(used, quiet)) / max(1, len(quiet)), 3),
        "first_audio_median_ms": round(statistics.median(audio)) if audio else None,
        "first_audio_p90_ms": round(statistics.quantiles(audio, n=10)[-1])
        if len(audio) >= 10
        else None,
        "first_audio_no_tool_median_ms": round(statistics.median(quick))
        if quick
        else None,
        "by_group": {name: f"{a}/{b}" for name, (a, b) in sorted(groups.items())},
        "misses": [row["id"] for row in show if not right(row)],
        "false_uses": [row["id"] for row in quiet if used(row)],
    }
    (OUT / label / "score.json").write_text(json.dumps(summary, indent=2))
    return summary


def scene_for(row: dict):
    shown = row["screen"]
    asked = (row.get("transcript") or row["say"])[:64]
    scene = replace(BASE, state=RESPOND, asked=asked)
    if row.get("at"):
        local = datetime.fromtimestamp(row["at"], zone())
        scene = replace(scene, epoch=row["at"] + int(local.utcoffset().total_seconds()))
    source = shown["source"]
    if source == "approval":
        return replace(scene, approval=True, note=shown.get("note", ""))
    if source == "outcome":
        return replace(scene, content="outcome", outcome=Outcome(kind=shown["outcome"]))
    if source in ("note", "echo"):
        return replace(scene, content="note", note=shown.get("note", ""))
    if source == "timer":
        return replace(
            scene,
            content="card",
            card={"kind": "timer"},
            timer=shown["card"],
        )
    if source in ("answer", "weather", "list", "task", "confirm"):
        return replace(scene, content="card", card={"kind": source, **shown["card"]})
    return scene


def render_all(label: str) -> None:
    host = Host()
    try:
        renderer = host.renderer()
        folder = OUT / label / "screens"
        folder.mkdir(parents=True, exist_ok=True)
        parsed = {}
        for row in load(label):
            for frame in row.get("frames", []):
                if frame.get("type") == "card" and frame.get("turn_id") == row.get(
                    "turn_id"
                ):
                    parsed[row["id"]] = renderer.parse(frame)
            renderer.set(scene_for(row))
            frame = renderer.render(30, full=True)
            image = Image.fromarray(rgb888(frame.pixels))
            image.save(folder / f"{row['id']}-{row.get('round', 0)}.png")
        renderer.close()
        (OUT / label / "firmware_parse.json").write_text(json.dumps(parsed, indent=2))
        refused = {key: why for key, (said, why) in parsed.items() if said != "show"}
        print(
            f"slate.display_eval: firmware parsed {len(parsed)} cards; "
            f"refused {refused}"
        )
    finally:
        host.close()


def sheet(labels: list[str], ids: list[str], output: Path) -> None:
    scale = 1
    tile_w, tile_h = 240 * scale, 320 * scale
    caption = 70
    font = ImageFont.load_default(size=13)
    rows = {label: {row["id"]: row for row in load(label)} for label in labels}
    canvas = Image.new(
        "RGB",
        (len(ids) * (tile_w + 12) + 12, len(labels) * (tile_h + caption + 28) + 12),
        (24, 24, 28),
    )
    draw = ImageDraw.Draw(canvas)
    for li, label in enumerate(labels):
        top = 12 + li * (tile_h + caption + 28)
        draw.text((12, top), label, fill=(230, 230, 230), font=font)
        for ci, case_id in enumerate(ids):
            left = 12 + ci * (tile_w + 12)
            row = rows[label].get(case_id)
            if row is None:
                continue
            path = OUT / label / "screens" / f"{case_id}-{row.get('round', 0)}.png"
            tile = Image.open(path).resize((tile_w, tile_h))
            canvas.paste(tile, (left, top + 18))
            words = f'"{row["say"]}"'
            lines = [words[i : i + 34] for i in range(0, min(len(words), 102), 34)]
            for n, line in enumerate(lines):
                draw.text(
                    (left, top + 22 + tile_h + n * 15),
                    line,
                    fill=(200, 200, 200),
                    font=font,
                )
            audio = row.get("end_to_first_audio_ms")
            draw.text(
                (left, top + 22 + tile_h + 48),
                f"{row['screen']['source']} | first audio {audio} ms",
                fill=(150, 200, 255),
                font=font,
            )
    output.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(output)
    print(f"slate.display_eval: wrote {output}")


def main() -> None:
    parser = argparse.ArgumentParser(prog="eval_display")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run")
    run.add_argument("label")
    run.add_argument("--only", nargs="*")
    run.add_argument("--repeat", type=int, default=1)
    scored = commands.add_parser("score")
    scored.add_argument("label")
    drawn = commands.add_parser("render")
    drawn.add_argument("label")
    sheet_command = commands.add_parser("sheet")
    sheet_command.add_argument("--labels", nargs="+", required=True)
    sheet_command.add_argument("--ids", nargs="+", required=True)
    sheet_command.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "run":
        selected = [c for c in cases() if not args.only or c["id"] in args.only]
        asyncio.run(run_all(args.label, selected, args.repeat))
        print(json.dumps(score(args.label), indent=2))
    elif args.command == "score":
        print(json.dumps(score(args.label), indent=2))
    elif args.command == "render":
        render_all(args.label)
    else:
        sheet(args.labels, args.ids, args.output)


if __name__ == "__main__":
    main()
